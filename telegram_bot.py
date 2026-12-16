import hashlib
import hmac
import html
import os
import requests

from db import create_code, list_recent_codes, reset_code_device_db, revoke_code_db


def get_bot_token() -> str:
    token = (
        os.environ.get("TELEGRAM_BOT_TOKEN")
        or os.environ.get("BOT_TOKEN")
        or ""
    ).strip()
    if token in ("", "YOUR_TELEGRAM_BOT_TOKEN"):
        return ""
    return token


def get_admin_chat_id() -> str:
    return (
        os.environ.get("TELEGRAM_CHAT_ID")
        or os.environ.get("ADMIN_CHAT_ID")
        or ""
    ).strip()


def get_webhook_secret() -> str:
    token = get_bot_token()
    if not token:
        return ""
    return hmac.new(
        token.encode("utf-8"),
        b"rapidpro-telegram-webhook",
        hashlib.sha256,
    ).hexdigest()


def send_telegram_msg_with_detail(message: str, chat_id: str | int | None = None) -> tuple[bool, str]:
    token = get_bot_token()
    target_chat = str(chat_id).strip() if chat_id is not None else get_admin_chat_id()

    if not token or not target_chat:
        print(f"[Telegram Notification (unconfigured)]: {message}", flush=True)
        return False, "TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID is empty"

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": target_chat,
        "text": message,
        "parse_mode": "HTML",
    }
    try:
        res = requests.post(url, json=payload, timeout=10)
        if not res.ok:
            err_desc = ""
            try:
                err_desc = res.json().get("description", res.text)
            except Exception:
                err_desc = res.text
            print(f"Telegram sendMessage failed ({res.status_code}): {err_desc}", flush=True)
            return False, f"HTTP {res.status_code}: {err_desc}"
        return True, ""
    except Exception as exc:
        print(f"Telegram notification error: {exc}", flush=True)
        return False, str(exc)


def send_telegram_msg(message: str, chat_id: str | int | None = None) -> bool:
    ok, _ = send_telegram_msg_with_detail(message, chat_id=chat_id)
    return ok


def handle_command(chat_id: int | str, command: str, args: list[str]) -> None:
    admin_id = get_admin_chat_id()
    if not admin_id or str(chat_id) != str(admin_id):
        send_telegram_msg(
            f"⛔ <b>Unauthorized.</b> Only the admin can use this bot.\n"
            f"<i>Your Chat ID:</i> <code>{html.escape(str(chat_id))}</code>",
            chat_id=chat_id,
        )
        return

    if command in ("/start", "/help"):
        msg = (
            "<b>🔑 RapidPro 10-Digit Activation Bot:</b>\n\n"
            "• <code>/generate</code> - Generate a new 10-digit activation code\n"
            "• <code>/revoke CODE</code> - Revoke an existing code (e.g. <code>/revoke 1234567890</code>)\n"
            "• <code>/reset CODE</code> - Unbind device from a code so a user can switch phones\n"
            "• <code>/list</code> - View recent codes &amp; registered devices"
        )
        send_telegram_msg(msg, chat_id=chat_id)

    elif command == "/generate":
        code = create_code(10)
        send_telegram_msg(
            f"<b>✅ New 10-Digit Code Generated:</b>\n"
            f"<code>{code}</code>\n\n"
            f"<i>Give this code to your customer.</i>",
            chat_id=chat_id,
        )

    elif command == "/revoke":
        if not args:
            send_telegram_msg("⚠️ Usage: <code>/revoke 1234567890</code>", chat_id=chat_id)
        else:
            target_code = args[0].strip()
            updated = revoke_code_db(target_code)
            safe_code = html.escape(target_code)
            if updated:
                send_telegram_msg(f"<b>🚫 Code Revoked:</b> <code>{safe_code}</code>", chat_id=chat_id)
            else:
                send_telegram_msg(f"⚠️ Code <code>{safe_code}</code> was not found.", chat_id=chat_id)

    elif command == "/reset":
        if not args:
            send_telegram_msg("⚠️ Usage: <code>/reset 1234567890</code>", chat_id=chat_id)
        else:
            target_code = args[0].strip()
            updated = reset_code_device_db(target_code)
            safe_code = html.escape(target_code)
            if updated:
                send_telegram_msg(
                    f"<b>🔄 Code Reset:</b> <code>{safe_code}</code> is active and unbound.",
                    chat_id=chat_id,
                )
            else:
                send_telegram_msg(f"⚠️ Code <code>{safe_code}</code> was not found.", chat_id=chat_id)

    elif command == "/list":
        rows = list_recent_codes(20)
        if not rows:
            send_telegram_msg("No activation codes found.", chat_id=chat_id)
        else:
            lines = ["<b>📋 Recent Activation Codes:</b>\n"]
            for r_code, r_active, r_device in rows:
                status = "✅ Active" if r_active == 1 else "🚫 Revoked"
                dev = html.escape(r_device) if r_device else "Unbound"
                lines.append(f"• <code>{html.escape(r_code)}</code> | {status} | Device: <code>{dev}</code>")
            send_telegram_msg("\n".join(lines), chat_id=chat_id)


