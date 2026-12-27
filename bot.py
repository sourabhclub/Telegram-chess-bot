"""Chess Arena Telegram bot: chat menu, Mini App launcher and group inline card.

The inline card opens the existing Mini App invite and is updated independently
of the game using already persisted challenge and history data.
"""
import logging
import asyncio
import json
import re
import time
import os
from urllib.parse import quote

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQueryResultPhoto,
    InputTextMessageContent,
    InputMediaPhoto,
    LinkPreviewOptions,
    KeyboardButton,
    ReplyKeyboardMarkup,
    Update,
    WebAppInfo,
)
from telegram.error import BadRequest, Forbidden, RetryAfter
from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    ContextTypes,
    InlineQueryHandler,
    ChosenInlineResultHandler,
    MessageHandler,
    filters,
)

BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
MINI_APP_URL = os.environ.get(
    "MINI_APP_URL", "https://sourabhclub.github.io/Telegram-chess-bot/"
).strip()
BOT_USERNAME = os.environ.get("BOT_USERNAME", "SourabhChessBot").strip().lstrip("@")

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger("chess_arena_bot")


def main_menu() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [
            [KeyboardButton("♟ Play Chess", web_app=WebAppInfo(url=MINI_APP_URL))],
            [KeyboardButton("🎮 Create New Game"), KeyboardButton("👥 Invite Friends")],
            [KeyboardButton("📖 Help")],
        ],
        resize_keyboard=True,
        is_persistent=False,
        one_time_keyboard=False,
        input_field_placeholder="Choose an option",
    )


def launch_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("♟ Join Match", web_app=WebAppInfo(url=MINI_APP_URL))]]
    )


WELCOME_BANNER = "https://raw.githubusercontent.com/sourabhclub/Telegram-chess-bot/main/chess_preview.png"


def welcome_keyboard():
    rows = [
        [InlineKeyboardButton("♟ Open Chess Arena", web_app=WebAppInfo(url=MINI_APP_URL))],
        [InlineKeyboardButton("Play with Friends", switch_inline_query="")],
        [InlineKeyboardButton("New Game", callback_data="arena:new"), InlineKeyboardButton("My Profile", web_app=WebAppInfo(url=MINI_APP_URL + ("&" if "?" in MINI_APP_URL else "?") + "view=profile"))],
        [InlineKeyboardButton("Add to Group", url=f"https://t.me/{BOT_USERNAME}?startgroup=groupgame"), InlineKeyboardButton("How to Play", callback_data="arena:help")],
    ]
    updates = os.getenv("ARENA_UPDATES_URL", "").strip()
    community = os.getenv("ARENA_COMMUNITY_URL", "").strip()
    links = []
    if updates.startswith("https://t.me/"):
        links.append(InlineKeyboardButton("Updates", url=updates))
    if community.startswith("https://t.me/"):
        links.append(InlineKeyboardButton("Community", url=community))
    if links:
        rows.append(links)
    return InlineKeyboardMarkup(rows)


def welcome_text(user, stats=None):
    name = (user.first_name or "Player").strip()[:48]
    intro = f"♟ CHESS ARENA\n\nWelcome, {name}!\n"
    if stats is None:
        return intro + "\nRatings temporarily unavailable.\n\nPlay online, challenge friends or review your games."
    games = int(stats["games"] or 0)
    win_rate = round(100 * int(stats["wins"] or 0) / games) if games else 0
    lines = [f"Overall · {stats['rating']} Elo · {games} games · {win_rate}% wins", ""]
    for label, icon in (("Bullet", "⚡"), ("Blitz", "🔥"), ("Rapid", "◷"), ("Classical", "♜")):
        category = stats["ratings"].get(label, {"rating": 1200, "games": 0})
        lines.append(f"{icon} {label}  {category['rating']} · {category['games']} games")
    return intro + "\n".join(lines) + "\n\nPlay online, challenge friends or review your games."


async def welcome_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if query.data == "arena:new":
        await create_game(update, context)
    elif query.data == "arena:help":
        await help_command(update, context)


