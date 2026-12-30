import hashlib
import hmac
import html
import os
from urllib.parse import parse_qs, urlparse
import requests

from bharatpe import is_bharatpe_configured
from db import (
    create_code,
    fulfill_order,
    get_price_inr,
    get_setting,
    list_recent_codes,
    list_recent_orders,
    reject_order,
    reset_code_device_db,
    revoke_code_db,
    set_setting,
)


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


def send_telegram_msg_with_detail(
    message: str,
    chat_id: str | int | None = None,
    reply_markup: dict | None = None,
) -> tuple[bool, str]:
    token = get_bot_token()
    target_chat = str(chat_id).strip() if chat_id is not None else get_admin_chat_id()

    if not token or not target_chat:
        print(f"[Telegram Notification (unconfigured)]: {message}", flush=True)
        return False, "TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID is empty"

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload: dict = {
        "chat_id": target_chat,
        "text": message,
        "parse_mode": "HTML",
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup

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


def send_telegram_msg(
    message: str,
    chat_id: str | int | None = None,
    reply_markup: dict | None = None,
) -> bool:
    ok, _ = send_telegram_msg_with_detail(message, chat_id=chat_id, reply_markup=reply_markup)
    return ok


def answer_callback_query(callback_id: str, text: str) -> None:
    token = get_bot_token()
    if not token or not callback_id:
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{token}/answerCallbackQuery",
            json={"callback_query_id": callback_id, "text": text, "show_alert": False},
            timeout=8,
        )
    except Exception as exc:
        print(f"Telegram answerCallbackQuery error: {exc}", flush=True)


def edit_telegram_msg(chat_id: str | int, message_id: int, text: str) -> None:
    token = get_bot_token()
    if not token:
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{token}/editMessageText",
            json={
                "chat_id": chat_id,
                "message_id": message_id,
                "text": text,
                "parse_mode": "HTML",
            },
            timeout=8,
        )
    except Exception as exc:
        print(f"Telegram editMessageText error: {exc}", flush=True)


def notify_new_order_created(order_id: str, amount: int) -> None:
    send_telegram_msg(
        f"🛒 <b>New Order Started</b>\n"
        f"• <b>Order ID:</b> <code>#{html.escape(order_id)}</code>\n"
        f"• <b>Amount:</b> ₹{amount}"
    )


def notify_order_paid(order: dict, tx_info: dict | None = None) -> None:
    payer = ""
    if tx_info and tx_info.get("payer_name"):
        payer = f"\n• <b>Customer:</b> {html.escape(str(tx_info['payer_name']))}"
    utr_str = html.escape(str(order.get("utr") or "N/A"))
    code_str = html.escape(str(order.get("code") or ""))
    via_str = html.escape(str(order.get("verified_via") or "Verified"))
    send_telegram_msg(
        f"💰 <b>New Order — ₹{order['amount']} Paid!</b>\n"
        f"• <b>Order ID:</b> <code>#{html.escape(order['order_id'])}</code>\n"
        f"• <b>Amount Paid:</b> ₹{order['amount']}{payer}\n"
        f"• <b>UTR:</b> <code>{utr_str}</code>\n"
        f"• <b>Code Fetched:</b> <code>{code_str}</code>\n"
        f"• <b>Verified Via:</b> {via_str}"
    )


def notify_order_pending_verification(order: dict, reason: str = "") -> None:
    order_id = order["order_id"]
    amount = order["amount"]
    utr = html.escape(str(order.get("utr") or ""))

    note = "Auto-checking BharatPe QR transactions... or tap below to approve manually:"
    if reason == "not_configured":
        note = "BharatPe API token not set yet — check your UPI app &amp; tap Approve to release code:"
    elif reason == "token_expired":
        note = "⚠️ BharatPe session token expired — tap Approve below or refresh with /setmerchant:"

    keyboard = {
        "inline_keyboard": [
            [
                {
                    "text": f"✅ Confirm ₹{amount} Paid → Send Code",
                    "callback_data": f"approve:{order_id}",
                }
            ],
            [
                {
                    "text": "❌ Reject UTR",
                    "callback_data": f"reject:{order_id}",
                }
            ],
        ]
    }
    send_telegram_msg(
        f"🔔 <b>Payment UTR Submitted — ₹{amount}</b>\n"
        f"• <b>Order ID:</b> <code>#{html.escape(order_id)}</code>\n"
        f"• <b>Amount:</b> ₹{amount}\n"
        f"• <b>UTR:</b> <code>{utr}</code>\n\n"
        f"<i>{note}</i>",
        reply_markup=keyboard,
    )


