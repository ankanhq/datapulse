"""Read files the way people really keep them.

Shop files have a title above the headings, a "Total" row at the bottom, amounts
written like ₹1,25,000 and dates like 01/11/26. DuckDB's reader takes those for
words, extra rows or the wrong date, so this module puts them right around it:
``tidy_file`` before the load, ``fix_columns`` after. When unsure it changes nothing.
"""

from __future__ import annotations

import csv
import io
import re
import tempfile

HEAD_ROWS = 30
_TOTAL = re.compile(r"^(grand |sub[ -]?|net )?totals?\s*[:=]?$", re.I)
_RS = r"(?:₹|rs\.?|inr|\$|€|£)"
# An amount with a currency sign, thousands commas (1,25,000 or 125,000) or both.
_AMOUNT = (rf"^\s*[-(]?\s*{_RS}?\s*-?\s*(?:\d{{1,3}}(?:,\d{{2,3}})*,\d{{3}}|\d+)(?:\.\d+)?\s*"
           rf"(?:/-)?\s*{_RS}?\s*\)?\s*$")
# Written as in much of Europe and South America: 1.234,50 or 12,5. One or two digits
# after the comma, so "1,234" is never taken for this.
_COMMA = rf"^\s*-?\s*{_RS}?\s*-?\s*(?:\d{{1,3}}(?:[.\x{{00A0}} ]\d{{3}})+|\d+)(?:,\d{{1,2}})?\s*{_RS}?\s*$"
SHORT_YEAR = r"^\s*[0-9]{1,2}[/.-][0-9]{1,2}[/.-][0-9]{2}\s*$"
# Day first, as in India and most of the world; month first only if that can't fit.
_DATES = ["%d/%m/%y", "%d-%m-%y", "%d.%m.%y", "%m/%d/%y", "%m-%d-%y",
          "%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y", "%m/%d/%Y",
          "%d %b %Y", "%d-%b-%Y", "%d/%b/%Y", "%d %B %Y", "%d-%B-%Y",
          "%d-%b-%y", "%d %b %y", "%b %d, %Y", "%B %d, %Y", "%b %d %Y", "%B %d %Y"]


def _decode(raw: bytes) -> tuple[str, bool]:
    """The text, and whether the file has to be rewritten as UTF-8 to be read."""
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return raw.decode("utf-16", errors="replace"), True
    try:
        return raw.decode("utf-8-sig"), False
    except UnicodeDecodeError:
        # Older Excel on Windows. Real binary files have zero bytes; leave those be.
        return ("", False) if b"\x00" in raw else (raw.decode("cp1252", errors="replace"), True)


