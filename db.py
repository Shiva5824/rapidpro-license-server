import ipaddress
import os
import re
import secrets
import sqlite3
import string
import time
from contextlib import contextmanager

try:
    import psycopg2
except ImportError:
    psycopg2 = None


_initialized_db_key: tuple[str, str] | None = None
_ANDROID_PAREN_RE = re.compile(r"\(([^)]*Android[^)]*)\)", re.IGNORECASE)
_LOCALE_TOKEN_RE = re.compile(r"^[a-z]{2}(?:[-_][a-z]{2,4})?$", re.IGNORECASE)
_BUILD_SUFFIX_RE = re.compile(
    r"\s+(?:Build/|MIUI/|HUAWEI/|Honor/|OS\d+\.).*$",
    re.IGNORECASE,
)
_IGNORED_MODELS = {"", "k", "wv", "u", "linux", "android", "mobile", "unknown"}


def extract_android_hw_model(user_agent: str) -> str:
    """
    Extracts a normalized physical phone model identifier from Android User-Agent strings
    across Dalvik/HttpURLConnection and Android System WebView (including Xiaomi MIUI/HyperOS,
    Samsung, Realme/Oppo/OnePlus, Vivo/iQOO, Motorola, etc.).
    Returns '' if no concrete hardware model is present (e.g. reduced 'K', curl, or OkHttp).
    """
    ua = (user_agent or "").strip()
    if not ua:
        return ""
    m = _ANDROID_PAREN_RE.search(ua)
    if not m:
        return ""
    tokens = [t.strip() for t in m.group(1).split(";") if t.strip()]
    android_idx = -1
    for idx, tok in enumerate(tokens):
        if tok.lower().startswith("android"):
            android_idx = idx
            break
    if android_idx == -1:
        return ""

    for tok in tokens[android_idx + 1:]:
        low = tok.lower()
        if low in ("wv", "u", "mobile") or _LOCALE_TOKEN_RE.match(tok):
            continue
        cleaned = _BUILD_SUFFIX_RE.sub("", tok).strip()
        cleaned = re.sub(r"\s+", " ", cleaned).strip().lower()
        if cleaned in _IGNORED_MODELS or len(cleaned) < 2:
            return ""
        return cleaned
    return ""


def classify_android_client(user_agent: str, app_pkg: str = "") -> str:
    """
    Identifies legitimate Android app HTTP clients (including Ktor, OkHttp, Flutter/Dart,
    Dalvik/HttpURLConnection, and Android WebView even under Chrome UA reduction 'Android 10; K').
    Returns '' for non-Android / desktop / CLI clients (curl, python-requests, desktop browsers, iOS).
    """
    pkg = (app_pkg or "").strip().lower()
    if pkg:
        return f"pkg:{pkg}"
    ua = (user_agent or "").strip().lower()
    if not ua:
        return ""
    if "dalvik/" in ua:
        return "dalvik"
    if "ktor" in ua:
        return "ktor"
    if "okhttp" in ua:
        return "okhttp"
    if "dart" in ua or "flutter" in ua:
        return "dart"
    if "java/" in ua or "apache-httpclient" in ua:
        return "java_http"
    if "android" in ua and (
        "; wv)" in ua
        or "; wv;" in ua
        or "version/4.0" in ua
        or "android 10; k)" in ua
    ):
        return "android_wv"
    return ""


def get_ip_prefix(ip_str: str) -> str:
    raw = (ip_str or "").split(",")[0].strip()
    if not raw:
        return ""
    try:
        addr = ipaddress.ip_address(raw)
        if isinstance(addr, ipaddress.IPv4Address):
            net = ipaddress.IPv4Network(f"{addr}/24", strict=False)
            return str(net.network_address) + "/24"
        net6 = ipaddress.IPv6Network(f"{addr}/64", strict=False)
        return str(net6.network_address) + "/64"
    except ValueError:
        return ""


ENV_SETTING_DEFAULTS = {
    "price_inr": ("DEFAULT_PRICE", "200"),
    "upi_id": ("UPI_ID", ""),
    "upi_name": ("UPI_NAME", "RapidPro"),
    "bharatpe_merchant_id": ("BHARATPE_MERCHANT_ID", ""),
    "bharatpe_token": ("BHARATPE_TOKEN", ""),
    "bharatpe_cookie": ("BHARATPE_COOKIE", ""),
}