def _parse_upi_input(raw_text: str) -> tuple[str, str]:
    """
    Accepts either a plain UPI ID (e.g. 'BHARATPE.999@fbpe') or a full scanned
    QR URI ('upi://pay?pa=BHARATPE.999@fbpe&pn=MerchantName...') and returns (vpa, name).
    """
    cleaned = raw_text.strip()
    if cleaned.lower().startswith("upi://"):
        parsed = urlparse(cleaned)
        qs = parse_qs(parsed.query)
        pa = (qs.get("pa") or [""])[0].strip()
        pn = (qs.get("pn") or [""])[0].strip()
        return pa, pn
    return cleaned, ""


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
        price = get_price_inr()
        upi_id = get_setting("upi_id") or "Not set (/setupi)"
        bp_status = "✅ Active" if is_bharatpe_configured() else "⚙️ Manual / Not set (/setmerchant)"
        msg = (
            f"<b>🔑 RapidPro Store &amp; License Bot</b>\n"
            f"• <b>Current Price:</b> ₹{price}\n"
            f"• <b>UPI ID:</b> <code>{html.escape(upi_id)}</code>\n"
            f"• <b>BharatPe Auto-Verify:</b> {bp_status}\n\n"
            f"<b>💰 Store &amp; Payment Commands:</b>\n"
            f"• <code>/price</code> - View current price &amp; payment setup\n"
            f"• <code>/setprice 200</code> - Change website code price instantly\n"
            f"• <code>/setupi yourupi@bank</code> - Set UPI ID (or paste BharatPe QR link)\n"
            f"• <code>/setmerchant MID TOKEN</code> - Set BharatPe Merchant ID &amp; token\n"
            f"• <code>/orders</code> - View recent orders &amp; fetched codes\n\n"
            f"<b>📲 License Commands:</b>\n"
            f"• <code>/generate</code> - Generate a free 10-digit code manually\n"
            f"• <code>/revoke CODE</code> - Revoke an existing code\n"
            f"• <code>/reset CODE</code> - Unbind phone from a code\n"
            f"• <code>/list</code> - View recent codes &amp; bound devices"
        )
        send_telegram_msg(msg, chat_id=chat_id)

    elif command == "/price":
        price = get_price_inr()
        upi_id = get_setting("upi_id") or "Not set yet"
        mid = get_setting("bharatpe_merchant_id")
        bp_status = (
            f"✅ Configured (MID: <code>{html.escape(mid)}</code>)"
            if is_bharatpe_configured()
            else "⚙️ Not configured yet (using 1-tap Telegram Approve fallback)"
        )
        send_telegram_msg(
            f"<b>💳 Live Payment Gateway Settings:</b>\n\n"
            f"• <b>Access Code Price:</b> ₹{price}\n"
            f"• <b>Receiving UPI ID:</b> <code>{html.escape(upi_id)}</code>\n"
            f"• <b>BharatPe Auto-UTR:</b> {bp_status}\n\n"
            f"<i>Change anytime with <code>/setprice 250</code> or <code>/setupi your@upi</code>.</i>",
            chat_id=chat_id,
        )

    elif command == "/setprice":
        if not args:
            send_telegram_msg(
                f"Current price is <b>₹{get_price_inr()}</b>.\nUsage: <code>/setprice 200</code>",
                chat_id=chat_id,
            )
            return
        try:
            new_price = int(float(args[0].strip().replace("₹", "")))
            if new_price < 1 or new_price > 100000:
                raise ValueError("Out of range")
        except ValueError:
            send_telegram_msg("⚠️ Enter a valid amount in ₹ (e.g. <code>/setprice 200</code>).", chat_id=chat_id)
            return

        set_setting("price_inr", str(new_price))
        send_telegram_msg(
            f"✅ <b>Website Price Updated!</b>\nNew price: <b>₹{new_price}</b> (live immediately).",
            chat_id=chat_id,
        )

    elif command == "/setupi":
        if not args:
            curr = get_setting("upi_id") or "Not set"
            send_telegram_msg(
                f"Current UPI ID: <code>{html.escape(curr)}</code>\n\n"
                f"Usage: <code>/setupi BHARATPE.12345@fbpe</code>\n"
                f"<i>Tip: You can also scan your BharatPe QR code and paste the full <code>upi://pay?pa=...</code> link!</i>",
                chat_id=chat_id,
            )
            return
        raw_arg = " ".join(args)
        vpa, pname = _parse_upi_input(raw_arg)
        if "@" not in vpa or " " in vpa:
            send_telegram_msg(
                "⚠️ Invalid UPI ID. Example: <code>/setupi yourname@ybl</code> or paste your BharatPe QR <code>upi://pay?pa=...</code> link.",
                chat_id=chat_id,
            )
            return
        set_setting("upi_id", vpa)
        if pname:
            set_setting("upi_name", pname)
        send_telegram_msg(
            f"✅ <b>Receiving UPI ID Updated!</b>\n"
            f"• <b>UPI ID:</b> <code>{html.escape(vpa)}</code>"
            + (f"\n• <b>Merchant Name:</b> {html.escape(pname)}" if pname else ""),
            chat_id=chat_id,
        )

    elif command == "/setmerchant":
        if len(args) < 2:
            send_telegram_msg(
                "<b>⚙️ BharatPe Auto-Verify Setup:</b>\n\n"
                "Usage:\n<code>/setmerchant MERCHANT_ID ACCESS_TOKEN</code>\n\n"
                "<i>How to find them:</i>\n"
                "1. Log in to <code>enterprise.bharatpe.in</code> in Chrome on PC.\n"
                "2. Press F12 → Network tab → click Transactions → open a <code>transactions?module=PAYMENT_QR&amp;merchantId=...</code> request.\n"
                "3. Copy <code>merchantId</code> from the URL and the <code>token</code> request header.",
                chat_id=chat_id,
            )
            return
        mid = args[0].strip()
        tok = args[1].strip()
        set_setting("bharatpe_merchant_id", mid)
        set_setting("bharatpe_token", tok)
        if len(args) > 2:
            set_setting("bharatpe_cookie", " ".join(args[2:]).strip())
        send_telegram_msg(
            f"✅ <b>BharatPe Auto-Verification Enabled!</b>\n"
            f"• <b>Merchant ID:</b> <code>{html.escape(mid)}</code>\n"
            f"• <b>Token:</b> Saved securely in PostgreSQL.",
            chat_id=chat_id,
        )

    elif command == "/orders":
        rows = list_recent_orders(15)
        if not rows:
            send_telegram_msg("No orders yet.", chat_id=chat_id)
        else:
            lines = ["<b>🧾 Recent Store Orders:</b>\n"]
            for oid, amt, st, utr, code, via in rows:
                icon = "✅" if st == "paid" else ("⏳" if st == "verifying" else ("❌" if st == "rejected" else "🛒"))
                utr_txt = f" | UTR: <code>{html.escape(utr)}</code>" if utr else ""
                code_txt = f" | Code: <code>{html.escape(code)}</code>" if code else ""
                lines.append(f"{icon} <code>#{html.escape(oid)}</code> | ₹{amt} ({html.escape(st)}){utr_txt}{code_txt}")
            send_telegram_msg("\n".join(lines), chat_id=chat_id)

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
            for r_code, r_active, r_device, r_model, r_app_count in rows:
                status = "✅ Active" if r_active == 1 else "🚫 Revoked"
                if r_device:
                    dev = html.escape(r_device)
                    extra = []
                    if r_model:
                        extra.append(html.escape(r_model.upper()))
                    if r_app_count and int(r_app_count) > 1:
                        extra.append(f"{int(r_app_count)} apps")
                    suffix = f" ({', '.join(extra)})" if extra else ""
                    dev_info = f"<code>{dev}</code>{suffix}"
                else:
                    dev_info = "<code>Unbound</code>"
                lines.append(f"• <code>{html.escape(r_code)}</code> | {status} | Device: {dev_info}")
            send_telegram_msg("\n".join(lines), chat_id=chat_id)