HELP_TEXT = (
    "📖 *Chess Arena — Help*\n\n"
    "• *Play Chess* — Open the Mini App.\n"
    "• *Create New Game* — Create a Chess Challenge.\n"
    "• *Invite Friends* — Share a match invitation.\n"
    "• *Game Analysis* — Review completed games or import PGN inside the app.\n\n"
    f"In a group or private chat, type @{BOT_USERNAME} and tap Chess Challenge. The card updates as the match starts and finishes."
)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if context.args and context.args[0].startswith("invite_"):
        invite_id = context.args[0][7:]
        invite_url = MINI_APP_URL + "?invite=" + quote(invite_id, safe="")
        await update.effective_message.reply_text(
            "♟ Chess Challenge! Open the match to play or watch.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Join Match", web_app=WebAppInfo(url=invite_url))]]),
        )
        return
    if context.args and context.args[0].startswith("groupgame"):
        await update.effective_message.reply_text(
            "♟ Chess Arena challenge\n\nCreate a Chess Challenge and share its unique link.",
            reply_markup=launch_keyboard(),
        )
        return
    # Mini App buttons are supported in private bot chats. In a group keep
    # the existing deep-link challenge flow rather than sending a private button.
    if update.effective_chat.type != "private":
        await update.effective_message.reply_text("♟ Chess Arena · Open the bot to play.", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Open Chess Arena", url=f"https://t.me/{BOT_USERNAME}?startapp")]]))
        return
    stats = None
    try:
        from server import telegram_welcome_ratings
        stats = await asyncio.wait_for(asyncio.to_thread(telegram_welcome_ratings, update.effective_user.id), timeout=3)
    except Exception:
        logger.info("Welcome ratings temporarily unavailable")
    text = welcome_text(update.effective_user, stats)
    keyboard = welcome_keyboard()
    try:
        await update.effective_message.reply_photo(photo=WELCOME_BANNER, caption=text, reply_markup=keyboard)
    except Exception:
        await update.effective_message.reply_text(text, reply_markup=keyboard)


async def play(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(
        "♟ Chess Arena is ready. Tap below to open the game.",
        reply_markup=launch_keyboard(),
    )


async def create_game(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        from server import create_telegram_invite_for_user
        user = update.effective_user
        invite_id = await asyncio.to_thread(create_telegram_invite_for_user, user.id, user.username or "", user.first_name or "", user.last_name or "")
        deep_link = f"https://t.me/{BOT_USERNAME}?startapp=invite_{invite_id}"
        share_url = "https://t.me/share/url?url=" + quote(deep_link, safe="") + "&text=" + quote("Join my Chess Arena challenge! ♟", safe="")
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("♟ Join Match", url=deep_link)],
            [InlineKeyboardButton("👥 Invite Player", url=share_url)],
        ])
        await update.effective_message.reply_photo(
            photo="https://raw.githubusercontent.com/sourabhclub/Telegram-chess-bot/main/chess_preview.png",
            caption=("♟ *Chess Arena — Chess Challenge*\n\n"
                     "A unique invitation is ready. You or your friend can set the settings first. "
                     "The first save locks them. One opponent can play; others can watch and chat."),
            parse_mode="Markdown", reply_markup=keyboard,
        )
    except Exception as exc:
        logger.warning("Could not create private invitation (%s)", type(exc).__name__)
        await update.effective_message.reply_text("Could not create a challenge right now. Please try again.")


async def invite_friends(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        from server import create_telegram_invite_for_user
        user = update.effective_user
        invite_id = await asyncio.to_thread(create_telegram_invite_for_user, user.id, user.username or "", user.first_name or "", user.last_name or "")
        deep_link = f"https://t.me/{BOT_USERNAME}?startapp=invite_{invite_id}"
        share_url = "https://t.me/share/url?url=" + quote(deep_link, safe="") + "&text=" + quote("Join my Chess Arena challenge! ♟", safe="")
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("♟ Join Match", url=deep_link)],
            [InlineKeyboardButton("👥 Invite Player", url=share_url)],
        ])
        await update.effective_message.reply_photo(
            photo="https://raw.githubusercontent.com/sourabhclub/Telegram-chess-bot/main/chess_preview.png",
            caption="♟ *Chess Arena — Chess Challenge*\n\nShare this unique invitation with a friend. The first player to save settings locks the match settings.",
            parse_mode="Markdown", reply_markup=keyboard,
        )
    except Exception as exc:
        logger.warning("Could not create invite link (%s)", type(exc).__name__)
        await update.effective_message.reply_text("Could not create an invitation right now. Please try again.")


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(
        HELP_TEXT, parse_mode="Markdown", reply_markup=main_menu()
    )


# Static art is hosted on the existing free Pages site, not generated on Render.
INVITE_ASSETS = MINI_APP_URL.split("?", 1)[0].rstrip("/") + "/"
CARD_POLL_SECONDS = 12
CARD_BATCH_SIZE = 12
RESULT_CODES = {"1-0", "0-1", "1/2-1/2"}


