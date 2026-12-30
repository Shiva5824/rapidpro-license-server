import hmac
import html
import os
import random
import threading
import time
from urllib.parse import quote
import requests
from flask import Flask, jsonify, request

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

from bharatpe import is_bharatpe_configured, verify_bharatpe_utr
from db import (
    attach_utr_to_order,
    create_code,
    create_order,
    fulfill_order,
    get_db_backend,
    get_order,
    get_price_inr,
    get_setting,
    init_db,
    mark_order_notified_pending,
    revoke_code_db,
    touch_order_checked,
    verify_and_bind_code,
)
from telegram_bot import (
    ensure_webhook_registered,
    get_admin_chat_id,
    get_bot_token,
    get_webhook_secret,
    handle_telegram_update,
    notify_new_order_created,
    notify_order_paid,
    notify_order_pending_verification,
    send_telegram_msg,
)

app = Flask(__name__)
_bootstrapped = False
_keepalive_started = False


def get_public_base_url() -> str:
    return (
        os.environ.get("PUBLIC_URL")
        or os.environ.get("RENDER_EXTERNAL_URL")
        or ""
    ).strip()


def _keepalive_loop(health_url: str, interval: int) -> None:
    time.sleep(random.uniform(3.0, 12.0))
    headers = {"User-Agent": "RapidPro-KeepAlive/1.0"}
    while True:
        try:
            requests.get(health_url, headers=headers, timeout=10)
        except Exception as exc:
            print(f"Keep-alive ping warning: {exc}", flush=True)
        time.sleep(interval)


def start_keepalive_thread() -> None:
    global _keepalive_started
    if _keepalive_started:
        return
    base_url = get_public_base_url()
    if not base_url:
        return
    try:
        interval = max(5, int(os.environ.get("KEEPALIVE_INTERVAL_SECONDS", "30")))
    except ValueError:
        interval = 30

    health_url = f"{base_url.rstrip('/')}/health"
    _keepalive_started = True
    t = threading.Thread(
        target=_keepalive_loop,
        args=(health_url, interval),
        daemon=True,
        name="render-keepalive",
    )
    t.start()
    print(f"Keep-alive self-poller started: GET {health_url} every {interval}s", flush=True)


start_keepalive_thread()


def check_admin_api_key() -> bool:
    expected = os.environ.get("ADMIN_API_KEY", "").strip()
    if not expected:
        return True
    body = request.get_json(silent=True) or {}
    provided = (
        request.headers.get("X-API-Key")
        or request.args.get("api_key")
        or body.get("api_key")
        or ""
    ).strip()
    return hmac.compare_digest(provided, expected)


def build_upi_uri(upi_id: str, upi_name: str, amount: int, order_id: str) -> str:
    if not upi_id:
        return ""
    safe_pa = quote(upi_id, safe="@._-")
    safe_pn = quote(upi_name or "RapidPro", safe="")
    safe_tn = quote(f"RapidPro {order_id}", safe="")
    return f"upi://pay?pa={safe_pa}&pn={safe_pn}&am={amount:.2f}&cu=INR&tn={safe_tn}"


@app.before_request
def bootstrap_once():
    global _bootstrapped
    if not _bootstrapped:
        try:
            init_db()
            base_url = get_public_base_url()
            if base_url and get_bot_token():
                ensure_webhook_registered(base_url)
            _bootstrapped = True
        except Exception as exc:
            print(f"Bootstrap warning: {exc}", flush=True)


@app.after_request
def add_cors_headers(response):
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type, X-API-Key, X-Requested-With"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    return response


@app.route("/", methods=["GET"])
@app.route("/health", methods=["GET"])
def health_check():
    return jsonify(
        {
            "status": "online",
            "service": "RapidPro License Verification Server",
            "database": get_db_backend(),
            "telegram_configured": bool(get_bot_token() and get_admin_chat_id()),
            "bharatpe_configured": is_bharatpe_configured(),
            "price_inr": get_price_inr(),
            "multi_app_same_phone": True,
            "clear_data_rebind": True,
        }
    )


# =========================================================
# Storefront & UPI Payment Gateway Endpoints
# =========================================================


@app.route("/api/store_config", methods=["GET", "OPTIONS"])
def store_config():
    if request.method == "OPTIONS":
        return ("", 204)
    upi_id = get_setting("upi_id")
    upi_name = get_setting("upi_name") or "RapidPro"
    return jsonify(
        {
            "ok": True,
            "price_inr": get_price_inr(),
            "upi_configured": bool(upi_id),
            "upi_id": upi_id,
            "upi_name": upi_name,
            "auto_verify_enabled": is_bharatpe_configured(),
        }
    )


@app.route("/api/orders/create", methods=["POST", "OPTIONS"])
def api_create_order():
    if request.method == "OPTIONS":
        return ("", 204)

    upi_id = get_setting("upi_id")
    upi_name = get_setting("upi_name") or "RapidPro"
    price = get_price_inr()

    order = create_order(price)
    upi_uri = build_upi_uri(upi_id, upi_name, price, order["order_id"])
    notify_new_order_created(order["order_id"], price)

    return jsonify(
        {
            "ok": True,
            "order_id": order["order_id"],
            "amount": price,
            "upi_configured": bool(upi_id),
            "upi_id": upi_id,
            "upi_name": upi_name,
            "upi_uri": upi_uri,
        }
    )