def handle_callback_query(cb: dict) -> None:
    cb_id = cb.get("id", "")
    from_id = (cb.get("from") or {}).get("id")
    msg = cb.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    message_id = msg.get("message_id")
    data = str(cb.get("data") or "")

    admin_id = get_admin_chat_id()
    if not admin_id or str(from_id) != str(admin_id):
        answer_callback_query(cb_id, "⛔ Unauthorized")
        return

    if data.startswith("approve:"):
        order_id = data.split(":", 1)[1].strip()
        newly_fulfilled, order = fulfill_order(order_id, verified_via="Telegram Admin")
        if not order:
            answer_callback_query(cb_id, "Order not found")
            return
        answer_callback_query(cb_id, f"✅ Approved! Code {order['code']} sent.")
        if chat_id and message_id:
            utr_str = html.escape(str(order.get("utr") or "N/A"))
            code_str = html.escape(str(order.get("code") or ""))
            edit_telegram_msg(
                chat_id,
                message_id,
                f"💰 <b>New Order — ₹{order['amount']} Paid!</b>\n"
                f"• <b>Order ID:</b> <code>#{html.escape(order_id)}</code>\n"
                f"• <b>Amount Paid:</b> ₹{order['amount']}\n"
                f"• <b>UTR:</b> <code>{utr_str}</code>\n"
                f"• <b>Code Fetched:</b> <code>{code_str}</code>\n"
                f"• <b>Verified Via:</b> Telegram Admin ✅",
            )

    elif data.startswith("reject:"):
        order_id = data.split(":", 1)[1].strip()
        order = reject_order(order_id)
        if not order:
            answer_callback_query(cb_id, "Order not found")
            return
        if order["status"] == "paid":
            answer_callback_query(cb_id, f"Already paid (Code: {order['code']})")
            return
        answer_callback_query(cb_id, "❌ Order rejected")
        if chat_id and message_id:
            utr_str = html.escape(str(order.get("utr") or "N/A"))
            edit_telegram_msg(
                chat_id,
                message_id,
                f"❌ <b>Order Rejected</b>\n"
                f"• <b>Order ID:</b> <code>#{html.escape(order_id)}</code>\n"
                f"• <b>Amount:</b> ₹{order['amount']}\n"
                f"• <b>UTR:</b> <code>{utr_str}</code>",
            )


