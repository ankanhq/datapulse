"""Ask in plain words: "Which item sold the most in March?"

No AI service and nothing to pay for. The question is read with rules, against this
file's own column names and values, and turned into one SQL query. The answer always
says how the question was read, so a wrong reading is easy to spot, and a word that
is in neither the rules nor the file is named instead of being guessed at.
"""

from __future__ import annotations

import re
from datetime import date, timedelta
from typing import Any, Optional

from cleaning import _one_letter_apart
from insights import _identifier_columns, _pct, _plain, _qi

MAX_VALUES = 400        # a text column with more different values isn't searched for them
MAX_GROUPS = 12         # bars in one answer
MAX_ROWS = 20           # rows listed in one answer

MONTHS = ["january", "february", "march", "april", "may", "june", "july", "august",
          "september", "october", "november", "december"]
DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
_MONTH = "|".join([*MONTHS, *(m[:3] for m in MONTHS), "sept"])
_MONEY = re.compile(r"amount|revenue|sales?\b|total|income|price|paid$|cost|value|turnover|earning|fee|spend|betrag|umsatz|importe|montant", re.I)
_ONE_PIECE = re.compile(r"^(price|cost|rate|value|fee)$|unit|each|per\b|average|avg|discount|tax|vat|gst", re.I)
_QUANTITY = re.compile(r"quantit|qty|units?\b|pieces|sold|count|nos?$|menge|cantidad|hours|stock", re.I)
_PERSON = re.compile(r"customer|client|buyer|name|employee|staff|person|seller|member|user|student|kunde", re.I)
_PLACE = re.compile(r"shop|store|branch|city|region|country|state|place|location|area|town|outlet", re.I)
_THING = re.compile(r"item|product|dish|menu|sku|service|article|artikel|goods|model|title", re.I)

# Words that carry no meaning of their own here. Anything else left over is reported.
_STOP = set("""up down a about actually all am an and any anything are as at be been being best but by can come comes could did
do does done each every file for from generally get gets give go goes going got had has have how i if in into is it its
just kind like made make makes many me mine more most much my need no not now of off on one ones only or other our out
overall over per please really same see seem sheet show so some such tell than that the their them then there these they
thing things this those to too up us use usually very want was we well were what whats what's when where which who whose will with
would you your hi hello hey ok okay data spreadsheet table was wise compared compare comparison vs versus between better worse
bring brings brought happen happens happened doing perform performed performing performance find list display calculate
business shop's store's during within across among whole entire far still also amount value number numbers total sum
row rows record records entry entries order orders bill bills transaction transactions sale sales time times date dates
customer customers people person""".split())


class _Text:
    """The question, with each part blanked out once it has been understood."""

    def __init__(self, question: str) -> None:
        text = question.lower().replace("’", "'").replace("best-sell", "best sell")
        self.left = f" {re.sub(r'[?!;:\"()]|,(?![0-9])|[.](?![0-9])', ' ', text)} "

    def take(self, pattern: str) -> Optional[re.Match]:
        m = re.search(pattern, self.left)
        if m:
            self.left = self.left[:m.start()] + " " * (m.end() - m.start()) + self.left[m.end():]
        return m

    def has(self, pattern: str) -> bool:
        return re.search(pattern, self.left) is not None


def _fmt(x: Any) -> str:
    """A number as the page writes it: 1,031 and 48.5. Halves go up."""
    x = float(x)
    if x == int(x):
        return f"{int(x):,}"
    if abs(x) >= 1000:
        return f"{_pct(x):,}"
    return f"{x:,.2f}".rstrip("0").rstrip(".")


def _word(text: str) -> str:
    """A pattern for a name as typed by a person, also in the plural."""
    parts = [re.escape(p) for p in re.split(r"[\s_\-]+", text.lower()) if p]
    return r"(?<![\w])" + r"[\s_\-]+".join(parts) + r"(?:'?s|es)?(?![\w])"


def _shift(d: date, months: int) -> date:
    y, m = divmod(d.year * 12 + d.month - 1 + months, 12)
    return date(y, m + 1, 1)


def _day(d: date) -> str:
    return f"{MONTHS[d.month - 1].title()} {d.day}, {d.year}"