@app.route("/api/orders/verify_utr", methods=["POST", "OPTIONS"])
def api_verify_utr():
    if request.method == "OPTIONS":
        return ("", 204)

    data = request.get_json(silent=True) or {}
    order_id = str(data.get("order_id") or "").strip()
    utr = "".join(ch for ch in str(data.get("utr") or "") if ch.isdigit())

    if not order_id:
        return jsonify({"ok": False, "message": "Missing order ID."}), 400
    if len(utr) != 12:
        return jsonify({"ok": False, "message": "Please enter a valid 12-digit UTR / UPI Reference Number."}), 400

    attach_status, order = attach_utr_to_order(order_id, utr)
    if attach_status == "not_found":
        return jsonify({"ok": False, "message": "Order not found. Please start a new order."}), 404
    if attach_status == "already_paid" and order:
        return jsonify(
            {
                "ok": True,
                "status": "paid",
                "order_id": order["order_id"],
                "amount": order["amount"],
                "code": order["code"],
            }
        )
    if attach_status == "utr_used_elsewhere":
        return jsonify(
            {
                "ok": False,
                "message": "This 12-digit UTR has already been used for another activation code.",
            }
        ), 409

    # Attempt instant BharatPe Merchant QR verification
    matched, reason, tx_info = verify_bharatpe_utr(utr, order["amount"])
    if matched:
        newly_fulfilled, paid_order = fulfill_order(order_id, verified_via="BharatPe Auto-Verify")
        if newly_fulfilled and paid_order:
            notify_order_paid(paid_order, tx_info=tx_info)
        return jsonify(
            {
                "ok": True,
                "status": "paid",
                "order_id": paid_order["order_id"],
                "amount": paid_order["amount"],
                "code": paid_order["code"],
            }
        )

    if reason.startswith("amount_mismatch:"):
        paid_amt = reason.split(":", 1)[1]
        return jsonify(
            {
                "ok": False,
                "message": f"Amount paid (₹{paid_amt}) is less than the required ₹{order['amount']}.",
            }
        ), 400

    # Still indexing on BharatPe or waiting 1-tap Telegram fallback approval
    if mark_order_notified_pending(order_id):
        notify_order_pending_verification(order, reason=reason)

    return jsonify(
        {
            "ok": True,
            "status": "verifying",
            "order_id": order["order_id"],
            "amount": order["amount"],
            "message": "Verifying your payment... Keep this screen open, your code will appear automatically!",
        }
    )


@app.route("/api/orders/status/<order_id>", methods=["GET", "OPTIONS"])
def api_order_status(order_id: str):
    if request.method == "OPTIONS":
        return ("", 204)

    order = get_order(order_id.strip())
    if not order:
        return jsonify({"ok": False, "message": "Order not found."}), 404

    if order["status"] == "paid" and order["code"]:
        return jsonify(
            {
                "ok": True,
                "status": "paid",
                "order_id": order["order_id"],
                "amount": order["amount"],
                "code": order["code"],
            }
        )

    if order["status"] == "rejected":
        return jsonify(
            {
                "ok": True,
                "status": "rejected",
                "order_id": order["order_id"],
                "amount": order["amount"],
                "message": "Payment could not be verified. Please double-check your 12-digit UTR and submit again.",
            }
        )

    # Re-check BharatPe automatically at most once every 8 seconds while 'verifying'
    if (
        order["status"] == "verifying"
        and order.get("utr")
        and is_bharatpe_configured()
        and (time.time() - order.get("last_checked_at", 0) >= 8.0)
    ):
        touch_order_checked(order["order_id"])
        matched, _, tx_info = verify_bharatpe_utr(order["utr"], order["amount"])
        if matched:
            newly_fulfilled, paid_order = fulfill_order(
                order["order_id"],
                verified_via="BharatPe Auto-Verify",
            )
            if newly_fulfilled and paid_order:
                notify_order_paid(paid_order, tx_info=tx_info)
            return jsonify(
                {
                    "ok": True,
                    "status": "paid",
                    "order_id": paid_order["order_id"],
                    "amount": paid_order["amount"],
                    "code": paid_order["code"],
                }
            )

    upi_id = get_setting("upi_id")
    upi_name = get_setting("upi_name") or "RapidPro"
    return jsonify(
        {
            "ok": True,
            "status": order["status"],
            "order_id": order["order_id"],
            "amount": order["amount"],
            "utr": order.get("utr") or "",
            "upi_id": upi_id,
            "upi_uri": build_upi_uri(upi_id, upi_name, order["amount"], order["order_id"]),
        }
    )


# =========================================================
# App License Verification & Admin Endpoints
# =========================================================


@app.route("/generate_code", methods=["GET", "POST"])
def generate_code_api():
    if not check_admin_api_key():
        return jsonify({"status": "error", "message": "Unauthorized"}), 401

    code = create_code(10)
    return jsonify({"status": "success", "code": code})


