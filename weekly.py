"""The Monday email: what changed last week in a linked sheet.

``digest`` compares the last full week (Monday to Sunday) with the week before,
using plain SQL over the sheet's own rows. ``render`` turns that into a subject,
an HTML body and a plain-text body. Nothing here sends mail or touches the
database: main.py decides who gets one, scripts/send_weekly.py sends it.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from html import escape
from typing import Any, Optional

from insights import _looks_like_id_name, _qi

# India has no daylight saving, so a fixed offset is exact and needs no tz files.
IST = timezone(timedelta(hours=5, minutes=30))
SEND_HOUR = 8            # Monday, India time: nothing is due before this
GIVE_UP_HOUR = 11        # after this, tell the owner the sheet couldn't be read
ROW_COUNT = "__rows__"   # the "number of rows" choice
QUIET_PCT = 10           # smaller changes than this are a quiet week
MAX_GROUPS = 30          # a text column with more values than this isn't a grouping

_MONEY_WORDS = ("revenue", "sales", "amount", "total", "price", "income", "value", "paid")
_DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


# --- choices ---------------------------------------------------------------

def label(metric: str) -> str:
    if metric == ROW_COUNT:
        return "Number of rows"
    text = metric.replace("_", " ").strip()
    return text[:1].upper() + text[1:]


def metric_choices(columns: list[dict]) -> list[dict[str, str]]:
    """What the owner can follow: each number column that isn't an id, or the
    number of rows. The likeliest one (money first) leads, as the default."""
    names = [c["name"] for c in columns if c["type"] == "number" and not _looks_like_id_name(c["name"])]

    def rank(name: str) -> int:
        low = name.lower()
        return next((i for i, w in enumerate(_MONEY_WORDS) if w in low), len(_MONEY_WORDS))

    names.sort(key=rank)
    return [{"value": n, "label": label(n)} for n in [*names, ROW_COUNT]]


def date_column(columns: list[dict]) -> Optional[str]:
    return next((c["name"] for c in columns if c["type"] == "date"), None)


# --- calendar --------------------------------------------------------------

def monday(day: date) -> date:
    return day - timedelta(days=day.weekday())


def next_send(now: datetime) -> date:
    """The Monday a newly switched-on email first arrives."""
    if now.weekday() == 0 and now.hour < GIVE_UP_HOUR:
        return now.date()
    return monday(now.date()) + timedelta(days=7)


# --- numbers ---------------------------------------------------------------

def digest(cur, table: str, columns: list[dict], metric: str, start: date) -> dict[str, Any]:  # noqa: ANN001
    """Compare the week starting on Monday ``start`` with the week before it."""
    when = date_column(columns)
    if when is None:
        raise ValueError("The sheet has no date column.")
    names = {c["name"] for c in columns}
    if metric != ROW_COUNT and metric not in names:
        metric = metric_choices(columns)[0]["value"]
    day = f"CAST({_qi(when)} AS DATE)"
    value = "COUNT(*)" if metric == ROW_COUNT else f"COALESCE(SUM({_qi(metric)}), 0)"
    before = start - timedelta(days=7)
    end = start + timedelta(days=7)
    span = f"{day} >= ? AND {day} < ?"

    got = {r[0]: (float(r[1]), int(r[2])) for r in cur.execute(
        f"SELECT {day}, {value}, COUNT(*) FROM {_qi(table)} WHERE {span} GROUP BY 1", [before, end]
    ).fetchall()}
    days = []
    for i in range(7):
        was = got.get(before + timedelta(days=i), (0.0, 0))
        now = got.get(start + timedelta(days=i), (0.0, 0))
        days.append({"day": _DAYS[i], "was": was[0], "now": now[0], "was_rows": was[1], "now_rows": now[1]})
    was, now = sum(d["was"] for d in days), sum(d["now"] for d in days)
    out: dict[str, Any] = {
        "metric": metric, "start": start, "days": days, "was": was, "now": now,
        "was_rows": sum(d["was_rows"] for d in days), "now_rows": sum(d["now_rows"] for d in days),
        "pct": round((now - was) / was * 100) if was > 0 else None,
        "empty_days": [d["day"] for d in days if d["was_rows"] and not d["now_rows"]],
        "mover": None, "odd": None,
    }
    if out["now_rows"]:
        out["odd"] = _odd_row(cur, table, day, metric, start, end)
        if out["was_rows"]:
            out["mover"] = _mover(cur, table, columns, day, value, before, start, end, now - was)
    return out


def _odd_row(cur, table, day, metric, start, end) -> Optional[dict]:  # noqa: ANN001
    """The week's largest single value, if it is far above what is normal."""
    if metric == ROW_COUNT:
        return None
    col = _qi(metric)
    n, mid, q1, q3 = cur.execute(
        f"SELECT COUNT({col}), MEDIAN({col}), QUANTILE_CONT({col}, 0.25), QUANTILE_CONT({col}, 0.75) "
        f"FROM {_qi(table)} WHERE {day} >= ? AND {day} < ?", [start - timedelta(days=56), end]).fetchone()
    if n < 20 or mid <= 0:
        return None
    top = cur.execute(f"SELECT {col}, {day} FROM {_qi(table)} WHERE {day} >= ? AND {day} < ? "
                      f"AND {col} IS NOT NULL ORDER BY 1 DESC LIMIT 1", [start, end]).fetchone()
    if top is None or float(top[0]) <= max(float(mid) * 5, float(q3) + 3 * float(q3 - q1)):
        return None
    return {"value": float(top[0]), "date": top[1], "usual": float(mid)}


