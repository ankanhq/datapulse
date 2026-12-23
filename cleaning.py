"""The Fix it button: problems in a file, and a clean copy with the owner's fixes.

``find_problems`` only reports. ``clean_sql`` builds one SELECT that applies the
fixes the owner chose. The loaded table and the original file are never changed,
so every fix can be undone by not asking for it.

Rowmira makes a change by itself only where the file already holds the answer
(which spelling is used most, which row is a copy). A blank or a strange number
is shown to the owner, who types the right value or leaves it.
"""

from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from typing import Any

from insights import _fmt, _identifier_columns, _j, _looks_like_id_name, _qi

ROWS_SHOWN = 10          # rows shown for one problem
MAX_SPELLINGS = 300      # a text column with more values than this isn't a set of names
MAX_NAME_FIXES = 12      # spelling problems reported for one file
ODD_MIN_ROWS = 20        # rows needed before "far above the rest" means anything
BLANK_IS_NORMAL = 0.5    # a column emptier than this is probably optional (notes…)

_BILL_WORDS = {"bill", "invoice", "receipt", "order", "transaction", "txn", "ref", "reference", "serial"}


# --- spellings -------------------------------------------------------------

def _spelling_key(text: str) -> str:
    """Equal keys mean the same name typed differently: capitals and spaces, and
    punctuation too unless there are digits ("1.5 kg" is not "15 kg"). Letters and
    vowel signs always count, so Bengali and Hindi words stay apart."""
    text = " ".join(unicodedata.normalize("NFKC", text).casefold().split())
    if any(ch.isdigit() for ch in text):
        return text
    kept = "".join(ch for ch in text if unicodedata.category(ch)[0] not in "ZP")
    return kept or text


def _one_letter_apart(a: str, b: str) -> bool:
    """One letter added, missing or changed, or two neighbours swapped."""
    if len(a) > len(b):
        a, b = b, a
    if len(b) - len(a) > 1 or a == b:
        return False
    i = 0
    while i < len(a) and a[i] == b[i]:
        i += 1
    if len(a) < len(b):
        return a[i:] == b[i + 1:]
    return a[i + 1:] == b[i + 1:] or (a[i:i + 2] == b[i:i + 2][::-1] and a[i + 2:] == b[i + 2:])


def _typo_of(key: str, n: int, other: str, m: int) -> bool:
    """A rare long word one letter from a common one. A guess, so it is only
    offered. The last letter is left alone: "Shirt" and "Shirts" may differ."""
    return (min(len(key), len(other)) >= 6 and n * 10 <= m and not any(c.isdigit() for c in key + other)
            and key[:-1] not in (other, other[:-1]) and other[:-1] != key and _one_letter_apart(key, other))


def _spellings(cur, table: str, column: str) -> list[dict]:  # noqa: ANN001
    rows = cur.execute(
        f"SELECT CAST({_qi(column)} AS VARCHAR) v, COUNT(*) n FROM {_qi(table)} "
        f"WHERE TRIM(CAST({_qi(column)} AS VARCHAR)) <> '' GROUP BY 1 ORDER BY n DESC, v LIMIT ?",
        [MAX_SPELLINGS + 1]).fetchall()
    if len(rows) > MAX_SPELLINGS:
        return []
    groups: dict[str, list[tuple[str, int]]] = defaultdict(list)
    for v, n in rows:
        groups[_spelling_key(v)].append((v, int(n)))
    size = {k: sum(n for _, n in g) for k, g in groups.items()}
    guessed: set[str] = set()
    for key in sorted(groups, key=lambda k: size[k]):
        home = next((o for o in sorted(size, key=lambda k: -size[k])
                     if o != key and o in groups and _typo_of(key, size[key], o, size[o])), None)
        if home:
            groups[home] += groups.pop(key)
            guessed.add(home)
    out = []
    for key, found in groups.items():
        if len(found) < 2:
            continue
        found.sort(key=lambda x: (-x[1], x[0] != x[0].strip(), x[0]))
        out.append({"kind": "names", "id": f"names:{column}:{key}", "column": column, "sure": key not in guessed,
                    "options": [{"value": v, "rows": n} for v, n in found], "to": " ".join(found[0][0].split())})
    return out


# --- problems --------------------------------------------------------------

def _rows(cur, table: str, where: str, params: list, order: str = "rowid", limit: int = ROWS_SHOWN) -> list[dict]:  # noqa: ANN001
    cur.execute(f"SELECT rowid AS __rowid, * FROM {_qi(table)} WHERE {where} ORDER BY {order} LIMIT {int(limit)}", params)
    names = [d[0] for d in cur.description]
    return [{k: _j(v) for k, v in zip(names, r)} for r in cur.fetchall()]


def _is_blank(column: dict) -> str:
    col = _qi(column["name"])
    return f"({col} IS NULL OR TRIM(CAST({col} AS VARCHAR)) = '')" if column["type"] == "text" else f"{col} IS NULL"


def _has_bill_number(cur, table: str, columns: list[dict], total: int) -> bool:  # noqa: ANN001
    """Whether some column tells two real sales apart, so equal rows must be copies."""
    for c in columns:
        tokens = set(re.split(r"[^a-z]+", c["name"].lower()))
        if not (_looks_like_id_name(c["name"]) or tokens & _BILL_WORDS):
            continue
        distinct = cur.execute(f"SELECT COUNT(DISTINCT {_qi(c['name'])}) FROM {_qi(table)}").fetchone()[0]
        if distinct >= total * 0.5:
            return True
    return False


