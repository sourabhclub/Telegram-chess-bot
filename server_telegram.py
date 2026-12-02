"""Run the existing Chess Arena backend and Telegram bot in one web service.

This is an additive launcher: server.py remains untouched. The Telegram bot uses
webhooks on the same Flask app, so no separate paid Render Background Worker is
needed.

Render Start Command (only after this file is uploaded and env vars are set):
    python server_telegram.py

Required env vars:
    TELEGRAM_BOT_TOKEN       BotFather token (keep secret)
    TELEGRAM_WEBHOOK_SECRET Random 32+ character secret using A-Z, a-z, 0-9, _ or -
    MINI_APP_URL             HTTPS Telegram Mini App URL
"""

import asyncio
import logging
import os
import re
import threading
from concurrent.futures import TimeoutError as FutureTimeout

from flask import jsonify, request
from telegram import Update

from server import app, socketio
from bot import BOT_TOKEN, MINI_APP_URL, build_application

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("chess_arena_telegram_webhook")

WEBHOOK_SECRET = os.environ.get("TELEGRAM_WEBHOOK_SECRET", "").strip()
PUBLIC_BASE_URL = os.environ.get("RENDER_EXTERNAL_URL", "").rstrip("/")
WEBHOOK_PATH = "/telegram/webhook"

bot_loop = asyncio.new_event_loop()
bot_application = None
bot_ready = threading.Event()
bot_start_error = None


def _run_bot_loop() -> None:
    asyncio.set_event_loop(bot_loop)
    bot_loop.run_forever()


def _valid_configuration() -> bool:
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
    global bot_application
    bot_application = build_application()
    await bot_application.initialize()
    await bot_application.start()
    await bot_application.bot.set_webhook(
        url=PUBLIC_BASE_URL + WEBHOOK_PATH,
        secret_token=WEBHOOK_SECRET,
        allowed_updates=Update.ALL_TYPES,
        drop_pending_updates=False,
    )
    logger.info("Telegram webhook registered at %s", PUBLIC_BASE_URL + WEBHOOK_PATH)


@app.post(WEBHOOK_PATH)
def telegram_webhook():
    if not bot_ready.is_set() or bot_application is None:
        return jsonify({"ok": False, "error": "bot_starting"}), 503

    supplied_secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not supplied_secret or not __import__("hmac").compare_digest(supplied_secret, WEBHOOK_SECRET):
        return jsonify({"ok": False, "error": "unauthorized"}), 403

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"ok": False, "error": "invalid_json"}), 400

    try:
        update = Update.de_json(payload, bot_application.bot)
        future = asyncio.run_coroutine_threadsafe(
            bot_application.update_queue.put(update), bot_loop
        )
        future.result(timeout=3)
    except FutureTimeout:
        logger.warning("Timed out queueing Telegram update")
        return jsonify({"ok": False, "error": "queue_timeout"}), 503
    except Exception:
        logger.exception("Failed to accept Telegram update")
        return jsonify({"ok": False, "error": "update_error"}), 500

    return jsonify({"ok": True})


@app.get("/telegram/status")
def telegram_status():
    return jsonify({"status": "ready" if bot_ready.is_set() else "starting"})


def main() -> None:
    global bot_start_error
    if _valid_configuration():
        thread = threading.Thread(target=_run_bot_loop, name="telegram-async-loop", daemon=True)
        thread.start()
        try:
            asyncio.run_coroutine_threadsafe(_initialize_bot(), bot_loop).result(timeout=30)
            bot_ready.set()
        except Exception as exc:
            bot_start_error = str(exc)
            logger.exception("Telegram bot initialization failed")
    else:
        logger.error("Telegram bot not initialized; chess web server will still start.")

    port = int(os.environ.get("PORT", "5000"))
    logger.info("Starting Chess Arena Flask/Socket.IO server on port %s", port)
    socketio.run(app, host="0.0.0.0", port=port, allow_unsafe_werkzeug=True)


if __name__ == "__main__":
    main()
