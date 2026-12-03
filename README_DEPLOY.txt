CHESS ARENA — TELEGRAM PRIVATE GAME UPDATE

UPLOAD THESE FILES TO THE ROOT OF THE EXISTING GITHUB REPOSITORY:
1. index.html              (replace existing)
2. server.py               (replace existing)
3. server_telegram.py      (replace existing)
4. bot.py                  (replace existing)
5. requirements.txt        (replace existing)
6. chess_preview.png       (new file; upload to repository root)

RENDER START COMMAND (KEEP AS-IS):
python server_telegram.py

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

DATABASE / PERSISTENCE:
Telegram invitations, private-game state and private-game chat are stored in SQLite using CHESS_DB (default chess_data.sqlite3). Keep the existing persistent Render disk/database path. If the service uses an ephemeral filesystem, data can be lost on restart/redeploy; use a persistent disk and point CHESS_DB to it.

WHAT CHANGED:
- Private game cards now use a chess preview image and unique invite deep links.
- Create New Game and Invite Friends both create/share a unique private invitation.
- The settings setter's username/avatar is shown inside the invitation screen after settings are saved.
- Telegram WebApp photo_url is saved as the Telegram profile avatar when supplied in signed initData.
- Private-game chat messages include sender avatar and username.
- Existing website profile namespace and regular matchmaking are retained.

VALIDATION:
Python syntax compilation was run for server.py, server_telegram.py and bot.py. A live Render/Telegram end-to-end test was not possible here. After deployment, test with two Telegram accounts: create an invitation, share it, save settings once, confirm Ready on both accounts, play moves, close/reopen the link, and open it from a third account to verify spectator access and chat.
