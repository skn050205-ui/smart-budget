"""DB 연결(PostgreSQL/SQLite 듀얼) 및 스키마 초기화·마이그레이션.

- 환경변수 DATABASE_URL 이 설정되어 있으면 Supabase 등 PostgreSQL에 연결.
- 없으면 로컬 SQLite(DATABASE_PATH 또는 ./data/budget.db) 사용.
"""
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

BASE_DIR = Path(__file__).resolve().parent.parent
DB_PATH = Path(os.getenv("DATABASE_PATH", BASE_DIR / "data" / "budget.db"))

CARD_NAME = "현대카드"
CASH_NAME = "현금(카카오뱅크)"
DEFAULT_ASSETS = [CARD_NAME, CASH_NAME, "네이버페이", "지역화폐"]

KST = timezone(timedelta(hours=9))


def now_kst_str() -> str:
    return datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S")


def get_database_url() -> str:
    url = os.getenv("DATABASE_URL", "").strip()
    if not url:
        return ""
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    # Supabase 등 클라우드 PostgreSQL은 SSL 필요 (로컬 호스트 제외)
    parsed = urlparse(url)
    qs = dict(parse_qsl(parsed.query))
    if "sslmode" not in qs and parsed.hostname not in ("localhost", "127.0.0.1"):
        qs["sslmode"] = "require"
        url = urlunparse(parsed._replace(query=urlencode(qs)))
    return url


def is_postgres() -> bool:
    return bool(get_database_url())


class DBConn:
    """SQLite와 PostgreSQL(psycopg3)의 플레이스홀더(? vs %s) 차이를 흡수하는 얇은 래퍼."""

    def __init__(self, raw, pg: bool):
        self._raw = raw
        self.pg = pg

    def execute(self, sql: str, params=()):
        if self.pg:
            sql = sql.replace("?", "%s")
        return self._raw.execute(sql, params)

    def commit(self):
        self._raw.commit()

    def rollback(self):
        self._raw.rollback()

    def close(self):
        self._raw.close()


@contextmanager
def get_conn():
    url = get_database_url()
    if url:
        import psycopg
        from psycopg.rows import dict_row

        # Supabase Transaction Pooler(6543) 호환을 위해 prepared statement 비활성화
        raw = psycopg.connect(url, row_factory=dict_row, prepare_threshold=None)
        conn = DBConn(raw, pg=True)
    else:
        DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        raw = sqlite3.connect(DB_PATH)
        raw.row_factory = sqlite3.Row
        raw.execute("PRAGMA foreign_keys = ON")
        conn = DBConn(raw, pg=False)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


SQLITE_TX_SQL = """
CREATE TABLE IF NOT EXISTS transactions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    date TEXT NOT NULL,                       -- YYYY-MM-DD
    type TEXT NOT NULL CHECK (type IN ('income', 'expense', 'transfer')),
    asset_id INTEGER NOT NULL REFERENCES assets(id) ON DELETE RESTRICT,   -- 이체 시 출금 자산
    to_asset_id INTEGER REFERENCES assets(id) ON DELETE RESTRICT,         -- 이체 시 입금 자산
    amount INTEGER NOT NULL CHECK (amount > 0),
    category TEXT NOT NULL DEFAULT '',
    memo TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    source TEXT NOT NULL DEFAULT 'manual',
    CHECK ((type = 'transfer') = (to_asset_id IS NOT NULL)),
    CHECK (to_asset_id IS NULL OR to_asset_id <> asset_id)
);
"""