def _mover(cur, table, columns, day, value, before, start, end, change) -> Optional[dict]:  # noqa: ANN001
    """The group (a shop, a product…) that moved the total the most, the same way
    the total went."""
    best = None
    for c in columns:
        if c["type"] != "text" or _looks_like_id_name(c["name"]):
            continue
        col = _qi(c["name"])
        rows = cur.execute(
            f"SELECT {col}, {day} >= ? AS this_week, {value} FROM {_qi(table)} "
            f"WHERE {day} >= ? AND {day} < ? AND {col} IS NOT NULL GROUP BY 1, 2 LIMIT ?",
            [start, before, end, MAX_GROUPS * 2 + 1]).fetchall()
        groups: dict[str, list[float]] = {}
        for name, this_week, total in rows:
            groups.setdefault(str(name), [0.0, 0.0])[int(this_week)] = float(total)
        if not 2 <= len(groups) <= MAX_GROUPS:
            continue
        for name, (was, now) in groups.items():
            diff = now - was
            if diff * change > 0 and (best is None or abs(diff) > abs(best["now"] - best["was"])):
                best = {"column": c["name"], "name": name, "was": was, "now": now}
    if best is None:
        return None
    seen = {r[0] for r in cur.execute(
        f"SELECT DISTINCT {day} FROM {_qi(table)} WHERE {day} >= ? AND {day} < ? "
        f"AND CAST({_qi(best['column'])} AS VARCHAR) = ?", [before, end, best["name"]]).fetchall()}
    best["empty_days"] = [_DAYS[i] for i in range(7)
                          if before + timedelta(days=i) in seen and start + timedelta(days=i) not in seen]
    return best


# --- words -----------------------------------------------------------------
# Every sentence, once per language. Column, shop and product names stay as typed.
# LANGUAGES lists what people can choose: a language goes in only after someone
# who speaks it has read its sentences.

LANGUAGES = {"en": "English", "bn": "বাংলা"}
_BN_DIGITS = str.maketrans("0123456789", "০১২৩৪৫৬৭৮৯")

