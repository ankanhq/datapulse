"""Persistent metadata store for datasets and saved reports.

Uses the Supabase Postgres given by ``DATABASE_URL`` in production; falls back to
a local SQLite file when ``DATABASE_URL`` is unset or ``sqlite:///…`` (handy for
local dev and CI). Only *metadata* lives here — the analysis itself still runs on
in-memory DuckDB. Persisting the schema and connected source URL lets URL-backed
datasets survive restarts and be reloaded/refreshed per user.

Every row carries a ``user_id`` so data is strictly private per user; callers pass
the authenticated user id and the API enforces ownership.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from typing import Any, Optional

DATABASE_URL = os.getenv("DATABASE_URL", "").strip()

_lock = threading.RLock()
_conn = None
_backend: Optional[str] = None  # "postgres" | "sqlite"


def _is_postgres(url: str) -> bool:
    return url.startswith(("postgres://", "postgresql://", "postgresql+"))


def _q(sql: str) -> str:
    """Translate ``?`` placeholders to ``%s`` for psycopg (Postgres)."""
    return sql.replace("?", "%s") if _backend == "postgres" else sql


def _connect_postgres():
    import psycopg  # lazy: only needed when a Postgres URL is configured

    dsn = DATABASE_URL
    for prefix in ("postgresql+psycopg://", "postgresql+psycopg2://", "postgres://"):
        if dsn.startswith(prefix):
            dsn = "postgresql://" + dsn.split("://", 1)[1]
            break
    return psycopg.connect(dsn, autocommit=True)


def init_db() -> None:
    """Open the connection (idempotent) and create tables if needed."""
    global _conn, _backend
    with _lock:
        if _conn is not None:
            return
        if DATABASE_URL and _is_postgres(DATABASE_URL):
            _conn = _connect_postgres()
            _backend = "postgres"
        else:
            path = DATABASE_URL
            if path.startswith("sqlite:///"):
                path = path[len("sqlite:///"):]
            path = path or "./datapulse.db"
            _conn = sqlite3.connect(path, check_same_thread=False)
            _conn.isolation_level = None  # autocommit
            _backend = "sqlite"
        _create_tables()


def _exec(sql: str, params: tuple = ()):  # noqa: ANN001
    global _conn
    with _lock:
        try:
            return _conn.execute(_q(sql), params)
        except Exception:
            # Supabase drops idle connections and restarts after a pause. Open a
            # new connection and try once more, but only if this one is dead.
            if _backend != "postgres" or not _conn.closed:
                raise
            _conn = _connect_postgres()
            return _conn.execute(_q(sql), params)


def ping() -> None:
    """Run a trivial query. Raises if the store can't be reached."""
    _exec("SELECT 1").fetchone()


