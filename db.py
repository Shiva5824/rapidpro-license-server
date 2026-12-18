import os
import secrets
import sqlite3
import string
import time
from contextlib import contextmanager

try:
    import psycopg2
except ImportError:
    psycopg2 = None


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


def init_db() -> None:
    with get_conn() as (conn, _):
        c = conn.cursor()
        if get_db_backend() == "postgresql":
            c.execute(
                """
                CREATE TABLE IF NOT EXISTS codes (
                    code VARCHAR(32) PRIMARY KEY,
                    is_active INTEGER NOT NULL DEFAULT 1,
                    device_id TEXT,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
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
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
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


def verify_and_bind_code(code: str, device_id: str) -> tuple[str, str | None]:
    """
    Verifies a 10-digit code and atomically binds it to device_id if unbound.
    """
    init_db()
    with get_conn() as (conn, ph):
        c = conn.cursor()
        c.execute(
            f"SELECT is_active, device_id FROM codes WHERE code = {ph}",
            (code,),
        )
        row = c.fetchone()
        if not row:
            return "not_found", None

        is_active, registered_device = row
        if not is_active:
            return "revoked", registered_device

        if registered_device is None or registered_device == "":
            c.execute(
                f"""
                UPDATE codes
                SET device_id = {ph}
                WHERE code = {ph} AND (device_id IS NULL OR device_id = '') AND is_active = 1
                """,
                (device_id, code),
            )
            if c.rowcount == 1:
                return "activated_new", device_id

            c.execute(
                f"SELECT is_active, device_id FROM codes WHERE code = {ph}",
                (code,),
            )
            row2 = c.fetchone()
            if not row2 or not row2[0]:
                return "revoked", None
            if row2[1] == device_id:
                return "activated_existing", device_id
            return "bound_other", row2[1]

        if registered_device != device_id:
            return "bound_other", registered_device

        return "activated_existing", device_id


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
            f"UPDATE codes SET device_id = NULL, is_active = 1 WHERE code = {ph}",
            (code,),
        )
        return c.rowcount > 0


def list_recent_codes(limit: int = 20) -> list[tuple[str, int, str | None]]:
    init_db()
    with get_conn() as (conn, ph):
        c = conn.cursor()
        c.execute(
            f"SELECT code, is_active, device_id FROM codes ORDER BY created_at DESC LIMIT {ph}",
            (limit,),
        )
        return list(c.fetchall())