TEXT: dict[str, dict[str, Any]] = {
    "en": {
        "days": list(_DAYS),
        "short": [d[:3] for d in _DAYS],
        "months": ["January", "February", "March", "April", "May", "June", "July", "August", "September",
                   "October", "November", "December"],
        "and": " and ",
        "rows": "The number of rows",
        "none_head": "No rows from last week",
        "none": "Your sheet has nothing dated {a} to {b}. If you were open, add those days and next Monday's "
                "email will include them.",
        "total_head": "{what}: {now} last week",
        "first": "There is nothing from the week before to compare it with yet.",
        "quiet_head": "A quiet week",
        "quiet": "Nothing unusual happened.",
        "rose_head": "{what} rose {pct}% last week",
        "fell_head": "{what} fell {pct}% last week",
        "same": "The total was {now}, the same as {was} the week before.",
        "up": "The total was {now}, up from {was} the week before.",
        "down": "The total was {now}, down from {was} the week before.",
        "mover_up": "{name} rose the most, from {was} to {now}.",
        "mover_down": "{name} fell the most, from {was} to {now}.",
        "mover_empty": "{name} has no rows for {days}. Was it closed, or is something missing from the sheet?",
        "empty": "There are no rows at all for {days}. Were you closed, or is something missing from the sheet?",
        "odd": "One row is far above the rest: {value} on {date}, when a usual row is about {usual}. Check it. "
               "Without that row, the week's total is {rest}.",
        "day": "Day", "before": "Week before", "last": "Last week", "no_rows": "No rows",
        "span": "{a} to {b}",
        "open": "Open Rowmira",
        "why": "You turned on this Monday email in Rowmira.", "stop": "Unsubscribe",
        "problem_head": "Rowmira couldn't read your sheet",
        "problem": "There is no weekly summary today.",
        "problem_next": "Rowmira will try again next Monday.",
    },
    "bn": {
        "days": ["সোমবার", "মঙ্গলবার", "বুধবার", "বৃহস্পতিবার", "শুক্রবার", "শনিবার", "রবিবার"],
        "short": ["সোম", "মঙ্গল", "বুধ", "বৃহ", "শুক্র", "শনি", "রবি"],
        "months": ["জানুয়ারি", "ফেব্রুয়ারি", "মার্চ", "এপ্রিল", "মে", "জুন", "জুলাই", "আগস্ট", "সেপ্টেম্বর",
                   "অক্টোবর", "নভেম্বর", "ডিসেম্বর"],
        "and": " ও ",
        "rows": "সারির সংখ্যা",
        "none_head": "গত সপ্তাহের কোনও তথ্য নেই",
        "none": "আপনার শিটে {a} থেকে {b} তারিখের কিছু নেই। দোকান খোলা থাকলে ওই দিনগুলো যোগ করুন, "
                "পরের সোমবারের ইমেলে সেগুলো আসবে।",
        "total_head": "গত সপ্তাহে {what}: {now}",
        "first": "তুলনা করার মতো আগের সপ্তাহের কোনও তথ্য এখনও নেই।",
        "quiet_head": "গত সপ্তাহে বড় কোনও বদল নেই",
        "quiet": "অস্বাভাবিক কিছু হয়নি।",
        "rose_head": "গত সপ্তাহে {what} {pct}% বেড়েছে",
        "fell_head": "গত সপ্তাহে {what} {pct}% কমেছে",
        "same": "মোট {now}, আগের সপ্তাহের সমান।",
        "up": "মোট {now}, আগের সপ্তাহে ছিল {was}। অর্থাৎ বেড়েছে।",
        "down": "মোট {now}, আগের সপ্তাহে ছিল {was}। অর্থাৎ কমেছে।",
        "mover_up": "সবচেয়ে বেশি বেড়েছে {name}: {was} থেকে {now}।",
        "mover_down": "সবচেয়ে বেশি কমেছে {name}: {was} থেকে {now}।",
        "mover_empty": "{name}: {days} কোনও সারি নেই। দোকান কি বন্ধ ছিল, নাকি শিটে কিছু বাদ পড়েছে?",
        "empty": "{days} কোনও সারিই নেই। দোকান কি বন্ধ ছিল, নাকি শিটে কিছু বাদ পড়েছে?",
        "odd": "একটি সারি বাকিগুলোর থেকে অনেক বেশি: {date} তারিখে {value}, যেখানে সাধারণত প্রায় {usual} হয়। "
               "একবার দেখে নিন। ওই সারি বাদ দিলে সপ্তাহের মোট {rest}।",
        "day": "দিন", "before": "আগের সপ্তাহ", "last": "গত সপ্তাহ", "no_rows": "সারি নেই",
        "span": "{a} থেকে {b}",
        "open": "Rowmira খুলুন",
        "why": "আপনি Rowmira-তে এই সোমবারের ইমেল চালু করেছেন।", "stop": "ইমেল বন্ধ করুন",
        "problem_head": "Rowmira আপনার শিট পড়তে পারেনি",
        "problem": "তাই আজ সাপ্তাহিক হিসাব নেই। শিটের লিঙ্কটি ঠিক আছে কি না দেখে নিন।",
        "problem_next": "পরের সোমবার Rowmira আবার চেষ্টা করবে।",
    },
    "hi": {
        "days": ["सोमवार", "मंगलवार", "बुधवार", "गुरुवार", "शुक्रवार", "शनिवार", "रविवार"],
        "short": ["सोम", "मंगल", "बुध", "गुरु", "शुक्र", "शनि", "रवि"],
        "months": ["जनवरी", "फ़रवरी", "मार्च", "अप्रैल", "मई", "जून", "जुलाई", "अगस्त", "सितंबर",
                   "अक्टूबर", "नवंबर", "दिसंबर"],
        "and": " और ",
        "rows": "पंक्तियों की संख्या",
        "none_head": "पिछले हफ़्ते का कोई डेटा नहीं है",
        "none": "आपकी शीट में {a} से {b} तक का कुछ नहीं है। अगर दुकान खुली थी, तो वे दिन जोड़ दें, "
                "अगले सोमवार के ईमेल में वे आ जाएँगे।",
        "total_head": "पिछले हफ़्ते {what}: {now}",
        "first": "तुलना करने के लिए उससे पहले के हफ़्ते का डेटा अभी नहीं है।",
        "quiet_head": "पिछले हफ़्ते कोई बड़ा बदलाव नहीं",
        "quiet": "कुछ असामान्य नहीं हुआ।",
        "rose_head": "पिछले हफ़्ते {what}: {pct}% की बढ़त",
        "fell_head": "पिछले हफ़्ते {what}: {pct}% की गिरावट",
        "same": "कुल {now}, उससे पहले के हफ़्ते के बराबर।",
        "up": "कुल {now}, जो उससे पहले के हफ़्ते के {was} से ज़्यादा है।",
        "down": "कुल {now}, जो उससे पहले के हफ़्ते के {was} से कम है।",
        "mover_up": "सबसे ज़्यादा बढ़त {name} में हुई: {was} से {now}।",
        "mover_down": "सबसे ज़्यादा गिरावट {name} में हुई: {was} से {now}।",
        "mover_empty": "{name}: {days} की कोई पंक्ति नहीं है। क्या दुकान बंद थी, या शीट में कुछ छूट गया है?",
        "empty": "{days} की कोई भी पंक्ति नहीं है। क्या दुकान बंद थी, या शीट में कुछ छूट गया है?",
        "odd": "एक पंक्ति बाकी से बहुत ज़्यादा है: {date} को {value}, जबकि आमतौर पर लगभग {usual} होता है। "
               "इसे एक बार देख लें। उस पंक्ति के बिना हफ़्ते का कुल {rest} है।",
        "day": "दिन", "before": "उससे पहले", "last": "पिछला हफ़्ता", "no_rows": "कोई पंक्ति नहीं",
        "span": "{a} से {b}",
        "open": "Rowmira खोलें",
        "why": "आपने Rowmira में यह सोमवार का ईमेल चालू किया है।", "stop": "ईमेल बंद करें",
        "problem_head": "Rowmira आपकी शीट नहीं पढ़ पाया",
        "problem": "इसलिए आज हफ़्ते का हिसाब नहीं है। देख लें कि शीट का लिंक ठीक है।",
        "problem_next": "Rowmira अगले सोमवार फिर कोशिश करेगा।",
    },
}