def card_image(stage):
    return INVITE_ASSETS + "smart-cards/" + stage + ".jpg"


def card_link(invite_id, mode="invite"):
    return f"https://t.me/{BOT_USERNAME}?startapp={mode}_{invite_id}"


def inline_invite_keyboard(invite_id):
    return InlineKeyboardMarkup([[InlineKeyboardButton("▶ Join Match", url=card_link(invite_id))]])


async def inline_game_card(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Send an actual photo, not an article with a thumbnail."""
    query = update.inline_query
    try:
        from server import create_telegram_invite_for_user
        user = query.from_user
        invite_id = await asyncio.to_thread(
            create_telegram_invite_for_user, user.id, user.username or "",
            user.first_name or "", user.last_name or "")
        result = InlineQueryResultPhoto(
            id="P" + invite_id,
            photo_url=card_image("inline"),
            thumbnail_url=card_image("inline"),
            title="Chess Challenge",
            description="Play a match on Chess Arena",
            caption="♟ CHESS ARENA — Chess Challenge\n"
                + card_name(user.full_name) + "\nTime control: not set",
            reply_markup=inline_invite_keyboard(invite_id),
        )
        await query.answer([result], cache_time=0, is_personal=True)
    except Exception as exc:
        logger.warning("Could not create inline private invitation (%s)", type(exc).__name__)
        await query.answer([], cache_time=0, is_personal=True)


def remember_card(invite_id, inline_id, owner_id, prefix):
    """Atomic ownership check + registration before any edit. No gameplay writes."""
    from server import db_connect
    with db_connect() as conn:
        cursor = conn.execute(
            """INSERT INTO arena_v77_inline(invite_id,inline_id,animated,stage,updated)
               SELECT invite_id, ?, ?, ?, ? FROM telegram_invites
               WHERE invite_id=? AND owner_token=?
                 AND (status<>'waiting' OR created>=?)
               ON CONFLICT(invite_id) DO NOTHING""",
            (inline_id, int(prefix == "P"), "waiting" if prefix == "C" else "new",
             time.time(), invite_id, "tg:" + str(owner_id), time.time()-86400))
        return cursor.rowcount


async def chosen_inline_game_card(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chosen = update.chosen_inline_result
    if not chosen:
        return
    if not chosen.inline_message_id or not re.fullmatch(
            r"[SACP][A-Za-z0-9_-]{16}", chosen.result_id):
        logger.warning("Smart card feedback missing inline ID or invalid result format")
        return
    if not 1 <= len(chosen.inline_message_id) <= 512:
        return
    try:
        registered = await asyncio.to_thread(remember_card, chosen.result_id[1:],
                                chosen.inline_message_id, chosen.from_user.id, chosen.result_id[0])
        logger.info("Smart card registration: %s", "inserted" if registered else "already registered or ownership/expiry check failed")
        wake = context.application.bot_data.get("v77_card_wake")
        if wake is not None:
            wake.set()
    except Exception as exc:
        logger.warning("Smart card registration unavailable (%s)", type(exc).__name__)


async def menu_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = (update.effective_message.text or "").strip()
    if text == "♟ Play Chess":
        await play(update, context)
    elif text == "🎮 Create New Game":
        await create_game(update, context)
    elif text == "👥 Invite Friends":
        await invite_friends(update, context)
    elif text == "📖 Help":
        await help_command(update, context)


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.error("Unhandled Telegram bot error (%s)", type(context.error).__name__)


def card_name(value):
    # Plain text only: user names cannot forge an extra caption line or markup.
    return " ".join(str(value or "Player").split())[:48] or "Player"


def rating_label(value):
    try:
        return f" · {int(value)} Elo" if value is not None else ""
    except (TypeError, ValueError):
        return ""


def control_label(row):
    try:
        settings = json.loads(row.get("settings_json") or "{}")
        control = row.get("history_control") or settings.get("control")
        if not control:
            return "Time control: not set"
        rated = row.get("history_rated")
        if rated is None:
            rated = settings.get("rated")
        return str(control)[:24] + (" · Rated" if rated else " · Casual")
    except (ValueError, TypeError, AttributeError):
        return "Time control: not set"


def waiting_caption(row):
    return ("♟ CHESS ARENA — Chess Challenge\n"
            + card_name(row.get("owner_name")) + rating_label(row.get("owner_rating"))
            + "\n" + control_label(row) + "\nWaiting for opponent")


def card_target(row):
    status = row["status"]
    if status == "waiting":
        if row["created"] < time.time()-86400:
            return "expired"
        return "configured" if row.get("settings_json") else "waiting"
    return status


def v77_card_fields(row):
    target = card_target(row)
    invite_id = row["invite_id"]
    if target in ("waiting", "configured"):
        return waiting_caption(row), inline_invite_keyboard(invite_id)
    if target in ("cancelled", "expired"):
        return "♟ CHESS ARENA\nChallenge " + target + ".", None

    # Live colors come from the durable game's white/black tokens, not the
    # invite creator's seat. No extra player lookup or per-move engine work.
    a = row.get("white_name")
    b = row.get("black_name")
    ar = row.get("white_rating")
    br = row.get("black_rating")
    if target == "started":
        try:
            state = json.loads(row.get("live_state") or "{}")
        except (ValueError, TypeError):
            state = {}
        if not isinstance(state, dict):
            state = {}
        players = {
            row.get("owner_token"): (row.get("owner_name"), row.get("owner_rating")),
            row.get("opponent_token"): (row.get("opponent_name"), row.get("opponent_rating")),
        }
        a, ar = players.get(state.get("white_token"), (None, None))
        b, br = players.get(state.get("black_token"), (None, None))
        if not state.get("white_token") or not state.get("black_token"):
            a = b = None
    known = bool(a and b)
    if not known:
        a, ar = row.get("owner_name"), row.get("owner_rating")
        b, br = row.get("opponent_name"), row.get("opponent_rating")
    a, b = card_name(a), card_name(b)
    result = row.get("result")
    title = ("MATCH LIVE" if target == "started" else
             "DRAW" if result == "1/2-1/2" else
             a + " wins" if result == "1-0" and known else
             b + " wins" if result == "0-1" and known else "MATCH COMPLETED")
    caption = ("♟ CHESS ARENA — " + title + "\n"
               + ("⚪ " if known else "") + a + rating_label(ar) + "\n"
               + ("⚫ " if known else "") + b + rating_label(br) + "\n"
               + control_label(row))
    if target == "started":
        return caption, InlineKeyboardMarkup([[InlineKeyboardButton("▶ Watch Match", url=card_link(invite_id))]])
    if result in RESULT_CODES:
        caption += "\nResult: " + result
    return caption, InlineKeyboardMarkup([
        [InlineKeyboardButton("▶ Review Game", url=card_link(invite_id))],
        [InlineKeyboardButton("Copy PGN", url=card_link(invite_id, "pgn")),
         InlineKeyboardButton("♛ Sourabh Coach", url=card_link(invite_id, "coach"))],
    ])


PENDING_CARDS_SQL = """SELECT a.invite_id,a.inline_id,a.animated,a.stage,i.status,
  i.created,i.settings_json,i.owner_token,i.opponent_token,
  po.username AS owner_name,po.rating AS owner_rating,
  pp.username AS opponent_name,pp.rating AS opponent_rating,
  h.white_name,h.black_name,h.result,h.white_rating,h.black_rating,
  h.control AS history_control,h.rated AS history_rated,g.state_json AS live_state
  FROM arena_v77_inline a JOIN telegram_invites i ON i.invite_id=a.invite_id
  LEFT JOIN players po ON po.token=i.owner_token
  LEFT JOIN players pp ON pp.token=i.opponent_token
  LEFT JOIN history h ON h.game_id=i.game_id
  LEFT JOIN private_game_state g ON g.game_id=i.game_id
  WHERE a.stage NOT IN ('unavailable','expired')
    AND (a.stage='new'
      OR (i.status IN ('started','finished','cancelled') AND a.stage<>i.status)
      OR (i.status='waiting' AND a.stage='waiting' AND i.settings_json IS NOT NULL)
      OR (i.status='waiting' AND i.created<?))
  ORDER BY a.updated LIMIT ?"""


def pending_cards():
    from server import db_connect
    with db_connect() as conn:
        return [dict(r) for r in conn.execute(
            PENDING_CARDS_SQL, (time.time()-86400, CARD_BATCH_SIZE)).fetchall()]


def mark_card(row, stage, media):
    from server import db_connect
    with db_connect() as conn:
        conn.execute("""UPDATE arena_v77_inline SET stage=?,animated=?,updated=?
                        WHERE invite_id=? AND inline_id=? AND stage=?""",
                     (stage, int(media), time.time(), row["invite_id"],
                      row["inline_id"], row["stage"]))


def not_changed(exc):
    return isinstance(exc, BadRequest) and "message is not modified" in str(exc).lower()


def permanently_unavailable(exc):
    return isinstance(exc, Forbidden) or (isinstance(exc, BadRequest) and any(
        x in str(exc).lower() for x in ("message to edit not found", "message can't be edited",
                                        "message_id_invalid", "inline message id is invalid")))


async def edit_card(bot, row):
    """One card gets one state transition. A failed photo leaves a working link."""
    target = card_target(row)
    if target == "finished" and row.get("result") not in RESULT_CODES:
        return row["stage"], bool(row["animated"])  # History not durable yet.
    caption, keyboard = v77_card_fields(row)
    args = dict(inline_message_id=row["inline_id"], reply_markup=keyboard)
    media = bool(row["animated"])
    if target not in ("cancelled", "expired") and (media or row["stage"] == "new"):
        asset = "waiting" if target in ("waiting", "configured") else target
        try:
            await bot.edit_message_media(media=InputMediaPhoto(
                media=card_image(asset), caption=caption), **args)
            return target, True
        except BadRequest as exc:
            if not_changed(exc):
                return target, True
            if permanently_unavailable(exc):
                raise
            # URL/media permissions or older text-message edit behavior: edit
            # the existing caption/text instead; do not break the join link.
            logger.warning("Static card media edit rejected; trying caption/text fallback (%s)", type(exc).__name__)
    try:
        if media:
            await bot.edit_message_caption(caption=caption, **args)
        else:
            await bot.edit_message_text(text=caption,
                link_preview_options=LinkPreviewOptions(is_disabled=True), **args)
    except BadRequest as exc:
        if not not_changed(exc):
            raise
    if media and target not in ("cancelled", "expired"):
        return row["stage"], media  # Retry rejected artwork on next bounded poll.
    return target, media


async def v77_card_worker(application):
    """Bounded polling in bot process only; no changes to socket or match paths."""
    wake = application.bot_data["v77_card_wake"]
    while True:
        wake.clear()
        try:
            rows = await asyncio.to_thread(pending_cards)
            for row in rows:
                try:
                    stage, media = await edit_card(application.bot, row)
                    await asyncio.to_thread(mark_card, row, stage, media)
                    if stage != row["stage"]:
                        logger.info("Smart card stage: %s -> %s (photo=%s)", row["stage"], stage, media)
                except RetryAfter as exc:
                    delay = exc.retry_after
                    # No wakeup may bypass Telegram's rate limit.
                    await asyncio.sleep(max(1, delay.total_seconds() if hasattr(delay, "total_seconds") else float(delay)))
                    break
                except Exception as exc:
                    logger.info("Smart card update deferred (%s)", type(exc).__name__)
                    stage = "unavailable" if permanently_unavailable(exc) else row["stage"]
                    await asyncio.to_thread(mark_card, row, stage, bool(row["animated"]))
                await asyncio.sleep(.2)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.info("Smart card check deferred (%s)", type(exc).__name__)
        try:
            await asyncio.wait_for(wake.wait(), timeout=CARD_POLL_SECONDS)
            await asyncio.sleep(.5)  # Coalesce bursts of chosen results.
        except asyncio.TimeoutError:
            pass


async def v77_card_start(application):
    application.bot_data["v77_card_wake"] = asyncio.Event()
    application.bot_data["v77_card_task"] = asyncio.create_task(v77_card_worker(application))


async def v77_card_stop(application):
    task = application.bot_data.pop("v77_card_task", None)
    if task:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    application.bot_data.pop("v77_card_wake", None)


def build_application() -> Application:
    application = Application.builder().token(BOT_TOKEN).post_init(v77_card_start).post_shutdown(v77_card_stop).build()
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("play", play))
    application.add_handler(CommandHandler("challenge", create_game))
    application.add_handler(CommandHandler("invite", invite_friends))
    application.add_handler(CallbackQueryHandler(welcome_callback, pattern=r"^arena:(new|help)$"))
    application.add_handler(InlineQueryHandler(inline_game_card))
    application.add_handler(ChosenInlineResultHandler(chosen_inline_game_card))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, menu_text))
    application.add_error_handler(error_handler)
    return application


def main() -> None:
    if not BOT_TOKEN:
        raise SystemExit(
            "Missing TELEGRAM_BOT_TOKEN. Set it as a private environment variable; do not put it in this file."
        )
    if not MINI_APP_URL.startswith("https://"):
        raise SystemExit("MINI_APP_URL must be an HTTPS URL.")
    logger.info("Starting Chess Arena bot for @%s", BOT_USERNAME)
    build_application().run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