@app.route("/verify", methods=["GET", "POST", "OPTIONS"])
def verify_code():
    if request.method == "OPTIONS":
        return ("", 204)

    data = request.get_json(silent=True) or {}
    code = (
        data.get("code")
        or request.form.get("code")
        or request.args.get("code")
        or ""
    )
    code = str(code).strip()
    device_id = (
        data.get("device_id")
        or request.form.get("device_id")
        or request.args.get("device_id")
        or "UNKNOWN_DEVICE"
    )
    device_id = str(device_id).strip() or "UNKNOWN_DEVICE"

    if not code or len(code) != 10 or not code.isdigit():
        return jsonify({"valid": False, "message": "Invalid 10-digit code format."}), 400

    user_agent = request.headers.get("User-Agent", "")
    app_pkg = (
        data.get("app_id")
        or request.args.get("app_id")
        or request.headers.get("X-Requested-With")
        or ""
    )
    device_model_hint = (
        data.get("device_model")
        or request.args.get("device_model")
        or ""
    )
    client_ip = request.headers.get("X-Forwarded-For") or request.remote_addr or ""

    status, info = verify_and_bind_code(
        code,
        device_id,
        user_agent=user_agent,
        app_pkg=str(app_pkg),
        client_ip=str(client_ip),
        device_model_hint=str(device_model_hint),
    )

    if status == "not_found":
        return jsonify({"valid": False, "message": "Code not found."}), 404

    if status == "revoked":
        return jsonify({"valid": False, "message": "Code has been revoked/used."}), 403

    if status == "bound_other":
        print(
            f"[verify] bound_other: code={code[:4]}*** dev={device_id} pkg={app_pkg} ua={user_agent[:140]}",
            flush=True,
        )
        return jsonify({"valid": False, "message": "Code is bound to another device."}), 403

    hw_model = info.get("hw_model") or ""
    model_line = f"\n<b>Phone Model:</b> <code>{html.escape(hw_model.upper())}</code>" if hw_model else ""

    if status == "activated_new":
        msg = (
            f"<b>🎉 New Device Activated!</b>\n"
            f"<b>Device ID:</b> <code>{html.escape(device_id)}</code>"
            f"{model_line}\n"
            f"<b>Code:</b> <code>{html.escape(code)}</code>"
        )
        send_telegram_msg(msg)
    elif status == "activated_same_phone_app":
        app_count = info.get("app_count", 2)
        rebind_tag = " (Re-activated after Update / Clear Data)" if info.get("replaced_clear_data") else ""
        msg = (
            f"<b>📲 Additional App Activated (Same Phone){rebind_tag}!</b>\n"
            f"<b>App Device ID:</b> <code>{html.escape(device_id)}</code>"
            f"{model_line}\n"
            f"<b>Apps on Phone:</b> {app_count}\n"
            f"<b>Code:</b> <code>{html.escape(code)}</code>"
        )
        send_telegram_msg(msg)

    return jsonify(
        {
            "valid": True,
            "message": "Activation successful!",
            "device_id": device_id,
        }
    )


@app.route("/revoke", methods=["POST"])
def revoke_code():
    if not check_admin_api_key():
        return jsonify({"status": "error", "message": "Unauthorized"}), 401

    data = request.get_json(silent=True) or {}
    code = str(data.get("code") or request.form.get("code") or "").strip()
    if not code:
        return jsonify({"status": "error", "message": "Missing code"}), 400

    revoke_code_db(code)
    send_telegram_msg(f"<b>🚫 Code Revoked:</b> <code>{html.escape(code)}</code>")
    return jsonify({"status": "success", "message": f"Code {code} revoked."})


@app.route("/telegram/webhook", methods=["POST"])
def telegram_webhook():
    expected_secret = get_webhook_secret()
    if not expected_secret:
        return jsonify({"ok": False, "error": "Telegram bot token not configured"}), 503

    header_secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not hmac.compare_digest(header_secret, expected_secret):
        return jsonify({"ok": False, "error": "Forbidden"}), 403

    update = request.get_json(silent=True) or {}
    try:
        handle_telegram_update(update)
    except Exception as exc:
        print(f"Webhook handler error: {exc}", flush=True)
    return jsonify({"ok": True})


@app.route("/setup_webhook", methods=["GET", "POST"])
def setup_webhook_route():
    base_url = get_public_base_url() or request.url_root.rstrip("/")
    if base_url.startswith("http://") and "localhost" not in base_url and "127.0.0.1" not in base_url:
        base_url = "https://" + base_url[len("http://"):]
    result = ensure_webhook_registered(base_url, force_notify=True)
    return jsonify(result), (200 if result.get("ok") else 400)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5000"))
    init_db()
    base_url = get_public_base_url()
    if base_url and get_bot_token():
        ensure_webhook_registered(base_url)
    print(f"Starting RapidPro 10-Digit License Server on port {port} ({get_db_backend()})...")
    app.run(host="0.0.0.0", port=port)