class _File:
    """What can be asked about: the columns, and the values in the text columns."""

    def __init__(self, cur, table: str, columns: list[dict], total: int) -> None:
        self.cur, self.table, self.total = cur, table, total
        whole = {c["name"] for c in columns if "INT" in c["sql_type"].upper()}
        numbers = [c["name"] for c in columns if c["type"] == "number"]
        ids = _identifier_columns(cur, table, numbers, whole, "", [], total) if numbers and total >= 10 else set()
        self.columns = [c["name"] for c in columns]
        self.ids = ids
        self.numbers = [n for n in numbers if n not in ids]
        self.dates = [c["name"] for c in columns if c["type"] == "date"]
        self.texts = [c["name"] for c in columns if c["type"] == "text"]
        # "Total price" before "price": the price of one piece isn't what a sale brought in.
        money = [n for n in self.numbers if _MONEY.search(_plain(n))]
        self.money = next((n for n in money if not _ONE_PIECE.search(_plain(n))), money[0] if money else None)
        self.quantity = next((n for n in self.numbers if _QUANTITY.search(_plain(n)) and n != self.money), None)
        self.values: dict[str, list[str]] = {}
        self.distinct: dict[str, int] = {}
        for name in self.texts:
            rows = cur.execute(
                f"SELECT TRIM({_qi(name)}) v, COUNT(*) c FROM {_qi(table)} WHERE TRIM({_qi(name)}) <> '' "
                f"GROUP BY 1 ORDER BY 2 DESC, 1 LIMIT {MAX_VALUES + 1}").fetchall()
            self.distinct[name] = len(rows)
            if len(rows) <= MAX_VALUES:
                # "Main Street" and "main street" are one shop, under the spelling used most.
                names: dict[str, str] = {}
                for v, _ in rows:
                    names.setdefault(v.lower(), v)
                self.values[name] = list(names.values())
                self.distinct[name] = len(names)
        # Columns that sort rows into groups, not ones that name each row.
        self.groups = [n for n in self.texts if n in self.values and 2 <= self.distinct[n] <= max(3, total / 2)]
        self.things = next((n for n in self.groups if _THING.search(_plain(n))), None)
        self.span: Optional[tuple[date, date]] = None
        if self.dates:
            lo, hi = cur.execute(f"SELECT CAST(MIN({_qi(self.dates[0])}) AS DATE), CAST(MAX({_qi(self.dates[0])}) AS DATE) "
                                 f"FROM {_qi(table)}").fetchone()
            self.span = (lo, hi) if lo else None


def _sorry(message: str, file: _File) -> dict[str, Any]:
    return {"ok": False, "answer": message, "examples": [q for q, _ in _good_questions(file)][:4]}


