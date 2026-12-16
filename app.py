import hmac
import html
import os
import random
import threading
import time
import requests
from flask import Flask, jsonify, request

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

from db import create_code, get_db_backend, init_db, revoke_code_db, verify_and_bind_code
from telegram_bot import (
    ensure_webhook_registered,
    get_admin_chat_id,
    get_bot_token,
    get_webhook_secret,
    handle_telegram_update,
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
    # Stagger worker threads slightly so pings are evenly spaced
    time.sleep(random.uniform(3.0, 12.0))
    headers = {"User-Agent": "RapidPro-KeepAlive/1.0"}
    while True:
        try:
            requests.get(health_url, headers=headers, timeout=10)
        except Exception as exc:
            print(f"Keep-alive ping warning: {exc}", flush=True)
        time.sleep(interval)


def start_keepalive_thread() -> None:
    """
    Continuously polls the public /health URL so the instance stays active.
    Defaults to every 30s (well below Render's 15-minute inactivity window
    while avoiding Cloudflare/Render 1-second rate-limit blocks).
    Override via KEEPALIVE_INTERVAL_SECONDS env var if needed.
    """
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
    """
    If ADMIN_API_KEY is set in environment variables, require it via X-API-Key header
    or api_key parameter on admin HTTP endpoints (/generate_code and /revoke).
    If ADMIN_API_KEY is left empty, keep endpoints open for backwards compatibility.
    """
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
            print(f"Bootstrap warning: {exc}")


@app.after_request
def add_cors_headers(response):
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type, X-API-Key"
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
        }
    )


@app.route("/generate_code", methods=["GET", "POST"])
def generate_code_api():
    """Generates a random 10-digit activation code."""
    if not check_admin_api_key():
        return jsonify({"status": "error", "message": "Unauthorized"}), 401

    code = create_code(10)
    return jsonify({"status": "success", "code": code})


@app.route("/verify", methods=["GET", "POST", "OPTIONS"])
def verify_code():
    """Verifies a 10-digit code and binds it to device_id."""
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

    status, _ = verify_and_bind_code(code, device_id)

    if status == "not_found":
        return jsonify({"valid": False, "message": "Code not found."}), 404

    if status == "revoked":
        return jsonify({"valid": False, "message": "Code has been revoked/used."}), 403

    if status == "bound_other":
        return jsonify({"valid": False, "message": "Code is bound to another device."}), 403

    if status == "activated_new":
        msg = (
            f"<b>🎉 New Device Activated!</b>\n"
            f"<b>Device ID:</b> <code>{html.escape(device_id)}</code>\n"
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
    """Revokes a 10-digit activation code."""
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
    """Receives Telegram bot commands (/generate, /revoke, /reset, /list) via webhook."""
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
        print(f"Webhook handler error: {exc}")
    return jsonify({"ok": True})


@app.route("/setup_webhook", methods=["GET", "POST"])
def setup_webhook_route():
    """Registers or refreshes the Telegram bot webhook with the current public URL."""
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