def header_index(rows: list[list[str]]) -> int:
    """Which row holds the headings: 0 unless a title sits above them."""
    filled = [sum(1 for c in r if str(c or "").strip()) for r in rows]
    if len(rows) < 3:
        return 0
    usual = max(set(filled), key=lambda n: (filled.count(n), n))
    if usual < 2:
        return 0
    first = next(i for i, n in enumerate(filled) if n >= usual)
    # Everything above must be clearly a title, not a heading row with gaps.
    return first if first and all(n <= max(1, usual // 2) for n in filled[:first]) else 0


def _is_total(row: list[str], width: int) -> bool:
    cells = [c.strip() for c in row]
    return any(_TOTAL.match(c) for c in cells) and sum(1 for c in cells if c) < max(width, 2)


def tidy_file(path: str) -> tuple[str, list[str]]:
    """Returns (path to load, notes for the person). The same path means unchanged."""
    with open(path, "rb") as f:
        raw = f.read()
    text, rewrite = _decode(raw)
    if not text.strip():
        return path, []
    head = "\n".join(text[:200_000].splitlines()[:HEAD_ROWS * 2])

    def parse(delim: str) -> list[list[str]]:
        try:
            return list(csv.reader(io.StringIO(head), delimiter=delim))[:HEAD_ROWS]
        except csv.Error:
            return []

    def usual_width(rows: list[list[str]]) -> int:
        widths = [len(r) for r in rows if r]
        return max(set(widths), key=widths.count) if widths else 0

    delim = max(",;\t|", key=lambda d: usual_width(parse(d)))
    rows, notes = parse(delim), []
    width = usual_width(rows)
    start, stop = 0, len(text)  # the part of the text to keep
    if width >= 2:
        top = header_index(rows)
        if top:
            reader = csv.reader(io.StringIO(head), delimiter=delim)
            for _ in range(top):
                next(reader)
            start = sum(len(x) for x in text[:200_000].splitlines(keepends=True)[:reader.line_num])
            notes.append(f"Skipped {top} {'line' if top == 1 else 'lines'} above the headings")
        # The end of the file: blank rows (",,") and "Total,,6180" rows.
        from_ = max(start, len(text) - 20_000)
        tail = text[from_:].splitlines(keepends=True)
        end, totals = len(tail), 0
        while end > 6 and totals < 4:
            line = tail[end - 1]
            if line.strip(" \t\r\n,;|\""):
                if line.count('"') % 2:  # part of a cell that spans lines
                    break
                if not _is_total(next(csv.reader([line], delimiter=delim), []), width):
                    break
                totals += 1
            end -= 1
        if any(line.strip() for line in tail[end:]):
            stop -= sum(len(line) for line in tail[end:])
        if totals:
            notes.append(f"Left out {totals} total {'row' if totals == 1 else 'rows'} at the end")
    if start == 0 and stop == len(text) and not rewrite:
        return path, []
    out = tempfile.NamedTemporaryFile("w", prefix="datapulse_", suffix=".csv", delete=False,
                                      encoding="utf-8", newline="")
    with out:
        out.write(text[start:stop])
    return out.name, notes


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def fix_columns(con, table: str) -> None:  # noqa: ANN001
    """Turn text columns that are really amounts or dates into numbers and dates,
    and blank out not-a-number values. Only when every filled cell fits."""
    for _, name, sql_type, *_ in con.execute(f"PRAGMA table_info({_q(table)})").fetchall():
        if name.lower() in ("rowid", "__rowid"):  # the app's own name for a row's place in the file
            con.execute(f"ALTER TABLE {_q(table)} RENAME {_q(name)} TO {_q(name + ' ')}")
            name += " "
        col, tbl, kind = _q(name), _q(table), sql_type.upper()
        if kind in ("DOUBLE", "FLOAT"):
            con.execute(f"UPDATE {tbl} SET {col} = NULL WHERE NOT isfinite({col})")
            continue
        if kind == "TIME":  # a time of day on its own can't go on a calendar
            con.execute(f"ALTER TABLE {tbl} ALTER {col} TYPE VARCHAR")
            continue
        if kind != "VARCHAR":
            continue
        full = f"{col} IS NOT NULL AND TRIM({col}) <> ''"
        n, amounts, marked, codes = con.execute(
            f"SELECT COUNT(*), COUNT(*) FILTER (REGEXP_MATCHES({col}, ?, 'i')), "
            f"COUNT(*) FILTER (REGEXP_MATCHES({col}, ?, 'i')), "
            f"COUNT(*) FILTER (REGEXP_MATCHES({col}, '^\\s*0[0-9]')) FROM {tbl} WHERE {full}",
            [_AMOUNT, rf"{_RS}|,|/-"]).fetchone()
        if not n:
            continue
        comma, tails = con.execute(
            f"SELECT COUNT(*) FILTER (REGEXP_MATCHES({col}, ?, 'i')), "
            f"COUNT(*) FILTER (REGEXP_MATCHES({col}, ',[0-9]{{1,2}}[^0-9]*$')) FROM {tbl} WHERE {full}", [_COMMA]).fetchone()
        if comma == n and tails and not con.execute(
                f"SELECT COUNT(*) FROM {tbl} WHERE REGEXP_MATCHES({col}, '^\\s*0[0-9]')").fetchone()[0]:
            con.execute(f"ALTER TABLE {tbl} ALTER {col} TYPE DOUBLE USING "
                        f"TRY_CAST(REPLACE(REGEXP_REPLACE({col}, '[^0-9,]', '', 'g'), ',', '.') AS DOUBLE) "
                        f"* CASE WHEN REGEXP_MATCHES({col}, '^[^0-9]*-') THEN -1 ELSE 1 END")
            continue
        if amounts == n and marked and not codes:
            digits = f"REGEXP_REPLACE({col}, '[^0-9.]', '', 'g')"
            # "Rs. 50" leaves a dot in front that belongs to the "Rs."
            digits = f"REGEXP_REPLACE({digits}, '^\\.', '')" if con.execute(
                f"SELECT COUNT(*) FROM {tbl} WHERE REGEXP_MATCHES({col}, 'rs\\.', 'i')").fetchone()[0] else digits
            value = f"TRY_CAST({digits} AS DOUBLE) * CASE WHEN {col} LIKE '%(%' OR REGEXP_MATCHES({col}, '^[^0-9]*-') THEN -1 ELSE 1 END"
            whole = con.execute(f"SELECT COUNT(*) FROM {tbl} WHERE {full} AND {col} LIKE '%.%' "
                                f"AND NOT REGEXP_MATCHES({col}, '^[^0-9]*[0-9,]+[^0-9.]*$')").fetchone()[0] == 0
            con.execute(f"ALTER TABLE {tbl} ALTER {col} TYPE {'BIGINT' if whole else 'DOUBLE'} USING {value}")
            continue
        for fmt in _DATES:
            # "%Y" would also take 26, as the year 26.
            fits = " OR NOT REGEXP_MATCHES(" + col + ", '[0-9]{4}')" if "%Y" in fmt else ""
            if con.execute(f"SELECT COUNT(*) FROM {tbl} WHERE {full} AND "
                           f"(TRY_STRPTIME(TRIM({col}), ?) IS NULL{fits})", [fmt]).fetchone()[0] == 0:
                con.execute(f"ALTER TABLE {tbl} ALTER {col} TYPE DATE USING "
                            f"CAST(TRY_STRPTIME(TRIM({col}), '{fmt}') AS DATE)")
                break