def _migrate_sqlite(raw: sqlite3.Connection) -> None:
    """기존 SQLite 구버전 스키마(1·2단계)를 현재 구조로 자동 변환."""
    row = raw.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='transactions'").fetchone()
    if row and "transfer" not in row[0]:
        raw.commit()
        raw.execute("PRAGMA foreign_keys = OFF")
        raw.executescript(
            "BEGIN;"
            "ALTER TABLE transactions RENAME TO transactions_old;"
            "DROP INDEX IF EXISTS idx_tx_date;"
            + SQLITE_TX_SQL
            + """
            INSERT INTO transactions (id, date, type, asset_id, amount, category, memo, created_at)
                SELECT id, date, type, asset_id, amount, category, memo, created_at FROM transactions_old;
            DROP TABLE transactions_old;
            COMMIT;
            """
        )
        raw.execute("PRAGMA foreign_keys = ON")


def _init_postgres(conn: DBConn) -> None:
    stmts = [
        """
        CREATE TABLE IF NOT EXISTS assets (
            id SERIAL PRIMARY KEY,
            name TEXT NOT NULL UNIQUE,
            initial_balance BIGINT NOT NULL DEFAULT 0,
            sort_order INTEGER NOT NULL DEFAULT 0
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS transactions (
            id SERIAL PRIMARY KEY,
            date TEXT NOT NULL,
            type TEXT NOT NULL CHECK (type IN ('income', 'expense', 'transfer')),
            asset_id INTEGER NOT NULL REFERENCES assets(id) ON DELETE RESTRICT,
            to_asset_id INTEGER REFERENCES assets(id) ON DELETE RESTRICT,
            amount BIGINT NOT NULL CHECK (amount > 0),
            category TEXT NOT NULL DEFAULT '',
            memo TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT '',
            source TEXT NOT NULL DEFAULT 'manual',
            CHECK ((type = 'transfer') = (to_asset_id IS NOT NULL)),
            CHECK (to_asset_id IS NULL OR to_asset_id <> asset_id)
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_tx_date ON transactions(date)",
        """
        CREATE TABLE IF NOT EXISTS notifications (
            id SERIAL PRIMARY KEY,
            received_at TEXT NOT NULL DEFAULT '',
            text TEXT NOT NULL,
            status TEXT NOT NULL,
            reason TEXT NOT NULL DEFAULT '',
            tx_id INTEGER REFERENCES transactions(id) ON DELETE SET NULL
        )
        """,
    ]
    for s in stmts:
        conn.execute(s)


def _init_sqlite(conn: DBConn) -> None:
    raw: sqlite3.Connection = conn._raw
    raw.executescript(
        """
        CREATE TABLE IF NOT EXISTS assets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            initial_balance INTEGER NOT NULL DEFAULT 0,
            sort_order INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        """
    )
    _migrate_sqlite(raw)
    raw.executescript(
        SQLITE_TX_SQL
        + """
        CREATE INDEX IF NOT EXISTS idx_tx_date ON transactions(date);
        CREATE TABLE IF NOT EXISTS notifications (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            received_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
            text TEXT NOT NULL,
            status TEXT NOT NULL,
            reason TEXT NOT NULL DEFAULT '',
            tx_id INTEGER REFERENCES transactions(id) ON DELETE SET NULL
        );
        """
    )
    cols = {r["name"] for r in raw.execute("PRAGMA table_info(transactions)")}
    if "source" not in cols:
        raw.execute("ALTER TABLE transactions ADD COLUMN source TEXT NOT NULL DEFAULT 'manual'")
    if raw.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='auto_grants'").fetchone():
        raw.execute("DELETE FROM transactions WHERE id IN (SELECT tx_id FROM auto_grants WHERE tx_id IS NOT NULL)")
        raw.execute("DROP TABLE auto_grants")
    raw.execute("DELETE FROM settings WHERE key IN ('card_budget_amount', 'card_budget_day', 'card_grant_start')")


def init_db() -> None:
    with get_conn() as conn:
        if conn.pg:
            _init_postgres(conn)
        else:
            _init_sqlite(conn)
        for i, name in enumerate(DEFAULT_ASSETS):
            conn.execute(
                "INSERT INTO assets (name, initial_balance, sort_order) VALUES (?, 0, ?) ON CONFLICT (name) DO NOTHING",
                (name, i),
            )
