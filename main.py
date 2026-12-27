"""Rowmira API — a free, self-serve CSV analytics engine.

FastAPI + DuckDB. Any visitor uploads a CSV; it is parsed into an isolated,
per-dataset in-memory DuckDB table and explored through generic endpoints that
adapt to whatever columns the file has. Nothing is persisted to disk: uploads
live in memory only, keyed by an opaque dataset id, and are evicted once the
process is holding too many or they go stale — which keeps memory bounded on a
free-tier host and means one visitor never sees another's data.

Run with:
    uvicorn main:app --reload
"""

from __future__ import annotations

import csv
import hmac
import base64
import ctypes
import http.client
import io
import ipaddress
import itertools
import json
import os
import re
import shutil
import socket
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
import zipfile
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Iterator, Optional
from urllib.parse import parse_qs, urlencode, urlparse

import duckdb
from fastapi import Depends, FastAPI, File, Header, HTTPException, Query, Response, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

import ask as ask_mod
import auth
import cleaning
import db
import insights as insights_mod
import tidy
import weekly

# ---------------------------------------------------------------------------
# Configuration (environment-driven so deployments need no code changes).
# ---------------------------------------------------------------------------

# Source CSV used by the "Try with sample data" button. The Dockerfile builds a
# 100k-row file here; locally it defaults to the dev dataset.
SAMPLE_FILE_PATH = os.getenv("DATAPULSE_DATA_FILE", "./data_10m.csv")

# CORS allowed origins (comma-separated). Defaults to the local dev servers; in
# production set DATAPULSE_CORS_ORIGINS to the deployed frontend's URL.
_DEFAULT_CORS_ORIGINS = "http://localhost:5173,http://localhost:3000"
# The app's own address is always allowed, whatever the environment lists.
_APP_ORIGIN = "https://rowmira.vercel.app"
CORS_ALLOW_ORIGINS = list(dict.fromkeys([
    *(o.strip()
      for o in os.getenv("DATAPULSE_CORS_ORIGINS", _DEFAULT_CORS_ORIGINS).split(",")
      if o.strip()),
    _APP_ORIGIN,
]))

# How often one account may load data (upload, paste, link, refresh) and call
# anything at all, per minute. Stops one person or script using up the small server.
LOADS_PER_MINUTE = int(os.getenv("DATAPULSE_LOADS_PER_MINUTE", "20"))
CALLS_PER_MINUTE = int(os.getenv("DATAPULSE_CALLS_PER_MINUTE", "600"))

# Free-tier guard rails.
MAX_UPLOAD_BYTES = int(os.getenv("DATAPULSE_MAX_UPLOAD_MB", "25")) * 1024 * 1024
# An .xlsx is a zip: a small one can unpack to gigabytes. Refuse those unopened.
MAX_EXCEL_UNPACKED_BYTES = int(os.getenv("DATAPULSE_MAX_EXCEL_UNPACKED_MB", "250")) * 1024 * 1024
MAX_EXCEL_TEXT_BYTES = 60 * 1024 * 1024
# Rows stay in memory, so memory is what limits how many files can be open, not a
# count: a small shop's file takes about 0.3 MB, a 25 MB file 35 to 70 MB. The rest of
# the 512 MB is for the program itself (100) and for reading one large file (200).
MAX_OPEN_BYTES = int(os.getenv("DATAPULSE_MAX_OPEN_MB", "120")) * 1024 * 1024
MAX_OPEN_FILES = 500  # a backstop
DATASET_TTL_SECONDS = int(os.getenv("DATAPULSE_DATASET_TTL", "1800"))  # 30 min
# The sample is capped so it loads instantly and stays light regardless of how
# big the source file is.
SAMPLE_ROW_CAP = int(os.getenv("DATAPULSE_SAMPLE_ROWS", "50000"))

# Directory for shared Evidence-Mode reports. NOTE: persistence here is
# best-effort — free hosts (Render free tier) use an ephemeral filesystem that is
# wiped on redeploy/restart, so shared links may expire. For durable sharing this
# would move to object storage or a database.
REPORTS_DIR = os.getenv("DATAPULSE_REPORTS_DIR", "./.reports")
MAX_REPORT_BYTES = 4 * 1024 * 1024  # guard against oversized report payloads

# Shared secret guarding the internal /internal/refresh-due endpoint that the
# scheduled GitHub Action calls. Unset -> the endpoint refuses every request.
REFRESH_SECRET = os.getenv("REFRESH_SECRET", "")

# Who may open the admin page: sign-in addresses, comma-separated. Unset -> nobody.
ADMIN_EMAILS = {e.strip().lower() for e in os.getenv("ADMIN_EMAILS", "").split(",") if e.strip()}

# Auto-refresh cadences and how stale (seconds) a dataset may be before a run
# re-fetches it. 'off' is absent here so it never becomes due.
AUTO_REFRESH_MODES = ("off", "hourly", "daily")
_AUTO_REFRESH_INTERVAL = {"hourly": 3_600, "daily": 86_400}

# Display/serving caps.
MAX_CHART_BUCKETS = 2_000      # time-series granularity guard
CATEGORY_TOP_N = 50            # category_counts slices
HISTOGRAM_BINS = 30            # numeric_histogram bins
SPLIT_SERIES_TOP_N = 8         # max lines when a time series is split by a category
EXPORT_BATCH = 50_000          # rows pulled per batch while streaming export

# Filter operators allowed per classified column type.
_OPS_BY_TYPE = {
    "number": {"eq", "neq", "gte", "lte"},
    "date": {"gte", "lte"},
    "text": {"eq", "neq", "contains"},
}
_SQL_OP = {"eq": "=", "neq": "!=", "gte": ">=", "lte": "<="}

# Approximate seconds per time-series bucket, finest -> coarsest.
INTERVAL_SECONDS = {
    "hour": 3_600,
    "day": 86_400,
    "week": 604_800,
    "month": 2_592_000,
    "year": 31_536_000,
}
INTERVAL_ORDER = ["hour", "day", "week", "month", "year"]


# ---------------------------------------------------------------------------
# Dataset registry (in-memory, thread-safe, evicting).
# ---------------------------------------------------------------------------

@dataclass
class Dataset:
    id: str
    table: str
    columns: list[dict[str, str]]   # [{name, type, sql_type}]
    row_count: int
    source: str                     # "upload" | "paste" | "sample" | "url"
    name: str
    user_id: str = ""               # owner (Supabase user id) — enforced on access
    source_url: Optional[str] = None  # set when source == "url" (re-fetchable)
    created_at: float = field(default_factory=time.time)
    last_access: float = field(default_factory=time.time)
    notes: list[str] = field(default_factory=list)  # what was left out on loading
    size: int = 0                   # bytes its rows take in memory

    @property
    def column_names(self) -> list[str]:
        return [c["name"] for c in self.columns]

    def type_of(self, name: str) -> Optional[str]:
        for c in self.columns:
            if c["name"] == name:
                return c["type"]
        return None

    def public(self) -> dict[str, Any]:
        """Shape returned to the client (no internal table name leaked)."""
        return {
            "dataset_id": self.id,
            "name": self.name,
            "source": self.source,
            "source_url": self.source_url,
            "row_count": self.row_count,
            "columns": self.columns,
            "notes": self.notes,
        }


con: Optional[duckdb.DuckDBPyConnection] = None
_registry: dict[str, Dataset] = {}
_lock = threading.Lock()       # guards the registry; held only for a moment
# One file is read at a time, because reading is what takes the most memory. Everyone
# else keeps working meanwhile. Take this before _lock, never the other way round.
_load_lock = threading.Lock()
_excel_lock = threading.Lock()  # Excel is slow to read, so it has a queue of its own


@asynccontextmanager
async def lifespan(app: FastAPI):
    global con
    con = duckdb.connect(database=":memory:")
    db.init_db()  # open the metadata store (Postgres in prod, SQLite locally)
    print(f"[startup] Rowmira ready. Sample source: {SAMPLE_FILE_PATH!r}. "
          f"Limits: {MAX_UPLOAD_BYTES // (1024*1024)}MB/file, "
          f"{MAX_OPEN_BYTES // (1024*1024)}MB of open files, {DATASET_TTL_SECONDS}s TTL.")
    yield
    if con is not None:
        con.close()
        print("[shutdown] DuckDB connection closed.")