def get_database_url() -> str:
    url = os.environ.get("DATABASE_URL", "").strip()
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    return url


def get_sqlite_path() -> str:
    path = os.environ.get("DB_PATH", "licenses.db").strip() or "licenses.db"
    parent = os.path.dirname(os.path.abspath(path))
    if parent and not os.path.exists(parent):
        os.makedirs(parent, exist_ok=True)
    return path


def get_db_backend() -> str:
    return "postgresql" if get_database_url() else "sqlite"


@contextmanager
def get_conn():
    db_url = get_database_url()
    if db_url:
        if psycopg2 is None:
            raise RuntimeError("DATABASE_URL is set, but psycopg2-binary is not installed.")
        conn = psycopg2.connect(db_url, connect_timeout=10)
        try:
            yield conn, "%s"
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
    else:
        conn = sqlite3.connect(get_sqlite_path(), timeout=10)
        try:
            yield conn, "?"
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def init_db(force: bool = False) -> None:
    global _initialized_db_key
    backend = get_db_backend()
    target = get_database_url() if backend == "postgresql" else os.path.abspath(get_sqlite_path())
    current_key = (backend, target)
    if not force and _initialized_db_key == current_key:
        return

    with get_conn() as (conn, _):
        c = conn.cursor()
        if backend == "postgresql":
            c.execute(
                """
                CREATE TABLE IF NOT EXISTS codes (
                    code VARCHAR(32) PRIMARY KEY,
                    is_active INTEGER NOT NULL DEFAULT 1,
                    device_id TEXT,
                    hw_model TEXT,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            c.execute("ALTER TABLE codes ADD COLUMN IF NOT EXISTS hw_model TEXT")
            c.execute(
                """
                CREATE TABLE IF NOT EXISTS code_devices (
                    code VARCHAR(32) NOT NULL,
                    device_id TEXT NOT NULL,
                    raw_device_id TEXT,
                    app_pkg TEXT NOT NULL DEFAULT '',
                    hw_model TEXT NOT NULL DEFAULT '',
                    ip_prefix TEXT NOT NULL DEFAULT '',
                    user_agent TEXT NOT NULL DEFAULT '',
                    bound_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (code, device_id)
                )
                """
            )
            c.execute(
                """
                INSERT INTO code_devices (code, device_id, raw_device_id, app_pkg, hw_model, ip_prefix, user_agent)
                SELECT code, LOWER(TRIM(device_id)), TRIM(device_id), '', COALESCE(hw_model, ''), '', ''
                FROM codes
                WHERE device_id IS NOT NULL AND TRIM(device_id) != ''
                ON CONFLICT (code, device_id) DO NOTHING
                """
            )
            c.execute(
                """
                CREATE TABLE IF NOT EXISTS settings (
                    key VARCHAR(64) PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            c.execute(
                """
                CREATE TABLE IF NOT EXISTS orders (
                    order_id VARCHAR(32) PRIMARY KEY,
                    amount INTEGER NOT NULL,
                    status VARCHAR(24) NOT NULL DEFAULT 'created',
                    utr VARCHAR(64) UNIQUE,
                    code VARCHAR(32),
                    verified_via VARCHAR(64),
                    last_checked_at DOUBLE PRECISION NOT NULL DEFAULT 0,
                    notified_pending INTEGER NOT NULL DEFAULT 0,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
        else:
            c.execute(
                """
                CREATE TABLE IF NOT EXISTS codes (
                    code TEXT PRIMARY KEY,
                    is_active INTEGER NOT NULL DEFAULT 1,
                    device_id TEXT,
                    hw_model TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            c.execute("PRAGMA table_info(codes)")
            existing_cols = {row[1] for row in c.fetchall()}
            if "hw_model" not in existing_cols:
                c.execute("ALTER TABLE codes ADD COLUMN hw_model TEXT")
            c.execute(
                """
                CREATE TABLE IF NOT EXISTS code_devices (
                    code TEXT NOT NULL,
                    device_id TEXT NOT NULL,
                    raw_device_id TEXT,
                    app_pkg TEXT NOT NULL DEFAULT '',
                    hw_model TEXT NOT NULL DEFAULT '',
                    ip_prefix TEXT NOT NULL DEFAULT '',
                    user_agent TEXT NOT NULL DEFAULT '',
                    bound_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (code, device_id)
                )
                """
            )
            c.execute(
                """
                INSERT OR IGNORE INTO code_devices (code, device_id, raw_device_id, app_pkg, hw_model, ip_prefix, user_agent)
                SELECT code, LOWER(TRIM(device_id)), TRIM(device_id), '', COALESCE(hw_model, ''), '', ''
                FROM codes
                WHERE device_id IS NOT NULL AND TRIM(device_id) != ''
                """
            )
            c.execute(
                """
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            c.execute(
                """
                CREATE TABLE IF NOT EXISTS orders (
                    order_id TEXT PRIMARY KEY,
                    amount INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'created',
                    utr TEXT UNIQUE,
                    code TEXT,
                    verified_via TEXT,
                    last_checked_at REAL NOT NULL DEFAULT 0,
                    notified_pending INTEGER NOT NULL DEFAULT 0,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
    _initialized_db_key = current_key


def get_setting(key: str) -> str:
    init_db()
    with get_conn() as (conn, ph):
        c = conn.cursor()
        c.execute(f"SELECT value FROM settings WHERE key = {ph}", (key,))
        row = c.fetchone()
        if row and row[0] is not None and str(row[0]).strip() != "":
            return str(row[0]).strip()

    env_name, fallback = ENV_SETTING_DEFAULTS.get(key, ("", ""))
    if env_name:
        env_val = os.environ.get(env_name, "").strip()
        if env_val:
            return env_val
    return fallback


def set_setting(key: str, value: str) -> None:
    init_db()
    val = str(value).strip()
    with get_conn() as (conn, ph):
        c = conn.cursor()
        if get_db_backend() == "postgresql":
            c.execute(
                f"""
                INSERT INTO settings (key, value, updated_at)
                VALUES ({ph}, {ph}, CURRENT_TIMESTAMP)
                ON CONFLICT (key) DO UPDATE
                SET value = EXCLUDED.value, updated_at = CURRENT_TIMESTAMP
                """,
                (key, val),
            )
        else:
            c.execute(
                f"""
                INSERT INTO settings (key, value, updated_at)
                VALUES ({ph}, {ph}, CURRENT_TIMESTAMP)
                ON CONFLICT(key) DO UPDATE
                SET value = excluded.value, updated_at = CURRENT_TIMESTAMP
                """,
                (key, val),
            )


def get_price_inr() -> int:
    raw = get_setting("price_inr")
    try:
        val = int(float(raw))
        return max(1, val)
    except Exception:
        return 200


def _generate_unique_code_in_tx(c, ph: str, length: int = 10) -> str:
    for _ in range(12):
        code = "".join(secrets.choice(string.digits) for _ in range(length))
        c.execute(f"SELECT 1 FROM codes WHERE code = {ph}", (code,))
        if c.fetchone() is None:
            c.execute(
                f"INSERT INTO codes (code, is_active) VALUES ({ph}, 1)",
                (code,),
            )
            return code
    raise RuntimeError("Failed to generate a unique activation code.")


def create_code(length: int = 10) -> str:
    init_db()
    with get_conn() as (conn, ph):
        c = conn.cursor()
        return _generate_unique_code_in_tx(c, ph, length=length)


def create_order(amount: int) -> dict:
    init_db()
    with get_conn() as (conn, ph):
        c = conn.cursor()
        for _ in range(10):
            order_id = "RP" + "".join(secrets.choice(string.digits) for _ in range(8))
            c.execute(f"SELECT 1 FROM orders WHERE order_id = {ph}", (order_id,))
            if c.fetchone() is None:
                c.execute(
                    f"INSERT INTO orders (order_id, amount, status) VALUES ({ph}, {ph}, 'created')",
                    (order_id, int(amount)),
                )
                return {
                    "order_id": order_id,
                    "amount": int(amount),
                    "status": "created",
                }
    raise RuntimeError("Failed to generate unique order ID.")


def get_order(order_id: str) -> dict | None:
    init_db()
    with get_conn() as (conn, ph):
        c = conn.cursor()
        c.execute(
            f"""
            SELECT order_id, amount, status, utr, code, verified_via, last_checked_at, notified_pending
            FROM orders WHERE order_id = {ph}
            """,
            (order_id,),
        )
        row = c.fetchone()
        if not row:
            return None
        return {
            "order_id": row[0],
            "amount": row[1],
            "status": row[2],
            "utr": row[3],
            "code": row[4],
            "verified_via": row[5],
            "last_checked_at": float(row[6] or 0),
            "notified_pending": int(row[7] or 0),
        }


def attach_utr_to_order(order_id: str, utr: str) -> tuple[str, dict | None]:
    """
    Binds a 12-digit UTR to an order if that UTR has not already been used by another order.
    Returns (result_status, order_dict):
      - 'not_found'
      - 'already_paid'
      - 'utr_used_elsewhere'
      - 'attached'
    """
    init_db()
    with get_conn() as (conn, ph):
        c = conn.cursor()
        c.execute(
            f"SELECT order_id, amount, status, utr, code, verified_via, notified_pending FROM orders WHERE order_id = {ph}",
            (order_id,),
        )
        row = c.fetchone()
        if not row:
            return "not_found", None

        if row[2] == "paid" and row[4]:
            return "already_paid", {
                "order_id": row[0],
                "amount": row[1],
                "status": row[2],
                "utr": row[3],
                "code": row[4],
                "verified_via": row[5],
                "notified_pending": int(row[6] or 0),
            }

        # Check if UTR belongs to another order
        c.execute(
            f"SELECT order_id, status FROM orders WHERE utr = {ph}",
            (utr,),
        )
        existing = c.fetchone()
        if existing and existing[0] != order_id:
            return "utr_used_elsewhere", None

        c.execute(
            f"""
            UPDATE orders
            SET utr = {ph}, status = 'verifying', last_checked_at = {ph}
            WHERE order_id = {ph} AND status != 'paid'
            """,
            (utr, time.time(), order_id),
        )
        return "attached", {
            "order_id": row[0],
            "amount": row[1],
            "status": "verifying",
            "utr": utr,
            "code": row[4],
            "verified_via": row[5],
            "notified_pending": int(row[6] or 0),
        }


def mark_order_notified_pending(order_id: str) -> bool:
    init_db()
    with get_conn() as (conn, ph):
        c = conn.cursor()
        c.execute(
            f"UPDATE orders SET notified_pending = 1 WHERE order_id = {ph} AND notified_pending = 0",
            (order_id,),
        )
        return c.rowcount > 0


def touch_order_checked(order_id: str) -> None:
    init_db()
    with get_conn() as (conn, ph):
        c = conn.cursor()
        c.execute(
            f"UPDATE orders SET last_checked_at = {ph} WHERE order_id = {ph}",
            (time.time(), order_id),
        )


def fulfill_order(order_id: str, verified_via: str = "BharatPe Auto-Verify") -> tuple[bool, dict | None]:
    """
    Atomically marks an order as 'paid' and mints a fresh 10-digit code if not already paid.
    Returns (newly_fulfilled, order_dict).
    """
    init_db()
    with get_conn() as (conn, ph):
        c = conn.cursor()
        c.execute(
            f"SELECT order_id, amount, status, utr, code, verified_via FROM orders WHERE order_id = {ph}",
            (order_id,),
        )
        row = c.fetchone()
        if not row:
            return False, None

        if row[2] == "paid" and row[4]:
            return False, {
                "order_id": row[0],
                "amount": row[1],
                "status": "paid",
                "utr": row[3],
                "code": row[4],
                "verified_via": row[5],
            }

        new_code = _generate_unique_code_in_tx(c, ph, length=10)
        c.execute(
            f"""
            UPDATE orders
            SET status = 'paid', code = {ph}, verified_via = {ph}
            WHERE order_id = {ph} AND status != 'paid'
            """,
            (new_code, verified_via, order_id),
        )
        if c.rowcount == 1:
            return True, {
                "order_id": row[0],
                "amount": row[1],
                "status": "paid",
                "utr": row[3],
                "code": new_code,
                "verified_via": verified_via,
            }

        # Concurrent fulfillment won; fetch resulting paid record
        c.execute(
            f"SELECT order_id, amount, status, utr, code, verified_via FROM orders WHERE order_id = {ph}",
            (order_id,),
        )
        row2 = c.fetchone()
        return False, {
            "order_id": row2[0],
            "amount": row2[1],
            "status": row2[2],
            "utr": row2[3],
            "code": row2[4],
            "verified_via": row2[5],
        }


def reject_order(order_id: str) -> dict | None:
    init_db()
    with get_conn() as (conn, ph):
        c = conn.cursor()
        c.execute(
            f"SELECT order_id, amount, status, utr, code FROM orders WHERE order_id = {ph}",
            (order_id,),
        )
        row = c.fetchone()
        if not row:
            return None
        if row[2] == "paid":
            return {
                "order_id": row[0],
                "amount": row[1],
                "status": "paid",
                "utr": row[3],
                "code": row[4],
            }
        # Free the utr column on rejection so a mistyped UTR doesn't permanently block retry
        c.execute(
            f"UPDATE orders SET status = 'rejected', utr = NULL WHERE order_id = {ph}",
            (order_id,),
        )
        return {
            "order_id": row[0],
            "amount": row[1],
            "status": "rejected",
            "utr": row[3],
            "code": None,
        }


def list_recent_orders(limit: int = 15) -> list[tuple]:
    init_db()
    with get_conn() as (conn, ph):
        c = conn.cursor()
        c.execute(
            f"SELECT order_id, amount, status, utr, code, verified_via FROM orders ORDER BY created_at DESC LIMIT {ph}",
            (limit,),
        )
        return list(c.fetchall())


def _insert_code_device(
    c,
    ph: str,
    code: str,
    norm_dev: str,
    raw_dev: str,
    norm_pkg: str,
    norm_model: str,
    ip_prefix: str,
    ua_short: str,
) -> None:
    if get_db_backend() == "postgresql":
        c.execute(
            f"""
            INSERT INTO code_devices (code, device_id, raw_device_id, app_pkg, hw_model, ip_prefix, user_agent)
            VALUES ({ph}, {ph}, {ph}, {ph}, {ph}, {ph}, {ph})
            ON CONFLICT (code, device_id) DO UPDATE
            SET hw_model = CASE WHEN code_devices.hw_model = '' THEN EXCLUDED.hw_model ELSE code_devices.hw_model END,
                app_pkg = CASE WHEN code_devices.app_pkg = '' THEN EXCLUDED.app_pkg ELSE code_devices.app_pkg END,
                ip_prefix = CASE WHEN code_devices.ip_prefix = '' THEN EXCLUDED.ip_prefix ELSE code_devices.ip_prefix END
            """,
            (code, norm_dev, raw_dev, norm_pkg, norm_model, ip_prefix, ua_short),
        )
    else:
        c.execute(
            f"""
            INSERT INTO code_devices (code, device_id, raw_device_id, app_pkg, hw_model, ip_prefix, user_agent)
            VALUES ({ph}, {ph}, {ph}, {ph}, {ph}, {ph}, {ph})
            ON CONFLICT(code, device_id) DO UPDATE
            SET hw_model = CASE WHEN code_devices.hw_model = '' THEN excluded.hw_model ELSE code_devices.hw_model END,
                app_pkg = CASE WHEN code_devices.app_pkg = '' THEN excluded.app_pkg ELSE code_devices.app_pkg END,
                ip_prefix = CASE WHEN code_devices.ip_prefix = '' THEN excluded.ip_prefix ELSE code_devices.ip_prefix END
            """,
            (code, norm_dev, raw_dev, norm_pkg, norm_model, ip_prefix, ua_short),
        )


def verify_and_bind_code(
    code: str,
    device_id: str,
    user_agent: str = "",
    app_pkg: str = "",
    client_ip: str = "",
    device_model_hint: str = "",
) -> tuple[str, dict]:
    """
    Verifies a 10-digit code and allows multi-app activation across all suite apps
    on the SAME physical Android phone (where Android 8.0+ scopes ANDROID_ID per APK
    signing certificate), while rejecting any different physical phone with 'bound_other'.

    Returns (status, details_dict):
      status in {'not_found', 'revoked', 'bound_other', 'activated_new',
                 'activated_existing', 'activated_same_phone_app'}
    """
    init_db()
    raw_dev = (str(device_id or "").strip() or "UNKNOWN_DEVICE")
    norm_dev = raw_dev.lower()
    norm_pkg = (app_pkg or "").strip().lower()
    norm_model = (device_model_hint or "").strip().lower() or extract_android_hw_model(user_agent)
    ip_prefix = get_ip_prefix(client_ip)
    ua_short = (user_agent or "").strip()[:255]
    try:
        max_apps = max(2, int(os.environ.get("MAX_APPS_PER_CODE", "8")))
    except ValueError:
        max_apps = 8

    backend = get_db_backend()
    lock_clause = " FOR UPDATE" if backend == "postgresql" else ""

    with get_conn() as (conn, ph):
        c = conn.cursor()
        c.execute(
            f"SELECT is_active, device_id, COALESCE(hw_model, '') FROM codes WHERE code = {ph}{lock_clause}",
            (code,),
        )
        row = c.fetchone()
        if not row:
            return "not_found", {}

        is_active, registered_device, code_hw_model = row
        reg_raw = (registered_device or "").strip()
        reg_norm = reg_raw.lower()
        bound_model = (code_hw_model or "").strip().lower()

        if not is_active:
            return "revoked", {"device_id": reg_raw}

        c.execute(
            f"SELECT device_id, app_pkg, hw_model, ip_prefix, user_agent FROM code_devices WHERE code = {ph} ORDER BY bound_at ASC",
            (code,),
        )
        bound_rows = list(c.fetchall())
        bound_devs = {r[0].strip().lower(): r for r in bound_rows if r[0]}
        if reg_norm and reg_norm not in bound_devs:
            bound_devs[reg_norm] = (reg_norm, "", bound_model, "", "")

        if not bound_model:
            for r in bound_devs.values():
                if r[2]:
                    bound_model = r[2].strip().lower()
                    break

        # 1. Brand-new unbound code -> bind primary device & hardware model
        if not reg_norm and not bound_devs:
            c.execute(
                f"""
                UPDATE codes
                SET device_id = {ph}, hw_model = {ph}
                WHERE code = {ph} AND (device_id IS NULL OR device_id = '') AND is_active = 1
                """,
                (raw_dev, norm_model, code),
            )
            if c.rowcount == 1:
                _insert_code_device(
                    c, ph, code, norm_dev, raw_dev, norm_pkg, norm_model, ip_prefix, ua_short
                )
                return "activated_new", {
                    "device_id": raw_dev,
                    "hw_model": norm_model,
                    "app_count": 1,
                }
            # Concurrent first-activation race fallback: reload state
            c.execute(
                f"SELECT is_active, device_id, COALESCE(hw_model, '') FROM codes WHERE code = {ph}",
                (code,),
            )
            row2 = c.fetchone()
            if not row2 or not row2[0]:
                return "revoked", {}
            reg_raw = (row2[1] or "").strip()
            reg_norm = reg_raw.lower()
            bound_model = (row2[2] or "").strip().lower()
            bound_devs[reg_norm] = (reg_norm, "", bound_model, "", "")

        # 2. Exact device_id match (same app on same phone re-verifying)
        if norm_dev == reg_norm or norm_dev in bound_devs:
            if not bound_model and norm_model:
                c.execute(
                    f"UPDATE codes SET hw_model = {ph} WHERE code = {ph}",
                    (norm_model, code),
                )
                bound_model = norm_model
            _insert_code_device(
                c,
                ph,
                code,
                norm_dev,
                raw_dev,
                norm_pkg,
                norm_model or bound_model,
                ip_prefix,
                ua_short,
            )
            return "activated_existing", {
                "device_id": raw_dev,
                "hw_model": norm_model or bound_model,
                "app_count": len(bound_devs),
            }

        # 3. Different device_id (2nd/3rd/4th/5th app, OR user updated an APK / cleared app data on same phone)
        client_channel = classify_android_client(user_agent, norm_pkg)

        if norm_dev == "unknown_device" and not (bound_model and norm_model == bound_model):
            return "bound_other", {"device_id": reg_raw}

        same_physical_phone = False
        replace_old_dev: str | None = None

        if bound_model and norm_model:
            # Both existing activation and new request expose hardware model -> must match!
            if norm_model != bound_model:
                return "bound_other", {"device_id": reg_raw}
            same_physical_phone = True
            # If user cleared app data or updated an APK with same package on this phone, replace old slot
            if norm_pkg:
                for existing_dev, existing_row in bound_devs.items():
                    if (existing_row[1] or "").strip().lower() == norm_pkg and existing_dev != norm_dev:
                        replace_old_dev = existing_dev
                        break
        elif not bound_model and norm_model:
            # First activation was legacy or from Ktor/OkHttp without model in UA -> lock hardware model now
            same_physical_phone = True
        elif client_channel:
            # App uses Ktor / OkHttp / Dart / reduced-UA WebView ('Android 10; K') which omits phone model in UA.
            known_ips = {(r[3] or "").strip() for r in bound_devs.values() if (r[3] or "").strip()}
            ip_matches = bool(ip_prefix and ip_prefix in known_ips)

            # Check if this same app package / opaque client channel is re-activating after Clear Data / update
            matching_channel_devs = []
            opaque_devs = []
            for existing_dev, existing_row in bound_devs.items():
                ex_pkg = (existing_row[1] or "").strip().lower()
                ex_model = (existing_row[2] or "").strip().lower()
                ex_ua = (existing_row[4] or "").strip()
                ex_chan = classify_android_client(ex_ua, ex_pkg)
                if not ex_model:
                    opaque_devs.append(existing_dev)
                if (norm_pkg and ex_pkg == norm_pkg) or (ex_chan == client_channel and client_channel != "dalvik"):
                    matching_channel_devs.append(existing_dev)

            if ip_matches:
                same_physical_phone = True
                if matching_channel_devs:
                    replace_old_dev = matching_channel_devs[0]
            elif len(opaque_devs) < 6:
                # Allow suite apps with model-less UAs (Ktor/OkHttp/Flutter/Reduced-WV) & Clear Data across mobile IP changes
                same_physical_phone = True

        if not same_physical_phone:
            return "bound_other", {"device_id": reg_raw}

        # Rotate old slot on Clear Data / reinstall so a legitimate user never hits a slot ceiling on their own phone
        if replace_old_dev and replace_old_dev in bound_devs:
            c.execute(
                f"DELETE FROM code_devices WHERE code = {ph} AND device_id = {ph}",
                (code, replace_old_dev),
            )
            bound_devs.pop(replace_old_dev, None)
        elif len(bound_devs) >= max_apps:
            # Evict oldest non-primary slot on the same phone
            evict_candidate = None
            for r in bound_rows:
                cand = (r[0] or "").strip().lower()
                if cand and cand != reg_norm:
                    evict_candidate = cand
                    break
            if evict_candidate:
                c.execute(
                    f"DELETE FROM code_devices WHERE code = {ph} AND device_id = {ph}",
                    (code, evict_candidate),
                )
                bound_devs.pop(evict_candidate, None)
            else:
                return "bound_other", {"device_id": reg_raw}

        effective_model = bound_model or norm_model
        if not bound_model and effective_model:
            c.execute(
                f"UPDATE codes SET hw_model = {ph} WHERE code = {ph}",
                (effective_model, code),
            )

        # Store norm_model (empty for opaque Ktor/OkHttp channels so opaque count stays accurate, or effective_model when norm_model present)
        stored_row_model = norm_model if norm_model else ""
        _insert_code_device(
            c,
            ph,
            code,
            norm_dev,
            raw_dev,
            norm_pkg,
            stored_row_model,
            ip_prefix,
            ua_short,
        )
        return "activated_same_phone_app", {
            "device_id": raw_dev,
            "hw_model": effective_model,
            "app_count": len(bound_devs) + 1,
            "replaced_clear_data": bool(replace_old_dev),
        }


def revoke_code_db(code: str) -> bool:
    init_db()
    with get_conn() as (conn, ph):
        c = conn.cursor()
        c.execute(
            f"UPDATE codes SET is_active = 0 WHERE code = {ph}",
            (code,),
        )
        return c.rowcount > 0


def reset_code_device_db(code: str) -> bool:
    init_db()
    with get_conn() as (conn, ph):
        c = conn.cursor()
        c.execute(
            f"DELETE FROM code_devices WHERE code = {ph}",
            (code,),
        )
        c.execute(
            f"UPDATE codes SET device_id = NULL, hw_model = NULL, is_active = 1 WHERE code = {ph}",
            (code,),
        )
        return c.rowcount > 0


def list_recent_codes(limit: int = 20) -> list[tuple[str, int, str | None, str, int]]:
    init_db()
    with get_conn() as (conn, ph):
        c = conn.cursor()
        c.execute(
            f"""
            SELECT
                codes.code,
                codes.is_active,
                codes.device_id,
                COALESCE(codes.hw_model, ''),
                (SELECT COUNT(*) FROM code_devices cd WHERE cd.code = codes.code)
            FROM codes
            ORDER BY codes.created_at DESC
            LIMIT {ph}
            """,
            (limit,),
        )
        return list(c.fetchall())
