"""Chess Arena Telegram bot: chat menu, Mini App launcher and group inline card.

The inline card opens the existing Mini App invite and is updated independently
of the game using already persisted challenge and history data.
"""
from html import escape
import logging
import asyncio
import json
import math
import re
import time
import os
import threading
from urllib.parse import quote

from telegram import (
    Bot,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQueryResultArticle,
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
        [InlineKeyboardButton("Challenge a friend", switch_inline_query="")],
        [InlineKeyboardButton("Chess Academy", web_app=WebAppInfo(url=MINI_APP_URL + ("&" if "?" in MINI_APP_URL else "?") + "view=academy")),
         InlineKeyboardButton("Leaderboard", web_app=WebAppInfo(url=MINI_APP_URL + ("&" if "?" in MINI_APP_URL else "?") + "view=leaderboard"))],
        [InlineKeyboardButton("Tournaments", web_app=WebAppInfo(url=MINI_APP_URL + ("&" if "?" in MINI_APP_URL else "?") + "view=tournaments"))],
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
CARD_POLL_SECONDS = 5
CARD_BATCH_SIZE = 12
RESULT_CODES = {"1-0", "0-1", "1/2-1/2"}
_CARD_WORKER_LOCK = threading.Lock()
_CARD_WORKER = None


def card_image(stage):
    return INVITE_ASSETS + "smart-cards/" + stage + ".jpg"


def card_link(invite_id, mode="invite"):
    return f"https://t.me/{BOT_USERNAME}?startapp={mode}_{invite_id}"


def inline_invite_keyboard(invite_id):
    return InlineKeyboardMarkup([[InlineKeyboardButton("▶ Join Match", url=card_link(invite_id))]])


async def inline_game_card(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Keep the proven single-tap article result; not a gallery or GIF picker."""
    query = update.inline_query
    started = time.monotonic()
    try:
        from server import create_telegram_invite_for_user
        user = query.from_user
        invite_id = await asyncio.to_thread(
            create_telegram_invite_for_user, user.id, user.username or "",
            user.first_name or "", user.last_name or "", anonymous_inline=True)
        persisted = time.monotonic()
        result = InlineQueryResultArticle(
            id="S" + invite_id,
            title="♟ Chess Challenge",
            description="Play a match on Chess Arena",
            thumbnail_url=card_image("inline"),
            input_message_content=InputTextMessageContent(
                "<b>♛ Open Challenge</b>\n\n"
                + "<i>◷ Awaiting match settings</i>",
                parse_mode="HTML",
                link_preview_options=LinkPreviewOptions(is_disabled=True)),
            reply_markup=inline_invite_keyboard(invite_id),
        )
        await query.answer([result], cache_time=0, is_personal=True)
        logger.info('Inline challenge timing: persistence=%.3fs answer=%.3fs', persisted-started, time.monotonic()-persisted)
    except Exception as exc:
        logger.warning("Could not create inline private invitation (%s)", type(exc).__name__)
        try:
            await query.answer([], cache_time=0, is_personal=True)
        except Exception as answer_error:
            logger.info("Inline query answer unavailable (%s)", type(answer_error).__name__)


def remember_card(invite_id, inline_id, owner_id, prefix):
    """Atomic ownership check + registration before any edit. No gameplay writes."""
    from server import db_connect
    with db_connect() as conn:
        cursor = conn.execute(
            """INSERT INTO arena_v77_inline(invite_id,inline_id,animated,stage,updated)
               SELECT invite_id, ?, ?, ?, ? FROM telegram_invites
               WHERE invite_id=? AND COALESCE(inline_sender_token,owner_token)=?
                 AND (status<>'waiting' OR created>=?)
               ON CONFLICT(invite_id) DO NOTHING""",
            (inline_id, int(prefix == "P"), "waiting" if prefix == "C" else "new",
             time.time(), invite_id, "tg:" + str(owner_id), time.time()-86400))
        inserted = cursor.rowcount == 1
    return inserted


async def chosen_inline_game_card(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chosen = update.chosen_inline_result
    if not chosen or not chosen.inline_message_id or not re.fullmatch(
            r"[SACP][A-Za-z0-9_-]{16}", chosen.result_id):
        return
    if not 1 <= len(chosen.inline_message_id) <= 512:
        return
    try:
        inserted = await asyncio.to_thread(remember_card, chosen.result_id[1:],
                                           chosen.inline_message_id, chosen.from_user.id, chosen.result_id[0])
        logger.info("Smart card registration: %s", "inserted" if inserted else "existing or ineligible")
        # Webhook request loops may end immediately after this handler. Wake
        # an independent worker, never schedule recurring work on those loops.
        worker = await asyncio.to_thread(ensure_card_worker)
        if worker:
            worker[1].set()
    except Exception as exc:
        logger.info("Smart card registration unavailable (%s)", type(exc).__name__)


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


def bold_name(value):
    return "<b>" + escape(card_name(value)) + "</b>"


def premium_control(row):
    label = control_label(row)
    if label == "Time control: not set":
        return escape(label)
    control, _, mode = label.partition(" · ")
    # Standard chess speed categories use estimated duration (40 moves).
    match = re.fullmatch(r"(\d+)\s*\+\s*(\d+)", control)
    category = ""
    if match:
        minutes, increment = map(int, match.groups())
        seconds = minutes * 60 + increment * 40
        category = "Bullet" if seconds < 180 else "Blitz" if seconds < 600 else "Rapid" if seconds < 3600 else "Classical"
    return "<b>" + escape(control) + "</b>" + (" | " + category if category else "") + (" · " + escape(mode) if mode else "")


def waiting_caption(row):
    configured = card_target(row) == "configured"
    return ("<b>♛ " + ("Challenge Ready" if configured else "Open Challenge") + "</b>\n\n"
            + (bold_name(row.get("owner_name")) + rating_label(row.get("owner_rating")) if configured else "")
            + ("\n<i>Settings by</i> " + bold_name(row.get("opponent_name")) + rating_label(row.get("opponent_rating"))
               if configured and row.get("settings_setter") and row.get("settings_setter") == row.get("opponent_token") and row.get("opponent_name") else "")
            + "\n\n" + (premium_control(row) + "\n\n<i>Waiting for opponent…</i>" if configured else "<i>◷ Awaiting match settings</i>"))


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
        return "<b>♛ Chess Challenge</b>\n\n<i>Challenge " + target + ".</i>", None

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
    live = target == "started"
    title = "● Match in Progress" if live else "♛ Match Drawn" if result == "1/2-1/2" else "♛ Match Completed"
    caption = ("<b>" + title + "</b>\n\n"
               + ("♔ " if known else "") + bold_name(a) + rating_label(ar) + ("  🏆" if not live and known and result == "1-0" else "") + "\n"
               + ("♚ " if known else "") + bold_name(b) + rating_label(br) + ("  🏆" if not live and known and result == "0-1" else "") + "\n\n")
    if live:
        return caption + premium_control(row), InlineKeyboardMarkup([[InlineKeyboardButton("▶ Watch Match", url=card_link(invite_id))]])
    if result in RESULT_CODES:
        score, outcome = {"1-0": ("1 — 0", "White wins"), "0-1": ("0 — 1", "Black wins"), "1/2-1/2": ("½ — ½", "Draw")}[result]
        caption += "<b>" + score + "</b> · " + outcome + "\n\n"
    caption += premium_control(row)
    if row.get('review_revision') is not None:
        progress=int(row.get('review_progress') or 0)
        name=bold_name(row.get('review_name'))
        if progress<100:
            paused=time.time()-float(row.get('review_updated') or 0)>120
            caption += '\n\n'+name+(' · analysis paused' if paused else ' is analysing the game…')+' · '+str(progress)+'%'
        else:
            records=json.loads(row.get('review_records') or '[]')
            caption += '\n\n<b>Game Review</b>\n<pre>'
            def review_row(left, label, right):
                return f'{str(left):>6} {label:^11} {str(right):<6}\n'
            caption += review_row('White', 'Verdict', 'Black')
            def stats(color):
                a=[v for v in records[color::2] if not v[7]]
                if not a:return '—'
                factors=[math.exp(-max(0,min(1,v[4]))*5.2) for v in a]
                mean=sum(factors)/len(factors)
                geo=math.exp(sum(math.log(max(.01,x)) for x in factors)/len(factors))
                return f'{100*(.55*mean+.45*geo):.1f}%'
            caption += review_row(stats(0),'Accuracy',stats(1))
            for label in ('Brilliant','Great','Best','Excellent','Good','Inaccuracy','Mistake','Missed Win','Blunder'):
                counts=[sum(v[1]==label for v in records[c::2]) for c in (0,1)]
                caption += review_row(counts[0],label,counts[1])
            caption += '</pre><i>Analysed by</i> '+name
    return caption, InlineKeyboardMarkup([
        [InlineKeyboardButton("▶ Watch Analysis" if row.get("review_revision") is not None and row.get("review_progress",0)<100 else "▶ Game Review", url=card_link(invite_id,"review"))],
        [InlineKeyboardButton("Copy PGN", url=card_link(invite_id, "pgn")),
         InlineKeyboardButton("♛ Sourabh Coach", url=card_link(invite_id, "coach"))],
    ])


PENDING_CARDS_SQL = """SELECT a.invite_id,a.inline_id,a.animated,a.stage,i.status,
  i.created,i.settings_json,i.settings_setter,i.owner_token,i.opponent_token,
  po.username AS owner_name,po.rating AS owner_rating,
  pp.username AS opponent_name,pp.rating AS opponent_rating,
  h.white_name,h.black_name,h.result,h.white_rating,h.black_rating,
  r.revision AS review_revision,r.progress AS review_progress,r.name AS review_name,r.records AS review_records,r.updated AS review_updated, h.control AS history_control,h.rated AS history_rated,COALESCE(a_g.state_json,g.state_json) AS live_state
  FROM arena_v77_inline a JOIN telegram_invites i ON i.invite_id=a.invite_id
  LEFT JOIN players po ON po.token=i.owner_token
  LEFT JOIN players pp ON pp.token=i.opponent_token
  LEFT JOIN history h ON h.game_id=i.game_id
   LEFT JOIN arena_shared_review r ON r.game_id=i.game_id
  LEFT JOIN private_game_state g ON g.game_id=i.game_id
  LEFT JOIN active_games a_g ON a_g.game_id=i.game_id
  WHERE a.stage NOT IN ('unavailable','expired')
    AND (a.stage='new'
      OR (i.status IN ('started','cancelled') AND a.stage<>i.status)
       OR (i.status='finished' AND a.stage<>CASE WHEN r.revision IS NULL THEN 'finished' ELSE 'review:' || CAST(r.revision AS TEXT) || CASE WHEN r.progress<100 AND r.updated<? THEN ':paused' ELSE '' END END)
      OR (i.status='waiting' AND a.stage='waiting' AND i.settings_json IS NOT NULL)
      OR (i.status='waiting' AND i.created<?))
  ORDER BY a.updated LIMIT ?"""


def pending_cards():
    from server import db_connect
    with db_connect() as conn:
        return [dict(r) for r in conn.execute(
            PENDING_CARDS_SQL, (time.time()-120, time.time()-86400, CARD_BATCH_SIZE)).fetchall()]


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
    """One durable state transition, with a playable text/caption fallback."""
    target = card_target(row)
    if target == "configured" and (not row.get("owner_name") or not isinstance(row.get("owner_rating"), (int, float))):
        # A temporarily missing join is not a reason to publish an incorrect
        # identity or invent 1200 Elo. Leave the durable stage retryable.
        return row["stage"], bool(row["animated"])
    if target == "finished" and row.get("result") not in RESULT_CODES:
        return row["stage"], bool(row["animated"])  # Wait for durable history.
    caption, keyboard = v77_card_fields(row)
    if target=='finished' and row.get('review_revision') is not None:
        stage='review:'+str(row['review_revision'])+(':paused' if row['review_progress']<100 and time.time()-row['review_updated']>120 else '')
        args=dict(inline_message_id=row['inline_id'],reply_markup=keyboard,parse_mode='HTML')
        try:
            if row['animated']: await bot.edit_message_caption(caption=caption,**args)
            else: await bot.edit_message_text(text=caption,**args)
        except BadRequest as exc:
            if not not_changed(exc): raise
        return stage,bool(row['animated'])
    args = dict(inline_message_id=row["inline_id"], reply_markup=keyboard)
    media = bool(row["animated"])
    # Before settings: brand/challenge artwork. After settings: waiting artwork.
    # Preserve live and finished assets; the selection thumbnail is unchanged.
    asset = {"waiting": "inline", "configured": "waiting"}.get(target, target)
    if target not in ("cancelled", "expired"):
        try:
            # Article result -> photo: retain the single-tap inline list.
            # A previous failed conversion may be retried on the next state.
            await bot.edit_message_media(media=InputMediaPhoto(
                media=card_image(asset), caption=caption, parse_mode="HTML"), **args)
            return target, True
        except BadRequest as exc:
            if not_changed(exc):
                return target, True
            if permanently_unavailable(exc):
                raise
            logger.info("Smart card photo rejected; using text/caption fallback (%s)",
                        card_error_kind(exc))
    try:
        if media:
            await bot.edit_message_caption(caption=caption, parse_mode="HTML", **args)
        else:
            preview = (LinkPreviewOptions(is_disabled=True)
                       if target in ("cancelled", "expired") else
                       LinkPreviewOptions(url=card_image(asset), prefer_large_media=True))
            try:
                await bot.edit_message_text(text=caption, parse_mode="HTML",
                    link_preview_options=preview, **args)
            except BadRequest as exc:
                if not_changed(exc):
                    return target, False
                if permanently_unavailable(exc) or target in ("cancelled", "expired"):
                    raise
                await bot.edit_message_text(text=caption, parse_mode="HTML",
                    link_preview_options=LinkPreviewOptions(is_disabled=True), **args)
    except BadRequest as exc:
        if not not_changed(exc):
            raise
    return target, media


def card_error_kind(exc):
    """Useful diagnostics without inline IDs, tokens or request URLs."""
    if isinstance(exc, BadRequest):
        msg = str(exc).lower()
        for fragments, label in (
            (("failed to get http url", "wrong file identifier", "wrong type of the web page",
              "webpage_curl_failed", "wrong file", "failed to get http"), "photo-fetch"),
            (("no media", "media not allowed", "cannot change", "can't change", "message is not a media"), "media-rejected"),
            (("there is no text", "message text is empty", "message is not a text"), "text-rejected"),
            (("message to edit not found", "message can't be edited", "inline message id is invalid"), "not-editable"),
        ):
            if any(x in msg for x in fragments):
                return label
    code = getattr(exc, "sqlstate", None) or getattr(exc, "pgcode", None)
    if code and re.fullmatch(r"[A-Z0-9]{5}", str(code)):
        return type(exc).__name__ + "/" + str(code)
    return type(exc).__name__


async def v77_card_worker(bot, wake, stop):
    """Run on the worker's own event loop and Telegram HTTP client."""
    first_ok = False
    last_db_error = None
    while not stop.is_set():
        wake.clear()
        try:
            rows = await asyncio.to_thread(pending_cards)
            if not first_ok or last_db_error:
                logger.info("Smart card worker DB check OK")
                first_ok = True
                last_db_error = None
            for row in rows:
                if stop.is_set():
                    break
                try:
                    stage, media = await edit_card(bot, row)
                    await asyncio.to_thread(mark_card, row, stage, media)
                    if stage != row["stage"]:
                        logger.info("Smart card transition: %s -> %s (photo=%s)",
                                    row["stage"], stage, media)
                except RetryAfter as exc:
                    delay = exc.retry_after
                    delay = delay.total_seconds() if hasattr(delay, "total_seconds") else float(delay)
                    logger.info("Smart card worker rate limited; delaying edits")
                    # New chosen results cannot bypass Telegram's retry delay.
                    await asyncio.to_thread(stop.wait, max(1, delay))
                    break
                except Exception as exc:
                    logger.warning("Smart card update deferred (%s)", card_error_kind(exc))
                    stage = "unavailable" if permanently_unavailable(exc) else row["stage"]
                    await asyncio.to_thread(mark_card, row, stage, bool(row["animated"]))
                await asyncio.sleep(.2)
        except Exception as exc:
            kind = card_error_kind(exc)
            if kind != last_db_error:
                logger.warning("Smart card DB check deferred (%s)", kind)
                last_db_error = kind
        if not stop.is_set():
            await asyncio.to_thread(wake.wait, CARD_POLL_SECONDS)


async def _card_client(wake, stop):
    # Do not borrow application.bot: its HTTP session may belong to a
    # different event loop (especially in a custom Flask webhook launcher).
    async with Bot(token=BOT_TOKEN) as bot:
        logger.info("Smart card worker ready")
        await v77_card_worker(bot, wake, stop)


def _card_thread_main(wake, stop):
    logger.info("Smart card worker started")
    while not stop.is_set():
        try:
            asyncio.run(_card_client(wake, stop))
        except Exception as exc:
            logger.warning("Smart card client restart (%s)", card_error_kind(exc))
            stop.wait(CARD_POLL_SECONDS)
    logger.info("Smart card worker stopped")


def ensure_card_worker():
    """One daemon per bot process; independent of PTB post_init execution."""
    global _CARD_WORKER
    with _CARD_WORKER_LOCK:
        if _CARD_WORKER and _CARD_WORKER[0].is_alive():
            return _CARD_WORKER
        if not BOT_TOKEN:
            return None
        wake, stop = threading.Event(), threading.Event()
        thread = threading.Thread(target=_card_thread_main, args=(wake, stop),
                                  name="arena-smart-card", daemon=True)
        _CARD_WORKER = (thread, wake, stop)
        thread.start()
        return _CARD_WORKER


def wake_card_worker():
    """Nonblocking hint; retain polling as a fallback across processes."""
    worker = _CARD_WORKER
    if worker and worker[0].is_alive():
        worker[1].set()


async def v77_card_start(application):
    ensure_card_worker()


async def v77_card_stop(application):
    with _CARD_WORKER_LOCK:
        worker = _CARD_WORKER
        if worker:
            worker[2].set()
            worker[1].set()
    if worker:
        await asyncio.to_thread(worker[0].join, 2)


def build_application() -> Application:
    application = Application.builder().token(BOT_TOKEN).concurrent_updates(3).post_init(v77_card_start).post_shutdown(v77_card_stop).build()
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
    # Also start when a custom launcher calls initialize/start directly.
    ensure_card_worker()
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