app = FastAPI(title="Rowmira API", version="2.0.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ALLOW_ORIGINS,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def _private_responses(request, call_next):  # noqa: ANN001, ANN201
    """Answers hold people's rows: no browser or proxy may keep a copy."""
    response = await call_next(request)
    response.headers.setdefault("Cache-Control", "no-store")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
    return response


# ---------------------------------------------------------------------------
# Helpers.
# ---------------------------------------------------------------------------

def _qi(identifier: str) -> str:
    """Quote a SQL identifier (table/column), escaping embedded quotes.

    Column names come from user CSVs, so every identifier interpolated into SQL
    goes through here. Combined with validating column names against the
    dataset's known set, this is what keeps the dynamic SQL non-injectable.
    """
    return '"' + identifier.replace('"', '""') + '"'


def _classify(sql_type: str) -> str:
    """Map a DuckDB SQL type to one of: number | date | text."""
    t = sql_type.upper()
    if any(k in t for k in ("INT", "DECIMAL", "DOUBLE", "FLOAT", "REAL", "NUMERIC", "HUGEINT")):
        return "number"
    if any(k in t for k in ("TIMESTAMP", "DATE", "TIME")):
        return "date"
    return "text"


def _jsonable(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return value


def _fmt_num(x: float) -> str:
    """Human-readable number for chart labels (no scientific notation)."""
    if x == int(x):
        return f"{int(x):,}"
    return f"{x:,.2f}".rstrip("0").rstrip(".")


# "Main Street" and "main street" are one shop. Every total has to agree on that, so the
# pages that count and add up read a file through a view that spells each name one way.
# The Data page, Fix it and the downloads read the file as it is.
_views: dict[str, str] = {}     # table -> the view over it, or the table itself
_view_lock = threading.Lock()
_SAME_MAX = 300                 # a column with more mixed spellings than this is left alone


def _one_spelling(table: str, columns: list[dict]) -> str:
    """What to read for totals: ``table`` when every name is spelled one way, else a view."""
    with _view_lock:
        if table in _views:
            return _views[table]
        cur, fixed = _cursor(), []
        for c in columns:
            if c["type"] != "text" or c["sql_type"].upper() != "VARCHAR":
                continue
            ident = _qi(c["name"])
            mixed = cur.execute(
                f"SELECT LIST(v ORDER BY n DESC, v) FROM (SELECT {ident} v, COUNT(*) n FROM {_qi(table)} "
                f"WHERE TRIM({ident}) <> '' GROUP BY 1) GROUP BY LOWER(TRIM(v)) HAVING COUNT(*) > 1 "
                f"LIMIT {_SAME_MAX + 1}").fetchall()
            if not mixed or len(mixed) > _SAME_MAX:
                continue
            text = lambda v: "'" + v.replace("'", "''") + "'"  # noqa: E731
            cases = " ".join(f"WHEN {ident} IN ({', '.join(map(text, vs))}) THEN {text(vs[0].strip())}" for (vs,) in mixed)
            fixed.append(f"CASE {cases} ELSE {ident} END AS {ident}")
        view = table
        if fixed:
            view = f"{table}_same"
            cur.execute(f"CREATE OR REPLACE VIEW {_qi(view)} AS SELECT rowid, * REPLACE ({', '.join(fixed)}) FROM {_qi(table)}")
        _views[table] = view
        return view


def _drop_rows(table: str) -> None:
    """Forget a file's rows, and the view over them."""
    with _view_lock:
        _views.pop(table, None)
        con.execute(f"DROP VIEW IF EXISTS {_qi(table + '_same')}")
    con.execute(f"DROP TABLE IF EXISTS {_qi(table)}")


def _drop_locked(dataset_id: str) -> None:
    _drop_rows(_registry[dataset_id].table)
    del _registry[dataset_id]


def _open_bytes() -> int:
    """Memory held by the rows of all open files."""
    return con.cursor().execute("SELECT COALESCE(SUM(memory_usage_bytes), 0) FROM duckdb_memory() "
                                "WHERE tag = 'IN_MEMORY_TABLE'").fetchone()[0]


def _evict_locked(keep: Optional[str] = None, room: int = 0) -> None:
    """Close files nobody has used for a while, then as many as it takes to fit in
    memory with ``room`` to spare. Caller must hold _lock. ``keep`` stays open.

    What goes first is a large file left alone the longest: closing one of those makes
    room that would otherwise cost dozens of small shops theirs. A file whose owner
    has since opened another goes sooner still.
    """
    assert con is not None
    now = time.time()
    for k in [k for k, d in _registry.items() if k != keep and now - d.last_access > DATASET_TTL_SECONDS]:
        _drop_locked(k)
    while (len(_registry) > MAX_OPEN_FILES or _open_bytes() + room > MAX_OPEN_BYTES) and _registry.keys() - {keep}:
        newest: dict[str, float] = {}
        for d in _registry.values():
            newest[d.user_id] = max(newest.get(d.user_id, 0), d.last_access)

        def weight(k: str) -> float:
            d = _registry[k]
            idle = now - d.last_access + 60
            return idle * (d.size + 100_000) * (1 if d.last_access == newest[d.user_id] else 20)

        _drop_locked(max(_registry.keys() - {keep}, key=weight))


try:
    _malloc_trim = ctypes.CDLL("libc.so.6").malloc_trim
except (OSError, AttributeError):  # not Linux
    _malloc_trim = None


@contextmanager
def _loading(path: str, keep: Optional[str] = None):
    """Wait for a turn to read a file and make room for its rows. Reading leaves tens
    of MB that Python and DuckDB have finished with; hand it back afterwards, or a few
    large files in a row would fill a small server."""
    with _load_lock:
        with _lock:
            _evict_locked(keep, room=min(2 * os.path.getsize(path), MAX_OPEN_BYTES // 2))
        try:
            yield
        finally:
            if _malloc_trim:
                _malloc_trim(0)


_rate_lock = threading.Lock()
_rate: dict[tuple[str, str], tuple[int, int]] = {}   # (kind, user) -> (minute, count)
# People blocked since this process started. Supabase refuses them a new token at
# once, but one they already hold stays valid for up to an hour; this closes that gap.
_blocked_now: set[str] = set()
_removed_now: set[str] = set()  # the same gap, for accounts the owner removed


def _check_rate(kind: str, user: str, limit: int) -> None:
    minute = int(time.time() // 60)
    with _rate_lock:
        if len(_rate) > 5_000:
            for k in [k for k, (m, _) in _rate.items() if m != minute]:
                del _rate[k]
        then, count = _rate.get((kind, user), (minute, 0))
        count = count + 1 if then == minute else 1
        _rate[(kind, user)] = (minute, count)
    if count > limit:
        raise HTTPException(status_code=429, headers={"Retry-After": "60"},
                            detail="That's a lot in one minute. Wait a minute, then try again.")


def require_user(authorization: Optional[str] = Header(None)) -> str:
    """FastAPI dependency: verify the Supabase bearer token and return the user id.

    401 if the header is missing/malformed or the token can't be verified.
    """
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Please sign in first.")
    token = authorization.split(" ", 1)[1].strip()
    try:
        user = auth.user_id_from_token(token)
    except auth.AuthError:
        raise HTTPException(status_code=401, detail="You've been signed out. Please sign in again.")
    if user in _removed_now:
        raise HTTPException(status_code=401, detail="You've been signed out. Please sign in again.")
    if user in _blocked_now:
        raise HTTPException(status_code=403, detail="This account is blocked. Email rowmirasupport@gmail.com.")
    _check_rate("call", user, CALLS_PER_MINUTE)
    return user


def require_loader(user: str = Depends(require_user)) -> str:
    """For the endpoints that load a file or fetch a link, the heavy ones."""
    _check_rate("load", user, LOADS_PER_MINUTE)
    return user


def require_email(authorization: Optional[str] = Header(None)) -> str:
    """The signed-in person's own address, from the verified token. Guests have none."""
    require_user(authorization)
    claims = auth.verify_token(authorization.split(" ", 1)[1].strip())
    email = (claims.get("email") or "").strip()
    if not email or claims.get("is_anonymous"):
        raise HTTPException(status_code=403, detail="Sign in first, so Rowmira knows where to send the email.")
    return email


def _is_expired(ds: Dataset) -> bool:
    return time.time() - ds.last_access > DATASET_TTL_SECONDS


def _reload_dataset(meta: dict) -> Dataset:
    """Read a persisted dataset's rows into memory again.

    Only URL-backed (re-fetchable) and sample datasets can be reloaded after a
    restart/eviction; upload/paste data is not persisted, so we say so plainly.
    """
    assert con is not None
    dataset_id, source = meta["id"], meta["source"]
    table = f"ds_{dataset_id}"
    linked = source == "url" and meta.get("source_url")
    if not linked and not (source == "sample" and os.path.exists(SAMPLE_FILE_PATH)):
        raise HTTPException(
            status_code=404,
            detail="The rows of this file are gone, because Rowmira doesn't keep uploaded rows. "
                   "Please upload it again.",
        )
    path = _fetch_csv_url(meta["source_url"]) if linked else None
    try:
        with _loading(path or SAMPLE_FILE_PATH):
            with _lock:  # another request may have read it while this one waited
                ds = _registry.get(dataset_id)
                if ds is not None:
                    ds.last_access = time.time()
                    return ds
                before = _open_bytes()
            if path:
                columns, row_count = _build_table(table, path, None)
            else:
                columns, row_count = _build_table(table, SAMPLE_FILE_PATH, SAMPLE_ROW_CAP)
            ds = Dataset(id=dataset_id, table=table, columns=columns, row_count=row_count,
                         source=source, name=meta["name"], user_id=meta["user_id"],
                         source_url=meta.get("source_url"),
                         created_at=meta.get("created_at") or time.time())
            with _lock:
                ds.size = max(0, _open_bytes() - before)
                _registry[dataset_id] = ds
                _evict_locked(dataset_id)
    finally:
        if path:
            try:
                os.unlink(path)
            except OSError:
                pass
    db.save_dataset(dataset_id, ds.user_id, ds.name, ds.source, ds.source_url,
                    ds.columns, ds.row_count, ds.created_at)
    return ds


def _get_dataset(dataset_id: str, user_id: str) -> Dataset:
    """Fetch a dataset the caller owns, reloading from the store if needed.

    404 if unknown, 403 if it belongs to another user.
    """
    assert con is not None
    with _lock:
        ds = _registry.get(dataset_id)
        if ds is not None and not _is_expired(ds):
            if ds.user_id != user_id:
                raise HTTPException(status_code=403, detail="This file belongs to another account.")
            ds.last_access = time.time()
            return ds
        if ds is not None:  # expired -> drop the stale in-memory table, then reload
            _drop_locked(dataset_id)

    meta = db.get_dataset(dataset_id)
    if meta is None:
        raise HTTPException(status_code=404, detail="That file isn't here anymore. Open it again.")
    if meta["user_id"] != user_id:
        raise HTTPException(status_code=403, detail="This file belongs to another account.")
    return _reload_dataset(meta)


def _read_as_text(cur, table: str, path: str) -> list[str]:
    """Columns the reader would spoil, so they are loaded as text first: whole numbers
    with a leading zero, such as phone numbers and codes (the zero would go), and dates
    with a two-digit year (01/11/26 would become 26 November 2001). Best effort: a
    failed check changes nothing."""
    checks = []
    for r in cur.execute(f"PRAGMA table_info({_qi(table)})").fetchall():
        col, kind = _qi(r[1]), r[2].upper()
        if "INT" in kind:
            checks.append((r[1], f"COALESCE(BOOL_OR(REGEXP_MATCHES({col}, '^\\s*0[0-9]')), false)"))
        elif kind == "DATE":
            checks.append((r[1], f"COALESCE(BOOL_OR(REGEXP_MATCHES({col}, '{tidy.SHORT_YEAR}')), false)"))
    if not checks:
        return []
    try:
        found = cur.execute(
            f"SELECT {', '.join(c for _, c in checks)} FROM read_csv_auto(?, header=true, ignore_errors=true, "
            f"null_padding=true, all_varchar=true)", [path]).fetchone()
    except duckdb.Error:
        return []
    return [name for (name, _), yes in zip(checks, found) if yes]


def _build_table(table: str, path: str, row_cap: Optional[int],
                        notes: Optional[list[str]] = None) -> tuple[list[dict], int]:
    """Load the file at ``path``, first putting right what trips up the reader (see
    tidy.py). What was left out is added to ``notes``. Assumes ``_load_lock`` is held."""
    if row_cap:  # our own sample file
        return _load_table(table, path, row_cap)
    try:
        ready, said = tidy.tidy_file(path)
    except Exception:  # noqa: BLE001 - never worse than reading the file as it is
        ready, said = path, []
    try:
        result = _load_table(table, ready, None)
    finally:
        if ready != path:
            os.unlink(ready)
    if notes is not None:
        notes += said
    return result


def _load_table(table: str, path: str, row_cap: Optional[int]) -> tuple[list[dict], int]:
    """Load the CSV at ``path`` into ``table`` and validate the parsed shape.

    Assumes ``_load_lock`` is held. Returns ``(columns, row_count)`` or raises
    HTTPException(400) with a friendly message, dropping the table on failure.
    """
    cur = _cursor()
    limit = f" LIMIT {int(row_cap)}" if row_cap else ""
    try:
        # Tolerant read: skip bad lines and pad ragged rows rather than
        # crashing, but still surface a clean error if nothing usable comes
        # out. sample_size=-1 scans the whole (<=25MB) file for type detection.
        # OR REPLACE so reloading a persisted dataset into its deterministic table
        # name (ds_<id>) is idempotent even if a stale table lingers.
        cur.execute(
            f"CREATE OR REPLACE TABLE {_qi(table)} AS "
            f"SELECT * FROM read_csv_auto(?, header=true, ignore_errors=true, "
            f"null_padding=true, sample_size=-1){limit}",
            [path],
        )
    except Exception as exc:  # noqa: BLE001 - any parse failure -> friendly 400
        cur.execute(f"DROP TABLE IF EXISTS {_qi(table)}")
        raise HTTPException(
            status_code=400,
            detail="Rowmira couldn't read this file as a table. Check that the first row has column names, "
                   "or save it as a CSV from Excel or Google Sheets, then try again.",
        ) from exc

    codes = _read_as_text(cur, table, path)
    if codes:
        types = ", ".join("'" + c.replace("'", "''") + "': 'VARCHAR'" for c in codes)
        cur.execute(
            f"CREATE OR REPLACE TABLE {_qi(table)} AS "
            f"SELECT * FROM read_csv_auto(?, header=true, ignore_errors=true, "
            f"null_padding=true, sample_size=-1, types={{{types}}}){limit}",
            [path],
        )

    if not row_cap:
        tidy.fix_columns(cur, table)
    info = cur.execute(f"PRAGMA table_info({_qi(table)})").fetchall()
    # PRAGMA table_info -> (cid, name, type, notnull, dflt_value, pk)
    columns = [
        {"name": r[1], "type": _classify(r[2]), "sql_type": r[2]}
        for r in info
    ]
    row_count = cur.execute(f"SELECT COUNT(*) FROM {_qi(table)}").fetchone()[0]

    # Validation that needs the parsed shape.
    problem: Optional[str] = None
    if not columns:
        problem = "Rowmira found no columns in this file."
    elif row_count == 0:
        problem = "This file has column names but no rows under them."
    elif all(c["name"].startswith("column") and c["name"][6:].isdigit() for c in columns):
        problem = "The first row needs column names, like Date, Product and Price."
    if problem:
        cur.execute(f"DROP TABLE IF EXISTS {_qi(table)}")
        raise HTTPException(status_code=400, detail=problem)

    return columns, int(row_count)


def _create_dataset(path: str, name: str, source: str, user_id: str,
                    row_cap: Optional[int] = None,
                    source_url: Optional[str] = None) -> Dataset:
    """Load a CSV file at ``path`` into a fresh isolated table, register it, and
    persist its metadata (owned by ``user_id``) so it survives restarts.

    Raises HTTPException(400) with a friendly message on anything DuckDB can't
    parse (non-CSV, malformed, no header, empty). Caller is responsible for the
    file's lifetime — the data lives in the table afterwards, not on disk.
    """
    assert con is not None
    dataset_id = uuid.uuid4().hex
    table = f"ds_{dataset_id}"  # hex-only -> always a safe identifier

    notes: list[str] = []
    with _loading(path):
        before = _open_bytes()
        columns, row_count = _build_table(table, path, row_cap, notes)
        ds = Dataset(
            id=dataset_id, table=table, columns=columns, row_count=row_count,
            source=source, name=name, user_id=user_id, source_url=source_url,
            notes=notes,
        )
        with _lock:
            ds.size = max(0, _open_bytes() - before)
            _registry[dataset_id] = ds
            _evict_locked(dataset_id)
    db.save_dataset(dataset_id, user_id, name, source, source_url, columns,
                    row_count, ds.created_at)
    return ds


def _cursor() -> duckdb.DuckDBPyConnection:
    """A per-request DuckDB cursor (safe for concurrent queries across threads)."""
    if con is None:
        raise HTTPException(status_code=503, detail="The server is still starting. Try again in a moment.")
    return con.cursor()


def _build_where(ds: Dataset, filters_json: Optional[str]) -> tuple[str, list[Any]]:
    """Translate the JSON ``filters`` param into a parameterised WHERE clause.

    ``filters`` is a JSON array of {col, op, value}. Columns are validated
    against the dataset's schema and operators against an allow-list per column
    type; values are always bound, so the result is not injectable.
    """
    if not filters_json:
        return "", []
    try:
        items = json.loads(filters_json)
        assert isinstance(items, list)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail="Invalid filters parameter.") from exc

    clauses: list[str] = []
    params: list[Any] = []
    for item in items:
        col = item.get("col")
        op = item.get("op")
        value = item.get("value")
        if col is None or value is None or value == "":
            continue
        col_type = ds.type_of(col)
        if col_type is None:
            raise HTTPException(status_code=400, detail=f"Unknown column {col!r}.")
        if op not in _OPS_BY_TYPE[col_type]:
            raise HTTPException(
                status_code=400,
                detail=f"Operator {op!r} is not valid for {col_type} column {col!r}.",
            )
        try:
            if col_type == "number":
                value = float(str(value).replace(",", ""))
                if value != value or abs(value) == float("inf"):
                    raise ValueError
            elif col_type == "date":
                datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"Type a {col_type} to filter {col!r}.") from exc
        ident = _qi(col)
        if op == "contains":
            clauses.append(f"CAST({ident} AS VARCHAR) ILIKE ?")
            params.append(f"%{value}%")
        else:
            sql_op = _SQL_OP[op]
            if col_type == "number":
                clauses.append(f"{ident} {sql_op} CAST(? AS DOUBLE)")
            elif col_type == "date":
                clauses.append(f"{ident} {sql_op} CAST(? AS TIMESTAMP)")
            else:
                clauses.append(f"{ident} {sql_op} ?")
            params.append(value)

    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    return where, params


def _augment_where(where: str, extra: str) -> str:
    """Append a server-built predicate to a WHERE clause from ``_build_where``."""
    return f"{where} AND {extra}" if where.strip() else f" WHERE {extra}"


def _order_clause(ds: Dataset, sort_by: Optional[str], sort_order: str) -> str:
    """Validated ORDER BY. Uses DuckDB's rowid as a stable tiebreaker so
    pagination is deterministic even when sorting a low-cardinality column."""
    if sort_order.lower() not in {"asc", "desc"}:
        raise HTTPException(status_code=400, detail="sort_order must be 'asc' or 'desc'.")
    if sort_by is None or sort_by == "":
        return " ORDER BY rowid"
    if sort_by not in ds.column_names:
        raise HTTPException(status_code=400, detail=f"Unknown sort column {sort_by!r}.")
    return f" ORDER BY {_qi(sort_by)} {sort_order.upper()}, rowid"


# ---------------------------------------------------------------------------
# Endpoints.
# ---------------------------------------------------------------------------

@app.get("/")
def root() -> dict[str, Any]:
    return {"message": "Rowmira API is running", "active_datasets": len(_registry)}


@app.get("/health")
def health() -> dict[str, str]:
    """Check the API and its database. The keep-alive job calls this one because
    the query also counts as activity for Supabase, which pauses idle projects."""
    try:
        db.ping()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail="The database can't be reached.") from exc
    return {"status": "ok"}


# What counts as an empty cell: Excel's own errors, and the usual ways to write "none".
_NO_VALUE = frozenset((
    "", "#N/A", "#N/A N/A", "#NA", "-1.#IND", "-1.#QNAN", "-NaN", "-nan", "1.#IND", "1.#QNAN", "<NA>",
    "N/A", "NA", "NULL", "NaN", "None", "n/a", "nan", "null",
    "#DIV/0!", "#VALUE!", "#REF!", "#NAME?", "#NUM!", "#NULL!"))
_MIDNIGHT = datetime.min.time()


def _excel_cell(v: Any) -> Any:
    """One cell as the CSV should have it: 5.0 is 5, and a date without a time is a date."""
    if v is None or v is True or v is False:
        return v
    if isinstance(v, str):
        return None if v in _NO_VALUE else v
    if isinstance(v, float) and v.is_integer():
        return int(v)
    if isinstance(v, datetime) and v.time() == _MIDNIGHT:
        return v.date()
    return v


def _headings(cells: list, width: int) -> list[str]:
    """A name for every column, no two the same."""
    out, seen = [], set()
    for n in range(width):
        v = cells[n] if n < len(cells) else None
        name = base = "" if v is None else str(v)
        if not name:
            name = base = f"Unnamed: {n}"
        k = 0
        while name in seen:
            k += 1
            name = f"{base}.{k}"
        seen.add(name)
        out.append(name)
    return out


def _xlsx_to_csv(src_path: str, out_path: str) -> None:
    """The first sheet, one row at a time. A sheet read whole took hundreds of MB; this
    holds one row, and the workbook's list of different texts."""
    import openpyxl  # lazy: keeps base memory/startup low for the CSV path

    book = openpyxl.load_workbook(src_path, read_only=True, data_only=True, keep_links=False)
    try:
        sheet = book.worksheets[0]
        sheet.reset_dimensions()  # the size a file claims can be wrong
        rows = (_trimmed([_excel_cell(v) for v in row]) for row in sheet.iter_rows(values_only=True))
        top = list(itertools.islice(rows, tidy.HEAD_ROWS))
        wide = max(map(len, top), default=0)
        first = tidy.header_index([["" if v is None else str(v) for v in r] + [""] * (wide - len(r)) for r in top])
        head, width = (top[first] if top else []), wide
        with tempfile.TemporaryFile("w+", prefix="datapulse_", encoding="utf-8", newline="") as body:
            write, blank = csv.writer(body, lineterminator="\n").writerow, 0
            for row in itertools.chain(top[first + 1:], rows):
                if not row:  # kept only if more rows follow
                    blank += 1
                    continue
                for _ in range(blank):
                    write([None] * max(width, 1))
                blank = 0
                width = max(width, len(row))
                write(row + [None] * (width - len(row)))
            body.seek(0)
            with open(out_path, "w", encoding="utf-8", newline="") as out:
                csv.writer(out, lineterminator="\n").writerow(_headings(head, width))
                if width == wide:
                    shutil.copyfileobj(body, out, 1024 * 1024)
                else:  # a later row was wider than the first ones: bring the rest up to it
                    done = csv.writer(out, lineterminator="\n")
                    for row in csv.reader(body):
                        done.writerow(row + [""] * (width - len(row)))
    finally:
        book.close()


def _trimmed(row: list) -> list:
    while row and row[-1] is None:
        row.pop()
    return row


def _xls_to_csv(src_path: str, out_path: str) -> None:
    """The old format. It holds at most 65,536 rows, so it can be read whole."""
    import pandas as pd  # lazy

    top = pd.read_excel(src_path, sheet_name=0, header=None, nrows=tidy.HEAD_ROWS, dtype=str)
    first = tidy.header_index(top.fillna("").values.tolist())
    # dtype=object keeps text as text: "0987654321" must not become a number.
    df = pd.read_excel(src_path, sheet_name=0, header=first, dtype=object)
    for i in range(df.shape[1]):
        df.isetitem(i, df.iloc[:, i].map(
            lambda v: v.date() if isinstance(v, datetime) and not pd.isna(v) and v.time() == _MIDNIGHT else v))
    df.to_csv(out_path, index=False)


def _excel_to_csv(src_path: str) -> str:
    """Read the first sheet of an Excel file and write it to a temp CSV path.

    By converting to CSV and then feeding it through the same read_csv_auto path as a
    normal upload, Excel files get the same column detection, charts and export.
    """
    try:
        with zipfile.ZipFile(src_path) as z:
            parts = {i.filename: i.file_size for i in z.infolist()}
    except zipfile.BadZipFile:
        parts = {}  # an old .xls, or not Excel at all: the reader below says so
    # The list of different texts is the one part that must be held in memory.
    if sum(parts.values()) > MAX_EXCEL_UNPACKED_BYTES or parts.get("xl/sharedStrings.xml", 0) > MAX_EXCEL_TEXT_BYTES:
        raise HTTPException(status_code=413, detail="This Excel file is too large once opened. "
                            "Save the sheet you need as CSV and upload that.")

    out = tempfile.NamedTemporaryFile(prefix="datapulse_", suffix=".csv", delete=False)
    out.close()
    try:
        (_xlsx_to_csv if parts else _xls_to_csv)(src_path, out.name)
    except Exception as exc:  # noqa: BLE001 - any read failure -> friendly 400
        os.unlink(out.name)
        raise HTTPException(
            status_code=400,
            detail="Rowmira couldn't read this Excel file. It may be damaged, locked with a password, or not "
                   "really an Excel file. Open it in Excel, save it again as .xlsx, then try once more.",
        ) from exc
    return out.name


# ---------------------------------------------------------------------------
# Fetching a CSV from a public URL (e.g. a Google Sheet "Publish to web" link).
# ---------------------------------------------------------------------------

URL_FETCH_TIMEOUT = int(os.getenv("DATAPULSE_URL_FETCH_TIMEOUT", "20"))  # seconds


_NAT64_PREFIX = ipaddress.ip_network("64:ff9b::/96")


def _reject_if_private(host: str) -> None:
    """Resolve ``host`` and refuse private/loopback/link-local/reserved targets.

    This is the core SSRF guard: it stops a user-supplied URL from being used to
    reach the server's own network (e.g. cloud metadata at 169.254.169.254).

    NAT64 and IPv4-mapped IPv6 addresses are unwrapped to the real IPv4 they point
    at before the check, so a public IPv4 host reached over IPv6 (common on
    IPv6-only / NAT64 networks) isn't mis-flagged as "reserved" and blocked.
    """
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror as exc:
        raise HTTPException(status_code=400, detail="That website can't be found. Check the link.") from exc
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if isinstance(ip, ipaddress.IPv6Address):
            if ip.ipv4_mapped:
                ip = ip.ipv4_mapped
            elif ip in _NAT64_PREFIX:
                ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        if (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
                or ip.is_multicast or ip.is_unspecified):
            raise HTTPException(
                status_code=400,
                detail="That link points to a private network, so Rowmira can't open it.",
            )


def _validate_public_url(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise HTTPException(status_code=400, detail="The link must start with http:// or https://.")
    if not parsed.hostname:
        raise HTTPException(status_code=400, detail="That doesn't look like a link. Copy the whole link and try again.")
    _reject_if_private(parsed.hostname)


class _ValidatingRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follow redirects, but re-validate every hop so a redirect can't be used to
    reach a private/internal address after the initial check passed."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _validate_public_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_SHEET_PATH = re.compile(r"^/spreadsheets(?:/u/\d+)?/d/(e/)?([\w-]+)(?:/([^/]*))?")


def _is_google_sheet(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.hostname == "docs.google.com" and bool(_SHEET_PATH.match(parsed.path))


def _sheet_csv_url(url: str) -> str:
    """Turn any Google Sheets link into its CSV address; leave other links alone.

    People paste what the address bar or the Share button gives them (/edit?usp=sharing,
    #gid=...). Google serves the same sheet as CSV at /export when anyone with the link
    can view it. The open tab (gid) is kept; without one Google sends the first tab.
    """
    parsed = urlparse(url)
    m = _SHEET_PATH.match(parsed.path) if parsed.hostname == "docs.google.com" else None
    if not m:
        return url
    published, sheet_id, action = m.groups()
    query = parse_qs(parsed.query)
    if action == "gviz" or "csv" in query.get("output", []) + query.get("format", []):
        return url
    gid = (query.get("gid") or parse_qs(parsed.fragment).get("gid") or [""])[0]
    params = {"output": "csv"} if published else {"format": "csv"}
    if gid.isdigit():
        params["gid"] = gid
        if published:
            params["single"] = "true"
    if query.get("resourcekey"):
        params["resourcekey"] = query["resourcekey"][0]
    base = f"https://docs.google.com/spreadsheets/d/{published or ''}{sheet_id}"
    return f"{base}/{'pub' if published else 'export'}?{urlencode(params)}"


_SHEET_PRIVATE = ("That sheet is private or the link is wrong. In Google Sheets, press Share, set "
                  "General access to \"Anyone with the link\", then paste the link again.")


def _connect_checked(base):  # noqa: ANN001, ANN202
    """Check the address actually connected to, before anything is sent. A name can
    answer with a public address when checked and a private one a moment later."""
    class Checked(base):
        def connect(self) -> None:
            super().connect()
            try:
                _reject_if_private(self.sock.getpeername()[0])
            except BaseException:
                self.close()
                raise
    return Checked


class _CheckedHTTP(urllib.request.HTTPHandler):
    def http_open(self, req):  # noqa: ANN001, ANN201
        return self.do_open(_connect_checked(http.client.HTTPConnection), req)


class _CheckedHTTPS(urllib.request.HTTPSHandler):
    def https_open(self, req):  # noqa: ANN001, ANN201
        return self.do_open(_connect_checked(http.client.HTTPSConnection), req)


def _fetch_csv_url(url: str) -> str:
    """Fetch a public CSV URL server-side into a size-capped temp .csv file.

    Validates the target is public (http/https, not a private address) at every
    redirect hop and rejects obvious non-CSV (HTML) responses. Returns the temp
    path; the caller must delete it.
    """
    url = _sheet_csv_url(url.strip())
    is_sheet = _is_google_sheet(url)
    _validate_public_url(url)
    opener = urllib.request.build_opener(_ValidatingRedirectHandler, _CheckedHTTP, _CheckedHTTPS)
    req = urllib.request.Request(url, headers={"User-Agent": "Rowmira/1.0 (+csv-fetch)"})
    try:
        resp = opener.open(req, timeout=URL_FETCH_TIMEOUT)
    except HTTPException:
        raise  # a redirect hop failed validation
    except urllib.error.HTTPError as exc:
        raise HTTPException(
            status_code=400,
            detail=_SHEET_PRIVATE if is_sheet and exc.code in (401, 403, 404, 410) else
                   f"The link returned an error (HTTP {exc.code}). Check that anyone can open it.",
        ) from exc
    except (urllib.error.URLError, socket.timeout, TimeoutError, ValueError) as exc:
        raise HTTPException(
            status_code=400,
            detail="That link didn't open. Check it and try again.",
        ) from exc

    ctype = (resp.headers.get("Content-Type") or "").lower()
    if "text/html" in ctype:
        resp.close()
        raise HTTPException(
            status_code=400,
            # A private sheet answers with Google's sign-in page.
            detail=_SHEET_PRIVATE if is_sheet else
                   "That link opens a web page, not a CSV file. Paste a Google Sheets link "
                   "or a direct link to a .csv file.",
        )

    tmp = tempfile.NamedTemporaryFile(prefix="datapulse_url_", suffix=".csv", delete=False)
    size = 0
    try:
        while True:
            chunk = resp.read(1024 * 1024)
            if not chunk:
                break
            size += len(chunk)
            if size > MAX_UPLOAD_BYTES:
                raise HTTPException(
                    status_code=413,
                    detail=f"The linked file is too large. The limit is "
                           f"{MAX_UPLOAD_BYTES // (1024 * 1024)} MB.",
                )
            tmp.write(chunk)
        tmp.close()
        if size == 0:
            raise HTTPException(status_code=400, detail="The linked file is empty.")
        return tmp.name
    except BaseException:
        try:
            os.unlink(tmp.name)
        except OSError:
            pass
        raise
    finally:
        resp.close()


def _name_from_url(url: str) -> str:
    """A friendly default dataset name derived from the URL, else a generic label."""
    try:
        base = os.path.basename(urlparse(url).path)
        if base and "." in base:
            return base
    except Exception:  # noqa: BLE001
        pass
    return "Linked CSV"


@app.post("/datasets")
async def upload_dataset(file: UploadFile = File(...),
                         user: str = Depends(require_loader)) -> dict[str, Any]:
    """Receive a CSV or Excel upload, load it into an isolated table, return id + schema."""
    filename = file.filename or "upload.csv"
    lower = filename.lower()
    is_excel = lower.endswith((".xlsx", ".xls"))
    if not (is_excel or lower.endswith((".csv", ".tsv", ".txt"))):
        raise HTTPException(
            status_code=400,
            detail="Please upload a CSV or Excel file (.csv, .xlsx, .xls).",
        )

    # Stream to a temp file, enforcing the size cap as we go (never trust the
    # client's Content-Length). Temp files are deleted right after loading.
    suffix = os.path.splitext(filename)[1] or ".csv"
    tmp = tempfile.NamedTemporaryFile(prefix="datapulse_", suffix=suffix, delete=False)
    cleanup = [tmp.name]
    size = 0
    try:
        while True:
            chunk = await file.read(1024 * 1024)
            if not chunk:
                break
            size += len(chunk)
            if size > MAX_UPLOAD_BYTES:
                raise HTTPException(
                    status_code=413,
                    detail=f"File is too large. The limit is "
                           f"{MAX_UPLOAD_BYTES // (1024 * 1024)} MB.",
                )
            tmp.write(chunk)
        tmp.close()

        if size == 0:
            raise HTTPException(status_code=400, detail="The uploaded file is empty.")

        def load() -> Dataset:
            path = tmp.name
            if is_excel:
                with _excel_lock:
                    path = _excel_to_csv(tmp.name)
                cleanup.append(path)
            return _create_dataset(path, name=filename, source="upload", user_id=user)

        # On a worker thread: reading takes seconds, and the server must answer others.
        return (await run_in_threadpool(load)).public()
    finally:
        for path in cleanup:
            try:
                os.unlink(path)
            except OSError:
                pass


class PasteRequest(BaseModel):
    text: str
    name: Optional[str] = None


@app.post("/datasets/text")
def upload_text(req: PasteRequest, user: str = Depends(require_loader)) -> dict[str, Any]:
    """Load pasted CSV / tab-separated text, exactly like an uploaded file.

    DuckDB's CSV reader auto-detects the delimiter, so spreadsheet copy-paste
    (tab-separated) and comma-separated text both work. Same size limit and
    validation as the file upload path.
    """
    if not req.text.strip():
        raise HTTPException(status_code=400, detail="Paste some rows first.")
    data = req.text.encode("utf-8")
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"Pasted text is too large. The limit is "
                   f"{MAX_UPLOAD_BYTES // (1024 * 1024)} MB.",
        )
    tmp = tempfile.NamedTemporaryFile(prefix="datapulse_", suffix=".csv", delete=False)
    try:
        tmp.write(data)
        tmp.close()
        ds = _create_dataset(tmp.name, name=(req.name or "Pasted data"), source="paste", user_id=user)
        return ds.public()
    finally:
        try:
            os.unlink(tmp.name)
        except OSError:
            pass


class UrlRequest(BaseModel):
    url: str
    name: Optional[str] = None


@app.post("/datasets/url")
def create_url_dataset(req: UrlRequest, user: str = Depends(require_loader)) -> dict[str, Any]:
    """Load a public CSV URL (e.g. a Google Sheet published to the web as CSV).

    The URL is fetched server-side through the same parsing/schema-detection path
    as an upload, and stored on the dataset so it can be re-fetched via /refresh.
    """
    if not req.url or not req.url.strip():
        raise HTTPException(status_code=400, detail="Paste a link first.")
    url = req.url.strip()
    path = _fetch_csv_url(url)
    try:
        ds = _create_dataset(path, name=(req.name or _name_from_url(url)),
                             source="url", user_id=user, source_url=url)
        # The data was just fetched, so seed last_refreshed_at from creation time;
        # auto-refresh starts off until the user opts in.
        db.set_last_refreshed(ds.id, ds.created_at)
        return {**ds.public(), "auto_refresh": "off", "last_refreshed_at": ds.created_at}
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def _refresh_from_source(meta: dict) -> dict[str, Any]:
    """Re-fetch a URL-backed dataset from ``meta['source_url']`` and update it.

    Shared by the user-facing refresh endpoint and the scheduled batch endpoint.
    The new data is parsed into a temp table first; if the dataset is currently
    loaded in memory its live table is swapped only after the fetch+parse succeed,
    so a failed refresh leaves the existing data intact. If it isn't loaded (the
    common case for the scheduler), only the persisted schema/row_count are
    updated — the data is re-fetched on next access anyway — and no orphan table
    is left behind. Persists the new metadata and stamps ``last_refreshed_at``.

    Returns the refreshed public dataset shape. Raises HTTPException on failure.
    """
    assert con is not None
    dataset_id = meta["id"]
    source_url = meta["source_url"]
    path = _fetch_csv_url(source_url)
    tmp_table = f"ds_{uuid.uuid4().hex}"
    try:
        with _loading(path, keep=dataset_id):
            before = _open_bytes()
            columns, row_count = _build_table(tmp_table, path, None)
            with _lock:
                live = _registry.get(dataset_id)
                if live is not None:
                    live.size = max(0, _open_bytes() - before)
                    _drop_rows(live.table)
                    con.execute(f"ALTER TABLE {_qi(tmp_table)} RENAME TO {_qi(live.table)}")
                    live.columns = columns
                    live.row_count = row_count
                    live.last_access = time.time()
                    _evict_locked(dataset_id)
                else:
                    con.execute(f"DROP TABLE IF EXISTS {_qi(tmp_table)}")
        now = time.time()
        db.save_dataset(dataset_id, meta["user_id"], meta["name"], "url", source_url,
                        columns, row_count, meta.get("created_at"))
        db.set_last_refreshed(dataset_id, now)
        return {
            "dataset_id": dataset_id, "name": meta["name"], "source": "url",
            "source_url": source_url, "row_count": row_count, "columns": columns,
            "auto_refresh": meta.get("auto_refresh", "off"), "last_refreshed_at": now,
        }
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


@app.post("/datasets/{dataset_id}/refresh")
def refresh_dataset(dataset_id: str, user: str = Depends(require_loader)) -> dict[str, Any]:
    """Re-fetch a URL-backed dataset's source and replace its data in place.

    Keeps the same dataset id (so the open view/filters stay valid).
    """
    meta = db.get_dataset(dataset_id)
    if meta is None:
        raise HTTPException(status_code=404, detail="That file isn't here anymore. Open it again.")
    if meta["user_id"] != user:
        raise HTTPException(status_code=403, detail="This file belongs to another account.")
    if meta["source"] != "url" or not meta["source_url"]:
        raise HTTPException(
            status_code=400,
            detail="This file has no link to refresh from. Refresh works only for a linked sheet.",
        )
    return _refresh_from_source(meta)


class AutoRefreshRequest(BaseModel):
    mode: str  # 'off' | 'hourly' | 'daily'


@app.post("/datasets/{dataset_id}/auto-refresh")
def set_auto_refresh(dataset_id: str, req: AutoRefreshRequest,
                     user: str = Depends(require_user)) -> dict[str, Any]:
    """Set the auto-refresh cadence for the caller's OWN url-backed dataset.

    Ownership comes from the verified token; a user can only change their own
    datasets. Only url-backed datasets have a source to re-fetch, so anything
    else is rejected.
    """
    if req.mode not in AUTO_REFRESH_MODES:
        raise HTTPException(
            status_code=400,
            detail=f"mode must be one of: {', '.join(AUTO_REFRESH_MODES)}.",
        )
    meta = db.get_dataset(dataset_id)
    if meta is None:
        raise HTTPException(status_code=404, detail="That file isn't here anymore. Open it again.")
    if meta["user_id"] != user:
        raise HTTPException(status_code=403, detail="This file belongs to another account.")
    if meta["source"] != "url" or not meta["source_url"]:
        raise HTTPException(
            status_code=400,
            detail="Auto-refresh works only for a linked sheet.",
        )
    db.set_auto_refresh(dataset_id, req.mode)
    return {
        "dataset_id": dataset_id,
        "auto_refresh": req.mode,
        "last_refreshed_at": meta.get("last_refreshed_at"),
    }


def _require_scheduler(secret: Optional[str]) -> None:
    if not REFRESH_SECRET or not secret or not hmac.compare_digest(secret, REFRESH_SECRET):
        raise HTTPException(status_code=403, detail="Forbidden.")


@app.post("/internal/refresh-due")
def internal_refresh_due(
    x_refresh_secret: Optional[str] = Header(None),
) -> dict[str, Any]:
    """Scheduler-only: refresh every url-backed dataset whose auto-refresh is due.

    Protected by the shared ``REFRESH_SECRET`` (sent in the ``X-Refresh-Secret``
    header), NOT by user auth — it acts across all users' datasets. Due means the
    dataset's ``last_refreshed_at`` is older than its cadence (hourly = 1h,
    daily = 24h). Resilient by design: each dataset is refreshed in isolation and
    an individual failure is recorded and skipped, never aborting the whole run.
    """
    _require_scheduler(x_refresh_secret)

    now = time.time()
    candidates = db.list_due_datasets()
    refreshed: list[str] = []
    skipped: list[dict[str, Any]] = []
    due = 0
    for meta in candidates:
        interval = _AUTO_REFRESH_INTERVAL.get(meta.get("auto_refresh"))
        if interval is None:
            continue
        last = meta.get("last_refreshed_at") or 0
        if now - last < interval:
            continue  # not due yet
        due += 1
        try:
            _refresh_from_source(meta)
            refreshed.append(meta["id"])
        except Exception as exc:  # noqa: BLE001 - isolate per-dataset failures
            detail = getattr(exc, "detail", None) or str(exc)
            skipped.append({"dataset_id": meta["id"], "error": str(detail)[:200]})
    return {
        "ran_at": now,
        "candidates": len(candidates),
        "due": due,
        "refreshed": refreshed,
        "skipped": skipped,
    }


@app.post("/datasets/sample")
def create_sample_dataset(user: str = Depends(require_loader)) -> dict[str, Any]:
    """Load the bundled demo dataset so first-time visitors see it work instantly."""
    if not os.path.exists(SAMPLE_FILE_PATH):
        raise HTTPException(
            status_code=404,
            detail=f"Sample data is unavailable on this server "
                   f"({SAMPLE_FILE_PATH!r} not found).",
        )
    ds = _create_dataset(
        SAMPLE_FILE_PATH, name="Sample data", source="sample", user_id=user,
        row_cap=SAMPLE_ROW_CAP,
    )
    return ds.public()


@app.get("/datasets")
def list_datasets(user: str = Depends(require_user)) -> dict[str, Any]:
    """List the signed-in user's datasets (from the persistent store)."""
    items = [
        {
            "dataset_id": d["id"], "name": d["name"], "source": d["source"],
            "source_url": d["source_url"], "row_count": d["row_count"],
            "columns": d["schema"], "created_at": d["created_at"],
            "auto_refresh": d["auto_refresh"], "last_refreshed_at": d["last_refreshed_at"],
        }
        for d in db.list_datasets(user)
    ]
    return {"datasets": items}


@app.delete("/datasets/{dataset_id}")
def forget_file(dataset_id: str, user: str = Depends(require_user)) -> dict[str, bool]:
    """Take a file off the caller's list, with its rows, share link and Monday email.
    Someone else's file looks the same as one that never was."""
    if not db.remove_file(dataset_id, user):
        raise HTTPException(status_code=404, detail="That file is already gone.")
    with _lock:
        if dataset_id in _registry:
            _drop_locked(dataset_id)
    return {"removed": True}


class PictureRequest(BaseModel):
    picture: str


MAX_PICTURE_CHARS = 60_000
_PHOTO = re.compile(r"data:image/(jpeg|webp);base64,([A-Za-z0-9+/]+={0,2})")


def _checked_picture(value: str) -> str:
    """A character's name, or a small JPEG or WebP. Nothing else is stored: an SVG,
    for one, can carry a script."""
    if re.fullmatch(r"[a-z]{2,20}", value):
        return value
    photo = _PHOTO.fullmatch(value) if len(value) <= MAX_PICTURE_CHARS else None
    if photo:
        try:
            raw = base64.b64decode(photo[2], validate=True)
        except ValueError:
            raw = b""
        if raw.startswith(b"\xff\xd8\xff") if photo[1] == "jpeg" else (raw[:4] == b"RIFF" and raw[8:12] == b"WEBP"):
            return value
    raise HTTPException(status_code=400, detail="That picture can't be used. Try another one.")


@app.get("/account/picture")
def get_picture(user: str = Depends(require_user)) -> dict[str, Any]:
    return {"picture": db.get_picture(user)}


@app.put("/account/picture")
def set_picture(req: PictureRequest, user: str = Depends(require_user)) -> dict[str, Any]:
    picture = _checked_picture(req.picture)
    db.save_picture(user, picture)
    return {"picture": picture}


@app.delete("/account/picture")
def remove_picture(user: str = Depends(require_user)) -> dict[str, Any]:
    db.delete_picture(user)
    return {"picture": None}


def _forget(user: str) -> None:
    """Drop everything one account owns: its open files, then its saved records."""
    with _lock:
        for did in [k for k, d in _registry.items() if d.user_id == user]:
            _drop_rows(_registry[did].table)
            del _registry[did]
    db.delete_user_data(user)


@app.delete("/account")
def delete_account(user: str = Depends(require_user)) -> dict[str, Any]:
    """Permanently delete the signed-in user's data and auth account (GDPR).

    Removes their live in-memory datasets, every persisted dataset/report row they
    own, and finally the Supabase auth user. ``require_user`` guarantees a caller
    can only ever delete their OWN account — the user id comes from the verified
    token, never from the request body.
    """
    assert con is not None
    # 1) Their files and saved records.
    _forget(user)
    # 2) Remove the auth account itself (best-effort; needs the service-role key).
    account_removed = auth.delete_auth_user(user)
    return {"deleted": True, "account_removed": account_removed}


@app.get("/datasets/{dataset_id}/summary")
def dataset_summary(dataset_id: str, user: str = Depends(require_user)) -> dict[str, Any]:
    """Row/column counts plus per-column basic stats (adapts to column types)."""
    ds = _get_dataset(dataset_id, user)
    cur = _cursor()

    # One scan computes every column's stats. Build the SELECT list and remember
    # which result slot maps to which (column, stat).
    select_parts: list[str] = ["COUNT(*)"]
    plan: list[tuple[str, str]] = []  # (column_name, stat_key) aligned to slots after COUNT(*)
    for c in ds.columns:
        ident = _qi(c["name"])
        if c["type"] == "number":
            select_parts += [f"MIN({ident})", f"MAX({ident})", f"AVG({ident})"]
            plan += [(c["name"], "min"), (c["name"], "max"), (c["name"], "avg")]
        elif c["type"] == "date":
            select_parts += [f"MIN({ident})", f"MAX({ident})"]
            plan += [(c["name"], "min"), (c["name"], "max")]
        else:
            select_parts += [f"COUNT(DISTINCT {ident})"]
            plan += [(c["name"], "distinct")]

    row = cur.execute(
        f"SELECT {', '.join(select_parts)} FROM {_qi(_one_spelling(ds.table, ds.columns))}"
    ).fetchone()

    total_rows = int(row[0])
    stats: dict[str, dict[str, Any]] = {c["name"]: {"type": c["type"]} for c in ds.columns}
    for slot, (col, key) in enumerate(plan, start=1):
        val = row[slot]
        if key == "avg" and val is not None:
            val = round(float(val), 4)
        stats[col][key] = _jsonable(val)

    numbers = [c["name"] for c in ds.columns if c["type"] == "number"]
    whole = {c["name"] for c in ds.columns if "INT" in c["sql_type"].upper()}
    ids = insights_mod._identifier_columns(cur, ds.table, numbers, whole, "", [], total_rows) if total_rows >= 10 else set()

    return {
        "total_rows": total_rows,
        "total_columns": len(ds.columns),
        # An order number is a number nobody wants added up, so the page leaves it out of totals.
        "columns": [{"name": c["name"], **stats[c["name"]], **({"identifier": True} if c["name"] in ids else {})}
                    for c in ds.columns],
    }


@app.get("/datasets/{dataset_id}/query")
def dataset_query(
    dataset_id: str,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=1000),
    sort_by: Optional[str] = None,
    sort_order: str = Query("asc"),
    filters: Optional[str] = None,
    user: str = Depends(require_user),
) -> dict[str, Any]:
    """Paginated, sortable, filterable rows over the uploaded dataset."""
    ds = _get_dataset(dataset_id, user)
    cur = _cursor()

    where, params = _build_where(ds, filters)
    order = _order_clause(ds, sort_by, sort_order)

    total_count = cur.execute(
        f"SELECT COUNT(*) FROM {_qi(ds.table)}{where}", params
    ).fetchone()[0]

    offset = (page - 1) * page_size
    # Expose DuckDB's stable rowid as __rowid so Evidence Mode can highlight the
    # exact rows an insight is built on (it never renders as a normal column).
    cur.execute(
        f"SELECT *, rowid AS __rowid FROM {_qi(ds.table)}{where}{order} LIMIT ? OFFSET ?",
        [*params, page_size, offset],
    )
    cols = [d[0] for d in cur.description]
    rows = [{k: _jsonable(v) for k, v in zip(cols, r)} for r in cur.fetchall()]

    return {
        "data": rows,
        "columns": ds.columns,
        "total_count": int(total_count),
        "current_page": page,
        "page_size": page_size,
    }


def _stream_csv(sql: str, params: list[Any]) -> Iterator[str]:
    """Yield CSV text for ``sql`` in batches (own cursor, never fully buffered)."""
    cur = con.cursor()
    cur.execute(sql, params)
    header = io.StringIO()
    csv.writer(header).writerow([d[0] for d in cur.description])
    yield header.getvalue()
    while True:
        batch = cur.fetchmany(EXPORT_BATCH)
        if not batch:
            break
        chunk = io.StringIO()
        csv.writer(chunk).writerows(batch)
        yield chunk.getvalue()


@app.get("/datasets/{dataset_id}/export")
def dataset_export(
    dataset_id: str,
    sort_by: Optional[str] = None,
    sort_order: str = Query("asc"),
    filters: Optional[str] = None,
    user: str = Depends(require_user),
) -> StreamingResponse:
    """Stream the current filtered + sorted view as CSV."""
    ds = _get_dataset(dataset_id, user)
    where, params = _build_where(ds, filters)
    order = _order_clause(ds, sort_by, sort_order)
    sql = f"SELECT * FROM {_qi(ds.table)}{where}{order}"
    return StreamingResponse(
        _stream_csv(sql, params),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="rowmira_export.csv"'},
    )


# ---------------------------------------------------------------------------
# Fix it — problems in the file, and a clean copy with the owner's fixes. The
# loaded data and the original are never changed (see cleaning.py).
# ---------------------------------------------------------------------------

@app.get("/datasets/{dataset_id}/problems")
def dataset_problems(dataset_id: str, user: str = Depends(require_user)) -> dict[str, Any]:
    ds = _get_dataset(dataset_id, user)
    return {"rows": ds.row_count, "problems": cleaning.find_problems(_cursor(), ds.table, ds.columns, ds.row_count)}


class NameFix(BaseModel):
    column: str
    values: list[str] = Field(max_length=cleaning.MAX_SPELLINGS)
    to: str = Field(max_length=500)


class ValueFix(BaseModel):
    row: int
    column: str
    old: Any = None  # what the owner saw, so a changed sheet can't be edited blindly
    value: str = Field(max_length=500)


class CleanRequest(BaseModel):
    remove_repeats: bool = False
    names: list[NameFix] = Field(default=[], max_length=100)
    edits: list[ValueFix] = Field(default=[], max_length=500)


@app.post("/datasets/{dataset_id}/clean")
def clean_copy(dataset_id: str, req: CleanRequest, user: str = Depends(require_user)) -> StreamingResponse:
    """Stream a copy of the file with the chosen fixes applied."""
    ds = _get_dataset(dataset_id, user)
    try:
        sql, params = cleaning.clean_sql(
            _cursor(), ds.table, ds.columns, req.remove_repeats,
            [n.model_dump() for n in req.names], [e.model_dump() for e in req.edits])
    except cleaning.SheetChanged as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except cleaning.BadFix as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return StreamingResponse(_stream_csv(sql, params), media_type="text/csv")


# ---------------------------------------------------------------------------
# Ask in plain words. Rules, not an AI service (see ask.py).
# ---------------------------------------------------------------------------

class AskRequest(BaseModel):
    question: str = Field(max_length=300)


@app.post("/datasets/{dataset_id}/ask")
def ask_question(dataset_id: str, req: AskRequest, user: str = Depends(require_user)) -> dict[str, Any]:
    ds = _get_dataset(dataset_id, user)
    return ask_mod.answer(_cursor(), ds.table, ds.columns, ds.row_count, req.question)


@app.get("/datasets/{dataset_id}/questions")
def good_questions(dataset_id: str, user: str = Depends(require_user)) -> dict[str, Any]:
    """Questions worth asking of this file, each with its answer."""
    ds = _get_dataset(dataset_id, user)
    return {"questions": ask_mod.ideas(_cursor(), ds.table, ds.columns, ds.row_count)}


def _has_times(cur, ds: Dataset, column: str) -> bool:  # noqa: ANN001
    """Whether a date column records the time of day, not only the day."""
    col = _qi(column)
    return bool(cur.execute(
        f"SELECT BOOL_OR(CAST({col} AS TIMESTAMP) <> DATE_TRUNC('day', CAST({col} AS TIMESTAMP))) "
        f"FROM {_qi(ds.table)}").fetchone()[0])


def _pick_interval(span_seconds: float, requested: Optional[str], has_times: bool = True) -> str:
    """Choose a time-series interval that stays under MAX_CHART_BUCKETS. Dates with
    no time of day are never charted by the hour."""
    def fits(iv: str) -> bool:
        return span_seconds / INTERVAL_SECONDS[iv] <= MAX_CHART_BUCKETS
    if requested and requested in INTERVAL_SECONDS and fits(requested):
        return requested
    return next((iv for iv in INTERVAL_ORDER[0 if has_times else 1:] if fits(iv)), "year")


@app.get("/datasets/{dataset_id}/chart")
def dataset_chart(
    dataset_id: str,
    chart_type: str = Query(..., description="category_counts | time_series | numeric_histogram"),
    column: str = Query(..., description="Column to chart"),
    y_column: Optional[str] = None,
    agg: str = Query("count", description="count | avg | sum (time_series)"),
    interval: Optional[str] = None,
    split_by: Optional[str] = Query(None, description="Category column: one time-series line per value."),
    filters: Optional[str] = None,
    user: str = Depends(require_user),
) -> dict[str, Any]:
    """Aggregated data shaped for charting; adapts to the chosen column's type."""
    ds = _get_dataset(dataset_id, user)
    cur = _cursor()
    if column not in ds.column_names:
        raise HTTPException(status_code=400, detail=f"Unknown column {column!r}.")
    where, params = _build_where(ds, filters)
    col = _qi(column)
    # A filter comes from the Data page, so it names a value as the file spells it.
    tbl = _qi(ds.table if where else _one_spelling(ds.table, ds.columns))

    if chart_type == "category_counts":
        sql = (
            f"SELECT CAST({col} AS VARCHAR) AS label, COUNT(*) AS count "
            f"FROM {tbl}{where} GROUP BY 1 ORDER BY 2 DESC LIMIT {CATEGORY_TOP_N}"
        )
        data = [{"label": lbl, "count": int(cnt)} for lbl, cnt in cur.execute(sql, params).fetchall()]
        return {"chart_type": chart_type, "column": column, "data": data}

    if chart_type == "time_series":
        if ds.type_of(column) != "date":
            raise HTTPException(status_code=400, detail=f"{column!r} is not a date column.")
        if agg not in {"count", "avg", "sum"}:
            raise HTTPException(status_code=400, detail="agg must be count, avg or sum.")
        if agg in {"avg", "sum"}:
            if not y_column or y_column not in ds.column_names:
                raise HTTPException(status_code=400, detail="A numeric y_column is required for avg/sum.")
            if ds.type_of(y_column) != "number":
                raise HTTPException(status_code=400, detail=f"{y_column!r} is not a numeric column.")

        min_ts, max_ts = cur.execute(
            f"SELECT MIN({col}), MAX({col}) FROM {tbl}{where}", params
        ).fetchone()
        if min_ts is None or max_ts is None:
            return {"chart_type": chart_type, "column": column, "interval": interval, "data": []}
        span = max((max_ts - min_ts).total_seconds(), 1.0)
        chosen = _pick_interval(span, interval, _has_times(cur, ds, column))

        agg_expr = "COUNT(*)" if agg == "count" else f"{agg.upper()}({_qi(y_column)})"

        # Optional "split by": draw one line per value of a category column. We
        # cap the number of lines to the top-N categories (by row count) so the
        # chart stays fast and readable regardless of cardinality.
        if split_by:
            if split_by not in ds.column_names:
                raise HTTPException(status_code=400, detail=f"Unknown split_by column {split_by!r}.")
            if split_by == column:
                raise HTTPException(status_code=400, detail="split_by must differ from the date column.")
            scol = _qi(split_by)
            key_expr = f"COALESCE(CAST({scol} AS VARCHAR), '(blank)')"
            top = cur.execute(
                f"SELECT {key_expr} AS k, COUNT(*) c FROM {tbl}{where} "
                f"GROUP BY 1 ORDER BY 2 DESC LIMIT {SPLIT_SERIES_TOP_N}", params
            ).fetchall()
            keys = [k for k, _ in top]
            if not keys:
                return {"chart_type": chart_type, "column": column, "interval": chosen,
                        "agg": agg, "y_column": y_column, "split_by": split_by,
                        "labels": [], "series": []}
            placeholders = ", ".join("?" for _ in keys)
            sql = (
                f"SELECT date_trunc('{chosen}', {col}) AS bucket, {key_expr} AS k, {agg_expr} AS value "
                f"FROM {tbl}{_augment_where(where, f'{key_expr} IN ({placeholders})')} "
                f"GROUP BY 1, 2 ORDER BY 1"
            )
            rows = cur.execute(sql, [*params, *keys]).fetchall()
            buckets: list[Any] = []
            seen: set = set()
            grid: dict[Any, dict[Any, float]] = {k: {} for k in keys}
            for bucket, k, v in rows:
                if bucket not in seen:
                    seen.add(bucket)
                    buckets.append(bucket)
                grid.setdefault(k, {})[bucket] = round(float(v), 4) if v is not None else None
            labels = [_jsonable(b) for b in buckets]
            series = [
                {"key": k, "values": [grid.get(k, {}).get(b) for b in buckets]}
                for k in keys
            ]
            return {"chart_type": chart_type, "column": column, "interval": chosen,
                    "agg": agg, "y_column": y_column, "split_by": split_by,
                    "labels": labels, "series": series}

        sql = (
            f"SELECT date_trunc('{chosen}', {col}) AS bucket, {agg_expr} AS value "
            f"FROM {tbl}{where} GROUP BY 1 ORDER BY 1"
        )
        data = [
            {"time": _jsonable(bucket), "value": round(float(v), 4) if v is not None else None}
            for bucket, v in cur.execute(sql, params).fetchall()
        ]
        return {"chart_type": chart_type, "column": column, "interval": chosen,
                "agg": agg, "y_column": y_column, "data": data}

    if chart_type == "numeric_histogram":
        if ds.type_of(column) != "number":
            raise HTTPException(status_code=400, detail=f"{column!r} is not a numeric column.")
        lo, hi, n = cur.execute(
            f"SELECT MIN({col}), MAX({col}), COUNT({col}) FROM {tbl}{where}", params
        ).fetchone()
        if n == 0 or lo is None:
            return {"chart_type": chart_type, "column": column, "data": []}
        lo, hi = float(lo), float(hi)
        # Also when they are too close, or too far apart, to tell bins apart.
        if not 0 < (hi - lo) / HISTOGRAM_BINS < float("inf") or lo + (hi - lo) / HISTOGRAM_BINS == lo:
            return {"chart_type": chart_type, "column": column,
                    "data": [{"label": _fmt_num(lo), "bin_start": lo, "bin_end": lo, "count": int(n)}]}
        bins = HISTOGRAM_BINS
        width = (hi - lo) / bins
        # Bucket each value; clamp the max into the last bin. lo/hi/width are
        # server-computed floats, safe to inline.
        sql = (
            f"SELECT LEAST({bins - 1}, CAST(FLOOR((CAST({col} AS DOUBLE) - {lo}) / {width}) AS INTEGER)) AS b, "
            f"COUNT(*) AS count FROM {tbl}{_augment_where(where, f'{col} IS NOT NULL')} "
            f"GROUP BY 1 ORDER BY 1"
        )
        counts = {int(b): int(c) for b, c in cur.execute(sql, params).fetchall()}
        data = []
        for b in range(bins):
            start = lo + b * width
            end = start + width
            data.append({
                "label": f"{_fmt_num(start)}–{_fmt_num(end)}",
                "bin_start": round(start, 6),
                "bin_end": round(end, 6),
                "count": counts.get(b, 0),
            })
        return {"chart_type": chart_type, "column": column, "data": data}

    raise HTTPException(
        status_code=400,
        detail=f"Invalid chart_type {chart_type!r}. Allowed: "
               f"category_counts, time_series, numeric_histogram.",
    )


def _compare_metric_expr(ds: Dataset, agg: str, metric_column: Optional[str]) -> str:
    """Validated aggregate expression used by Compare Mode."""
    if agg == "count":
        return "COUNT(*)"
    if agg not in {"sum", "avg"}:
        raise HTTPException(status_code=400, detail="agg must be count, sum or avg.")
    if not metric_column or metric_column not in ds.column_names:
        raise HTTPException(status_code=400, detail="A numeric metric_column is required for sum/avg.")
    if ds.type_of(metric_column) != "number":
        raise HTTPException(status_code=400, detail=f"{metric_column!r} is not a numeric column.")
    return f"{agg.upper()}({_qi(metric_column)})"


def _metric_value(value: Any, agg: str) -> float | int:
    if value is None:
        return 0
    if agg == "count":
        return int(value)
    return round(float(value), 4)


@app.get("/datasets/{dataset_id}/compare")
def dataset_compare(
    dataset_id: str,
    agg: str = Query("count", description="count | sum | avg"),
    metric_column: Optional[str] = None,
    date_column: Optional[str] = None,
    dimension_column: Optional[str] = None,
    interval: Optional[str] = None,
    filters: Optional[str] = None,
    user: str = Depends(require_user),
) -> dict[str, Any]:
    """Compact aggregate snapshot for Compare Mode.

    The frontend calls this twice (baseline/current) and computes deltas locally.
    Keeping the heavy aggregation in DuckDB avoids shipping large row payloads to
    the browser while preserving the existing upload/table/chart endpoints.
    """
    ds = _get_dataset(dataset_id, user)
    cur = _cursor()
    metric_expr = _compare_metric_expr(ds, agg, metric_column)
    where, params = _build_where(ds, filters)
    tbl = _qi(_one_spelling(ds.table, ds.columns))

    rows, total = cur.execute(
        f"SELECT COUNT(*), {metric_expr} FROM {tbl}{where}", params
    ).fetchone()

    series: list[dict[str, Any]] = []
    chosen_interval: Optional[str] = None
    if date_column:
        if date_column not in ds.column_names:
            raise HTTPException(status_code=400, detail=f"Unknown date column {date_column!r}.")
        if ds.type_of(date_column) != "date":
            raise HTTPException(status_code=400, detail=f"{date_column!r} is not a date column.")
        date_ident = _qi(date_column)
        min_ts, max_ts = cur.execute(
            f"SELECT MIN({date_ident}), MAX({date_ident}) FROM {tbl}{where}", params
        ).fetchone()
        if min_ts is not None and max_ts is not None:
            span = max((max_ts - min_ts).total_seconds(), 1.0)
            chosen_interval = _pick_interval(span, interval, _has_times(cur, ds, date_column))
            sql = (
                f"SELECT date_trunc('{chosen_interval}', {date_ident}) AS bucket, "
                f"{metric_expr} AS value FROM {tbl}{where} GROUP BY 1 ORDER BY 1"
            )
            series = [
                {"label": _jsonable(bucket), "value": _metric_value(value, agg)}
                for bucket, value in cur.execute(sql, params).fetchall()
            ]

    drivers: list[dict[str, Any]] = []
    if dimension_column:
        if dimension_column not in ds.column_names:
            raise HTTPException(status_code=400, detail=f"Unknown dimension column {dimension_column!r}.")
        dim = _qi(dimension_column)
        sql = (
            f"SELECT CAST({dim} AS VARCHAR) AS label, {metric_expr} AS metric_value "
            f"FROM {tbl}{where} GROUP BY 1 ORDER BY ABS(metric_value) DESC LIMIT 30"
        )
        drivers = [
            {"label": str(label) if label is not None else "Blank", "value": _metric_value(value, agg)}
            for label, value in cur.execute(sql, params).fetchall()
        ]

    return {
        "agg": agg,
        "metric_column": metric_column,
        "date_column": date_column,
        "dimension_column": dimension_column,
        "row_count": int(rows),
        "total": _metric_value(total, agg),
        "interval": chosen_interval,
        "series": series,
        "drivers": drivers,
    }


# ---------------------------------------------------------------------------
# Evidence Mode — evidence-backed insights.
# ---------------------------------------------------------------------------

@app.get("/datasets/{dataset_id}/insights")
def dataset_insights(
    dataset_id: str,
    mode: str = Query("analyst", description="student | analyst | founder | manager | researcher"),
    filters: Optional[str] = None,
    user: str = Depends(require_user),
) -> dict[str, Any]:
    """Compute the Evidence-Mode report: every insight is backed by real math,
    exact numbers and the actual row ids that prove it (see insights.py).

    compute_report is self-guarding (per-section try/except + time budget), but we
    also wrap the call here so a truly unexpected failure still returns HTTP 200
    with a valid, honest report instead of a 500/503 that blanks the Evidence tab.
    """
    ds = _get_dataset(dataset_id, user)
    where, params = _build_where(ds, filters)
    if con is None:
        raise HTTPException(status_code=503, detail="The server is still starting. Try again in a moment.")
    try:
        report = insights_mod.compute_report(
            con, ds.table if where else _one_spelling(ds.table, ds.columns), ds.columns, where, params, mode, raw=ds.table)
    except Exception:  # noqa: BLE001 - defence in depth; compute_report shouldn't raise
        import traceback
        traceback.print_exc()
        report = {
            "summary": {"rows": ds.row_count, "columns": len(ds.columns),
                        "column_types": {c["name"]: c["type"] for c in ds.columns},
                        "date_range": None, "key_numbers": {}},
            "data_quality": {"missing_by_column": {}, "duplicate_rows": 0,
                             "duplicate_example_rows": [],
                             "small_sample_warning": {"triggered": False, "row_count": ds.row_count,
                                                      "threshold": 30,
                                                      "message": "The findings didn't load for this file."}},
            "insights": [{
                "id": "insights_unavailable", "title": "Insights unavailable",
                "category": "executive_summary",
                "explanation": "Something went wrong while reading this file. "
                               "The table, charts and downloads still work.",
                "why_it_matters": "Rowmira shows nothing here rather than guess.",
                "confidence": 0.0, "trust_score": 0, "evidence_rows": [],
                "evidence_columns": [c["name"] for c in ds.columns], "supporting_metrics": {},
                "what_to_check_next": "Open the file again.",
                "is_limitation": True,
            }],
            "follow_up_questions": ["Does the first row have column names?"],
        }
    report["dataset_id"] = ds.id
    report["mode"] = mode if mode in insights_mod._MODES else "analyst"
    return report


@app.get("/datasets/{dataset_id}/rows")
def dataset_rows(
    dataset_id: str,
    rowids: str = Query(..., description="Comma-separated DuckDB rowids to fetch"),
    filters: Optional[str] = None,
    user: str = Depends(require_user),
) -> dict[str, Any]:
    """Return the full data for specific rowids so the evidence drawer can show
    the exact rows behind a claim. Ids are bound, never interpolated."""
    ds = _get_dataset(dataset_id, user)
    cur = _cursor()
    try:
        ids = [int(x) for x in rowids.split(",") if x.strip() != ""][:200]
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="rowids must be comma-separated integers.") from exc
    if not ids:
        return {"data": [], "columns": ds.columns}

    where, params = _build_where(ds, filters)
    placeholders = ",".join("?" for _ in ids)
    clause = f"rowid IN ({placeholders})"
    where = f"{where} AND {clause}" if where else f" WHERE {clause}"
    cur.execute(
        f"SELECT *, rowid AS __rowid FROM {_qi(ds.table)}{where} ORDER BY rowid",
        [*params, *ids],
    )
    cols = [d[0] for d in cur.description]
    rows = [{k: _jsonable(v) for k, v in zip(cols, r)} for r in cur.fetchall()]
    # Preserve the caller's requested order (rowid order from SQL may differ).
    by_id = {r["__rowid"]: r for r in rows}
    ordered = [by_id[i] for i in ids if i in by_id]
    return {"data": ordered, "columns": ds.columns}


# ---------------------------------------------------------------------------
# Shared reports — persist a computed report and serve it read-only by token.
# ---------------------------------------------------------------------------

class ReportSubmission(BaseModel):
    report: dict[str, Any]
    dataset_name: Optional[str] = None


_TOKEN_RE = re.compile(r"^[0-9a-f]{32}$")


@app.post("/reports")
def create_report(body: ReportSubmission, user: str = Depends(require_user)) -> dict[str, Any]:
    """Store a computed Evidence-Mode report (owned by the signed-in user) and
    return a token. Reports persist in the database and are private per user."""
    payload = {
        "report": body.report,
        "dataset_name": body.dataset_name,
        "created_at": time.time(),
    }
    if len(json.dumps(payload).encode("utf-8")) > MAX_REPORT_BYTES:
        raise HTTPException(status_code=413, detail="Report is too large to share.")

    token = uuid.uuid4().hex
    try:
        db.save_report(token, user, payload)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail="Could not save the report. Please try again.") from exc
    return {"token": token, "url": f"/report/{token}"}


