"""Chess Arena Telegram bot: chat entry point and Mini App launcher.

Run as a separate process from the existing Flask/Socket.IO server:
    TELEGRAM_BOT_TOKEN=... MINI_APP_URL=https://... python bot.py

This first integration layer intentionally does not import or modify server.py.
"""

import logging
import os
from urllib.parse import quote

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    Update,
    WebAppInfo,
)
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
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
        [[InlineKeyboardButton("♟ Open Chess Arena", web_app=WebAppInfo(url=MINI_APP_URL))]]
    )


WELCOME = (
    "♟ *Welcome to Chess Arena!*\n\n"
    "Play online chess, challenge friends, and track your games.\n\n"
    "Tap *Play Chess* to open the full-screen game."
)

HELP_TEXT = (
    "📖 *Chess Arena Help*\n\n"
    "• *Play Chess* — opens Chess Arena in Telegram.\n"
    "• *Create New Game* — opens the game so you can choose your time control and start.\n"
    "• *Invite Friends* — share the Chess Arena link with a friend.\n\n"
    "The chessboard and live gameplay are provided by the Chess Arena web app."
)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    # Keep /start deterministic; deep-link invite handling will be added with
    # the server-side invitation flow rather than pretending a link is a game.
    await update.effective_message.reply_text(
        WELCOME,
        parse_mode="Markdown",
        reply_markup=main_menu(),
    )


async def play(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(
        "♟ Chess Arena is ready. Tap below to open the game.",
        reply_markup=launch_keyboard(),
    )


async def create_game(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(
        "🎮 Open Chess Arena to choose your time control and start a game.",
        reply_markup=launch_keyboard(),
    )


async def invite_friends(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    # Share the app entry URL for now. A game-specific invite URL requires
    # the backend invitation/join flow and will be wired in the next stage.
    share_url = "https://t.me/share/url?url=" + quote(MINI_APP_URL, safe="") + "&text=" + quote(
        "Join me on Chess Arena! ♟", safe=""
    )
    keyboard = InlineKeyboardMarkup(
        [[InlineKeyboardButton("👥 Share Chess Arena", url=share_url)],
         [InlineKeyboardButton("♟ Open Chess Arena", web_app=WebAppInfo(url=MINI_APP_URL))]]
    )
    await update.effective_message.reply_text(
        "👥 Share Chess Arena with a friend. Game-specific invitations will be connected to the live game server in the next stage.",
        reply_markup=keyboard,
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(
        HELP_TEXT, parse_mode="Markdown", reply_markup=main_menu()
    )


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