def _num(x: float, lang: str = "en") -> str:
    text = f"{x:,.0f}" if abs(x) >= 100 or x == int(x) else f"{x:,.2f}"
    if lang == "en":
        return text
    # India groups 12,34,567: the last three digits, then pairs.
    sign, body = ("-", text[1:]) if text.startswith("-") else ("", text)
    whole, _, cents = body.replace(",", "").partition(".")
    head, tail = whole[:-3], whole[-3:]
    pairs = [head[max(0, i - 2):i] for i in range(len(head), 0, -2)][::-1]
    text = sign + ",".join([*pairs, tail]) + (f".{cents}" if cents else "")
    return text.translate(_BN_DIGITS) if lang == "bn" else text


def _date(d: date, lang: str = "en") -> str:
    return f"{_num(d.day, lang)} {TEXT[lang]['months'][d.month - 1]}"


def _list(days: list[str], lang: str) -> str:
    names = [TEXT[lang]["days"][_DAYS.index(d)] for d in days]
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])}{TEXT[lang]['and']}{names[-1]}"


def _one_line(text: str, cap: int) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= cap else text[: cap - 1].rstrip() + "…"


def words(d: dict[str, Any], lang: str = "en") -> tuple[str, list[str]]:
    """The headline and the sentences under it."""
    t = TEXT[lang]

    def num(x: float) -> str:
        return _num(x, lang)

    what = t["rows"] if d["metric"] == ROW_COUNT else _one_line(label(d["metric"]), 40)
    if not d["now_rows"]:
        return t["none_head"], [t["none"].format(a=_date(d["start"], lang),
                                                 b=_date(d["start"] + timedelta(days=6), lang))]
    if not d["was_rows"]:
        head = t["total_head"].format(what=what, now=num(d["now"]))
        lines = [t["first"]]
    else:
        pct, up = d["pct"], d["now"] > d["was"]
        quiet = pct is not None and abs(pct) < QUIET_PCT and not d["empty_days"] and not d["odd"]
        if quiet:
            head = t["quiet_head"]
        elif pct is None or pct == 0:
            head = t["total_head"].format(what=what, now=num(d["now"]))
        else:
            head = t["rose_head" if up else "fell_head"].format(what=what, pct=num(abs(pct)))
        move = "same" if d["now"] == d["was"] else ("up" if up else "down")
        lines = [t[move].format(now=num(d["now"]), was=num(d["was"])) + (f" {t['quiet']}" if quiet else "")]
        m = d["mover"]
        if m and not quiet:
            name = _one_line(m["name"], 60)
            lines.append(t["mover_up" if m["now"] > m["was"] else "mover_down"].format(
                name=name, was=num(m["was"]), now=num(m["now"])))
            alone = [x for x in m["empty_days"] if x not in d["empty_days"]]
            if alone and m["now"] < m["was"]:
                lines.append(t["mover_empty"].format(name=name, days=_list(alone, lang)))
    if d["empty_days"]:
        lines.append(t["empty"].format(days=_list(d["empty_days"], lang)))
    if d["odd"]:
        o = d["odd"]
        lines.append(t["odd"].format(value=num(o["value"]), date=_date(o["date"], lang), usual=num(o["usual"]),
                                     rest=num(d["now"] - o["value"])))
    return head, lines


