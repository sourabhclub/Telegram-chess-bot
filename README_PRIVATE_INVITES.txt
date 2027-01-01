CHESS ARENA — TELEGRAM PRIVATE INVITES

See README_DEPLOY.txt for the combined web service configuration.

Telegram private game flow:
1. Bot > Create New Game creates a one-time invitation.
2. Share Invite sends a direct Telegram Mini App link (`startapp=invite_<token>`), so the recipient opens the Mini App without an extra bot-chat button.
3. The bot must have its Main Mini App configured in BotFather to the same MINI_APP_URL; `startapp` direct links depend on that setup.
4. Both users authenticate through Telegram WebApp initData.
5. First participant to save settings locks them.
6. Both participants tap I'm Ready; the private game starts when both sockets are connected.

Website users retain their existing browser-generated player tokens. Telegram users use server-verified Telegram WebApp initData and a separate token namespace/profile in the same players/history tables.

Validation performed: Python syntax compilation for all Python files and JavaScript syntax check for the inline page script. A live two-account Telegram/Render test was not performed in this environment.

Direct-link note: if Telegram opens the bot chat instead of the Mini App, configure BotFather > Bot Settings > Configure Mini App (Main Mini App) and set its URL to the existing MINI_APP_URL.