@app.get("/reports/{token}")
def get_report(token: str, user: str = Depends(require_user)) -> dict[str, Any]:
    """Return one of the signed-in user's stored reports by token.

    404 if unknown, 403 if it belongs to another user.
    """
    if not _TOKEN_RE.match(token):  # tokens are uuid4 hex -> no injection
        raise HTTPException(status_code=400, detail="Invalid report token.")
    row = db.get_report(token)
    if row is None:
        raise HTTPException(status_code=404, detail="This report was not found.")
    if row["user_id"] != user:
        raise HTTPException(status_code=403, detail="This report belongs to another account.")
    return row["payload"]


# ---------------------------------------------------------------------------
# Share links — the headline findings, readable by anyone who has the link.
# ---------------------------------------------------------------------------

SHARE_ROWS = 5          # rows shown per finding, and only if the owner says so
SHARE_COLUMNS = 6
SHARE_CELL_CHARS = 200
# The numbers a finding's picture needs (see FindingFigure.jsx). Everything else
# in supporting_metrics stays private.
_SHARE_METRICS = ("busiest_weekday_pct", "outlier_count", "max_outlier", "worst_missing_pct",
                  "pearson_r", "all_clear", "share_pct")


class ShareRequest(BaseModel):
    show_rows: bool = False


