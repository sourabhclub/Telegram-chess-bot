"""Run the existing Chess Arena backend and Telegram bot in one web service.

This is an additive launcher: server.py remains untouched. The Telegram bot uses
webhooks on the same Flask app, so no separate paid Render Background Worker
is needed.

Render Start Command:
    python server_telegram.py

Required env vars:
    TELEGRAM_BOT_TOKEN
    TELEGRAM_WEBHOOK_SECRET
    MINI_APP_URL
"""

import asyncio
import hmac
from collections import OrderedDict
import logging
import os
import re
import threading
import time
from concurrent.futures import TimeoutError as FutureTimeout

from flask import jsonify, request
from telegram import Update
from telegram.error import NetworkError, RetryAfter

from server import app, socketio, create_telegram_invite_for_user, rate_allowed, abuse_notice
from bot import BOT_TOKEN, MINI_APP_URL, build_application

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
# HTTP client INFO logs may include token-bearing Telegram API URLs.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger("chess_arena_telegram_webhook")
logger.info("Private invitation backend API loaded: %s", callable(create_telegram_invite_for_user))

WEBHOOK_SECRET = os.environ.get("TELEGRAM_WEBHOOK_SECRET", "").strip()
PUBLIC_BASE_URL = os.environ.get("RENDER_EXTERNAL_URL", "").rstrip("/")
WEBHOOK_PATH = "/telegram/webhook"
GATEWAY = os.getenv('TELEGRAM_GATEWAY_URL','').rstrip('/')
# Live edge cutover requires an explicit operator verification; direct Render remains default.
if GATEWAY and os.getenv('TELEGRAM_GATEWAY_VERIFIED')!='1':
    logger.warning('Telegram gateway configured but not verified; using direct origin webhook')
    GATEWAY=''
EDGE_SECRET = os.getenv('EDGE_SECRET','')

bot_loop = asyncio.new_event_loop()
bot_application = None
bot_ready = threading.Event()
bot_start_error = None
bot_start_seconds = None
UPDATE_LOCK = threading.Lock()
RECENT_UPDATES = OrderedDict()
UPDATE_TTL = 3600
UPDATE_MAX = 10000
DIAGNOSTICS_TOKEN = os.environ.get('SECURITY_DIAGNOSTICS_TOKEN', '').strip()



def _run_bot_loop() -> None:
    asyncio.set_event_loop(bot_loop)
    bot_loop.run_forever()


def _valid_configuration() -> bool:
    if GATEWAY and (not re.fullmatch(r'https://[A-Za-z0-9.-]+',GATEWAY)
                    or not re.fullmatch(r'[A-Za-z0-9_-]{32,256}',EDGE_SECRET)
                    or len({EDGE_SECRET,WEBHOOK_SECRET,os.getenv('INVITE_KEY')}) != 3 or len(os.getenv('INVITE_KEY',''))<32):
        logger.error('Invalid Telegram gateway URL or secrets')
        return False
    if not BOT_TOKEN:
        logger.error("Missing TELEGRAM_BOT_TOKEN environment variable.")
        return False
    if not MINI_APP_URL.startswith("https://"):
        logger.error("MINI_APP_URL must be an HTTPS URL.")
        return False
    if not PUBLIC_BASE_URL.startswith("https://"):
        logger.error("RENDER_EXTERNAL_URL is missing; this launcher is intended for Render.")
        return False
    if not re.fullmatch(r"[A-Za-z0-9_-]{32,256}", WEBHOOK_SECRET):
        logger.error("TELEGRAM_WEBHOOK_SECRET must be 32-256 chars: letters, digits, _ or -.")
        return False
    return True


