"""Small SQLite/Neon Postgres adapter for Mira.

Mira speaks one tiny query dialect: SQLite-style ``?`` parameters. When a Neon
DSN is configured the adapter translates to psycopg's ``%s`` style, applies
bounded cold-start retries, and reuses a tiny per-instance pool. Without a DSN
local development uses SQLite. Production refuses the ephemeral fallback unless
``MIRA_ALLOW_SQLITE_IN_PROD=true`` is set explicitly.
"""
from __future__ import annotations

import os
import re
import sqlite3
import time
from collections import deque
from contextlib import closing, contextmanager
from pathlib import Path
from threading import Lock
from typing import Any, Iterator

ROOT = Path(__file__).resolve().parents[1]
SQLITE_PATH = Path(os.environ.get("MIRA_DB", ROOT / "mira.db"))
MIGRATIONS_DIR = ROOT / "migrations"

_DSN = (
    os.environ.get("DATABASE_URL")
    or os.environ.get("NEON_DATABASE_URL")
    or os.environ.get("MIRA_DATABASE_URL")
    or ""
).strip()
_DB_LOCK = Lock()
_POOL_LOCK = Lock()
_POOL: deque[Any] = deque()
_POOL_MAX = max(0, min(32, int(os.environ.get("MIRA_DB_POOL_SIZE", "4") or "4")))
_RETRY_ATTEMPTS = max(1, min(6, int(os.environ.get("MIRA_DB_RETRIES", "3") or "3")))
_RETRY_BASE_DELAY = max(0.01, min(0.5, float(os.environ.get("MIRA_DB_RETRY_DELAY", "0.05") or "0.05")))
_CONNECT_TIMEOUT = max(1, min(30, int(os.environ.get("MIRA_DB_CONNECT_TIMEOUT", "3") or "3")))
_APP_ENV = os.environ.get("MIRA_APP_ENV", "development").strip().lower()
_IS_VERCEL = os.environ.get("VERCEL", "").strip() == "1"
_ALLOW_SQLITE_IN_PROD = os.environ.get(
    "MIRA_ALLOW_SQLITE_IN_PROD", ""
).strip().lower() in {"1", "true", "yes"}
_SCHEMA_READY = False


def postgres_enabled() -> bool:
    return bool(_DSN)


def require_production_store() -> None:
    if (_APP_ENV == "production" or _IS_VERCEL) and not _DSN and not _ALLOW_SQLITE_IN_PROD:
        raise RuntimeError(
            "DATABASE_URL is required in production. Set a Neon Postgres DSN "
            "or explicitly set MIRA_ALLOW_SQLITE_IN_PROD=true."
        )


def schema_sql() -> str:
    return "\n".join(
        path.read_text(encoding="utf-8") for path in sorted(MIGRATIONS_DIR.glob("*.sql"))
    )


def _translate(sql: str) -> str:
    query = sql.replace("?", "%s")
    if re.search(r"INSERT\s+OR\s+IGNORE", query, re.IGNORECASE):
        query = re.sub(r"INSERT\s+OR\s+IGNORE", "INSERT", query, count=1, flags=re.IGNORECASE)
        stripped = query.rstrip().rstrip(";").rstrip()
        if not re.search(r"ON\s+CONFLICT", stripped, re.IGNORECASE):
            query = stripped + " ON CONFLICT DO NOTHING"
    return query


class Cursor:
    """psycopg cursor adapter exposing the sqlite3 methods Mira uses."""

    def __init__(self, cursor: Any) -> None:
        self._cursor = cursor

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> "Cursor":
        query = _translate(sql)
        if params:
            self._cursor.execute(query, params)
        else:
            self._cursor.execute(query)
        return self

    def executemany(self, sql: str, seq: Any) -> "Cursor":
        self._cursor.executemany(_translate(sql), seq)
        return self

    def fetchone(self) -> dict[str, Any] | None:
        row = self._cursor.fetchone()
        return dict(row) if row is not None else None

    def fetchall(self) -> list[dict[str, Any]]:
        return [dict(row) for row in self._cursor.fetchall()]

    @property
    def rowcount(self) -> int:
        return int(self._cursor.rowcount)

    @property
    def description(self) -> Any:
        return self._cursor.description


class Row(dict):
    """Dict row that also tolerates integer indexing like sqlite3.Row."""

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, int):
            return list(self.values())[key]
        return super().__getitem__(key)

    def keys(self):  # type: ignore[override]
        return super().keys()


def _is_transient(exc: Exception) -> bool:
    return type(exc).__name__ in {"OperationalError", "InterfaceError"}


def _pool_get() -> Any | None:
    with _POOL_LOCK:
        if not _POOL:
            return None
        raw = _POOL.popleft()
    try:
        if bool(getattr(raw, "closed", False)) or bool(getattr(raw, "broken", False)):
            try:
                raw.close()
            except Exception:
                pass
            return None
    except Exception:
        return None
    return raw