def _share_columns(names: list[str], involved: list[str]) -> list[str]:
    """Up to SHARE_COLUMNS names in file order, always keeping the involved ones."""
    keep = [c for c in involved if c in names][:SHARE_COLUMNS]
    keep += [c for c in names if c not in keep][:SHARE_COLUMNS - len(keep)]
    return [c for c in names if c in keep]


def _share_payload(ds: Dataset, show_rows: bool) -> dict[str, Any]:
    """What a visitor sees. Built here from the data, never from what the browser
    sends, and holding only what the page shows."""
    report = insights_mod.compute_report(con, _one_spelling(ds.table, ds.columns), ds.columns, "", [], "founder", raw=ds.table)
    by_id = {i["id"]: i for i in report.get("insights", [])}
    types = {c["name"]: c["type"] for c in ds.columns}
    findings = []
    for t in report.get("key_takeaways", [])[:3]:
        full = by_id.get(f"top_insight_{t['rank']}") or by_id.get(t.get("source_insight")) or {}
        metrics = full.get("supporting_metrics") or {}
        shown = {k: metrics[k] for k in _SHARE_METRICS if k in metrics}
        if metrics.get("top_movers"):
            mover = metrics["top_movers"][0]
            shown["top_movers"] = [{k: mover.get(k) for k in ("first_half", "second_half")}]
        finding: dict[str, Any] = {"text": t["text"], "metrics": shown}
        ids = [int(i) for i in full.get("evidence_rows") or []]
        if show_rows and ids:
            involved = full.get("evidence_columns") or []
            cols = _share_columns(list(types), involved)
            cur = _cursor()
            cur.execute(
                f"SELECT {', '.join(_qi(c) for c in cols)} FROM {_qi(ds.table)} "
                f"WHERE rowid IN ({','.join('?' for _ in ids[:SHARE_ROWS])}) ORDER BY rowid",
                ids[:SHARE_ROWS],
            )
            rows = [[_jsonable(v) for v in r] for r in cur.fetchall()]
            finding["columns"] = [{"name": c, "type": types[c], "involved": c in involved} for c in cols]
            finding["rows"] = [[v[:SHARE_CELL_CHARS] if isinstance(v, str) else v for v in r] for r in rows]
        findings.append(finding)
    return {
        "dataset_name": ds.name,
        "rows": ds.row_count,
        "date_range": (report.get("summary") or {}).get("date_range"),
        "findings": findings,
    }


