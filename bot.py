"""Chess Arena Telegram bot: chat menu, Mini App launcher and group inline card.

The inline card opens the bot in private chat first; the private-chat button then
opens the Mini App. A game-specific invite/join flow is a separate backend step.
"""
import logging
import asyncio
import os
from urllib.parse import quote

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQueryResultArticle,
    InputTextMessageContent,
    InputMediaAnimation,
    LinkPreviewOptions,
    KeyboardButton,
    ReplyKeyboardMarkup,
    Update,
    WebAppInfo,
)
from telegram.error import NetworkError, RetryAfter, Forbidden, BadRequest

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
    f"In a group or private chat, type @{BOT_USERNAME} and tap Chess Challenge. Animation appears in chats that allow it. Type classic for a text-only invitation."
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


INVITE_ASSETS = "https://sourabhclub.github.io/Telegram-chess-bot/"
INVITE_CAPTION = "♟ *Chess Arena — Chess Challenge*\nChallenge a player in a real-time match."


def inline_invite_keyboard(invite_id):
    deep_link = f"https://t.me/{BOT_USERNAME}?startapp=invite_{invite_id}"
    return InlineKeyboardMarkup([[InlineKeyboardButton("▶ Join Match", url=deep_link)]])


async def inline_game_card(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """A list-style result sends immediately, without opening a media picker."""
    query = update.inline_query
    try:
        from server import create_telegram_invite_for_user
        user = query.from_user
        typed = (query.query or "").strip().lower()
        # Default to animation in direct chats and groups. Telegram enforces chat
        # permissions; if the media edit is rejected, the original text card stays.
        animated = typed == "animated" or (
            typed != "classic" and query.chat_type in ("private", "sender", "group", "supergroup")
        )
        invite_id = await asyncio.to_thread(create_telegram_invite_for_user, user.id, user.username or "", user.first_name or "", user.last_name or "")
        result = InlineQueryResultArticle(
            id=("A" if animated else "C") + invite_id,
            title="♟ Chess Challenge",
            description="Animated invitation · chats allowing GIFs" if animated else "Tap to send · ready to play",
            thumbnail_url=INVITE_ASSETS + "chess_challenge_thumb.jpg",
            input_message_content=InputTextMessageContent(
                INVITE_CAPTION, parse_mode="Markdown",
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            ),
            reply_markup=inline_invite_keyboard(invite_id),
        )
        await query.answer([result], cache_time=0, is_personal=True)
    except Exception as exc:
        logger.warning("Could not create inline private invitation (%s)", type(exc).__name__)
        await query.answer([], cache_time=0, is_personal=True)


async def chosen_inline_game_card(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Remember only the selected card; animation remains best effort."""
    import re
    chosen=update.chosen_inline_result
    if not chosen or not chosen.inline_message_id or not re.fullmatch(r"[AC][A-Za-z0-9_-]{16}",chosen.result_id):return
    invite_id=chosen.result_id[1:]
    try:
        from server import invite_row, v7_invite_expired
        row=await asyncio.to_thread(invite_row,invite_id)
        if not row or row['owner_token']!='tg:'+str(chosen.from_user.id) or row['status']!='waiting' or v7_invite_expired(row):return
        animated=False
        if chosen.result_id[0]=='A':
            try:
                await context.bot.edit_message_media(inline_message_id=chosen.inline_message_id,
                    media=InputMediaAnimation(media=INVITE_ASSETS+"chess_challenge.mp4",caption=INVITE_CAPTION,parse_mode="Markdown"),
                    reply_markup=inline_invite_keyboard(invite_id))
                animated=True
            except Exception as exc:
                logger.info("Animated invitation left as text (%s)",type(exc).__name__)
        try:
            from server import v77_remember_inline
            await asyncio.to_thread(v77_remember_inline,invite_id,chosen.inline_message_id,animated)
        except Exception as exc:
            logger.info("Smart card registration unavailable (%s)",type(exc).__name__)
    except Exception as exc:
        logger.info("Inline invitation unavailable (%s)",type(exc).__name__)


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


def v77_card_fields(row):
    status=row['status']
    a=row['white_name'] or row['owner_name'] or 'Player'
    b=row['black_name'] or row['opponent_name'] or 'Player'
    if status=='cancelled':
        caption='♟ CHESS ARENA\nChallenge cancelled.'
        keyboard=None
    else:
        caption='♟ CHESS ARENA\n'+a+' vs '+b+'\n'+('Live match' if status=='started' else 'Result · '+row['result'])
        keyboard=InlineKeyboardMarkup([[InlineKeyboardButton('▶ Watch Match' if status=='started' else '▶ Open Replay',url=f"https://t.me/{BOT_USERNAME}?startapp=invite_{row['invite_id']}")]])
    return caption,keyboard


async def v77_card_worker(application):
    """Poll only changed selected invitations, never the move path."""
    import time
    from server import db_connect
    def pending():
        with db_connect() as conn:
            rows=conn.execute("""SELECT a.invite_id,a.inline_id,a.animated,a.stage,i.status,i.settings_json,
              po.username AS owner_name,pp.username AS opponent_name,h.white_name,h.black_name,h.result
              FROM arena_v77_inline a JOIN telegram_invites i ON i.invite_id=a.invite_id
              LEFT JOIN players po ON po.token=i.owner_token LEFT JOIN players pp ON pp.token=i.opponent_token
              LEFT JOIN history h ON h.game_id=i.game_id
              WHERE i.status IN ('started','finished','cancelled') AND a.stage<>i.status
                AND a.stage<>'unavailable' ORDER BY a.updated LIMIT 12""").fetchall()
            return [dict(r) for r in rows]
    def mark(row,stage):
        with db_connect() as conn:
            conn.execute('UPDATE arena_v77_inline SET stage=?,updated=? WHERE invite_id=? AND stage=?',(stage,time.time(),row['invite_id'],row['stage']))
    while True:
        try:
            rows=await asyncio.to_thread(pending)
            for row in rows:
                status=row['status']
                if status=='finished' and not row['result']:continue
                caption,keyboard=v77_card_fields(row)
                try:
                    if row['animated']:
                        await application.bot.edit_message_caption(inline_message_id=row['inline_id'],caption=caption,reply_markup=keyboard)
                    else:
                        await application.bot.edit_message_text(inline_message_id=row['inline_id'],text=caption,reply_markup=keyboard,link_preview_options=LinkPreviewOptions(is_disabled=True))
                    await asyncio.to_thread(mark,row,status)
                except Exception as exc:
                    # Telegram can reject expired/deleted/permission-limited inline cards.
                    # Do not retry forbidden edits; use original playable invitation link.
                    logger.info("Smart card edit not applied (%s)",type(exc).__name__)
                    if isinstance(exc, RetryAfter):
                        delay = exc.retry_after
                        await asyncio.sleep(min(60, max(1, delay.total_seconds() if hasattr(delay, 'total_seconds') else float(delay))))
                        break
                    elif isinstance(exc, (Forbidden, BadRequest)) and not isinstance(exc, NetworkError):
                        if 'message is not modified' in str(exc).lower():
                            await asyncio.to_thread(mark,row,status)
                        else:
                            await asyncio.to_thread(mark,row,'unavailable')
                    # Transient failures remain pending for the next poll.
                await asyncio.sleep(.2)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.info("Smart card check deferred (%s)",type(exc).__name__)
        await asyncio.sleep(12)

async def v77_card_start(application):
    application.bot_data['v77_card_task']=asyncio.create_task(v77_card_worker(application))

async def v77_card_stop(application):
    task=application.bot_data.pop('v77_card_task',None)
    if task:
        task.cancel()
        try:await task
        except asyncio.CancelledError:pass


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
