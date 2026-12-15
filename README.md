# RapidPro License Verification Server & Telegram Bot

Combined Flask license verification API + Telegram admin bot with persistent PostgreSQL storage (and local SQLite fallback). All secrets are kept out of code in environment variables.

## Environment Variables

Set these in Render (or `.env` locally):

| Variable | Required | Description |
| --- | --- | --- |
| `TELEGRAM_BOT_TOKEN` | Yes | Telegram bot token from `@BotFather` |
| `TELEGRAM_CHAT_ID` | Yes | Your Telegram numeric user/chat ID (admin only) |
| `DATABASE_URL` | Yes (Cloud) | PostgreSQL connection URL (Render Postgres, Neon, Supabase, etc.) |
| `ADMIN_API_KEY` | Optional | If set, protects `/generate_code` and `/revoke` HTTP endpoints via `X-API-Key` header or `api_key` param |
| `PUBLIC_URL` | Optional | Public HTTPS URL for Telegram webhook (auto-detected on Render via `RENDER_EXTERNAL_URL`) |

## Endpoints

- `GET /` or `GET /health` — Health & DB/Telegram configuration check
- `GET|POST /verify` — Verify a 10-digit `code` and bind it to `device_id`
- `GET|POST /generate_code` — Generate a 10-digit activation code
- `POST /revoke` — Revoke an activation code (`{"code": "1234567890"}`)
- `POST /telegram/webhook` — Receives Telegram bot commands (`/generate`, `/revoke`, `/reset`, `/list`)
- `GET /setup_webhook` — Manually trigger/verify Telegram webhook registration after updating env vars