def _share_status(share: Optional[dict]) -> dict[str, Any]:
    if share is None:
        return {"active": False}
    return {"active": True, "url": f"/s/{share['token']}", "show_rows": share["show_rows"]}


@app.get("/datasets/{dataset_id}/share")
def get_share(dataset_id: str, user: str = Depends(require_user)) -> dict[str, Any]:
    """Whether this dataset has a share link. Says no for other people's datasets."""
    return _share_status(db.get_dataset_share(dataset_id, user))


@app.post("/datasets/{dataset_id}/share")
def share_dataset(dataset_id: str, req: ShareRequest,
                  user: str = Depends(require_user)) -> dict[str, Any]:
    """Turn the share link on, or change what an existing link shows."""
    existing = db.get_dataset_share(dataset_id, user)
    if existing and not req.show_rows:
        # Hiding rows must work even after the file has left the server's memory.
        payload = existing["payload"]
        for f in payload["findings"]:
            f.pop("rows", None)
            f.pop("columns", None)
    else:
        payload = _share_payload(_get_dataset(dataset_id, user), req.show_rows)
        if not payload["findings"]:
            raise HTTPException(status_code=400, detail="There are no findings in this file to share yet.")
    token = existing["token"] if existing else uuid.uuid4().hex
    db.save_share(token, user, dataset_id, req.show_rows, payload)
    return _share_status(db.get_dataset_share(dataset_id, user))