def _period(q: _Text, file: _File) -> tuple[list[tuple[date, date, str]], Optional[list[int]], Optional[str]]:
    """The times named: whole periods as (from, up to, words), weekdays, and a complaint."""
    if not file.span:
        return [], None, None
    lo, hi = file.span
    spans: list[tuple[date, date, str]] = []

    def month(name: str, year: Optional[str]) -> tuple[date, date, str]:
        n = next(i for i, m in enumerate(MONTHS, 1) if m.startswith(name[:3]))
        # Without a year, the latest one in which the file has that month.
        y = int(year) if year else next((y for y in range(hi.year, lo.year - 1, -1)
                                         if date(y, n, 1) <= hi and _shift(date(y, n, 1), 1) > lo), hi.year)
        return date(y, n, 1), _shift(date(y, n, 1), 1), f"{MONTHS[n - 1].title()} {y}"

    if m := q.take(rf"\b(?:between|from)\s+({_MONTH})\b\s*(\d{{4}})?\s+(?:and|to|till|until)\s+({_MONTH})\b\s*(\d{{4}})?"):
        b = month(m[3], m[4])
        a = month(m[1], m[2] or m[4])
        if a[0] > b[0]:
            a = month(m[1], str(b[0].year - 1))
        return [(a[0], b[1], f"{a[2]} to {b[2]}")], _weekdays(q), None
    if m := q.take(r"\b(\d{4})-(\d\d)-(\d\d)\b"):
        try:
            d = date(int(m[1]), int(m[2]), int(m[3]))
            spans.append((d, d + timedelta(1), _day(d)))
        except ValueError:
            pass
    while m := (q.take(rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?(?P<m>{_MONTH})\b\s*(?P<y>\d{{4}})?")
                or q.take(rf"\b(?P<m>{_MONTH})\s+(\d{{1,2}})(?:st|nd|rd|th)?\b(?!\d)\s*(?P<y>\d{{4}})?")):
        a = month(m["m"], m["y"])
        day = next(int(g) for g in m.groups() if g and g.isdigit() and len(g) <= 2)
        try:
            d = a[0].replace(day=day)
        except ValueError:
            return [], None, f"There is no {day} {a[2]}."
        spans.append((d, d + timedelta(1), _day(d)))
    side = q.take(rf"\b(before|after|since|until)\s+(?=(?:{_MONTH})\b|\d{{4}}\b)")
    # "may" is also an ordinary word, so it needs a hint that a month is meant.
    while m := q.take(rf"(?<=\s)(?!may\s+(?:i|we|be|you|have)\b)({_MONTH})\b\s*(\d{{4}})?"):
        spans.append(month(m[1], m[2]))
    while m := q.take(r"\bq([1-4])\b\s*(\d{4})?"):
        y = int(m[2]) if m[2] else hi.year
        a = date(y, int(m[1]) * 3 - 2, 1)
        spans.append((a, _shift(a, 3), f"Q{m[1]} {y}"))
    while m := q.take(r"\b(?:in|of|for|during|year|and|vs|versus|to)?\s*((?:19|20)\d\d)\b"):
        y = int(m[1])
        spans.append((date(y, 1, 1), date(y + 1, 1, 1), str(y)))
    if side and spans:
        a = spans[0]
        word = side[1]
        spans = [(lo, a[0], f"before {a[2]}") if word == "before" else
                 (lo, a[1], f"until {a[2]}") if word == "until" else
                 (a[1] if word == "after" else a[0], hi + timedelta(1), f"{word} {a[2]}")]

    # "Last month" and the like count back from the last date in the file, not from today:
    # most files stop some days or months ago.
    end = hi + timedelta(1)
    if m := q.take(r"\b(?:last|past|previous|recent)\s+(\d{1,3})\s+(day|week|month|year)s?\b"):
        n = int(m[1])
        start = {"day": end - timedelta(n), "week": end - timedelta(7 * n), "month": _shift(hi, 1 - n), "year": _shift(hi, -12 * n)}[m[2]]
        spans.append((start, end, f"the last {n} {m[2]}{'' if n == 1 else 's'} in the file"))
    this, last = q.take(r"\b(this|current|latest)\s+(month|week|year)\b"), q.take(r"\b(last|previous)\s+(month|week|year)\b")
    for m, back in ((this, 0), (last, 1 if this else 0)):
        if not m:
            continue
        unit = m[2]
        if unit == "month":
            a = _shift(hi, -back)
            spans.append((a, _shift(a, 1), f"{MONTHS[a.month - 1].title()} {a.year}"))
        elif unit == "week":
            spans.append((end - timedelta(7 * (back + 1)), end - timedelta(7 * back), "the week before" if back else "the last 7 days in the file"))
        else:
            spans.append((date(hi.year - back, 1, 1), date(hi.year - back + 1, 1, 1), str(hi.year - back)))
    if q.take(r"\b(today|latest day|last day)\b"):
        spans.append((hi, end, f"{_day(hi)}, the last day in the file"))
    if q.take(r"\byesterday\b"):
        spans.append((hi - timedelta(1), hi, _day(hi - timedelta(1))))
    return list(dict.fromkeys(spans)), _weekdays(q), None


def _weekdays(q: _Text) -> Optional[list[int]]:
    if q.take(r"\bweekends?\b"):
        return [6, 7]  # read as one time, not as two days to compare
    if q.take(r"\bweekdays?\b(?=.*\b(?:vs|only|sales|total)\b)"):
        return [1, 2, 3, 4, 5]
    found = []
    for i, name in enumerate(DAYS, 1):
        while q.take(rf"\b{name}s?\b|\b{name[:3]}\b" if name[:3] not in ("sat", "sun") else rf"\b{name}s?\b"):
            found.append(i)
    return sorted(set(found)) or None


def _nearest(word: str, names: dict[str, Any]) -> Optional[str]:
    """The one name a mistyped word must mean, or None."""
    near = [n for n in names if len(n) >= 4 and _one_letter_apart(word, n)]
    return near[0] if len(near) == 1 else None


def answer(cur, table: str, columns: list[dict], total: int, question: str) -> dict[str, Any]:
    file = _File(cur, table, columns, total)
    return _answer(file, question)


def _answer(file: _File, question: str) -> dict[str, Any]:
    q = _Text(question)
    if not q.left.strip():
        return _sorry("Type a question first.", file)

    # Mistyped names first, so that what follows sees them right.
    names: dict[str, Any] = {}
    for n in file.columns:
        names[_plain(n).lower()] = n
    for vs in file.values.values():
        for v in vs:
            names[v.lower()] = v
    common = _STOP | set("""best worst top bottom biggest largest smallest fewest maximum minimum compare rows orders january"""
                         """ repeated missing weekend weekends weekdays earlier later""".split()) | set(MONTHS) | set(DAYS) | set("""average highest lowest biggest smallest busiest slowest percent percentage share
        month week weekday year trend growing selling seller popular sold sell duplicate duplicates blank blanks different unique
        median least fewest quiet quietest cheapest expensive earned earn spent money count above below under least""".split())
    for w in re.findall(r"[^\W\d_]{3,}", q.left):
        if w not in common and w not in names and w.rstrip("s") not in names and not any(w in n.split() for n in names):
            fixed = _nearest(w, names) or (_nearest(w, {c: c for c in common}) if len(w) > 4 else None)
            if fixed:
                q.left = re.sub(rf"\b{re.escape(w)}\b", fixed, q.left)

    if q.has(r"\bwhy\b"):
        return _sorry("Rowmira can show what changed and where, but not why. Try asking which group changed, or how a month compares with another.", file)
    if q.has(r"\b(predict|forecast|next (?:week|month|year)|tomorrow|will (?:i|we|it|my))\b"):
        return _sorry("Rowmira only works with the rows in your file, so it can't tell the future.", file)
    if q.has(r"\b(duplicates?|repeated|blanks?|missing|empty|mistakes?|errors?|wrong|typos?|clean)\b") and not file.values.get("status"):
        return {"ok": True, "kind": "fix", "reading": "Problems in the file",
                "answer": "Repeated rows, blanks and odd values are listed under Fix it, where you can put them right."}

    # Values in the file: "latte", "main street". The longest first, so "iced coffee"
    # isn't taken for "coffee".
    picked: dict[str, list[str]] = {}
    known = sorted(((v, c) for c, vs in file.values.items() for v in vs), key=lambda p: (-len(p[0]), file.texts.index(p[1])))
    column_words = {_plain(c).lower() for c in file.columns}
    for v, c in known:
        low = v.lower()
        if low in column_words or low in _STOP or low in ("may", "march", "average", "highest", "lowest", "total") or len(low) < 2:
            continue
        if q.take(_word(v)):
            picked.setdefault(c, [])
            if low not in (x.lower() for x in picked[c]):
                picked[c].append(v)

    # Column names, longest first.
    named: list[str] = []
    grouped: list[str] = []   # "by shop", "each shop", "which shop"
    by = r"\b(?:by|per|each|every|for each|across|which|what|whose|wise)\s+(?:of\s+)?(?:the\s+|my\s+)?(?:type of\s+|kind of\s+)?"
    superl = r"(?:(?:top|best|worst|biggest|highest|lowest|most|least|selling|popular|\d+)\s+)*"
    for c in sorted(file.columns, key=lambda c: -len(_plain(c))):
        name = _word(_plain(c))
        if q.has(by + superl + name) or q.has(r"\b(?:top|bottom|best|worst)\s+(?:\d+\s+)?(?:selling\s+)?" + name):
            grouped.append(c)
        if q.take(name):
            named.append(c)
    # "Items" for a column called "item_name", "customer" for "customer_id"
    for c in file.columns:
        if c in named:
            continue
        for part in _plain(c).lower().split():
            if len(part) > 3 and part not in ("name", "date", "number", "code", "type", "total") and q.has(_word(part)):
                if q.has(by + superl + _word(part)):
                    grouped.append(c)
                q.take(_word(part))
                named.append(c)
                break

    spans, weekdays, complaint = _period(q, file)
    if complaint:
        return _sorry(complaint, file)

    # --- what to work out ---
    pricey = q.has(r"\b(cheapest|(?:most |least )?expensive|dearest|costliest)\b")  # about one sale, not all of them added up
    ask_avg = pricey or bool(q.take(r"\b(average|avg|mean|typical|on average|usual)\b"))
    of_rows = q.has(r"\b(?:of|the|most|fewest|more)\s+(?:all\s+|my\s+|the\s+)?(?:rows|orders|bills|records|entries|transactions)\b")
    share = bool(q.take(r"\b(percent(?:age)?|share|proportion|fraction|part of|portion|split|breakdown|distribution)\b|%"))
    different = bool(q.take(r"\b(different|unique|distinct)\b"))
    how_many = bool(q.take(r"\b(how many|number of|count(?: of)?|how often)\b"))
    top_n = q.take(r"\b(?:top|first|best|biggest|highest|largest)\s+(\d{1,3})\b") or q.take(r"\b(\d{1,3})\s+(?:best|top|biggest|highest|largest|most)\b")
    low_n = q.take(r"\b(?:bottom|worst|lowest|smallest)\s+(\d{1,3})\b") or q.take(r"\b(\d{1,3})\s+(?:worst|lowest|smallest)\b")
    busy = q.take(r"\b(busiest|busy|quietest|quiet|slowest|slow)\b")
    lowest = bool(low_n or q.take(r"\b(lowest|least|worst|smallest|fewest|minimum|min|cheapest|least expensive|weakest|bottom|poorest)\b") or (busy and busy[1][0] in "qs"))
    highest = bool(top_n or q.take(r"\b(highest|most|best|biggest|largest|top|maximum|max|expensive|dearest|costliest|strongest|leading|popular|favou?rite)\b") or (busy and not lowest))
    trend = bool(q.take(r"\b(trends?|over time|grow(?:ing|th|n)?|going (?:up|down)|gone (?:up|down)|go(?:es)? (?:up|down)|increas\w*|decreas\w*|declin\w*|improv\w*|dropp?\w*|fall(?:ing|en)?|ris(?:e|en|ing)|chang\w+)\b"))
    sold = bool(q.take(r"\b(sold|sell(?:s|ing|er|ers)?|units|pieces|popular|buy(?:s|ing)?|bought|purchased?)\b"))
    q.take(r"\b(money|earn\w*|income|turnover|revenue|spen[dt]\w*|cash flow|worth)\b") if not file.money or file.money in named else None
    earns = q.take(r"\b(money|earn\w*|income|turnover|revenue|spen[dt]\w*|worth)\b")
    if earns and not file.money:
        return _sorry(f"This file has no column of money, so Rowmira can't tell what was {earns[1]}.", file)
    listing = q.has(r"\b(show|list|see|find|give)\b") and q.has(r"\b(rows?|orders?|bills?|records?|entries|transactions?)\b")

    bounds = []
    for pattern, op, words in ((r"\b(?:over|above|more than|greater than|bigger than|higher than|exceed\w*)\s+[$€£₹]?\s*([\d,]+(?:\.\d+)?)", ">", "over"),
                               (r"\bat least\s+[$€£₹]?\s*([\d,]+(?:\.\d+)?)", ">=", "at least"),
                               (r"\b(?:under|below|less than|smaller than|lower than|cheaper than)\s+[$€£₹]?\s*([\d,]+(?:\.\d+)?)", "<", "under"),
                               (r"\bat most\s+[$€£₹]?\s*([\d,]+(?:\.\d+)?)", "<=", "at most")):
        if m := q.take(pattern):
            bounds.append((op, float(m[1].replace(",", "")), words))

    # Time to group by.
    unit = None
    if m := q.take(r"\b(?:which|what|best|worst|busiest|by|per|each|every|a)?\s*(day of (?:the )?week|week ?day|hour|day|week|month|year|date)s?\b"
                   r"|\b(daily|weekly|monthly|yearly|hourly)\b"):
        w = m[1] or {"daily": "day", "weekly": "week", "monthly": "month", "yearly": "year", "hourly": "hour"}[m[2]]
        unit = "weekday" if "of" in w or w.replace(" ", "") == "weekday" else "day" if w == "date" else w
        if unit == "day" and (busy or highest or lowest) and w != "date":
            unit = "weekday"
    if (unit or trend or spans or weekdays or q.take(r"\bwhen\b")) and not file.span:
        return _sorry("This file has no column of dates, so Rowmira can't answer about time.", file)
    if unit == "hour":
        return _sorry("Rowmira can go by day, week or month, but not by hour yet.", file)

    # What is left must be small words, or it was not understood.
    unknown = [w for w in re.findall(r"[^\W_]+(?:'[a-z]+)?", q.left) if w not in _STOP and not w.isdigit() and len(w) > 1]
    if m := re.search(r"\b(?:in|at|for|from|of|by|did|does|with|about)\s+(?:the\s+|my\s+)?([^\W\d_]{3,})", q.left):
        if m[1] in unknown:
            said_as = next((w for w in re.findall(r"[^\W_]+", question) if w.lower() == m[1]), m[1])
            return _sorry(f"Rowmira can't find “{said_as}” in this file's columns or values.", file)

    # --- the measure ---
    number = next((c for c in named if c in file.numbers), None)
    by_sum = number or (file.quantity if sold and not earns else None) or file.money
    texts = [c for c in named if c in file.texts]
    if number and number in grouped:
        grouped.remove(number)
    group = next((c for c in grouped if c in file.texts), None)
    one_sale = q.has(r"\b(?:sale|order|bill|transaction|purchase|row)\b") and (highest or lowest) and not (named or sold)
    if not group:
        for pattern, kind, what in ((r"\bwho(?:se|m)?\b", _PERSON, "people"), (r"\bwhere\b", _PLACE, "places")):
            if q.has(pattern) and not any(kind.search(_plain(c)) for c in picked):
                group = next((c for c in file.groups if kind.search(_plain(c))), None)
                if not group:
                    return _sorry(f"This file has no column of {what}, so Rowmira can't answer that.", file)
    several = next((c for c, vs in picked.items() if len(vs) > 1), None)
    if not group and not unit:
        group = several
        if not group and share and not picked:
            group = next((c for c in texts if c in file.texts), None)
        if not group and (highest or lowest) and not one_sale and (sold or not number):
            group = next((c for c in texts if c in file.texts), None) or (file.things if sold or not named else None)
    counts = how_many and not (number or (sold and file.quantity)) or bool((busy or of_rows) and not (number or earns or sold))
    if ask_avg and not by_sum:
        return _sorry("This file has no column of numbers to take an average of.", file)

    understood = named or picked or spans or weekdays or unit or bounds or how_many or ask_avg or trend or sold or earns or busy or (file.things and (highest or lowest)) \
        or re.search(r"\b(total|sum|sales?|amount|rows?|orders?|bills?|transactions?|records?)\b", question.lower())
    if not understood or (unknown and not (named or picked)):
        what = f"Rowmira didn't understand “{unknown[0]}”." if unknown else "Rowmira didn't understand that."
        return _sorry(f"{what} Ask about the columns in this file, like {_or([_plain(c) for c in (file.groups + file.numbers + file.dates)[:3]])}.", file)

    # --- filters ---
    where, params, said = [], [], []
    for c, vs in picked.items():
        if share and not group and len(vs) == 1:
            continue
        where.append(f"LOWER(TRIM({_qi(c)})) IN ({', '.join('?' * len(vs))})")
        params += [v.lower() for v in vs]
        if c != group:
            said.append(f"{_plain(c)} is {_or(vs)}")
    d = f"CAST({_qi(file.dates[0])} AS DATE)" if file.span else ""
    by_period = len(spans) > 1 and not unit and not (group and group in grouped)
    if spans:
        where.append("(" + " OR ".join([f"({d} >= ? AND {d} < ?)"] * len(spans)) + ")")
        for a, b, _ in spans:
            params += [a, b]
        if not by_period:
            said.append(" and ".join(s[2] for s in spans))
    if weekdays:
        where.append(f"ISODOW({d}) IN ({', '.join(map(str, weekdays))})")
        if weekdays in ([6, 7], [1, 2, 3, 4, 5]) or len(weekdays) == 1 or group or unit:
            said.append(f"on {'weekends' if weekdays == [6, 7] else 'weekdays' if len(weekdays) == 5 else _or([DAYS[i - 1].title() for i in weekdays])}")
        elif not by_period:
            unit = "weekday"
    if bounds:
        if not by_sum:
            return _sorry("This file has no column of numbers to compare with that.", file)
        for op, n, words in bounds:
            where.append(f"{_qi(by_sum)} {op} ?")
            params.append(n)
            said.append(f"{_plain(by_sum)} {words} {_fmt(n)}")
    cond = (" WHERE " + " AND ".join(where)) if where else ""
    scope = f", {', '.join(said)}" if said else ""
    note = f"Rowmira didn't use “{unknown[0]}”, because it isn't in the file." if unknown else None
    if group and (unit or trend):
        note = f"This goes by {unit or 'time'} only. Rowmira can't split it by {_plain(group)} as well yet."

    def run(sql: str, more: Optional[list] = None, first: Optional[list] = None) -> list[tuple]:
        return file.cur.execute(sql, (first or []) + params + (more or [])).fetchall()

    src = f"FROM {_qi(file.table)}{cond}"
    matched = run(f"SELECT COUNT(*) {src}")[0][0]
    if not matched:
        return {"ok": True, "kind": "number", "answer": "No rows in the file match that.", "reading": f"Rows{scope}", "note": note, "rows": 0}
    ids = lambda order="", n=5: [r[0] for r in run(f"SELECT rowid {src} {order} LIMIT {n}")]  # noqa: E731
    done = lambda **kw: {"ok": True, "note": note, "rows": matched, **kw}  # noqa: E731

    # --- answers ---
    if different or (how_many and texts and not picked and not group and not number and not sold):
        c = next((x for x in texts), None) or (file.things if different else None)
        if c:
            n = run(f"SELECT COUNT(DISTINCT LOWER(TRIM(CAST({_qi(c)} AS VARCHAR)))) {src}")[0][0]
            name = _plain(c)
            proper = {v.lower(): v for v in file.values.get(c, [])}
            top = [(proper.get(r[0], r[0]), r[1]) for r in run(f"SELECT LOWER(TRIM(CAST({_qi(c)} AS VARCHAR))) k, COUNT(*) {src} GROUP BY 1 ORDER BY 2 DESC, 1 LIMIT {MAX_GROUPS + 1}") if r[0]]
            return done(kind="bars", reading=f"How many different values {name} has{scope}", measure="Rows",
                        answer=f"There {'is 1 different value' if n == 1 else f'are {_fmt(n)} different values'} in {name}.",
                        items=[{"label": k, "value": v} for k, v in top[:MAX_GROUPS]], more=max(0, n - MAX_GROUPS))

    if share and picked and not group:
        c, vs = next(iter(picked.items()))
        use = by_sum if (number or earns or (sold and file.quantity)) else None
        val = f"SUM({_qi(use)})" if use else "COUNT(*)"
        got = dict(run(f"SELECT LOWER(TRIM({_qi(c)})), {val} {src} GROUP BY 1"))
        whole, part = sum(float(v or 0) for v in got.values()), float(got.get(vs[0].lower()) or 0)
        if whole <= 0:
            return _sorry("The numbers add up to nothing, so there is no share to work out.", file)
        what = f"the total {_plain(use)}" if use else "all rows"
        return done(kind="share", reading=f"Share of {what} where {_plain(c)} is {vs[0]}{scope}", measure=f"Total {_plain(use)}" if use else "Rows",
                    answer=f"{vs[0]} is {_pct(100 * part / whole)}% of {what}: {_fmt(part)} of {_fmt(whole)}.",
                    items=[{"label": vs[0], "value": part}, {"label": "Everything else", "value": whole - part, "rest": True}])

    how = "avg" if ask_avg else "count" if (counts or not by_sum) else "sum"
    word = {"avg": "average ", "sum": "total ", "count": ""}[how]
    label = "rows" if how == "count" else _plain(by_sum)
    label = re.sub(r"(?i)^total\s+", "", label) if how == "sum" else label
    expr = "COUNT(*)" if how == "count" else f"{'AVG' if how == 'avg' else 'SUM'}({_qi(by_sum)})"
    measure = "Rows" if how == "count" else f"{word.strip().capitalize()} {label}"
    amount = lambda v: _fmt(round(float(v), 2))  # noqa: E731
    if how != "count" and matched >= 20 and not note and not lowest and unit != "weekday" and not one_sale:
        # One slip of the finger (450 for 4.50) can turn an answer round, so say so.
        top, whole = run(f"SELECT MAX({_qi(by_sum)}), SUM(ABS({_qi(by_sum)})) {src}")[0]
        if top and whole and top / whole >= 0.15:
            note = f"One row alone has {amount(top)}, which changes this a lot. Check that it is right."

    if by_period or unit or trend:
        return _over_time(file, run, src, d, expr, how, measure, scope, spans if by_period else [], unit, trend, highest, lowest, done, amount, matched)

    if group:
        rows = run(f"SELECT LOWER(TRIM({_qi(group)})) k, {expr} v {src} GROUP BY 1 HAVING k <> '' AND v IS NOT NULL ORDER BY 2 {'ASC' if lowest else 'DESC'}, 1")
        proper = {v.lower(): v for v in file.values.get(group, [])}
        rows = [(proper.get(k, k), v) for k, v in rows]
        if not rows:
            return _sorry(f"{_plain(group)} is blank in those rows.", file)
        n = int((low_n or top_n)[1]) if (low_n or top_n) else MAX_GROUPS
        whole = sum(float(r[1]) for r in rows)
        items = [{"label": r[0], "value": round(float(r[1]), 2)} for r in rows[:max(1, min(n, 30))]]
        first, name = rows[0], _plain(group)
        can_share = how != "avg" and whole > 0 and all(r[1] >= 0 for r in rows)
        pct = f" ({_pct(100 * float(first[1]) / whole)}% of the total)" if can_share and not picked.get(group) and len(rows) > 1 else ""
        side = "lowest" if lowest else "highest"
        one = "fewest" if lowest else "most"
        if how == "count":
            text = f"{first[0]} has the {one} rows: {amount(first[1])}{pct.replace('the total', 'these rows' if said else 'all rows')}."
        else:
            text = f"{first[0]} has the {side} {word}{label}: {amount(first[1])}{pct}."
        if len(rows) > 1:
            text = (f"{first[0]} and {rows[1][0]} are equal, with {amount(first[1])} each." if float(first[1]) == float(rows[1][1])
                    else f"{text} {rows[1][0]} is next with {amount(rows[1][1])}.")
        return done(kind="share" if share and can_share and len(rows) <= 8 else "bars", answer=text, measure=measure, group=name,
                    reading=f"{measure} for each {name}{scope}, {side} first", items=items, more=max(0, len(rows) - len(items)),
                    share=can_share and len(rows) <= 8, row_ids=[r[0] for r in run(
                        f"SELECT rowid {src}{' AND' if cond else ' WHERE'} LOWER(TRIM({_qi(group)})) = ? LIMIT 5", [first[0].lower()])])

    if (highest or lowest or listing or (bounds and not how_many)) and not how_many and not (ask_avg or (sold and not number)):
        rank = by_sum if (highest or lowest) else None
        if (highest or lowest) and not by_sum:
            return _sorry("Say what should be the highest or lowest, like one of the number columns.", file)
        n = min(int((top_n or low_n)[1]) if (top_n or low_n) else (5 if rank else MAX_ROWS), MAX_ROWS)
        order = f"{'WHERE' if not cond else 'AND'} {_qi(rank)} IS NOT NULL ORDER BY {_qi(rank)} {'ASC' if lowest else 'DESC'}, rowid" if rank else "ORDER BY rowid"
        found = ids(order, n)
        if rank:
            v = run(f"SELECT {'MIN' if lowest else 'MAX'}({_qi(rank)}) {src}")[0][0]
            tied = run(f"SELECT COUNT(*) {src} {'WHERE' if not cond else 'AND'} {_qi(rank)} = ?", [v])[0][0]
            name = None
            if tied == 1 and file.things and file.things not in picked:
                name = file.cur.execute(f"SELECT TRIM({_qi(file.things)}) FROM {_qi(file.table)} WHERE rowid = ?", [found[0]]).fetchone()[0]
            whose = f", in {_fmt(tied)} rows" if tied > 1 else f", for {name}" if name else ""
            note = None if note and note.startswith("One row") else note
            return done(kind="rows", row_ids=found, columns=[rank], reading=f"Rows with the {'lowest' if lowest else 'highest'} {_plain(rank)}{scope}",
                        answer=f"The {'lowest' if lowest else 'highest'} {_plain(rank)} is {amount(v)}{whose}.")
        return done(kind="rows", row_ids=found, columns=[by_sum] if bounds else [*picked], reading=f"Rows{scope}",
                    answer=f"{_fmt(matched)} {'row matches' if matched == 1 else 'rows match'}."
                    + (f" The first {len(found)} are below." if matched > len(found) else ""))

    if (highest or lowest) and not (how_many or ask_avg):
        return _sorry(f"Say which column to rank, like {_or([_plain(c) for c in file.groups[:3]]) or 'one of the number columns'}.", file)
    v = run(f"SELECT {expr} {src}")[0][0]
    if v is None:
        return _sorry(f"{_plain(by_sum)} is blank in those rows.", file)
    if how == "count":
        text = f"{_fmt(matched)} {'row' if matched == 1 else 'rows'}{'' if not said else ' match'}."
    else:
        text = f"The {word}{label} is {amount(v)}" + (f", from {_fmt(matched)} {'row' if matched == 1 else 'rows'}." if matched < file.total else ".")
    return done(kind="number", answer=text, value=round(float(v), 2), measure=measure, reading=f"{measure}{scope}", row_ids=ids())


def _over_time(file, run, src, d, expr, how, measure, scope, spans, unit, trend, highest, lowest, done, amount, matched) -> dict[str, Any]:
    """Answers with time along one side: months, weeks, days, weekdays or named periods."""
    said = (lambda v: f"{amount(v)} {'row' if float(v) == 1 else 'rows'}") if how == "count" else amount
    if spans:
        items = []
        for a, b, words in sorted(spans):
            v = run(f"SELECT {_only(expr, f'{d} >= ? AND {d} < ?')} {src}", first=[a, b])[0][0]
            items.append({"label": words, "value": round(float(v or 0), 2)})
        a, b = items[0], items[-1]
        diff = b["value"] - a["value"]
        change = f" ({_pct(100 * diff / a['value']):+d}%)" if a["value"] else ""
        text = (f"{b['label']} is {'higher' if diff > 0 else 'lower'}: {said(b['value'])}, against {amount(a['value'])} in {a['label']}{change}."
                if diff else f"They are the same: {amount(b['value'])}.")
        if max(x[1] for x in spans) > file.span[1] + timedelta(1) and diff < 0:
            text += f" The file stops on {_day(file.span[1])}, so the later one isn't complete."
        return done(kind="bars", answer=text, reading=f"{measure} in {' and '.join(i['label'] for i in items)}{scope}", measure=measure, items=items, keep=True)

    if unit == "weekday":
        # The middle one of all the Mondays, all the Tuesdays and so on. A plain total is unfair
        # when the file has five Mondays and four Sundays, and one huge order would win its day.
        rows = run(f"SELECT ISODOW({d}) k, {expr} v {src} GROUP BY 1 HAVING k IS NOT NULL AND v IS NOT NULL ORDER BY 1" if how == "avg" else
                   f"SELECT ISODOW(k), MEDIAN(v) FROM (SELECT {d} k, {expr} v {src} GROUP BY 1 HAVING k IS NOT NULL AND v IS NOT NULL) GROUP BY 1 ORDER BY 1")
        if not rows:
            return {"ok": False, "answer": "Those rows have no date.", "examples": []}
        best = (min if lowest else max)(rows, key=lambda r: r[1])
        other = (max if lowest else min)(rows, key=lambda r: r[1])
        what = measure if how == "avg" else f"{measure} on a usual day"
        text = f"{DAYS[best[0] - 1].title()} is the {'lowest' if lowest else 'highest'}: {said(best[1])}{'' if how == 'avg' else ' on a usual ' + DAYS[best[0] - 1].title()}."
        if len(rows) > 1:
            text += f" The {'highest' if lowest else 'lowest'} is {DAYS[other[0] - 1].title()} with {amount(other[1])}."
        return done(kind="bars", answer=text, reading=f"{what}, for each day of the week{scope}", measure=what, keep=True, unit="weekday",
                    mark=DAYS[best[0] - 1].title(), items=[{"label": DAYS[r[0] - 1].title(), "value": round(float(r[1]), 2)} for r in rows])

    lo, hi = run(f"SELECT MIN({d}), MAX({d}) {src}")[0]
    if lo is None:
        return {"ok": False, "answer": "Those rows have no date.", "examples": []}
    days = (hi - lo).days + 1
    unit = unit or ("month" if days > 120 else "week" if days > 28 else "day")
    rows = run(f"SELECT CAST(date_trunc('{unit}', {d}) AS DATE) k, {expr} v {src} GROUP BY 1 HAVING k IS NOT NULL AND v IS NOT NULL ORDER BY 1")
    named = {"day": lambda k: _day(k), "week": lambda k: f"Week of {_day(k)}", "month": lambda k: f"{MONTHS[k.month - 1].title()} {k.year}",
             "year": lambda k: str(k.year)}[unit]
    items = [{"label": named(k), "at": k.isoformat(), "value": round(float(v), 2)} for k, v in rows]
    base = {"kind": "line" if len(items) > 2 else "bars", "reading": f"{measure} for each {unit}{scope}", "measure": measure, "unit": unit, "items": items[-400:], "keep": True}
    if (highest or lowest) and not trend:
        best = (min if lowest else max)(items, key=lambda i: i["value"])
        return done(**base, mark=best["label"], answer=f"{best['label']} is the {'lowest' if lowest else 'highest'}: {said(best['value'])}.")
    if len(items) < 2 or days < 4:
        return done(**base, answer=f"There is only one {unit} to look at: {items[0]['label']}, with {amount(items[0]['value'])}.")
    # First half of the days against the second. Comparing the first and the last month would
    # mislead when the file starts or stops in the middle of one.
    mid = lo + timedelta(days=days // 2)
    start = mid - timedelta(days=days - days // 2) if days % 2 == 0 else lo
    a, b = run(f"SELECT {_only(expr, f'{d} >= DATE {chr(39)}{start}{chr(39)} AND {d} < DATE {chr(39)}{mid}{chr(39)}')}, "
               f"{_only(expr, f'{d} >= DATE {chr(39)}{mid}{chr(39)}')} {src}")[0]
    a, b = float(a or 0), float(b or 0)
    if not a:
        return done(**base, answer=f"The later half has {amount(b)}, and the earlier half has nothing to compare it with.")
    pct = 100 * (b - a) / a
    way = "about the same" if abs(pct) < 5 else "up" if pct > 0 else "down"
    text = (f"{measure} stayed about the same: {amount(a)} in the first half of the dates and {amount(b)} in the second." if way == "about the same"
            else f"{measure} went {way} by {_pct(abs(pct))}%: {amount(a)} in the first half of the dates and {amount(b)} in the second.")
    return done(**base, answer=text)


def _only(expr: str, condition: str) -> str:
    return f"{expr} FILTER (WHERE {condition})"


def _or(words: list[str]) -> str:
    return " or ".join([", ".join(words[:-1]), words[-1]]) if len(words) > 1 else "".join(words)


# --- questions worth asking of this file -----------------------------------------

def _good_questions(file: _File) -> list[tuple[str, str]]:
    """(question, what it is for), most useful first."""
    out = []
    main = file.money or file.quantity or (file.numbers[0] if file.numbers else None)
    name = re.sub(r"(?i)^total\s+", "", _plain(main)) if main else "rows"
    thing = file.things or (file.groups[0] if file.groups else None)
    other = next((g for g in file.groups if g != thing and file.distinct[g] <= 30), None)
    adds_up = bool(main and (_MONEY.search(_plain(main)) or _QUANTITY.search(_plain(main))))
    if thing:
        out.append((f"Which {_plain(thing)} has the {'highest total ' + name if adds_up else 'most rows'}?", "best"))
    if file.span and (file.span[1] - file.span[0]).days >= 13:
        out.append((f"Is {name if adds_up else 'the number of rows'} going up or down?", "trend"))
        out.append((f"Which day of the week has the {'highest ' + name if adds_up else 'most rows'}?", "weekday"))
    if other:
        out.append((f"Which {_plain(other)} has the lowest total {name}?" if adds_up else f"Which {_plain(other)} has the fewest rows?", "worst"))
    if main:
        out.append((f"What is the average {_plain(main)}?", "average"))
        out.append((f"Which rows have the highest {_plain(main)}?", "highest"))
    if other or thing:
        out.append((f"What share of rows does each {_plain(other or thing)} have?", "share"))
    return out


def ideas(cur, table: str, columns: list[dict], total: int) -> list[dict[str, Any]]:
    """Good questions for this file with their answers, leaving out any that don't work."""
    file = _File(cur, table, columns, total)
    out = []
    for question, use in _good_questions(file):
        got = _answer(file, question)
        if got["ok"]:
            out.append({"question": question, "use": use, "answer": got["answer"], "note": got["note"] if use in ("trend", "average") else None})
    return out