def handle_telegram_update(update: dict) -> None:
    msg = update.get("message") or update.get("edited_message") or {}
    text = (msg.get("text") or "").strip()
    chat_id = msg.get("chat", {}).get("id")
    if chat_id is None or not text:
        return

    parts = text.split()
    raw_cmd = parts[0].lower().split("@")[0]
    if not raw_cmd.startswith("/"):
        known = {"start", "help", "generate", "revoke", "reset", "list"}
        raw_cmd = f"/{raw_cmd}" if raw_cmd in known else "/help"
    args = parts[1:]
    handle_command(chat_id, raw_cmd, args)


def ensure_webhook_registered(public_base_url: str, force_notify: bool = False) -> dict:
    token = get_bot_token()
    if not token:
        return {"ok": False, "reason": "TELEGRAM_BOT_TOKEN is not set"}
    if not public_base_url:
        return {"ok": False, "reason": "No public HTTPS base URL configured"}

    target_url = f"{public_base_url.rstrip('/')}/telegram/webhook"
    api_base = f"https://api.telegram.org/bot{token}"

    try:
        me_res = requests.get(f"{api_base}/getMe", timeout=8).json()
        if not me_res.get("ok"):
            return {
                "ok": False,
                "reason": f"Invalid TELEGRAM_BOT_TOKEN: {me_res.get('description', 'getMe failed')}",
            }
        bot_username = "@" + (me_res.get("result") or {}).get("username", "")

        info_res = requests.get(f"{api_base}/getWebhookInfo", timeout=8).json()
        info = info_res.get("result") or {}
        current_url = info.get("url", "")

        # Always call setWebhook on startup / manual refresh so secret_token stays
        # in sync even when a token is rotated via @BotFather on the same bot.
        set_res = requests.post(
            f"{api_base}/setWebhook",
            json={
                "url": target_url,
                "secret_token": get_webhook_secret(),
                "allowed_updates": ["message"],
            },
            timeout=8,
        ).json()

        notify_ok = None
        notify_err = ""
        if set_res.get("ok") and get_admin_chat_id() and (current_url != target_url or force_notify):
            notify_ok, notify_err = send_telegram_msg_with_detail(
                "🚀 <b>RapidPro License Bot is Online!</b>\n"
                "Type <code>/generate</code> to create a 10-digit code."
            )
        return {
            "ok": bool(set_res.get("ok")),
            "status": "registered",
            "bot_username": bot_username,
            "webhook_url": target_url,
            "pending_updates": info.get("pending_update_count", 0),
            "last_webhook_error": info.get("last_error_message", ""),
            "admin_notify_ok": notify_ok,
            "admin_notify_error": notify_err,
        }
    except Exception as exc:
        return {"ok": False, "reason": str(exc)}