@app.delete("/datasets/{dataset_id}/share")
def unshare_dataset(dataset_id: str, user: str = Depends(require_user)) -> dict[str, Any]:
    """Turn the link off and delete what it showed. The old link never works again."""
    db.delete_share(dataset_id, user)
    return {"active": False}


@app.get("/shared/{token}")
def view_shared(token: str, response: Response) -> dict[str, Any]:
    """The public page's data. The one data endpoint with no sign-in: the random
    128-bit token is the key. A link that is off looks the same as one that never was."""
    share = db.get_share(token) if _TOKEN_RE.match(token) else None
    if share is None:
        raise HTTPException(status_code=404, detail="This link is off, or it was never made.")
    response.headers["Cache-Control"] = "no-store"
    return {**share["payload"], "shared_at": share["created_at"]}


# ---------------------------------------------------------------------------
# Monday email — what changed last week in a linked sheet. Render's free tier
# can't reach mail servers, so a GitHub Action (weekly-email.yml) asks for each
# finished email and sends it.
# ---------------------------------------------------------------------------

MAX_WEEKLY_PER_USER = 5


class WeeklyRequest(BaseModel):
    metric: str


def _now_ist() -> datetime:
    return datetime.now(weekly.IST)


def _weekly_meta(dataset_id: str, user_id: str) -> dict:
    meta = db.get_dataset(dataset_id)
    if meta is None:
        raise HTTPException(status_code=404, detail="That file isn't here anymore. Open it again.")
    if meta["user_id"] != user_id:
        raise HTTPException(status_code=403, detail="This file belongs to another account.")
    return meta