def _create_tables() -> None:
    _exec(
        """CREATE TABLE IF NOT EXISTS datasets (
            id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            name TEXT,
            source TEXT,
            source_url TEXT,
            schema_json TEXT,
            row_count INTEGER,
            created_at DOUBLE PRECISION,
            auto_refresh TEXT DEFAULT 'off',
            last_refreshed_at DOUBLE PRECISION
        )"""
    )
    _exec("CREATE INDEX IF NOT EXISTS idx_datasets_user ON datasets (user_id)")
    # Migrate older databases that predate the auto-refresh columns. SQLite has no
    # ``ADD COLUMN IF NOT EXISTS`` and Postgres' variant differs, so we just try
    # the ALTER and ignore the "column already exists" error (autocommit means a
    # failed statement doesn't poison anything).
    for coldef in ("auto_refresh TEXT DEFAULT 'off'", "last_refreshed_at DOUBLE PRECISION"):
        try:
            _exec(f"ALTER TABLE datasets ADD COLUMN {coldef}")
        except Exception:  # noqa: BLE001 - column already present
            pass
    _exec(
        """CREATE TABLE IF NOT EXISTS reports (
            token TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            payload_json TEXT,
            created_at DOUBLE PRECISION
        )"""
    )
    _exec("CREATE INDEX IF NOT EXISTS idx_reports_user ON reports (user_id)")
    # Public share links: at most one per dataset. Turning a link off deletes its
    # row, so nothing shared outlives the owner's decision.
    _exec(
        """CREATE TABLE IF NOT EXISTS shares (
            token TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            dataset_id TEXT NOT NULL UNIQUE,
            show_rows INTEGER NOT NULL DEFAULT 0,
            payload_json TEXT NOT NULL,
            created_at DOUBLE PRECISION
        )"""
    )
    _exec("CREATE INDEX IF NOT EXISTS idx_shares_user ON shares (user_id)")
    if _backend == "postgres":
        # Supabase can expose tables over its own API. Only this server, which
        # owns the tables, may read them.
        for table in ("datasets", "reports", "shares"):
            _exec(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
    # Who gets the Monday email: at most one per dataset. Turning it off deletes
    # the row, and the address with it. last_week is the Monday last sent.
    _exec(
        """CREATE TABLE IF NOT EXISTS weekly_emails (
            token TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            dataset_id TEXT NOT NULL UNIQUE,
            email TEXT NOT NULL,
            metric TEXT NOT NULL,
            last_week TEXT,
            created_at DOUBLE PRECISION
        )"""
    )
    _exec("CREATE INDEX IF NOT EXISTS idx_weekly_user ON weekly_emails (user_id)")
    if _backend == "postgres":
        _exec("ALTER TABLE weekly_emails ENABLE ROW LEVEL SECURITY")
    # The picture beside someone's name: a character's name, or their own small photo.
    _exec("CREATE TABLE IF NOT EXISTS pictures (user_id TEXT PRIMARY KEY, picture TEXT NOT NULL)")
    if _backend == "postgres":
        _exec("ALTER TABLE pictures ENABLE ROW LEVEL SECURITY")


# --- datasets --------------------------------------------------------------

_COLS = ("id, user_id, name, source, source_url, schema_json, row_count, created_at, "
         "auto_refresh, last_refreshed_at")


def save_dataset(id: str, user_id: str, name: str, source: str,
                 source_url: Optional[str], schema: list, row_count: int,
                 created_at: Optional[float] = None) -> None:
    """Insert or update a dataset's metadata (upsert on id).

    The auto-refresh settings (``auto_refresh``, ``last_refreshed_at``) are owned
    by their own setters, so an upsert here preserves whatever they already hold
    rather than resetting them on every re-save (e.g. a manual refresh).
    """
    created_at = created_at if created_at is not None else time.time()
    schema_json = json.dumps(schema)
    with _lock:
        cur = _exec("SELECT auto_refresh, last_refreshed_at FROM datasets WHERE id = ?", (id,))
        prev = cur.fetchone()
        auto_refresh = prev[0] if prev and prev[0] is not None else "off"
        last_refreshed_at = prev[1] if prev else None
        _exec("DELETE FROM datasets WHERE id = ?", (id,))
        _exec(
            "INSERT INTO datasets (id, user_id, name, source, source_url, schema_json, "
            "row_count, created_at, auto_refresh, last_refreshed_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (id, user_id, name, source, source_url, schema_json, int(row_count),
             created_at, auto_refresh, last_refreshed_at),
        )


def _row_to_dataset(row) -> dict:
    return {
        "id": row[0], "user_id": row[1], "name": row[2], "source": row[3],
        "source_url": row[4], "schema": json.loads(row[5]) if row[5] else [],
        "row_count": row[6], "created_at": row[7],
        "auto_refresh": row[8] or "off", "last_refreshed_at": row[9],
    }


def get_dataset(id: str) -> Optional[dict]:
    cur = _exec(f"SELECT {_COLS} FROM datasets WHERE id = ?", (id,))
    row = cur.fetchone()
    return _row_to_dataset(row) if row else None


def list_datasets(user_id: str) -> list[dict]:
    cur = _exec(
        f"SELECT {_COLS} FROM datasets WHERE user_id = ? ORDER BY created_at DESC", (user_id,)
    )
    return [_row_to_dataset(r) for r in cur.fetchall()]