def _first_copies(table: str, columns: list[dict]) -> str:
    keys = ", ".join(_qi(c["name"]) for c in columns)
    return f"SELECT MIN(rowid) FROM {_qi(table)} GROUP BY {keys}"


def find_problems(cur, table: str, columns: list[dict], total: int) -> list[dict[str, Any]]:  # noqa: ANN001
    out: list[dict[str, Any]] = []

    kept = cur.execute(f"SELECT COUNT(*) FROM ({_first_copies(table, columns)})").fetchone()[0]
    if kept < total:
        out.append({"kind": "repeats", "id": "repeats", "count": int(total - kept),
                    "sure": _has_bill_number(cur, table, columns, total),
                    "rows": _rows(cur, table, f"rowid NOT IN ({_first_copies(table, columns)})", [], limit=5)})

    names = [p for c in columns if c["type"] == "text" and not _looks_like_id_name(c["name"])
             for p in _spellings(cur, table, c["name"])]
    names.sort(key=lambda p: (not p["sure"], -sum(o["rows"] for o in p["options"][1:])))
    out += names[:MAX_NAME_FIXES]

    for c in columns:
        blank = _is_blank(c)
        n = cur.execute(f"SELECT COUNT(*) FROM {_qi(table)} WHERE {blank}").fetchone()[0]
        if n and n <= total * BLANK_IS_NORMAL:
            out.append({"kind": "blank", "id": f"blank:{c['name']}", "column": c["name"], "type": c["type"],
                        "count": int(n), "rows": _rows(cur, table, blank, [])})

    numeric = [c["name"] for c in columns if c["type"] == "number"]
    whole = {c["name"] for c in columns if c["type"] == "number" and "INT" in (c.get("sql_type") or "").upper()}
    ids = _identifier_columns(cur, table, numeric, whole, "", [], total) if total >= ODD_MIN_ROWS else set()
    for name in numeric:
        if total < ODD_MIN_ROWS or name in ids:
            continue
        col = _qi(name)
        n, mid, q1, q3 = cur.execute(f"SELECT COUNT({col}), MEDIAN({col}), QUANTILE_CONT({col}, 0.25), "
                                     f"QUANTILE_CONT({col}, 0.75) FROM {_qi(table)}").fetchone()
        if n < ODD_MIN_ROWS or mid <= 0:
            continue
        limit = max(float(mid) * 5, float(q3) + 3 * float(q3 - q1))
        count = cur.execute(f"SELECT COUNT(*) FROM {_qi(table)} WHERE {col} > ?", [limit]).fetchone()[0]
        # Many far-off values are how this column is, not mistakes in it.
        if 0 < count <= max(1, min(ROWS_SHOWN, n * 0.02)):
            out.append({"kind": "odd", "id": f"odd:{name}", "column": name, "type": "number", "count": int(count),
                        "usual": _fmt(mid), "rows": _rows(cur, table, f"{col} > ?", [limit], f"{col} DESC, rowid")})
    return out


# --- the clean copy --------------------------------------------------------

class BadFix(ValueError):
    """A fix that can't be applied. The message is for the owner."""


class SheetChanged(BadFix):
    """A row no longer holds what the owner saw."""


def _typed(value: str, kind: str, column: str) -> str:
    text = " ".join(str(value).split())
    if not text:
        raise BadFix(f"Type a value for {column}, or leave that row as it is.")
    if kind == "number":
        text = re.sub(r"[,\s₹$€£]", "", text)
        if not re.fullmatch(r"-?(\d+(\.\d+)?|\.\d+)", text):
            raise BadFix(f"{column} needs a number.")
    elif kind == "date" and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        raise BadFix(f"{column} needs a date.")
    return text


def _same(a: Any, b: Any) -> bool:
    return a == b or (a in (None, "") and b in (None, ""))


def clean_sql(cur, table: str, columns: list[dict], repeats: bool, names: list[dict],  # noqa: ANN001
              edits: list[dict]) -> tuple[str, list[Any]]:
    """The SELECT (and its parameters) for the clean copy, in the original order."""
    types = {c["name"]: c["type"] for c in columns}
    for f in [*names, *edits]:
        if f["column"] not in types:
            raise SheetChanged("This file has changed since you opened it.")

    select, params = [], []
    for c in columns:
        name, col = c["name"], _qi(c["name"])
        cases = ""
        for e in (e for e in edits if e["column"] == name):
            value = _typed(e["value"], c["type"], name)
            found = cur.execute(f"SELECT {col} FROM {_qi(table)} WHERE rowid = ?", [e["row"]]).fetchone()
            if found is None or not _same(_j(found[0]), e["old"]):
                raise SheetChanged("This file has changed since you opened it.")
            cases += " WHEN rowid = ? THEN ?"
            params += [e["row"], value]
        for f in (f for f in names if f["column"] == name):
            if not f["values"] or not f["to"].strip():
                raise BadFix(f"Choose a spelling for {name}.")
            cases += f" WHEN CAST({col} AS VARCHAR) IN ({', '.join('?' * len(f['values']))}) THEN ?"
            params += [*f["values"], f["to"].strip()]
        select.append(f"CASE{cases} ELSE CAST({col} AS VARCHAR) END AS {col}" if cases else col)

    where = f" WHERE rowid IN ({_first_copies(table, columns)})" if repeats else ""
    return f"SELECT {', '.join(select)} FROM {_qi(table)}{where} ORDER BY rowid", params