async def _initialize_bot() -> None:
    """Retry transient Telegram startup failures; never duplicate a started app."""
    global bot_application, bot_start_error, bot_start_seconds
    started = time.monotonic()
    initialized = False
    running = False
    attempt = 0
    while True:
        attempt += 1
        try:
            if bot_application is None:
                bot_application = build_application()
            if not initialized:
                await bot_application.initialize()
                initialized = True
            if not running:
                await bot_application.start()
                running = True
            await bot_application.bot.set_webhook(
                url=(GATEWAY or PUBLIC_BASE_URL) + WEBHOOK_PATH,
                secret_token=EDGE_SECRET if GATEWAY else WEBHOOK_SECRET,
                allowed_updates=Update.ALL_TYPES,
                drop_pending_updates=False,
            )
            bot_start_error = None
            bot_start_seconds = round(time.monotonic() - started, 3)
            bot_ready.set()
            logger.info("Telegram bot is READY after %.3fs", bot_start_seconds)
            return
        except Exception as exc:
            bot_start_error = "initialization_failed"
            logger.warning("Telegram startup attempt %s failed (%s)", attempt, type(exc).__name__)
            transient = isinstance(exc, (NetworkError, RetryAfter, OSError, asyncio.TimeoutError))
            if not transient:
                break
            # Keep a healthy running app if webhook registration alone failed.
            # A partly initialized app is rebuilt only after best-effort cleanup.
            if not running and bot_application is not None:
                try:
                    if bot_application.running:
                        await bot_application.stop()
                    await bot_application.shutdown()
                except Exception:
                    logger.warning("Telegram startup cleanup deferred")
                bot_application = None
                initialized = False
            delay = min(60, 2 ** min(attempt, 6))
            if isinstance(exc, RetryAfter):
                retry = exc.retry_after
                delay = max(delay, retry.total_seconds() if hasattr(retry, "total_seconds") else float(retry))
            await asyncio.sleep(delay)
    if bot_application is not None:
        try:
            if bot_application.running:
                await bot_application.stop()
            await bot_application.shutdown()
        except Exception:
            logger.warning("Telegram final startup cleanup deferred")
    bot_application = None
    logger.error("Telegram startup unavailable; web chess remains available")


@app.post(WEBHOOK_PATH)
def telegram_webhook():
    supplied_secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    # A separate budget for invalid secrets cannot exhaust the valid webhook budget.
    if not WEBHOOK_SECRET or not re.fullmatch(r"[A-Za-z0-9_-]{32,256}", supplied_secret) or not hmac.compare_digest(supplied_secret, WEBHOOK_SECRET):
        if not rate_allowed(('invalid-webhook', request.remote_addr or 'unknown'), 180):
            abuse_notice('invalid_webhook')
            return jsonify({"ok": False, "error": "rate_limited"}), 429, {'Retry-After': '60'}
        return jsonify({"ok": False, "error": "unauthorized"}), 403
    if not bot_ready.is_set() or bot_application is None:
        return jsonify({"ok": False, "error": "bot_starting"}), 503
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or type(payload.get('update_id')) is not int or not 0 <= payload['update_id'] < 2**63:
        return jsonify({"ok": False, "error": "invalid_json"}), 400
    update_id = payload['update_id']
    # Serialize queue acceptance; repeated Telegram deliveries do not create
    # duplicate invitations or replies during the bounded in-process window.
    if not UPDATE_LOCK.acquire(timeout=0.25):
        abuse_notice('webhook_queue_busy')
        return jsonify({"ok": False, "error": "queue_busy"}), 503, {'Retry-After': '1'}
    try:
        now = time.monotonic()
        while RECENT_UPDATES and (next(iter(RECENT_UPDATES.values())) + UPDATE_TTL <= now):
            RECENT_UPDATES.popitem(last=False)
        if update_id in RECENT_UPDATES:
            return jsonify({"ok": True})
        if not rate_allowed(('telegram-webhook',), 1200):
            return jsonify({"ok": False, "error": "rate_limited"}), 429, {'Retry-After': '60'}
        if bot_application.update_queue.qsize() >= 1000:
            return jsonify({"ok": False, "error": "queue_busy"}), 503
        future = None
        try:
            update = Update.de_json(payload, bot_application.bot)
            future = asyncio.run_coroutine_threadsafe(bot_application.update_queue.put(update), bot_loop)
            future.result(timeout=3)
        except FutureTimeout:
            if future is not None:
                future.cancel()
            logger.warning("Timed out queueing Telegram update")
            return jsonify({"ok": False, "error": "queue_timeout"}), 503
        except Exception as exc:
            logger.error("Could not accept Telegram update (%s)", type(exc).__name__)
            return jsonify({"ok": False, "error": "update_error"}), 500
        RECENT_UPDATES[update_id] = now
        if len(RECENT_UPDATES) > UPDATE_MAX:
            RECENT_UPDATES.popitem(last=False)
    finally:
        UPDATE_LOCK.release()
    return jsonify({"ok": True})