def remove_file(id: str, user_id: str) -> bool:
    """Remove one of this user's files with its share link and Monday email. False if
    they have no such file."""
    with _lock:
        meta = get_dataset(id)
        if meta is None or meta["user_id"] != user_id:
            return False
        for table, key in (("shares", "dataset_id"), ("weekly_emails", "dataset_id"), ("datasets", "id")):
            _exec(f"DELETE FROM {table} WHERE {key} = ? AND user_id = ?", (id, user_id))
    return True


def set_auto_refresh(id: str, mode: str) -> None:
    """Set a dataset's auto-refresh cadence ('off' | 'hourly' | 'daily')."""
    _exec("UPDATE datasets SET auto_refresh = ? WHERE id = ?", (mode, id))


def set_last_refreshed(id: str, ts: float) -> None:
    """Record when a dataset was last refreshed from its source URL."""
    _exec("UPDATE datasets SET last_refreshed_at = ? WHERE id = ?", (ts, id))


def list_due_datasets() -> list[dict]:
    """Every URL-backed dataset with auto-refresh enabled ('hourly' | 'daily').

    Whether each is actually *due* (based on ``last_refreshed_at``) is decided by
    the caller, so the time arithmetic stays in one place and out of SQL.
    """
    cur = _exec(
        f"SELECT {_COLS} FROM datasets "
        "WHERE source = 'url' AND auto_refresh IN ('hourly', 'daily')"
    )
    return [_row_to_dataset(r) for r in cur.fetchall()]


def delete_dataset(id: str) -> None:
    _exec("DELETE FROM datasets WHERE id = ?", (id,))


# --- reports ---------------------------------------------------------------

def save_report(token: str, user_id: str, payload: dict) -> None:
    _exec(
        "INSERT INTO reports (token, user_id, payload_json, created_at) VALUES (?, ?, ?, ?)",
        (token, user_id, json.dumps(payload), time.time()),
    )


def get_report(token: str) -> Optional[dict]:
    cur = _exec("SELECT token, user_id, payload_json FROM reports WHERE token = ?", (token,))
    row = cur.fetchone()
    if not row:
        return None
    return {"token": row[0], "user_id": row[1], "payload": json.loads(row[2])}


# --- share links -----------------------------------------------------------

def save_share(token: str, user_id: str, dataset_id: str, show_rows: bool, payload: dict) -> None:
    """Create the dataset's share, or replace what an existing one shows. An
    existing share keeps its token, so a link already sent keeps working."""
    _exec(
        "INSERT INTO shares (token, user_id, dataset_id, show_rows, payload_json, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (dataset_id) DO UPDATE SET "
        "show_rows = excluded.show_rows, payload_json = excluded.payload_json, "
        "created_at = excluded.created_at",
        (token, user_id, dataset_id, int(show_rows), json.dumps(payload), time.time()),
    )


def _row_to_share(row) -> Optional[dict]:  # noqa: ANN001
    if not row:
        return None
    return {"token": row[0], "user_id": row[1], "dataset_id": row[2],
            "show_rows": bool(row[3]), "payload": json.loads(row[4]), "created_at": row[5]}


_SHARE_COLS = "token, user_id, dataset_id, show_rows, payload_json, created_at"


def get_share(token: str) -> Optional[dict]:
    return _row_to_share(_exec(f"SELECT {_SHARE_COLS} FROM shares WHERE token = ?", (token,)).fetchone())


def get_dataset_share(dataset_id: str, user_id: str) -> Optional[dict]:
    return _row_to_share(_exec(
        f"SELECT {_SHARE_COLS} FROM shares WHERE dataset_id = ? AND user_id = ?", (dataset_id, user_id)
    ).fetchone())


def delete_share(dataset_id: str, user_id: str) -> None:
    _exec("DELETE FROM shares WHERE dataset_id = ? AND user_id = ?", (dataset_id, user_id))


# --- Monday email -----------------------------------------------------------

_WEEKLY_COLS = "token, user_id, dataset_id, email, metric, last_week"


def _row_to_weekly(row) -> Optional[dict]:  # noqa: ANN001
    return dict(zip(_WEEKLY_COLS.split(", "), row)) if row else None


