CHESS ARENA — COMBINED WEB SERVICE

Keep the existing Render start command python server_telegram.py.
The Procfile is an alternative Gunicorn entry point for the same service.
Use one instance and one worker without preloading. Do not run polling alongside
webhooks. Keep the full repository and install requirements.txt. The repository
selects Python 3.12. A Render PYTHON_VERSION override takes precedence.
NetworkX 3.4.2 requires Python 3.10 or newer.

Keep DATABASE_URL pointed at Neon. No disk or additional service is required.
Neon stores the latest active position and pending results before broadcast.
A failed write leaves the previous committed position in play. The service
reloads pending results at startup and retries history and rating updates.
ARENA_JOURNAL applies only to local SQLite development. Monitor /health and
/telegram/status. Allow pending writes to drain before rolling back the app.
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
After a restart, restored games stay paused until a participant rejoins.
The server reads legacy and digest session keys and deletes expired rows.
During the rollback window, leave ARENA_DIGEST_ONLY unset. New sessions use
the existing key format so the old server can read them. Keep the database
private. Once all servers and rollback builds accept digests, setting
ARENA_DIGEST_ONLY=1 hashes new keys. Existing keys expire naturally.
An older raw-only build cannot read sessions previously issued as digests.
Finished games remain available for rematches for 30 minutes, then history
and private replay links provide access. Arena automatically draws on the
third occurrence of a position. Bot history is optional and device-local.

MANUAL CHECK
Verify with two Telegram accounts that both Ready confirmations start one
game, the inline card updates, and reopening the link restores the match.
Use a third account to check spectator access and chat.