def handle_telegram_update(update: dict) -> None:
    if "callback_query" in update and update["callback_query"]:
        handle_callback_query(update["callback_query"])
        return

    msg = update.get("message") or update.get("edited_message") or {}
    text = (msg.get("text") or "").strip()
    chat_id = msg.get("chat", {}).get("id")
    if chat_id is None or not text:
        return

    parts = text.split()
    raw_cmd = parts[0].lower().split("@")[0]
    if not raw_cmd.startswith("/"):
        known = {
            "start",
            "help",
            "price",
            "setprice",
            "setupi",
            "setmerchant",
            "orders",
            "generate",
            "revoke",
            "reset",
            "list",
        }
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

        set_res = requests.post(
            f"{api_base}/setWebhook",
            json={
                "url": target_url,
                "secret_token": get_webhook_secret(),
                "allowed_updates": ["message", "callback_query"],
            },
            timeout=8,
        ).json()

        notify_ok = None
        notify_err = ""
        if set_res.get("ok") and get_admin_chat_id() and (current_url != target_url or force_notify):
            notify_ok, notify_err = send_telegram_msg_with_detail(
                f"🚀 <b>RapidPro Store &amp; License Bot is Online!</b>\n"
                f"• Current Price: <b>₹{get_price_inr()}</b> (change with <code>/setprice</code>)\n"
                f"• Type <code>/help</code> for all store &amp; license commands."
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