def save_weekly(token: str, user_id: str, dataset_id: str, email: str, metric: str) -> None:
    """Turn the email on, or change what it follows. An existing one keeps its
    token, so the unsubscribe link in emails already sent keeps working."""
    _exec(
        "INSERT INTO weekly_emails (token, user_id, dataset_id, email, metric, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (dataset_id) DO UPDATE SET "
        "email = excluded.email, metric = excluded.metric",
        (token, user_id, dataset_id, email, metric, time.time()),
    )


def get_weekly(dataset_id: str) -> Optional[dict]:
    return _row_to_weekly(_exec(
        f"SELECT {_WEEKLY_COLS} FROM weekly_emails WHERE dataset_id = ?", (dataset_id,)).fetchone())


def count_weekly(user_id: str) -> int:
    return int(_exec("SELECT COUNT(*) FROM weekly_emails WHERE user_id = ?", (user_id,)).fetchone()[0])


def list_weekly_unsent(week: str) -> list[str]:
    """Dataset ids whose email for the Monday ``week`` hasn't gone out."""
    return [r[0] for r in _exec(
        "SELECT dataset_id FROM weekly_emails WHERE last_week IS NULL OR last_week <> ? "
        "ORDER BY created_at", (week,)).fetchall()]


def set_weekly_sent(dataset_id: str, week: str) -> None:
    _exec("UPDATE weekly_emails SET last_week = ? WHERE dataset_id = ?", (week, dataset_id))


def delete_weekly(dataset_id: str, user_id: str) -> None:
    _exec("DELETE FROM weekly_emails WHERE dataset_id = ? AND user_id = ?", (dataset_id, user_id))


def delete_weekly_by_token(token: str) -> None:
    _exec("DELETE FROM weekly_emails WHERE token = ?", (token,))


# --- profile picture -------------------------------------------------------

def get_picture(user_id: str) -> Optional[str]:
    row = _exec("SELECT picture FROM pictures WHERE user_id = ?", (user_id,)).fetchone()
    return row[0] if row else None


def save_picture(user_id: str, picture: str) -> None:
    _exec("INSERT INTO pictures (user_id, picture) VALUES (?, ?) "
          "ON CONFLICT (user_id) DO UPDATE SET picture = excluded.picture", (user_id, picture))


def delete_picture(user_id: str) -> None:
    _exec("DELETE FROM pictures WHERE user_id = ?", (user_id,))


# --- the owner's admin page ------------------------------------------------

def usage_by_user() -> dict[str, dict[str, Any]]:
    """Counts per account: files opened, share links, Monday emails, last file.
    Counts only. Never a file's name, link or rows."""
    out: dict[str, dict[str, Any]] = {}
    for key, table in (("files", "datasets"), ("shares", "shares"), ("emails", "weekly_emails")):
        for user_id, n, last in _exec(
                f"SELECT user_id, COUNT(*), MAX(created_at) FROM {table} GROUP BY user_id").fetchall():
            row = out.setdefault(user_id, {"files": 0, "shares": 0, "emails": 0, "last_file": None})
            row[key] = int(n)
            if key == "files":
                row["last_file"] = last
    return out


def stop_sending(user_id: str) -> None:
    """Turn off someone's share links and Monday emails for good."""
    _exec("DELETE FROM shares WHERE user_id = ?", (user_id,))
    _exec("DELETE FROM weekly_emails WHERE user_id = ?", (user_id,))


# --- account deletion (GDPR) -----------------------------------------------

def delete_user_data(user_id: str) -> list[str]:
    """Delete every dataset, report, share link and weekly email owned by ``user_id``.

    Returns the ids of the deleted datasets so the caller can also drop any live
    in-memory tables. Scoped strictly to the given user — nothing else is touched.
    """
    with _lock:
        cur = _exec("SELECT id FROM datasets WHERE user_id = ?", (user_id,))
        dataset_ids = [r[0] for r in cur.fetchall()]
        _exec("DELETE FROM datasets WHERE user_id = ?", (user_id,))
        _exec("DELETE FROM reports WHERE user_id = ?", (user_id,))
        _exec("DELETE FROM shares WHERE user_id = ?", (user_id,))
        _exec("DELETE FROM weekly_emails WHERE user_id = ?", (user_id,))
        _exec("DELETE FROM pictures WHERE user_id = ?", (user_id,))
    return dataset_ids