def _pool_put(raw: Any) -> bool:
    try:
        if bool(getattr(raw, "closed", False)) or bool(getattr(raw, "broken", False)):
            return False
    except Exception:
        return False
    with _POOL_LOCK:
        if len(_POOL) >= _POOL_MAX:
            return False
        _POOL.append(raw)
    return True


def _connect_postgres(psycopg: Any, dict_row: Any) -> Any:
    last: Exception | None = None
    for attempt in range(_RETRY_ATTEMPTS):
        try:
            return psycopg.connect(_DSN, row_factory=dict_row, connect_timeout=_CONNECT_TIMEOUT)
        except Exception as exc:
            last = exc
            if not _is_transient(exc) or attempt == _RETRY_ATTEMPTS - 1:
                raise
            time.sleep(_RETRY_BASE_DELAY * (2 ** attempt))
    assert last is not None  # pragma: no cover
    raise last


class Connection:
    """psycopg connection adapter exposing ``conn.execute`` like sqlite3."""

    def __init__(self, connection: Any, *, pooled: bool = False) -> None:
        self._connection = connection
        self._pooled = pooled

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> Cursor:
        return Cursor(self._connection.cursor()).execute(sql, params)

    def executemany(self, sql: str, seq: Any) -> Cursor:
        return Cursor(self._connection.cursor()).executemany(sql, seq)

    def commit(self) -> None:
        self._connection.commit()

    def rollback(self) -> None:
        self._connection.rollback()

    def close(self) -> None:
        if self._pooled and _pool_put(self._connection):
            return
        try:
            self._connection.close()
        except Exception:
            pass

    def __enter__(self) -> "Connection":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if exc_type is None:
            self.commit()
        else:
            self.rollback()
        self.close()


def connection():
    if postgres_enabled():
        try:
            import psycopg
            from psycopg.rows import dict_row
        except ImportError as exc:  # pragma: no cover
            raise RuntimeError("psycopg is required when a Neon DATABASE_URL is configured") from exc
        raw = _pool_get()
        if raw is None:
            raw = _connect_postgres(psycopg, dict_row)
            return Connection(raw)
        return Connection(raw, pooled=True)
    SQLITE_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(SQLITE_PATH), timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


@contextmanager
def transaction() -> Iterator[Any]:
    if postgres_enabled():
        conn = connection()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        return
    with _DB_LOCK, closing(connection()) as conn:
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise


def _split_statements(sql: str) -> list[str]:
    statements: list[str] = []
    buffer: list[str] = []
    for line in sql.splitlines():
        stripped = line.strip()
        if stripped.startswith("--"):
            continue
        buffer.append(line)
        if stripped.endswith(";"):
            statement = "\n".join(buffer).strip().rstrip(";").strip()
            if statement:
                statements.append(statement)
            buffer = []
    tail = "\n".join(buffer).strip().rstrip(";").strip()
    if tail:
        statements.append(tail)
    return statements


def ensure_schema(force: bool = False) -> None:
    """Apply the idempotent schema once per warm instance."""
    global _SCHEMA_READY
    if _SCHEMA_READY and not force:
        return
    require_production_store()
    sql = schema_sql()
    if postgres_enabled():
        with transaction() as conn:
            for statement in _split_statements(sql):
                conn.execute(statement)
            ensure_column(conn, "mira_billing_events", "applied_at", "TEXT")
            ensure_column(conn, "mira_billing_events", "payment_ref", "TEXT")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_mira_billing_payment_ref "
                "ON mira_billing_events(payment_ref)"
            )
    else:
        SQLITE_PATH.parent.mkdir(parents=True, exist_ok=True)
        with _DB_LOCK, closing(connection()) as conn:
            conn.executescript(sql)
            ensure_column(conn, "mira_billing_events", "applied_at", "TEXT")
            ensure_column(conn, "mira_billing_events", "payment_ref", "TEXT")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_mira_billing_payment_ref "
                "ON mira_billing_events(payment_ref)"
            )
            conn.commit()
    _SCHEMA_READY = True


def pool_stats() -> dict[str, int]:
    with _POOL_LOCK:
        idle = len(_POOL)
    return {"max": _POOL_MAX, "idle": idle, "retries": _RETRY_ATTEMPTS}


def ensure_column(conn: Any, table: str, column: str, declaration: str) -> None:
    if postgres_enabled():
        row = conn.execute(
            "SELECT 1 FROM information_schema.columns "
            "WHERE table_name = ? AND column_name = ? LIMIT 1",
            (table, column),
        ).fetchone()
        if not row:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")
        return
    names = {str(row["name"]) for row in conn.execute(f"PRAGMA table_info({table})")}
    if column not in names:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")
