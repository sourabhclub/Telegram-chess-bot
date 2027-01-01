# Chess Arena

Telegram Mini App and web chess client with live Socket.IO games, tournaments,
private challenges, local Stockfish 19 Lite play, analysis and Chess Coach.

## Components

- `index.html` contains the client. Its production API endpoint is set by
  `SERVER_URL`. The optional browser smoke test intercepts network requests.
- `server.py` owns multiplayer state, authentication, history and ratings.
  `game_outbox.py` journals pending snapshots and retries failed writes.
- `arena_web.py` starts the combined service through Gunicorn.
  `server_telegram.py` handles webhooks and `bot.py` manages inline cards.
- `arena_tournaments.py` handles pairing and scoring. `fairplay.py` runs
  independent background screening with a locally configured engine.

## Local checks

Use Python 3.11 or 3.12 in a virtual environment.

```sh
python -m pip install -r requirements.txt
python -m unittest test_reliability
```

The tests use temporary SQLite files and simulated Telegram requests.
For the optional browser check, install Playwright 1.48+ and Chromium, then
run `python tests/browser_smoke.py`. Set `CHROMIUM_PATH` for a system browser.

## Operations

See [service configuration and recovery](README_DEPLOY.txt) and
[private invitations](README_PRIVATE_INVITES.txt). Run one application
worker per database. The journal contains game data. Keep it private,
outside any directory served as static files. A replacement host with an
empty disk can recover only writes committed to PostgreSQL.