# --- email -----------------------------------------------------------------

_FONT = "font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Arial,sans-serif;"
_INK, _SOFT, _WAS, _NOW = "#10242a", "#51676d", "#b9ced1", "#0a756c"


def _chart(days: list[dict], lang: str) -> str:
    top = max([max(d["was"], d["now"]) for d in days] + [0])
    if top <= 0:
        return ""

    def bar(v: float, color: str) -> str:
        h = max(round(max(v, 0) / top * 110), 2)
        return (f'<td valign="bottom" style="padding:0 1px"><div style="width:14px;height:{h}px;'
                f'background:{color};border-radius:3px 3px 0 0;font-size:0;line-height:0">&nbsp;</div></td>')

    cells = "".join(
        f'<td align="center" valign="bottom" style="height:112px"><table role="presentation" cellpadding="0" '
        f'cellspacing="0" align="center"><tr>{bar(d["was"], _WAS)}{bar(d["now"], _NOW)}</tr></table></td>'
        for d in days)
    names = "".join(f'<td align="center" style="{_FONT}font-size:13px;color:{_SOFT};padding-top:6px">{short}</td>'
                    for short in TEXT[lang]["short"])
    return (f'<table role="presentation" aria-hidden="true" width="100%" cellpadding="0" cellspacing="0" '
            f'style="margin:24px 0 0;table-layout:fixed"><tr>{cells}</tr><tr>{names}</tr></table>')


def _table(days: list[dict], lang: str) -> str:
    t = TEXT[lang]

    def key(color: str, text: str) -> str:
        return (f'<span style="display:inline-block;width:10px;height:10px;border-radius:3px;background:{color}">'
                f'</span>&nbsp;{text}')

    th = f"{_FONT}font-size:13px;font-weight:600;color:{_SOFT};padding:8px 0;border-bottom:1px solid #d9e3e5;"
    td = f"{_FONT}font-size:15px;color:{_INK};padding:8px 0;border-bottom:1px solid #edf2f3;"

    def cell(v: float, rows: int) -> str:
        return _num(v, lang) if rows else t["no_rows"]

    body = "".join(
        f'<tr><td style="{td}">{t["days"][i]}</td><td align="right" style="{td}">{cell(d["was"], d["was_rows"])}</td>'
        f'<td align="right" style="{td}font-weight:600">{cell(d["now"], d["now_rows"])}</td></tr>' for i, d in enumerate(days))
    return (f'<table width="100%" cellpadding="0" cellspacing="0" style="margin:20px 0 0;border-collapse:collapse">'
            f'<tr><th align="left" style="{th}">{t["day"]}</th><th align="right" style="{th}">{key(_WAS, t["before"])}</th>'
            f'<th align="right" style="{th}">{key(_NOW, t["last"])}</th></tr>{body}</table>')