@app.get("/telegram/status")
def telegram_status():
    return jsonify({"status": "ready" if bot_ready.is_set() else "starting"})


@app.get("/telegram/diagnostics")
def telegram_diagnostics():
    """Optional private diagnostics; disabled unless a separate token is configured."""
    if len(DIAGNOSTICS_TOKEN) < 32:
        return jsonify({"error": "not_found"}), 404
    auth = request.headers.get('Authorization', '')
    supplied = auth[7:] if auth.startswith('Bearer ') else ''
    if not supplied or not hmac.compare_digest(supplied.encode(), DIAGNOSTICS_TOKEN.encode()):
        return jsonify({"error": "unauthorized"}), 403
    if not bot_ready.is_set() or bot_application is None:
        return jsonify({
            "status": "starting",
            "bot_start_error": bot_start_error,
        }), 503

    async def collect_diagnostics():
        webhook_info = await bot_application.bot.get_webhook_info()
        bot_info = await bot_application.bot.get_me()
        return webhook_info, bot_info

    try:
        future = asyncio.run_coroutine_threadsafe(
            collect_diagnostics(), bot_loop
        )
        webhook_info, bot_info = future.result(timeout=10)
        return jsonify({
            "status": "ready",
            "bot_username": bot_info.username,
            "supports_inline_queries": getattr(bot_info, "supports_inline_queries", None),
            "webhook_url_configured": bool(webhook_info.url),
            "pending_update_count": webhook_info.pending_update_count,
            "allowed_updates": webhook_info.allowed_updates,
            "last_error_date": webhook_info.last_error_date.isoformat()
                if webhook_info.last_error_date else None,
            "last_error_message": "webhook_delivery_failed" if webhook_info.last_error_message else None,
            "max_connections": webhook_info.max_connections,
        })
    except FutureTimeout:
        logger.warning("Timed out collecting Telegram diagnostics")
        return jsonify({"status": "error", "error": "diagnostics_timeout"}), 504
    except Exception as exc:
        logger.error("Failed to collect Telegram diagnostics (%s)", type(exc).__name__)
        return jsonify({"status": "error", "error": "diagnostics_failed"}), 500


def start_telegram() -> None:
    if _valid_configuration():
        from server import db_connect
        from moderation_delivery import start
        start(db_connect, BOT_TOKEN, MINI_APP_URL)
        thread = threading.Thread(target=_run_bot_loop, name="telegram-async-loop", daemon=True)
        thread.start()

        # Do not block web-service startup on Telegram network calls.
        # _initialize_bot() sets bot_ready only after all startup stages succeed.
        asyncio.run_coroutine_threadsafe(_initialize_bot(), bot_loop)
        logger.info("Telegram initialization scheduled in background")
    else:
        logger.error("Telegram bot not initialized; chess web server will still start.")

def main() -> None:
    start_telegram()
    port = int(os.environ.get("PORT", "5000"))
    logger.info("Starting Chess Arena Flask/Socket.IO server on port %s", port)
    socketio.run(app, host="0.0.0.0", port=port, allow_unsafe_werkzeug=True)


if __name__ == "__main__":
    main()