def _weekly_blocker(meta: dict) -> Optional[str]:
    """Why this file can't have a Monday email, or None if it can."""
    if meta["source"] != "url" or not meta["source_url"]:
        return "not_linked"
    if weekly.date_column(meta["schema"]) is None:
        return "no_dates"
    return None


def _weekly_status(meta: dict) -> dict[str, Any]:
    blocker = _weekly_blocker(meta)
    if blocker:
        return {"available": False, "reason": blocker, "active": False}
    row = db.get_weekly(meta["id"])
    choices = weekly.metric_choices(meta["schema"])
    out = {"available": True, "active": row is not None, "choices": choices,
           "metric": row["metric"] if row else choices[0]["value"]}
    if row:
        now = _now_ist()
        first = weekly.next_send(now)
        if row["last_week"] == first.isoformat():  # today's has already gone
            first += timedelta(days=7)
        out.update(email=row["email"], next=first.isoformat())
    return out


def _check_metric(meta: dict, metric: str) -> str:
    if metric not in {c["value"] for c in weekly.metric_choices(meta["schema"])}:
        raise HTTPException(status_code=400, detail="That column isn't in this sheet. Pick another one.")
    return metric


@app.get("/datasets/{dataset_id}/weekly")
def get_weekly(dataset_id: str, user: str = Depends(require_user)) -> dict[str, Any]:
    return _weekly_status(_weekly_meta(dataset_id, user))


