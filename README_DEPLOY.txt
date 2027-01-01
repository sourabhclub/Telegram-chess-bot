CHESS ARENA — COMBINED WEB SERVICE

Use the complete repository including local engine files and Python modules.
Install requirements.txt. Use the Procfile web command with PORT set.
Use one threaded worker, no preloading, and one instance. Game sessions and
Telegram workers are process-local. Do not run polling alongside webhooks.
Set DATABASE_URL to PostgreSQL. ARENA_JOURNAL optionally selects a private,
writable SQLite file for uncommitted snapshots. Local replay survives process
restarts only while that disk survives. Monitor /health and /telegram/status.
Fair play requires Node with the bundled engine or ARENA_STOCKFISH_PATH.

KEEP EXISTING RENDER ENVIRONMENT VARIABLES:
- TELEGRAM_BOT_TOKEN
- MINI_APP_URL
- TELEGRAM_WEBHOOK_SECRET
- RENDER_EXTERNAL_URL (normally supplied by Render)

BOTFATHER:
The bot's Main Mini App must point to:
https://sourabhclub.github.io/Telegram-chess-bot/

The preview image is referenced from the public GitHub raw URL:
https://raw.githubusercontent.com/sourabhclub/Telegram-chess-bot/main/chess_preview.png
If the repository uses a branch other than main, update that branch segment in bot.py.

RECOVERY
After a restart the clock resumes when a player returns or after five minutes.
Session digests migrate on startup. Expired sessions are deleted hourly.
Finished games remain available for rematches for 30 minutes, then history
and private replay links provide access. Arena automatically draws on the
third occurrence of a position. Bot history is optional and device-local.

MANUAL CHECK
Verify with two Telegram accounts that both Ready confirmations start one
game, the inline card updates, and reopening the link restores the match.
Use a third account to check spectator access and chat.
