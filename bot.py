"""
Optional standalone long-polling Telegram bot.
Note: When hosted on Render (or any HTTPS web host), app.py automatically handles
Telegram bot commands via /telegram/webhook so you only need ONE web service!
Use bot.py only if you want to run the Telegram bot locally without a public URL.
"""
import time
import requests

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

from db import get_db_backend, init_db
from telegram_bot import (
    get_admin_chat_id,
    get_bot_token,
    handle_telegram_update,
    send_telegram_msg,
)


def poll_updates():
    token = get_bot_token()
    admin_id = get_admin_chat_id()
    if not token or not admin_id:
        raise SystemExit(
            "Error: Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID environment variables first."
        )

    init_db()
    api_url = f"https://api.telegram.org/bot{token}"

    # Remove any active webhook so long-polling works cleanly
    try:
        requests.post(f"{api_url}/deleteWebhook", timeout=8)
    except Exception as exc:
        print(f"Warning clearing webhook: {exc}")

    offset = 0
    print(f"Telegram Bot polling started ({get_db_backend()}) for Admin ID: {admin_id}...")
    send_telegram_msg(
        "🚀 <b>RapidPro License Bot is Online (Polling Mode)!</b>\n"
        "Type <code>/generate</code> to create a code."
    )

    while True:
        try:
            res = requests.get(
                f"{api_url}/getUpdates",
                params={"offset": offset, "timeout": 30},
                timeout=35,
            ).json()
            if res.get("ok"):
                for update in res.get("result", []):
                    offset = update["update_id"] + 1
                    handle_telegram_update(update)
        except Exception as exc:
            print("Polling error:", exc)
            time.sleep(3)


if __name__ == "__main__":
    poll_updates()
