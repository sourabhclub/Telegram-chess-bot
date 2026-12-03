"""Chess Arena Telegram bot: chat menu, Mini App launcher and group inline card.

The inline card opens the bot in private chat first; the private-chat button then
opens the Mini App. A game-specific invite/join flow is a separate backend step.
"""
import logging
import os
from urllib.parse import quote

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQueryResultArticle,
    InputTextMessageContent,
    KeyboardButton,
    ReplyKeyboardMarkup,
    Update,
    WebAppInfo,
)
from server import create_private_invite

from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    InlineQueryHandler,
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
logger = logging.getLogger("chess_arena_bot")


def main_menu() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [
            [KeyboardButton("♟ Play Chess", web_app=WebAppInfo(url=MINI_APP_URL))],
            [KeyboardButton("🎮 Create New Game"), KeyboardButton("👥 Invite Friends")],
            [KeyboardButton("📖 Help")],
        ],
        resize_keyboard=True,
        is_persistent=True,
        input_field_placeholder="Choose an option",
    )


def launch_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("♟ Enter The Game", web_app=WebAppInfo(url=MINI_APP_URL))]]
    )


WELCOME = (
    "♟ *Welcome to Chess Arena!*\n\n"
    "Play online chess, challenge friends, and track your games.\n\n"
    "Tap *Play Chess* to open the full-screen game."
)

HELP_TEXT = (
    "📖 *Chess Arena Help*\n\n"
    "• *Play Chess* — opens Chess Arena in Telegram.\n"
    "• *Create New Game* — opens the game so you can choose your settings.\n"
    "• *Invite Friends* — share Chess Arena with a friend.\n\n"
    "Group inline card is available by typing @SourabhChessBot in a group."
)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    # Private game links are opened in the Mini App with their unique invite token.
    if context.args and context.args[0].startswith("invite_"):
        invite_id = context.args[0][7:]
        invite_url = MINI_APP_URL + ("&" if "?" in MINI_APP_URL else "?") + "invite=" + quote(invite_id, safe="")
        await update.effective_message.reply_text(
            "♟ Private Chess Arena invitation\n\nOpen the invite to join this one-time game.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("♟ Open Private Game", web_app=WebAppInfo(url=invite_url))]])
        )
        return

    # Group inline card deep-links into this private chat. Open the Mini App here,
    # because Telegram Web App buttons are supported in private bot chats.
    if context.args and context.args[0].startswith("groupgame"):
        await update.effective_message.reply_text(
            "♟ Chess Arena challenge\n\nOpen the game to choose your time control and side.",
            reply_markup=launch_keyboard(),
        )
        return

    await update.effective_message.reply_text(
        WELCOME, parse_mode="Markdown", reply_markup=main_menu()
    )


async def play(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(
        "♟ Chess Arena is ready. Tap below to open the game.",
        reply_markup=launch_keyboard(),
    )


async def create_game(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not user:
        await update.effective_message.reply_text("Open this command in a private chat with the bot.")
        return
    invite_id = create_private_invite(user.id)
    # Direct Mini App deep link: opens the configured Main Mini App, not bot chat.
    deep_link = f"https://t.me/{BOT_USERNAME}?startapp=invite_{invite_id}"
    share_url = "https://t.me/share/url?url=" + quote(deep_link, safe="") + "&text=" + quote("Join my private Chess Arena game! ♟", safe="")
    await update.effective_message.reply_text(
        "🎮 *Private game invitation created!*\n\n"
        "Share this one-time link with one friend. Either player can choose the settings; the first save locks them.",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("👥 Share Invite", url=share_url)],
            [InlineKeyboardButton("♟ Open Game Settings", web_app=WebAppInfo(url=MINI_APP_URL + ("&" if "?" in MINI_APP_URL else "?") + "invite=" + quote(invite_id, safe="")))],
        ]),
    )


async def invite_friends(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    share_url = (
        "https://t.me/share/url?url=" + quote(MINI_APP_URL, safe="")
        + "&text=" + quote("Join me on Chess Arena! ♟", safe="")
    )
    keyboard = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("👥 Share Chess Arena", url=share_url)],
            [InlineKeyboardButton("♟ Open Chess Arena", web_app=WebAppInfo(url=MINI_APP_URL))],
        ]
    )
    await update.effective_message.reply_text(
        "👥 Share Chess Arena with a friend.",
        reply_markup=keyboard,
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(
        HELP_TEXT, parse_mode="Markdown", reply_markup=main_menu()
    )


async def inline_game_card(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Return a group-ready card when a user types @SourabhChessBot [anything]."""
    query = update.inline_query.query.strip().lower()
    if query and query not in {"game", "chess", "new game", "play"}:
        # Keep the bot useful and predictable: any non-empty query still returns
        # the single Chess Arena launch card rather than a fake live match.
        pass

    private_start_url = f"https://t.me/{BOT_USERNAME}?start=groupgame"
    result = InlineQueryResultArticle(
        id="chess-arena-create-game",
        title="♟ Chess Arena — Create New Game",
        description="Post a Chess Arena card in this group",
        input_message_content=InputTextMessageContent(
            "♟ *Chess Arena Challenge*\n\n"
            "Create a game and invite your friends to play.\n"
            "Choose your time control and side after opening Chess Arena.",
            parse_mode="Markdown",
        ),
        reply_markup=InlineKeyboardMarkup(
            [[InlineKeyboardButton("Enter The Game", url=private_start_url)]]
        ),
    )
    await update.inline_query.answer([result], cache_time=0, is_personal=False)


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
    logger.exception("Unhandled Telegram bot error", exc_info=context.error)


def build_application() -> Application:
    application = Application.builder().token(BOT_TOKEN).build()
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(InlineQueryHandler(inline_game_card))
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