@app.post("/datasets/{dataset_id}/weekly")
def turn_on_weekly(dataset_id: str, req: WeeklyRequest, user: str = Depends(require_user),
                   email: str = Depends(require_email)) -> dict[str, Any]:
    """Turn the Monday email on, or change the column it follows. It only ever goes
    to the owner's own sign-in address, so nobody can point it at someone else."""
    meta = _weekly_meta(dataset_id, user)
    if _weekly_blocker(meta):
        raise HTTPException(status_code=400, detail="The Monday email needs a linked Google Sheet with a date column.")
    metric = _check_metric(meta, req.metric)
    if db.get_weekly(dataset_id) is None and db.count_weekly(user) >= MAX_WEEKLY_PER_USER:
        raise HTTPException(status_code=400, detail=f"You can have {MAX_WEEKLY_PER_USER} Monday emails. "
                                                    "Turn one off first.")
    db.save_weekly(uuid.uuid4().hex, user, dataset_id, email, metric)
    return _weekly_status(meta)


@app.delete("/datasets/{dataset_id}/weekly")
def turn_off_weekly(dataset_id: str, user: str = Depends(require_user)) -> dict[str, Any]:
    meta = _weekly_meta(dataset_id, user)
    db.delete_weekly(dataset_id, user)
    return _weekly_status(meta)


@app.get("/datasets/{dataset_id}/weekly/preview")
def preview_weekly(dataset_id: str, metric: str, user: str = Depends(require_user)) -> dict[str, Any]:
    """The email as it would look now. If last week is empty, use the latest week
    that has rows and say so, so there is something to judge."""
    meta = _weekly_meta(dataset_id, user)
    if _weekly_blocker(meta):
        raise HTTPException(status_code=400, detail="The Monday email needs a linked Google Sheet with a date column.")
    _check_metric(meta, metric)
    ds = _get_dataset(dataset_id, user)
    cur = _cursor()
    start = last = weekly.monday(_now_ist().date()) - timedelta(days=7)
    d = weekly.digest(cur, _one_spelling(ds.table, ds.columns), ds.columns, metric, start)
    if not d["now_rows"]:
        when = f"CAST({_qi(weekly.date_column(ds.columns))} AS DATE)"
        latest = cur.execute(f"SELECT MAX({when}) FROM {_qi(ds.table)} WHERE {when} < ?", [start]).fetchone()[0]
        if latest is not None:
            start = weekly.monday(latest)
            d = weekly.digest(cur, _one_spelling(ds.table, ds.columns), ds.columns, metric, start)
    mail = weekly.render(d, ds.name, _APP_ORIGIN, "#")
    return {"subject": mail["subject"], "html": mail["html"], "older_week": start != last}


@app.post("/weekly/stop/{token}")
def stop_weekly(token: str) -> dict[str, bool]:
    """Unsubscribe, signed out. POST only, so mail scanners that open every link
    can't unsubscribe anyone. The answer is the same for unknown tokens."""
    if _TOKEN_RE.match(token):
        db.delete_weekly_by_token(token)
    return {"stopped": True}


@app.post("/internal/weekly/due")
def weekly_due(early: bool = False, x_refresh_secret: Optional[str] = Header(None)) -> dict[str, Any]:
    """Scheduler-only: which emails still have to go out this Monday. ``early``
    skips the day check, for a test run."""
    _require_scheduler(x_refresh_secret)
    now = _now_ist()
    if not early and (now.weekday() != 0 or now.hour < weekly.SEND_HOUR):
        return {"due": []}
    return {"due": db.list_weekly_unsent(weekly.monday(now.date()).isoformat())}


@app.post("/internal/weekly/{dataset_id}/build")
def weekly_build(dataset_id: str, x_refresh_secret: Optional[str] = Header(None)) -> dict[str, Any]:
    """Scheduler-only: read the sheet again and write one email. The rows live in
    their own table and are dropped before this returns."""
    _require_scheduler(x_refresh_secret)
    assert con is not None
    row, meta = db.get_weekly(dataset_id), db.get_dataset(dataset_id)
    now = _now_ist()
    this_monday = weekly.monday(now.date())
    if row is None or meta is None or row["last_week"] == this_monday.isoformat():
        return {"message": None}
    stop = f"{_APP_ORIGIN}/stop/{row['token']}"
    table, path = f"wk_{uuid.uuid4().hex}", None
    try:
        path = _fetch_csv_url(meta["source_url"])
        with _loading(path):
            columns, _ = _build_table(table, path, None)
        if weekly.date_column(columns) is None:
            raise HTTPException(status_code=400, detail="The sheet no longer has a column of dates.")
        d = weekly.digest(_cursor(), _one_spelling(table, columns), columns, row["metric"], this_monday - timedelta(days=7))
        mail = weekly.render(d, meta["name"], _APP_ORIGIN, stop)
    except HTTPException as exc:
        # Later runs try again. The last one tells the owner.
        if now.weekday() == 0 and now.hour < weekly.GIVE_UP_HOUR:
            return {"message": None, "retry": True}
        mail = weekly.render_problem(str(exc.detail), meta["name"], _APP_ORIGIN, stop)
    finally:
        with _lock:
            _drop_rows(table)
        if path:
            try:
                os.unlink(path)
            except OSError:
                pass
    return {"message": {**mail, "to": row["email"], "stop_token": row["token"], "week": this_monday.isoformat()}}


@app.post("/internal/weekly/{dataset_id}/sent")
def weekly_sent(dataset_id: str, week: str = Query(..., pattern=r"^\d{4}-\d{2}-\d{2}$"),
                x_refresh_secret: Optional[str] = Header(None)) -> dict[str, bool]:
    _require_scheduler(x_refresh_secret)
    db.set_weekly_sent(dataset_id, week)
    return {"ok": True}


# ---------------------------------------------------------------------------
# Admin — the owner sees who has an account and how much they use, and can block
# someone. Counts only: nothing here can open another person's file.
# ---------------------------------------------------------------------------

_USER_ID_RE = re.compile(r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$")


def _is_admin(authorization: Optional[str]) -> bool:
    """The token's address must be on the list, and Supabase must say that this very
    account has confirmed it. The token alone isn't enough to trust an address."""
    user_id = require_user(authorization)
    claims = auth.verify_token(authorization.split(" ", 1)[1].strip())
    email = (claims.get("email") or "").strip().lower()
    if not email or email not in ADMIN_EMAILS or claims.get("is_anonymous"):
        return False
    account = auth.get_auth_user(user_id)
    return (account.get("email") or "").lower() == email and bool(account.get("email_confirmed_at"))


def require_admin(authorization: Optional[str] = Header(None)) -> str:
    try:
        allowed = _is_admin(authorization)
    except auth.AdminUnavailable as exc:
        raise HTTPException(status_code=503, detail="The server can't reach Supabase's account list. "
                            "Check SUPABASE_SERVICE_ROLE_KEY on Render.") from exc
    if not allowed:
        raise HTTPException(status_code=404, detail="Not found.")  # don't confirm the page exists
    return require_user(authorization)


@app.get("/admin/me")
def admin_me(authorization: Optional[str] = Header(None)) -> dict[str, bool]:
    """Whether to show the Admin link. Everyone but the owner gets False."""
    try:
        return {"admin": _is_admin(authorization)}
    except auth.AdminUnavailable:
        return {"admin": False}


def _admin_user(u: dict, usage: dict[str, Any], now: datetime) -> dict[str, Any]:
    until = u.get("banned_until")
    try:
        blocked = bool(until) and datetime.fromisoformat(until.replace("Z", "+00:00")) > now
    except ValueError:
        blocked = False
    providers = (u.get("app_metadata") or {}).get("providers") or []
    return {
        "id": u["id"], "email": u.get("email") or None, "guest": bool(u.get("is_anonymous")),
        "providers": [str(p) for p in providers], "joined": u.get("created_at"),
        "last_sign_in": u.get("last_sign_in_at"), "blocked": blocked,
        **{k: usage.get(k, 0) for k in ("files", "shares", "emails")}, "last_file": usage.get("last_file"),
    }


@app.get("/admin/users")
def admin_users(response: Response, admin: str = Depends(require_admin)) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    try:
        found, cut = auth.list_auth_users()
    except auth.AdminUnavailable as exc:
        raise HTTPException(status_code=503, detail="Supabase didn't send the account list. Try again.") from exc
    usage = db.usage_by_user()
    now = datetime.now(weekly.IST)
    users = [_admin_user(u, usage.get(u["id"], {}), now) for u in found if u.get("id")]
    users.sort(key=lambda u: u["joined"] or "", reverse=True)
    return {"users": users, "cut": cut, "you": admin}


class BlockRequest(BaseModel):
    blocked: bool


@app.post("/admin/users/{user_id}/block")
def admin_block(user_id: str, req: BlockRequest, admin: str = Depends(require_admin)) -> dict[str, bool]:
    """Block someone, which also ends their share links and Monday emails, or let
    them back in. Links and emails stay off after unblocking."""
    if not _USER_ID_RE.match(user_id):
        raise HTTPException(status_code=400, detail="That isn't an account id.")
    if user_id == admin:
        raise HTTPException(status_code=400, detail="You can't block yourself.")
    try:
        auth.set_blocked(user_id, req.blocked)
    except auth.AdminUnavailable as exc:
        raise HTTPException(status_code=503, detail="Supabase didn't make that change. Try again.") from exc
    if req.blocked:
        _blocked_now.add(user_id)
        db.stop_sending(user_id)
    else:
        _blocked_now.discard(user_id)
    return {"blocked": req.blocked}


@app.delete("/admin/users/{user_id}")
def admin_remove(user_id: str, admin: str = Depends(require_admin)) -> dict[str, bool]:
    """Delete someone's account and everything it owns, for good. They aren't
    blocked: the same address can sign up again and starts empty."""
    if not _USER_ID_RE.match(user_id):
        raise HTTPException(status_code=400, detail="That isn't an account id.")
    if user_id == admin:
        raise HTTPException(status_code=400, detail="You can't remove yourself here. Use Settings.")
    # The account first: if Supabase refuses, nothing has been lost.
    try:
        auth.remove_user(user_id)
    except auth.AdminUnavailable as exc:
        raise HTTPException(status_code=503, detail="Supabase didn't remove that account. Try again.") from exc
    _removed_now.add(user_id)
    _forget(user_id)
    return {"removed": True}


if __name__ == "__main__":
    import argparse

    import uvicorn

    parser = argparse.ArgumentParser(description="Run the Rowmira API.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    uvicorn.run(app, host=args.host, port=args.port)
