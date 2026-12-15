import os
import secrets
import sqlite3
import string
from contextlib import contextmanager

try:
    import psycopg2
except ImportError:
    psycopg2 = None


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


def create_code(length: int = 10) -> str:
    init_db()
    with get_conn() as (conn, ph):
        c = conn.cursor()
        for _ in range(10):
            code = "".join(secrets.choice(string.digits) for _ in range(length))
            c.execute(f"SELECT 1 FROM codes WHERE code = {ph}", (code,))
            if c.fetchone() is None:
                c.execute(
                    f"INSERT INTO codes (code, is_active) VALUES ({ph}, 1)",
                    (code,),
                )
                return code
    raise RuntimeError("Failed to generate a unique activation code.")


def verify_and_bind_code(code: str, device_id: str) -> tuple[str, str | None]:
    """
    Verifies a 10-digit code and atomically binds it to device_id if unbound.
    Returns (status, device_id) where status is one of:
      - 'not_found'
      - 'revoked'
      - 'activated_new'
      - 'activated_existing'
      - 'bound_other'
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

            # Another request updated concurrently; re-check state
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
