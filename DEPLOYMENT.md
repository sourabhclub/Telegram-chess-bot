# Chess Arena rollout for PR #3

Keep this draft off production until approved. Disable any automatic production rollout before merging if you need to stage the steps below.

## Render and Neon

1. Keep the existing Neon `DATABASE_URL`, origin allowlist, Telegram bot token, `RENDER_EXTERNAL_URL`, `MINI_APP_URL`, `TELEGRAM_WEBHOOK_SECRET` and session migration settings. Check that a Neon restore point is available. Keep one Render instance and one worker for the live rooms. Use Python 3.12 and `pip install -r requirements.txt`. Keep the existing start command. Both `python server_telegram.py` and the repository's Gunicorn Procfile load the Telegram launcher.
2. Generate two independent secrets with `openssl rand -hex 32` twice. Save them as `EDGE_SECRET` and `INVITE_KEY` in Render. Keep `TELEGRAM_GATEWAY_URL` unset for the first backend rollout. Do not put secrets in Pages, Wrangler configuration or Git.
3. Release the backend first. Startup creates only the new `arena_analysis_links` table for this update. It needs CREATE permission. No rating, history, active game or session rewrite is required. Check `/health` for PostgreSQL, a live timer and normal storage. Confirm the existing direct bot webhook still works.
4. Publish the matching frontend through the existing GitHub Pages workflow at `https://sourabhclub.github.io/Telegram-chess-bot/`. Check that BotFather's Main Mini App points there, inline mode is enabled and inline feedback is set to 100% so Telegram sends chosen results. Refresh cached clients before enabling the gateway.

## Cloudflare Free

From the repository root, review `gateway/wrangler.toml` against your Render HTTPS origin and bot username. Use the free Workers and Queues allowances. Do not enable a paid plan. Check the account limits and monitor both queues, including retries and dead letters.

```sh
cd gateway
npx wrangler login
npx wrangler queues create arena-inline
npx wrangler queues create arena-inline-failed
npx wrangler deploy
npx wrangler secret put ORIGIN_SECRET
npx wrangler secret put EDGE_SECRET
npx wrangler secret put INVITE_KEY
```

Enter the existing Render `TELEGRAM_WEBHOOK_SECRET` as `ORIGIN_SECRET`. Enter the matching Render values for the other two. The Worker rejects inline requests until configured. It needs neither a bot token nor a database password.

Set Render `TELEGRAM_GATEWAY_URL` to the Worker HTTPS origin without a path, then restart Render. The launcher registers `/telegram/webhook` with Telegram and retains pending updates. Do not run polling alongside it.

## Acceptance and rollback

- With Render asleep, check that an inline query returns the challenge article. Selecting a result queues synchronization and can wake Render. Opening the Mini App can create the same signed invite before the queue arrives. Invites expire after 24 hours. Authentication, play, card edits and ordinary bot commands still require Render.
- Have two Telegram accounts open the challenge. Select a color on one, then join from the other. Verify one match, live card updates, switching apps, selected board recovery, one final history record and the expected rating change. Check a shared review in a separate browser, then revoke it.
- Inspect queue failures and retry transient errors within the invite lifetime. If the gateway fails, remove only `TELEGRAM_GATEWAY_URL` and restart Render to restore direct webhook delivery. Keep signing keys and the Worker available while previously issued links and queued deliveries drain.
- Before rolling back the app version, let simultaneous games finish. Older clients assume one board. Keep the additive table and existing Neon data intact. Reverting to a version without gateway support disables outstanding signed launches and shared analysis URLs.