def _page(head: str, lines: list[str], extra: str, name: str, sub: str, app: str, stop: str, lang: str) -> str:
    t = TEXT[lang]
    paras = "".join(f'<p style="{_FONT}font-size:16px;line-height:1.55;color:{_INK};margin:12px 0 0">{escape(x)}</p>'
                    for x in lines)
    small = f"{_FONT}font-size:13px;line-height:1.5;color:{_SOFT};"
    return f"""<!DOCTYPE html>
<html lang="{lang}"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{escape(head)}</title></head>
<body style="margin:0;padding:0;background:#eef3f4">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#eef3f4"><tr><td align="center" style="padding:24px 12px">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:560px;background:#ffffff;border-radius:16px"><tr><td style="padding:28px 24px">
<img src="{escape(app)}/email-logo.png" width="40" height="40" alt="Rowmira" style="display:block;border:0;border-radius:10px">
<p style="{small}margin:18px 0 0">{escape(name)}{escape(sub)}</p>
<h1 style="{_FONT}font-size:26px;line-height:1.25;color:{_INK};margin:4px 0 0">{escape(head)}</h1>
{paras}{extra}
<p style="margin:28px 0 0"><a href="{escape(app)}" style="{_FONT}display:inline-block;background:#0a756c;color:#ffffff;font-size:16px;font-weight:600;text-decoration:none;padding:12px 22px;border-radius:99px">{t["open"]}</a></p>
</td></tr></table>
<p style="{small}max-width:512px;margin:18px auto 0;text-align:center">{t["why"]} <a href="{escape(stop)}" style="color:{_SOFT}">{t["stop"]}</a></p>
</td></tr></table></body></html>"""


def render(d: dict[str, Any], name: str, app: str, stop: str, lang: str = "en") -> dict[str, str]:
    lang = lang if lang in TEXT else "en"
    t = TEXT[lang]
    name = _one_line(name, 60)
    head, lines = words(d, lang)
    sub = ", " + t["span"].format(a=_date(d["start"], lang), b=_date(d["start"] + timedelta(days=6), lang))
    has_rows = bool(d["now_rows"])
    extra = _chart(d["days"], lang) + _table(d["days"], lang) if has_rows else ""
    plain = [f"{name}{sub}", "", head, "", *lines]
    if has_rows:
        plain += ["", f"{t['day']}: {t['before']}, {t['last']}"]
        plain += [f"{t['days'][i]}: {_num(x['was'], lang) if x['was_rows'] else t['no_rows']}, "
                  f"{_num(x['now'], lang) if x['now_rows'] else t['no_rows']}" for i, x in enumerate(d["days"])]
    plain += ["", f"{t['open']}: {app}", f"{t['stop']}: {stop}"]
    # Sheets opened from a link all start with this name, so it says nothing.
    subject = head if name == "Google Sheet" else f"{head} ({name})"
    return {"subject": subject, "text": "\n".join(plain),
            "html": _page(head, lines, extra, name, sub, app, stop, lang)}


def render_problem(reason: str, name: str, app: str, stop: str, lang: str = "en") -> dict[str, str]:
    """Sent when the sheet couldn't be read, so silence never looks like good news."""
    lang = lang if lang in TEXT else "en"
    t = TEXT[lang]
    name = _one_line(name, 60)
    head = t["problem_head"]
    # The reason comes from the reader in English, so other languages say what to do instead.
    lines = [t["problem"], *([reason] if lang == "en" else []), t["problem_next"]]
    return {"subject": f"{head} ({name})",
            "text": "\n".join([name, "", head, "", *lines, "", f"{t['open']}: {app}", f"{t['stop']}: {stop}"]),
            "html": _page(head, lines, "", name, "", app, stop, lang)}
