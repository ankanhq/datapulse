"""Tests for Evidence Mode.

Two layers:
  * structural tests against the bundled sample dataset (shape of the report,
    score ranges, every claim carries numbers), and
  * evidence-integrity tests against a hand-built dataset with a KNOWN outlier,
    a KNOWN strong correlation and a KNOWN dominant category — proving that the
    rows an insight points at actually satisfy the claim (the core rule: never a
    claim without the computation that backs it).

Run:  pytest -q   (from the backend repo root)
"""

import random
import os
import re
import tempfile
import time
from datetime import date, datetime, timedelta

# Use the small sample file with a tiny cap so the suite is fast and deterministic.
os.environ.setdefault("DATAPULSE_DATA_FILE", "./data_100k.csv")
os.environ.setdefault("DATAPULSE_SAMPLE_ROWS", "3000")
# Auth + persistence config for tests: a known HS256 secret (so we can mint valid
# tokens) and a throwaway SQLite metadata store.
os.environ.setdefault("SUPABASE_JWT_SECRET", "test-jwt-secret-at-least-32-bytes-long-000")
# One test account makes every call, far faster than a person would.
os.environ["DATAPULSE_LOADS_PER_MINUTE"] = os.environ["DATAPULSE_CALLS_PER_MINUTE"] = "100000"
os.environ.setdefault("DATABASE_URL", f"sqlite:///{tempfile.mkdtemp()}/datapulse_test.db")

import jwt
import openpyxl
import pytest
from fastapi.testclient import TestClient

import main
import insights as insights_mod
import weekly

TEST_USER = "user-aaaa-1111"


def _token(sub=TEST_USER, email="a@example.com"):
    """Mint a valid HS256 Supabase-style access token for a user id."""
    return jwt.encode(
        {"sub": sub, "email": email, "aud": "authenticated", "exp": int(time.time()) + 3600},
        os.environ["SUPABASE_JWT_SECRET"], algorithm="HS256",
    )


# TestClient only runs the app's lifespan (which opens the DuckDB connection)
# when used as a context manager, so enter it once for the whole session.
client = None


@pytest.fixture(scope="session", autouse=True)
def _app_lifespan():
    global client
    with TestClient(main.app) as c:
        # Authenticate every request as TEST_USER by default.
        c.headers.update({"Authorization": f"Bearer {_token()}"})
        client = c
        yield

REQUIRED_INSIGHT_KEYS = {
    "id", "title", "category", "explanation", "why_it_matters", "confidence",
    "trust_score", "evidence_rows", "evidence_columns", "supporting_metrics",
    "what_to_check_next",
}


def _load_sample():
    r = client.post("/datasets/sample")
    assert r.status_code == 200, r.text
    return r.json()["dataset_id"]


def _paste(csv_text, name="synthetic"):
    r = client.post("/datasets/text", json={"text": csv_text, "name": name})
    assert r.status_code == 200, r.text
    return r.json()["dataset_id"]


# --------------------------------------------------------------------------
# Structural tests on the real sample dataset.
# --------------------------------------------------------------------------

def test_report_shape_and_scores():
    ds = _load_sample()
    r = client.get(f"/datasets/{ds}/insights", params={"mode": "analyst"})
    assert r.status_code == 200, r.text
    rep = r.json()

    for key in ("summary", "data_quality", "insights", "follow_up_questions"):
        assert key in rep, f"missing top-level key {key}"

    s = rep["summary"]
    assert s["rows"] > 0 and s["columns"] > 0
    assert set(s["column_types"]) and all(v in ("number", "date", "text") for v in s["column_types"].values())

    dq = rep["data_quality"]
    assert "missing_by_column" in dq and "duplicate_rows" in dq and "small_sample_warning" in dq
    assert dq["duplicate_rows"] >= 0

    assert len(rep["insights"]) >= 3
    for ins in rep["insights"]:
        assert REQUIRED_INSIGHT_KEYS <= set(ins), f"insight missing keys: {ins.get('id')}"
        assert 0.0 <= ins["confidence"] <= 1.0
        assert 0 <= ins["trust_score"] <= 100
        assert isinstance(ins["evidence_rows"], list)
        assert all(isinstance(x, int) for x in ins["evidence_rows"])
        # THE core rule: any non-limitation claim must carry the numbers proving it.
        if not ins.get("is_limitation"):
            assert ins["supporting_metrics"], f"{ins['id']} has a claim but no supporting_metrics"


def test_categories_present():
    ds = _load_sample()
    rep = client.get(f"/datasets/{ds}/insights").json()
    cats = {i["category"] for i in rep["insights"]}
    for expected in ("executive_summary", "hidden_patterns", "anomalies",
                     "correlations", "missing_data", "what_changed_most"):
        assert expected in cats, f"category {expected} not produced"


def test_top_insights_ranked(tmp_path):
    # Use the pattern-rich "story" sample so there ARE strong findings to rank.
    # (The uniform-random sample has no real patterns, so it correctly yields the
    # honest "no strong patterns" note instead — see test_top_insights_honest_note.)
    import generate_data

    p = tmp_path / "story.csv"
    generate_data.generate_story(str(p), days=180, seed=7)
    ds = _paste(p.read_text(), name="story")
    rep = client.get(f"/datasets/{ds}/insights").json()
    tops = [i for i in rep["insights"] if i["category"] == "top_insights"]
    assert 1 <= len(tops) <= 3
    ranks = [i["supporting_metrics"]["rank"] for i in tops]
    assert ranks == sorted(ranks) and ranks[0] == 1
    # Fix 2: nothing-burgers never headline — every Top insight beats the trust floor.
    assert all(i["trust_score"] > 20 for i in tops), [(i["title"], i["trust_score"]) for i in tops]


def test_top_insights_honest_note_when_no_strong_pattern():
    # Uniform-random data has no strong pattern; the Top section must say so
    # honestly rather than padding with high-trust "all-clear" non-findings.
    import random

    random.seed(11)
    rows = ["a,b"] + [f"{random.random():.3f},{random.random():.3f}" for _ in range(15)]
    ds = _paste("\n".join(rows))
    rep = client.get(f"/datasets/{ds}/insights").json()
    tops = [i for i in rep["insights"] if i["category"] == "top_insights"]
    assert len(tops) == 1 and tops[0]["is_limitation"] is True
    assert "Nothing strong stood out" in tops[0]["title"]


def test_audience_mode_changes_words_not_math():
    ds = _load_sample()
    a = client.get(f"/datasets/{ds}/insights", params={"mode": "student"}).json()
    b = client.get(f"/datasets/{ds}/insights", params={"mode": "researcher"}).json()
    a_by_id = {i["id"]: i for i in a["insights"]}
    b_by_id = {i["id"]: i for i in b["insights"]}
    common = set(a_by_id) & set(b_by_id)
    assert common
    worded_differently = False
    for iid in common:
        # identical numbers across audiences
        assert a_by_id[iid]["supporting_metrics"] == b_by_id[iid]["supporting_metrics"]
        assert a_by_id[iid]["confidence"] == b_by_id[iid]["confidence"]
        assert a_by_id[iid]["trust_score"] == b_by_id[iid]["trust_score"]
        if (a_by_id[iid]["why_it_matters"] != b_by_id[iid]["why_it_matters"]
                or a_by_id[iid]["explanation"] != b_by_id[iid]["explanation"]):
            worded_differently = True
    assert worded_differently, "audience mode should change wording"


def test_invalid_mode_falls_back():
    ds = _load_sample()
    rep = client.get(f"/datasets/{ds}/insights", params={"mode": "wizard"}).json()
    assert rep["mode"] == "analyst"


# --------------------------------------------------------------------------
# Evidence-integrity tests on a dataset with KNOWN structure.
# --------------------------------------------------------------------------

def _synthetic_csv():
    # 40 rows: y = 2*x (perfect linear) EXCEPT one planted outlier (row x=20 -> y=1000).
    # grp is "A" for 35 rows and "B" for 5 -> A dominates ~87.5%.
    # y is written as a float so it reads as a continuous MEASUREMENT: identifier
    # detection now (correctly) excludes integer sequences/all-distinct integer
    # columns from outlier analysis, and y is the measurement we're outlier-testing.
    lines = ["date,x,y,grp"]
    for i in range(1, 41):
        y = 2.0 * i
        if i == 20:
            y = 1000.0  # planted outlier
        grp = "A" if i <= 35 else "B"
        lines.append(f"2024-01-{i:02d},{i},{y},{grp}")
    return "\n".join(lines)


def test_anomaly_evidence_rows_are_really_outliers():
    ds = _paste(_synthetic_csv())
    rep = client.get(f"/datasets/{ds}/insights").json()
    anomaly = next((i for i in rep["insights"]
                    if i["id"] == "anomaly_y"), None)
    assert anomaly is not None, "expected an outlier insight for column y"
    lo = anomaly["supporting_metrics"]["lower_fence"]
    hi = anomaly["supporting_metrics"]["upper_fence"]
    assert anomaly["evidence_rows"], "outlier insight must cite rows"

    # Pull the exact cited rows and confirm each really is outside the IQR fence.
    ids = ",".join(str(r) for r in anomaly["evidence_rows"])
    rows = client.get(f"/datasets/{ds}/rows", params={"rowids": ids}).json()["data"]
    assert rows, "rows endpoint returned nothing for cited evidence"
    for row in rows:
        yval = float(row["y"])
        assert yval < lo or yval > hi, f"cited row y={yval} is inside the fence [{lo},{hi}]"
    # the planted y=1000 must be among the flagged values
    assert any(float(r["y"]) == 1000.0 for r in rows)


def _clean_linear_csv():
    # y = 2*x with no outliers -> a (near-)perfect positive correlation.
    # Both are floats so they read as continuous MEASUREMENTS: identifier
    # detection excludes integer id/index/sequence columns from correlation, and
    # here x and y are the two measurements whose relationship we're testing.
    lines = ["x,y,grp"]
    for i in range(1, 41):
        lines.append(f"{float(i)},{float(2*i)},{'A' if i <= 35 else 'B'}")
    return "\n".join(lines)


def test_correlation_is_real_and_strong():
    ds = _paste(_clean_linear_csv())
    rep = client.get(f"/datasets/{ds}/insights").json()
    corr = next((i for i in rep["insights"] if i["id"] == "correlation_top"), None)
    assert corr is not None
    r = corr["supporting_metrics"]["pearson_r"]
    # y is exactly 2*x -> a perfect positive linear correlation.
    assert r > 0.99, f"expected near-perfect correlation, got {r}"
    assert corr["supporting_metrics"]["n"] == 40
    assert corr["evidence_rows"]


def test_concentration_matches_dominant_group():
    ds = _paste(_synthetic_csv())
    rep = client.get(f"/datasets/{ds}/insights").json()
    conc = next((i for i in rep["insights"] if i["id"] == "concentration_grp"), None)
    assert conc is not None, "expected a concentration insight for grp"
    assert conc["supporting_metrics"]["dominant_value"] == "A"
    assert conc["supporting_metrics"]["share_pct"] > 40
    # every cited row should actually belong to the dominant group
    ids = ",".join(str(r) for r in conc["evidence_rows"])
    rows = client.get(f"/datasets/{ds}/rows", params={"rowids": ids}).json()["data"]
    assert rows and all(r["grp"] == "A" for r in rows)


# --------------------------------------------------------------------------
# "So what" interpretation layer: comparative leader framing + time patterns.
# --------------------------------------------------------------------------

def _leader_weekday_csv():
    """A crafted dataset with a CLEAR leader ('Alpha', also #1 overall, surging in
    the later half) and a strong WEDNESDAY skew, spanning multiple months — so the
    leader-framing clause, the runner-up clause and the busiest-weekday insight all
    fire deterministically."""
    import datetime as _dt

    lines = ["date,product"]
    start = _dt.date(2026, 1, 5)  # a Monday
    for wk in range(12):          # 12 weeks -> spans Jan, Feb, Mar
        for dow in range(7):
            d = start + _dt.timedelta(days=wk * 7 + dow)
            alpha_n = 2 if wk < 6 else 6  # Alpha surges in the later half
            for _ in range(alpha_n):
                lines.append(f"{d.isoformat()},Alpha")
            for _ in range(2):            # Beta stays flat
                lines.append(f"{d.isoformat()},Beta")
            if d.weekday() == 2:          # Wednesday spike (all Alpha)
                for _ in range(12):
                    lines.append(f"{d.isoformat()},Alpha")
    return "\n".join(lines)


def test_leader_framing_clause_and_metrics():
    ds = _paste(_leader_weekday_csv(), name="leader_weekday")
    insights = client.get(f"/datasets/{ds}/insights", params={"mode": "founder"}).json()["insights"]

    # Part 1a: the biggest-mover card frames the leader against the runner-up.
    wc = next((i for i in insights if i["id"] == "what_changed"), None)
    assert wc is not None and not wc["is_limitation"]
    m = wc["supporting_metrics"]
    assert m["second_label"] == "Beta"
    assert m["leader_total"] > m["second_total"] > 0
    assert m["lead_pct"] > 0
    assert "has the most rows overall" in wc["explanation"] and "Beta" in wc["explanation"]

    # Part 1b: the concentration card names the runner-up with its real share.
    conc = next((i for i in insights if i["id"] == "concentration_product"), None)
    assert conc is not None
    assert conc["supporting_metrics"]["runner_up"] == "Beta"
    assert "and 26% have Beta" in conc["explanation"]


def test_busiest_weekday_insight():
    ds = _paste(_leader_weekday_csv(), name="leader_weekday")
    insights = client.get(f"/datasets/{ds}/insights", params={"mode": "founder"}).json()["insights"]

    tp = next((i for i in insights if i["id"] == "time_pattern"), None)
    assert tp is not None and not tp["is_limitation"]
    assert tp["category"] == "hidden_patterns"  # reuses an existing key (no FE change)
    sm = tp["supporting_metrics"]
    assert sm["busiest_weekday"] == "Wednesday"
    assert sm["busiest_weekday_pct"] > sm["even_day_pct"]
    assert sm["peak_month"] is not None  # data spans >= 2 months
    # plain, meaning-first, real weekday name (never an index)
    assert "Wednesday" in tp["explanation"] and "busiest" in tp["explanation"].lower()
    assert tp["evidence_columns"] == ["date"]
    assert tp["evidence_rows"]


def test_time_pattern_technical_clause_only_for_technical_modes():
    ds = _paste(_leader_weekday_csv(), name="leader_weekday")
    founder = client.get(f"/datasets/{ds}/insights", params={"mode": "founder"}).json()["insights"]
    analyst = client.get(f"/datasets/{ds}/insights", params={"mode": "analyst"}).json()["insights"]
    f_tp = next(i for i in founder if i["id"] == "time_pattern")
    a_tp = next(i for i in analyst if i["id"] == "time_pattern")
    # identical numbers across audiences; only the wording changes
    assert f_tp["supporting_metrics"] == a_tp["supporting_metrics"]
    assert f_tp["confidence"] == a_tp["confidence"]
    assert f_tp["trust_score"] == a_tp["trust_score"]
    assert "even day" not in f_tp["explanation"]   # plain audience: no technical clause
    assert "even day" in a_tp["explanation"]        # analyst: one technical clause


def test_flat_weekday_emits_no_time_pattern():
    # Perfectly even weekdays (one row per day) must NOT invent a busiest-weekday card.
    import datetime as _dt

    start = _dt.date(2026, 1, 5)
    lines = ["date,product"]
    for i in range(140):  # 20 full weeks -> each weekday appears exactly 20 times
        d = start + _dt.timedelta(days=i)
        lines.append(f"{d.isoformat()},Alpha")
    ds = _paste("\n".join(lines), name="flat_week")
    insights = client.get(f"/datasets/{ds}/insights").json()["insights"]
    assert not any(i["id"] == "time_pattern" for i in insights)


# --------------------------------------------------------------------------
# Plain-language "key takeaways" digest (additive top-level field).
# --------------------------------------------------------------------------

# Terms that must never leak into a plain-language takeaway, even in analyst mode
# (which appends a technical "(slope … R²…)" clause to explanation).
_DIGEST_BANNED = ("slope", "R²", "R^2", "IQR", "Pearson")


def test_key_takeaways_digest_is_clean(tmp_path):
    import generate_data

    p = tmp_path / "story.csv"
    generate_data.generate_story(str(p), days=180, seed=7)
    ds = _paste(p.read_text(), name="story")
    # Analyst mode is the strict case: explanations carry a trailing technical
    # clause, and the digest must strip it.
    rep = client.get(f"/datasets/{ds}/insights", params={"mode": "analyst"}).json()

    assert "key_takeaways" in rep
    kts = rep["key_takeaways"]
    assert 0 < len(kts) <= 3, "story sample should yield a non-empty digest"

    report_ids = {i["id"] for i in rep["insights"]}
    for kt in kts:
        assert {"rank", "source_insight", "text"} <= set(kt)
        assert isinstance(kt["rank"], int) and isinstance(kt["source_insight"], str)
        assert kt["source_insight"] in report_ids
        text = kt["text"]
        assert text and isinstance(text, str)
        assert "\n" not in text, "each takeaway must be a single line"
        for word in _DIGEST_BANNED:
            assert word not in text, f"digest leaked {word!r}: {text!r}"
        # no trailing "(...)" technical parenthetical survived the strip
        assert not re.search(r"\([^()]*\)\s*$", text), f"digest kept a trailing clause: {text!r}"
    # ranks are 1..n, in order
    assert [k["rank"] for k in kts] == list(range(1, len(kts) + 1))


def test_key_takeaways_matches_across_modes(tmp_path):
    # The digest is the plain meaning, so it must be identical regardless of the
    # audience mode (which only changes the technical clause we strip off).
    import generate_data

    p = tmp_path / "story.csv"
    generate_data.generate_story(str(p), days=180, seed=7)
    ds = _paste(p.read_text(), name="story")
    a = client.get(f"/datasets/{ds}/insights", params={"mode": "founder"}).json()["key_takeaways"]
    b = client.get(f"/datasets/{ds}/insights", params={"mode": "analyst"}).json()["key_takeaways"]
    assert a and a == b


def test_key_takeaways_empty_when_no_strong_pattern():
    # Uniform-random data has no strong finding -> the honest "no strong patterns"
    # path fires and the digest is empty (the frontend hides the block).
    import random

    random.seed(11)
    rows = ["a,b"] + [f"{random.random():.3f},{random.random():.3f}" for _ in range(15)]
    ds = _paste("\n".join(rows))
    rep = client.get(f"/datasets/{ds}/insights").json()
    assert rep["key_takeaways"] == []


# --------------------------------------------------------------------------
# Copy polish: number formatting, pluralization, outlier phrasing, multiples,
# rare-but-real, generic date wording.
# --------------------------------------------------------------------------

def _multi_outlier_csv():
    """60 tightly-clustered values plus 3 huge extremes -> a multi-outlier card
    whose numbers exercise thousands separators."""
    lines = ["id,v"]
    for i in range(60):
        lines.append(f"{i},{100 + i % 5}")
    for j, val in enumerate([9000, 9500, 10000]):
        lines.append(f"{200 + j},{val}")
    return "\n".join(lines)


def _big_lead_csv():
    """'Alpha' both surges most AND towers over 'Beta' overall, so the leader gap
    exceeds 200% and must read as a multiple ('about 9× ahead')."""
    import datetime as _dt

    lines = ["date,product"]
    start = _dt.date(2026, 1, 5)
    for wk in range(8):
        for dow in range(7):
            d = start + _dt.timedelta(days=wk * 7 + dow)
            for _ in range(3 if wk < 4 else 15):
                lines.append(f"{d.isoformat()},Alpha")
            lines.append(f"{d.isoformat()},Beta")
    return "\n".join(lines)


def _renamed_date_trend_csv():
    """A ramping daily volume over a date column NOT named 'date' (here 'day')."""
    import datetime as _dt

    start = _dt.date(2026, 1, 1)
    lines = ["day,v"]
    for d in range(60):
        day = (start + _dt.timedelta(days=d)).isoformat()
        for _ in range(max(1, int(2 + 0.5 * d))):
            lines.append(f"{day},{d}")
    return "\n".join(lines)


def test_number_formatting_and_no_pluralize_on_story(tmp_path):
    # Analyst mode is strictest: explanations also carry the technical clause.
    import generate_data

    p = tmp_path / "story.csv"
    generate_data.generate_story(str(p), days=180, seed=7)
    ds = _paste(p.read_text(), name="story")
    rep = client.get(f"/datasets/{ds}/insights", params={"mode": "analyst"}).json()

    saw_grouped = False
    for ins in rep["insights"]:
        for field in (ins["title"], ins["explanation"]):
            assert "(s)" not in field, f"pluralize marker leaked: {field!r}"
            # the raw float that motivated _fmt must never reach the copy
            assert "500000.0" not in field, f"unformatted number leaked: {field!r}"
            if re.search(r"\d{1,3},\d{3}", field):
                saw_grouped = True
    # the story sample has thousands-scale counts, so at least one card must show
    # a thousands-separated number — proof _fmt is actually applied.
    assert saw_grouped, "expected a thousands-separated number somewhere in the copy"

    # the digest is built from explanations, so it inherits the formatting.
    for kt in rep["key_takeaways"]:
        assert "500000.0" not in kt["text"]
        assert "(s)" not in kt["text"]


def test_single_outlier_phrasing():
    ds = _paste(_synthetic_csv())
    ins = client.get(f"/datasets/{ds}/insights").json()["insights"]
    an = next(i for i in ins if i["id"] == "anomaly_y")
    assert an["title"] == "1 odd value in y"          # no "(s)", singular
    assert an["supporting_metrics"]["outlier_count"] == 1
    # one value: stated directly, never "they range X–X"
    assert "One y value" in an["explanation"]
    assert "values are far from the rest" not in an["explanation"]
    assert "while most are between" in an["explanation"]
    assert "1,000" in an["explanation"]                 # thousands separator


def test_multiple_outliers_keep_a_range():
    ds = _paste(_multi_outlier_csv())
    ins = client.get(f"/datasets/{ds}/insights").json()["insights"]
    an = next(i for i in ins if i["id"] == "anomaly_v")
    assert an["title"] == "3 odd values in v"          # no "(s)", plural
    assert an["supporting_metrics"]["outlier_count"] == 3
    # multiple outliers keep a range, formatted with thousands separators
    assert "values are far from the rest" in an["explanation"]
    assert "9,000 to 10,000" in an["explanation"]


def test_big_lead_reads_as_a_multiple():
    ds = _paste(_big_lead_csv())
    ins = client.get(f"/datasets/{ds}/insights", params={"mode": "founder"}).json()["insights"]
    wc = next(i for i in ins if i["id"] == "what_changed")
    lead_pct = wc["supporting_metrics"]["lead_pct"]
    assert lead_pct > 200                                # exact percent kept in metrics
    assert "9 times as many as Beta" in wc["explanation"]
    # the raw ">200%" figure must NOT appear as the lead in the copy
    assert f"{round(lead_pct)}% ahead" not in wc["explanation"]


def test_generic_date_column_wording(tmp_path):
    import generate_data

    # Column literally named "date": neutral subject, not "Your date activity".
    p = tmp_path / "story.csv"
    generate_data.generate_story(str(p), days=180, seed=7)
    ds = _paste(p.read_text(), name="story")
    ins = client.get(f"/datasets/{ds}/insights").json()["insights"]
    trend = next(i for i in ins if i["id"] == "trend")
    assert "rows per day" in trend["explanation"]
    assert "Your date activity" not in trend["explanation"]

    # A differently-named date column keeps the possessive "Your {name} activity".
    ds2 = _paste(_renamed_date_trend_csv(), name="renamed_date")
    ins2 = client.get(f"/datasets/{ds2}/insights").json()["insights"]
    trend2 = next(i for i in ins2 if i["id"] == "trend")
    assert "rows per day" in trend2["explanation"]


def test_small_sample_flagged_and_limitations_honest():
    # 3 rows; floats so a/b read as measurements (integer sequences would now be
    # flagged as identifiers and excluded, leaving no column to decline on).
    tiny = "a,b\n1.0,2.0\n3.0,4.0\n5.0,6.0\n"  # 3 rows
    ds = _paste(tiny)
    rep = client.get(f"/datasets/{ds}/insights").json()
    assert rep["data_quality"]["small_sample_warning"]["triggered"] is True
    # with 3 rows, outlier detection must decline rather than invent outliers
    anomaly = next((i for i in rep["insights"] if i["category"] == "anomalies"), None)
    assert anomaly is not None and anomaly["is_limitation"] is True


def test_filters_change_scope():
    ds = _paste(_synthetic_csv())
    full = client.get(f"/datasets/{ds}/insights").json()["summary"]["rows"]
    filt = client.get(
        f"/datasets/{ds}/insights",
        params={"filters": '[{"col":"grp","op":"eq","value":"B"}]'},
    ).json()["summary"]["rows"]
    assert filt == 5 and filt < full


def test_rows_endpoint_preserves_order_and_shape():
    ds = _paste(_synthetic_csv())
    rows = client.get(f"/datasets/{ds}/rows", params={"rowids": "5,1,3"}).json()["data"]
    assert [r["__rowid"] for r in rows] == [5, 1, 3]
    assert all("x" in r and "y" in r for r in rows)


# --------------------------------------------------------------------------
# Direct unit test of the formulas (no HTTP).
# --------------------------------------------------------------------------

# --------------------------------------------------------------------------
# Regression: NON-sample schemas must return HTTP 200 (never 500/503).
# These are the exact shapes that crashed the insights worker before the fix.
# --------------------------------------------------------------------------

def _sales_csv():
    # DATE column named 'order_date' (NOT 'timestamp'); this is the shape that
    # 503'd — DuckDB DATE arithmetic in what_changed_most. 30 rows, 2 numerics.
    rows = ["order_date,product,region,units,revenue"]
    prods, regs = ["Widget", "Gadget", "Gizmo"], ["North", "South", "East", "West"]
    for i in range(30):
        rows.append(f"2024-{1 + i // 28:02d}-{1 + i % 28:02d},{prods[i % 3]},{regs[i % 4]},{i + 1},{(i + 1) * 12.5}")
    return "\n".join(rows)

def _nodate_csv():
    rows = ["product,region,units,revenue"]
    for i in range(30):
        rows.append(f"{'ABC'[i % 3]},{'NS'[i % 2]},{i + 1},{(i + 1) * 3.0}")
    return "\n".join(rows)

def _onlytext_csv():
    rows = ["product,region,status"]
    for i in range(30):
        rows.append(f"{'ABC'[i % 3]},{'NS'[i % 2]},{'ok' if i % 2 else 'bad'}")
    return "\n".join(rows)

def _tiny_csv():
    return "a,b\n1,2\n3,4\n5,6\n"

def _singlecat_csv():
    rows = ["category,uid,amount"]
    for i in range(40):
        rows.append(f"OnlyOne,user_{i},{(i % 10) + 1.5}")
    return "\n".join(rows)

def _messy_csv():
    # duplicate header 'name' + an all-empty column
    rows = ["name,name,empty,val"]
    for i in range(25):
        rows.append(f"x{i},y{i},,{(i % 9) + 1}")
    return "\n".join(rows)


ALL_SCHEMAS = {
    "sales_date_col": _sales_csv,
    "no_date": _nodate_csv,
    "only_text": _onlytext_csv,
    "tiny_3_rows": _tiny_csv,
    "single_category": _singlecat_csv,
    "messy_dupe_headers_nulls": _messy_csv,
}


@pytest.mark.parametrize("name", list(ALL_SCHEMAS))
@pytest.mark.parametrize("mode", ["analyst", "student", "founder", "manager", "researcher"])
def test_insights_never_500s_on_any_schema(name, mode):
    ds = _paste(ALL_SCHEMAS[name]())
    r = client.get(f"/datasets/{ds}/insights", params={"mode": mode})
    assert r.status_code == 200, f"{name}/{mode} -> {r.status_code}: {r.text[:300]}"
    rep = r.json()
    # valid, complete structure
    for key in ("summary", "data_quality", "insights", "follow_up_questions"):
        assert key in rep, f"{name}: missing {key}"
    assert isinstance(rep["insights"], list) and len(rep["insights"]) >= 1
    for ins in rep["insights"]:
        assert REQUIRED_INSIGHT_KEYS <= set(ins), f"{name}: insight missing keys"
        assert 0.0 <= ins["confidence"] <= 1.0
        assert 0 <= ins["trust_score"] <= 100
        assert all(isinstance(x, int) for x in ins["evidence_rows"])
        # critical rule: any *claim* (non-limitation) carries the numbers proving it
        if not ins.get("is_limitation"):
            assert ins["supporting_metrics"], f"{name}: claim without supporting_metrics ({ins['id']})"


def test_sales_date_schema_is_the_regression_and_computes_what_changed():
    # The exact reproducer: a DATE column not named 'timestamp' must not 503, and
    # what_changed_most must actually compute (not just degrade to a limitation).
    ds = _paste(_sales_csv() + "\n2024-02-20,Widget,North,5,60" * 40)
    r = client.get(f"/datasets/{ds}/insights", params={"mode": "founder"})
    assert r.status_code == 200
    insights = r.json()["insights"]
    wc = [i for i in insights if i["category"] == "what_changed_most" and not i["is_limitation"]]
    assert wc, "what_changed_most should compute on a real DATE column"
    m = wc[0]["supporting_metrics"]
    assert "midpoint" in m and m["first_half_rows"] + m["second_half_rows"] > 0
    assert wc[0]["evidence_rows"], "the what-changed claim must cite rows"


def test_endpoint_returns_200_even_if_a_section_raises(monkeypatch):
    # Force one section to blow up; the endpoint must still return 200 with a
    # clearly-labelled limitation for that section (never a 500/503).
    import insights as ins_mod

    def boom(*a, **k):
        raise RuntimeError("injected failure")

    monkeypatch.setattr(ins_mod, "_correlation_insights", boom)
    ds = _paste(_sales_csv())
    r = client.get(f"/datasets/{ds}/insights")
    assert r.status_code == 200
    corr = [i for i in r.json()["insights"] if i["category"] == "correlations"]
    assert corr and corr[0]["is_limitation"] is True


def test_story_sample_shows_strong_evidence_cards(tmp_path):
    # The built-in "story" sample must produce strong cards on first click:
    # an upward volume trend, a busiest-weekday pattern, a dominant category, and
    # one obvious outlier.
    import generate_data

    p = tmp_path / "story.csv"
    generate_data.generate_story(str(p), days=180, seed=7)
    ds = _paste(p.read_text(), name="story")
    rep = client.get(f"/datasets/{ds}/insights").json()

    real = [i for i in rep["insights"] if not i.get("is_limitation")]
    hidden = [i for i in real if i["category"] == "hidden_patterns"]
    anomalies = [i for i in real if i["category"] == "anomalies"]

    # The weekday skew (WEDNESDAY_FACTOR) honestly lowers the daily-count trend R²,
    # so the trend is no longer "very consistent" — but it is still a real, upward
    # DIRECTION. Assert direction + a non-zero confidence, not a high R².
    trend = [i for i in hidden if "over time" in i["title"]]
    assert trend, "expected a trend card"
    assert trend[0]["supporting_metrics"]["direction"] == "increasing"
    assert trend[0]["confidence"] > 0, "the upward trend should carry some confidence"
    assert "More rows per day" in trend[0]["title"]

    # ...and that skew must surface as a confident busiest-weekday insight.
    weekday = [i for i in hidden if i["id"] == "time_pattern"]
    assert weekday and not weekday[0].get("is_limitation"), "expected a busiest-weekday insight"
    assert weekday[0]["supporting_metrics"]["busiest_weekday"] == "Wednesday"
    assert weekday[0]["confidence"] >= 0.7, "the Wednesday skew should read as high-confidence"
    assert "Wednesday" in weekday[0]["explanation"]

    concentration = [i for i in hidden if i["title"].startswith("Most common")]
    assert concentration and concentration[0]["confidence"] >= 0.4, "expected a dominant-category card"

    outlier = [i for i in anomalies if "odd value" in i["title"] and "revenue" in i["title"]]
    assert outlier, "expected an outlier card on revenue"
    assert outlier[0]["supporting_metrics"]["outlier_count"] == 1, "expected exactly one obvious outlier"
    # A single, high-trust extreme must be flagged rare-but-real (not "probably wrong").
    assert outlier[0]["supporting_metrics"].get("rare_but_real") is True
    assert "while most are between" in outlier[0]["explanation"]


def test_chart_time_series_split_by(tmp_path):
    # A split-by time series returns one aligned series per category value.
    import generate_data

    p = tmp_path / "story.csv"
    generate_data.generate_story(str(p), days=180, seed=7)
    ds = _paste(p.read_text(), name="story")

    r = client.get(f"/datasets/{ds}/chart", params={
        "chart_type": "time_series", "column": "date", "agg": "avg",
        "y_column": "revenue", "split_by": "product_line", "interval": "month",
    })
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["split_by"] == "product_line"
    assert len(body["labels"]) > 0
    assert len(body["series"]) >= 2
    for s in body["series"]:
        assert "key" in s and len(s["values"]) == len(body["labels"])


def test_chart_time_series_without_split_is_unchanged(tmp_path):
    import generate_data

    p = tmp_path / "story.csv"
    generate_data.generate_story(str(p), days=120, seed=3)
    ds = _paste(p.read_text(), name="story")

    r = client.get(f"/datasets/{ds}/chart", params={
        "chart_type": "time_series", "column": "date", "agg": "count", "interval": "month",
    })
    assert r.status_code == 200, r.text
    body = r.json()
    assert "data" in body and "series" not in body
    assert all({"time", "value"} <= set(pt) for pt in body["data"])


import contextlib
import csv
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


@contextlib.contextmanager
def _csv_server(state):
    """A tiny localhost HTTP server serving CSV from a mutable ``state`` dict
    ({"body": str, "ctype": str}), so tests can exercise fetch + refresh."""
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = state["body"].encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", state.get("ctype", "text/csv"))
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):  # keep test output quiet
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}/data.csv"
    finally:
        srv.shutdown()


def test_url_dataset_loads_refreshes_and_supports_evidence(monkeypatch):
    # The local test server is on loopback, which the SSRF guard blocks by design;
    # neutralise just that check so we can exercise the real fetch/parse/refresh.
    monkeypatch.setattr(main, "_reject_if_private", lambda host: None)

    v1 = "date,product,region,units,revenue\n" + "\n".join(
        f"2025-01-{1 + i % 28:02d},Widget,North,{i + 1},{(i + 1) * 10}" for i in range(40)
    )
    state = {"body": v1, "ctype": "text/csv"}
    with _csv_server(state) as url:
        r = client.post("/datasets/url", json={"url": url, "name": "Google Sheet"})
        assert r.status_code == 200, r.text
        body = r.json()
        ds = body["dataset_id"]
        assert body["source"] == "url"
        assert body["source_url"] == url
        assert body["row_count"] == 40
        assert {c["name"] for c in body["columns"]} == {"date", "product", "region", "units", "revenue"}

        # Evidence Mode works on a URL-backed dataset.
        assert client.get(f"/datasets/{ds}/insights").status_code == 200

        # Refresh re-pulls the latest data in place (same id, new row count).
        state["body"] = v1 + "\n" + "\n".join(
            f"2025-02-{1 + i % 28:02d},Gadget,South,{i + 1},{(i + 1) * 20}" for i in range(20)
        )
        r2 = client.post(f"/datasets/{ds}/refresh")
        assert r2.status_code == 200, r2.text
        assert r2.json()["dataset_id"] == ds
        assert r2.json()["row_count"] == 60


def test_url_rejects_private_address():
    # Loopback must be refused by the SSRF guard (no monkeypatch here).
    r = client.post("/datasets/url", json={"url": "http://127.0.0.1:9/x.csv"})
    assert r.status_code == 400
    assert "private" in r.json()["detail"].lower() or "local" in r.json()["detail"].lower()


def test_url_rejects_non_http_scheme():
    r = client.post("/datasets/url", json={"url": "file:///etc/passwd"})
    assert r.status_code == 400


def test_url_rejects_html_response(monkeypatch):
    monkeypatch.setattr(main, "_reject_if_private", lambda host: None)
    state = {"body": "<html><body>not csv</body></html>", "ctype": "text/html"}
    with _csv_server(state) as url:
        r = client.post("/datasets/url", json={"url": url})
        assert r.status_code == 400
        assert "csv" in r.json()["detail"].lower()


def test_refresh_rejects_non_url_dataset():
    ds = _paste("a,b\n1,2\n3,4\n")
    r = client.post(f"/datasets/{ds}/refresh")
    assert r.status_code == 400


def test_ssrf_guard_unwraps_nat64(monkeypatch):
    # On NAT64/IPv6-only networks a public IPv4 host resolves to a 64:ff9b::/96
    # address; the guard must unwrap it and allow the (public) embedded IPv4,
    # while still blocking a private IPv4 reached via NAT64.
    def fake_getaddrinfo(v6):
        return lambda *a, **k: [(10, 1, 6, "", (v6, 0, 0, 0))]

    monkeypatch.setattr(main.socket, "getaddrinfo", fake_getaddrinfo("64:ff9b::808:808"))  # 8.8.8.8
    main._reject_if_private("public.example")  # must not raise

    monkeypatch.setattr(main.socket, "getaddrinfo", fake_getaddrinfo("64:ff9b::a00:5"))  # 10.0.0.5
    with pytest.raises(Exception):
        main._reject_if_private("internal.example")


def test_endpoints_require_a_valid_token():
    # A bare client with no Authorization header must be rejected everywhere.
    anon = TestClient(main.app)
    assert anon.post("/datasets/sample").status_code == 401
    assert anon.get("/datasets").status_code == 401
    assert anon.get("/datasets/whatever/summary").status_code == 401
    # A garbage bearer token is also 401.
    bad = anon.post("/datasets/sample", headers={"Authorization": "Bearer not-a-jwt"})
    assert bad.status_code == 401


def test_datasets_are_private_per_user():
    # User A creates a dataset; user B must not be able to read it (403), and the
    # list endpoint only shows each user their own.
    a_headers = {"Authorization": f"Bearer {_token(sub='owner-A', email='a@x.com')}"}
    b_headers = {"Authorization": f"Bearer {_token(sub='owner-B', email='b@x.com')}"}

    ds = client.post("/datasets/text", json={"text": "x,y\n1,2\n3,4\n", "name": "A-data"},
                     headers=a_headers).json()["dataset_id"]

    assert client.get(f"/datasets/{ds}/summary", headers=a_headers).status_code == 200
    assert client.get(f"/datasets/{ds}/summary", headers=b_headers).status_code == 403
    assert client.get(f"/datasets/{ds}/insights", headers=b_headers).status_code == 403

    a_list = client.get("/datasets", headers=a_headers).json()["datasets"]
    b_list = client.get("/datasets", headers=b_headers).json()["datasets"]
    assert any(d["dataset_id"] == ds for d in a_list)
    assert all(d["dataset_id"] != ds for d in b_list)


def test_reports_are_private_per_user():
    a_headers = {"Authorization": f"Bearer {_token(sub='rep-A')}"}
    b_headers = {"Authorization": f"Bearer {_token(sub='rep-B')}"}
    token = client.post("/reports", json={"report": {"insights": []}, "dataset_name": "d"},
                        headers=a_headers).json()["token"]
    assert client.get(f"/reports/{token}", headers=a_headers).status_code == 200
    assert client.get(f"/reports/{token}", headers=b_headers).status_code == 403


def test_url_dataset_metadata_survives_restart(monkeypatch):
    # A URL-backed dataset must reload from the persistent store after the in-memory
    # registry is cleared (simulating a backend restart), and stay listed.
    monkeypatch.setattr(main, "_reject_if_private", lambda host: None)
    owner = {"Authorization": f"Bearer {_token(sub='persist-user')}"}
    state = {"body": "date,val\n2025-01-01,1\n2025-01-02,2\n2025-01-03,3\n", "ctype": "text/csv"}
    with _csv_server(state) as url:
        ds = client.post("/datasets/url", json={"url": url}, headers=owner).json()["dataset_id"]

        # Simulate a restart: wipe the in-memory registry (metadata stays in the DB).
        main._registry.clear()

        # Still listed (served from the store) ...
        listed = client.get("/datasets", headers=owner).json()["datasets"]
        assert any(d["dataset_id"] == ds for d in listed)
        # ... and reloadable/queryable (re-fetched from the source URL).
        r = client.get(f"/datasets/{ds}/summary", headers=owner)
        assert r.status_code == 200, r.text


def test_jwks_asymmetric_token_is_accepted(monkeypatch):
    # Simulate the NEW asymmetric signing keys: sign an ES256 token and make the
    # JWKS client return its public key, proving non-HS256 verification works.
    from cryptography.hazmat.primitives.asymmetric import ec

    priv = ec.generate_private_key(ec.SECP256R1())
    es_token = jwt.encode({"sub": "ecc-user", "aud": "authenticated", "exp": int(time.time()) + 3600},
                          priv, algorithm="ES256")

    class _FakeKey:
        key = priv.public_key()

    monkeypatch.setattr(main.auth, "_get_jwk_client",
                        lambda: type("C", (), {"get_signing_key_from_jwt": lambda self, t: _FakeKey()})())
    assert main.auth.user_id_from_token(es_token) == "ecc-user"


def test_share_report_roundtrip():
    ds = _paste(_synthetic_csv())
    rep = client.get(f"/datasets/{ds}/insights").json()
    created = client.post("/reports", json={"report": rep, "dataset_name": "synthetic"})
    assert created.status_code == 200, created.text
    token = created.json()["token"]
    assert created.json()["url"] == f"/report/{token}"

    got = client.get(f"/reports/{token}")
    assert got.status_code == 200
    stored = got.json()
    assert stored["dataset_name"] == "synthetic"
    assert stored["report"]["summary"]["rows"] == rep["summary"]["rows"]


def test_share_report_bad_token():
    assert client.get("/reports/not-a-real-token").status_code == 400
    assert client.get("/reports/" + "a" * 32).status_code == 404


def test_score_formulas_bounds():
    assert insights_mod._confidence(0, 1.0) == 0.0          # no rows -> no confidence
    assert insights_mod._confidence(1000, 1.0) == 1.0       # saturates at 1
    assert insights_mod._confidence(1000, 0.0) == 0.0       # no effect -> no confidence
    assert insights_mod._trust(1000, 0.0, 1.0) == 100       # big, clean, consistent
    assert insights_mod._trust(1000, 1.0, 1.0) == 0         # all missing -> zero trust
    assert 0 <= insights_mod._trust(25, 0.1, 0.5) <= 100


def test_weak_correlation_is_flagged_all_clear():
    # A confident "no relationship" is a completed check, not a weak claim. The
    # scores stay effect-scaled, but the flag lets the UI render the card
    # neutrally instead of in warning red.
    rng = random.Random(3)
    ds = _paste("Day,Units,Temperature\n" + "\n".join(
        f"2026-{i // 28 % 12 + 1:02d}-{i % 28 + 1:02d},{rng.randint(5, 40)},{rng.randint(10, 35)}" for i in range(400)))
    rep = client.get(f"/datasets/{ds}/insights").json()

    corr = [i for i in rep["insights"]
            if i["category"] == "correlations" and not i.get("is_limitation")]
    assert corr
    assert "unrelated" in corr[0]["title"]
    assert corr[0]["supporting_metrics"].get("all_clear") is True
    # why_it_matters must not contradict the "don't move together" claim
    assert "move together" not in corr[0]["why_it_matters"]


def test_histogram_respects_filters():
    # Regression: a filter plus the histogram's own NOT NULL check used to build
    # "WHERE ... WHERE ..." and fail with a 500.
    ds = _paste("region,amount\nN,1\nN,2\nS,3\nS,\nN,10\n", name="hist")
    r = client.get(f"/datasets/{ds}/chart", params={
        "chart_type": "numeric_histogram", "column": "amount",
        "filters": '[{"col":"region","op":"eq","value":"N"}]',
    })
    assert r.status_code == 200, r.text
    assert sum(b["count"] for b in r.json()["data"]) == 3


def test_health_reports_database_state(monkeypatch):
    import db

    assert client.get("/health").json() == {"status": "ok"}

    def down():
        raise RuntimeError("no database")

    monkeypatch.setattr(db, "ping", down)
    assert client.get("/health").status_code == 503


def test_dead_postgres_connection_is_replaced(monkeypatch):
    import db

    class Conn:
        def __init__(self, closed):
            self.closed = closed

        def execute(self, sql, params=()):
            if self.closed:
                raise RuntimeError("connection is closed")
            return "ok"

    monkeypatch.setattr(db, "_backend", "postgres")
    monkeypatch.setattr(db, "_conn", Conn(closed=True))
    monkeypatch.setattr(db, "_connect_postgres", lambda: Conn(closed=False))
    assert db._exec("SELECT 1") == "ok"


def test_app_address_is_allowed_by_cors():
    r = client.get("/", headers={"Origin": "https://rowmira.vercel.app"})
    assert r.headers.get("access-control-allow-origin") == "https://rowmira.vercel.app"
    r = client.get("/", headers={"Origin": "https://not-ours.example"})
    assert "access-control-allow-origin" not in r.headers


_SHARE_CSV = "date,shop,phone,amount\n" + "".join(
    f"2025-01-{(i % 28) + 1:02d},{'Salt Lake' if i % 3 else 'Gariahat'},98300{i:05d},{50000 if i == 40 else 100 + i % 9}\n"
    for i in range(120))


def _anon(path):
    return client.get(path, headers={"Authorization": ""})


def test_share_link_is_off_until_the_owner_turns_it_on():
    ds = _paste(_SHARE_CSV, "cafe")
    assert client.get(f"/datasets/{ds}/share").json() == {"active": False}
    on = client.post(f"/datasets/{ds}/share", json={}).json()
    assert on["active"] and on["show_rows"] is False
    r = _anon("/shared/" + on["url"].split("/")[-1])
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    body = r.json()
    assert body["dataset_name"] == "cafe" and body["findings"]
    # Findings only: no rows, and nothing that identifies the owner or the file.
    assert all("rows" not in f for f in body["findings"])
    assert "98300" not in r.text and TEST_USER not in r.text and ds not in r.text


def test_share_link_shows_a_few_rows_only_when_asked_and_keeps_its_address():
    ds = _paste(_SHARE_CSV)
    first = client.post(f"/datasets/{ds}/share", json={"show_rows": False}).json()
    second = client.post(f"/datasets/{ds}/share", json={"show_rows": True}).json()
    assert second["url"] == first["url"] and second["show_rows"] is True
    token = first["url"].split("/")[-1]
    findings = _anon(f"/shared/{token}").json()["findings"]
    with_rows = [f for f in findings if "rows" in f]
    assert with_rows
    for f in with_rows:
        assert 1 <= len(f["rows"]) <= 5 and len(f["columns"]) <= 6
        assert all(len(r) == len(f["columns"]) for r in f["rows"])
    # Hiding them again works even once the file has left memory.
    main._registry.clear()
    client.post(f"/datasets/{ds}/share", json={"show_rows": False})
    assert all("rows" not in f for f in _anon(f"/shared/{token}").json()["findings"])


def test_turning_a_share_link_off_kills_it_for_good():
    ds = _paste(_SHARE_CSV)
    old = client.post(f"/datasets/{ds}/share", json={"show_rows": True}).json()["url"].split("/")[-1]
    assert client.delete(f"/datasets/{ds}/share").json() == {"active": False}
    assert _anon(f"/shared/{old}").status_code == 404
    new = client.post(f"/datasets/{ds}/share", json={}).json()["url"].split("/")[-1]
    assert new != old and _anon(f"/shared/{old}").status_code == 404
    assert _anon("/shared/not-a-token").status_code == 404


def test_only_the_owner_controls_a_share_link():
    ds = _paste(_SHARE_CSV)
    b = {"Authorization": f"Bearer {_token(sub='share-B')}"}
    assert client.post(f"/datasets/{ds}/share", json={}, headers=b).status_code == 403
    token = client.post(f"/datasets/{ds}/share", json={}).json()["url"].split("/")[-1]
    assert client.get(f"/datasets/{ds}/share", headers=b).json() == {"active": False}
    client.delete(f"/datasets/{ds}/share", headers=b)
    assert _anon(f"/shared/{token}").status_code == 200
    assert client.get(f"/datasets/{ds}/share", headers={"Authorization": ""}).status_code == 401


def test_deleting_the_account_data_removes_share_links():
    mine = {"Authorization": f"Bearer {_token(sub='share-del')}"}
    ds = client.post("/datasets/text", json={"text": _SHARE_CSV, "name": "x"}, headers=mine).json()["dataset_id"]
    token = client.post(f"/datasets/{ds}/share", json={}, headers=mine).json()["url"].split("/")[-1]
    main.db.delete_user_data("share-del")
    assert _anon(f"/shared/{token}").status_code == 404


# --------------------------------------------------------------------------
# The Monday email.
# --------------------------------------------------------------------------

MONDAY = date(2026, 12, 21)  # "this" Monday in these tests; last week is 14-20 December


def _shop_csv(skip=(), extra=()):
    """Two shops, 14 days. Each sells 100 a day the week before, 90 last week."""
    rows = ["date,shop,amount"]
    for i in range(14):
        day = date(2026, 12, 7) + timedelta(days=i)
        for shop in ("Park Street", "Salt Lake"):
            if (shop, day.day) not in skip:
                rows += [f"{day},{shop},{50 if i < 7 else 45}"] * 2
    return "\n".join([*rows, *extra])


@contextlib.contextmanager
def _weekly_sheet(monkeypatch, body, when=datetime(2026, 12, 21, 9, 0, tzinfo=weekly.IST), user="wk", schedule="s3cret"):
    monkeypatch.setattr(main, "_reject_if_private", lambda host: None)
    monkeypatch.setattr(main, "_now_ist", lambda: when)
    monkeypatch.setattr(main, "REFRESH_SECRET", schedule)
    state = {"body": body, "ctype": "text/csv"}
    h = {"Authorization": f"Bearer {_token(sub=user, email=f'{user}@example.com')}"}
    with _csv_server(state) as url:
        ds = client.post("/datasets/url", json={"url": url, "name": "Café sales"}, headers=h).json()["dataset_id"]
        yield ds, h, state
    client.delete("/account", headers=h)


def _job(path):
    return client.post(f"/internal/weekly/{path}", headers={"X-Refresh-Secret": "s3cret"})


def test_weekly_email_reports_the_fall_and_who_caused_it(monkeypatch):
    skip = [("Salt Lake", 18), ("Salt Lake", 19)]
    with _weekly_sheet(monkeypatch, _shop_csv(skip)) as (ds, h, _):
        status = client.get(f"/datasets/{ds}/weekly", headers=h).json()
        assert status["available"] and not status["active"] and status["metric"] == "amount"
        on = client.post(f"/datasets/{ds}/weekly", json={"metric": "amount"}, headers=h).json()
        assert on["active"] and on["email"] == "wk@example.com" and on["next"] == "2026-12-21"

        assert _job("due").json()["due"] == [ds]
        m = _job(f"{ds}/build").json()["message"]
        # 1,400 the week before; last week 12 of 14 shop-days at 90 = 1,080.
        assert m["to"] == "wk@example.com"
        assert m["subject"] == "Amount fell 23% last week (Café sales)"
        assert "The total was 1,080, down from 1,400 the week before." in m["text"]
        assert "Salt Lake fell the most, from 700 to 450." in m["text"]
        assert "Salt Lake has no rows for Friday and Saturday." in m["text"]
        assert f"/stop/{m['stop_token']}" in m["html"] and m["stop_token"] in m["text"]

        # Once it is marked as sent, it can't go out again this week.
        assert _job(f"{ds}/sent?week={m['week']}").json() == {"ok": True}
        assert _job("due").json()["due"] == []
        assert _job(f"{ds}/build").json()["message"] is None
        assert client.get(f"/datasets/{ds}/weekly", headers=h).json()["next"] == "2026-12-28"

        # Unsubscribing works signed out, and for good.
        assert TestClient(main.app).post(f"/weekly/stop/{m['stop_token']}").json() == {"stopped": True}
        assert client.get(f"/datasets/{ds}/weekly", headers=h).json()["active"] is False


def test_weekly_email_quiet_odd_and_empty_weeks(monkeypatch):
    base = _shop_csv().replace(",45", ",49")
    odd = _shop_csv(extra=["2026-12-16,Park Street,50000"])
    for body, expect in (
        (base, ["A quiet week", "Nothing unusual happened."]),
        (odd, ["One row is far above the rest: 50,000 on 16 December", "the week's total is 1,260."]),
        ("\n".join(x for x in base.split("\n") if "-12-1" not in x and "-12-20" not in x),
         ["No rows from last week"]),
    ):
        with _weekly_sheet(monkeypatch, body) as (ds, h, _):
            client.post(f"/datasets/{ds}/weekly", json={"metric": "amount"}, headers=h)
            text = _job(f"{ds}/build").json()["message"]["text"]
            for part in expect:
                assert part in text, text


def test_weekly_email_escapes_what_the_sheet_says(monkeypatch):
    body = _shop_csv([("Salt Lake", 18)]).replace("Salt Lake", "<img src=x>")
    with _weekly_sheet(monkeypatch, body) as (ds, h, _):
        html = client.get(f"/datasets/{ds}/weekly/preview", params={"metric": "amount"}, headers=h).json()["html"]
        assert "&lt;img src=x&gt;" in html and "<img src=x>" not in html


def test_weekly_email_waits_when_the_sheet_is_unreachable_then_says_so(monkeypatch):
    with _weekly_sheet(monkeypatch, _shop_csv()) as (ds, h, state):
        client.post(f"/datasets/{ds}/weekly", json={"metric": "amount"}, headers=h)
        state["ctype"] = "text/html"
        assert _job(f"{ds}/build").json() == {"message": None, "retry": True}
        monkeypatch.setattr(main, "_now_ist", lambda: datetime(2026, 12, 21, 11, 45, tzinfo=weekly.IST))
        assert "couldn't read your sheet" in _job(f"{ds}/build").json()["message"]["subject"]
    assert not [t for (t,) in main.con.execute("SELECT table_name FROM information_schema.tables").fetchall()
                if t.startswith("wk_")]


def test_weekly_email_is_only_for_the_owner_on_mondays(monkeypatch):
    with _weekly_sheet(monkeypatch, _shop_csv(), datetime(2026, 12, 23, 9, 0, tzinfo=weekly.IST)) as (ds, h, _):
        stranger = {"Authorization": f"Bearer {_token(sub='wk-other')}"}
        guest = {"Authorization": f"Bearer {_token(sub='wk', email='')}"}
        body = {"metric": "amount"}
        assert client.post(f"/datasets/{ds}/weekly", json=body, headers=stranger).status_code == 403
        assert client.get(f"/datasets/{ds}/weekly/preview", params=body, headers=stranger).status_code == 403
        assert client.post(f"/datasets/{ds}/weekly", json=body, headers=guest).status_code == 403
        assert client.post(f"/datasets/{ds}/weekly", json={"metric": "nope"}, headers=h).status_code == 400
        assert client.post(f"/datasets/{ds}/weekly", json=body, headers=h).json()["next"] == "2026-12-28"
        assert _job("due").json()["due"] == []            # a Wednesday
        assert _job("due?early=true").json()["due"] == [ds]
        assert client.post("/internal/weekly/due").status_code == 403
        assert client.post(f"/internal/weekly/{ds}/build").status_code == 403
    assert main.db.get_weekly(ds) is None                 # deleting the account deletes it


def test_weekly_email_needs_a_linked_sheet():
    ds = _paste("date,amount\n2026-12-01,5\n2026-12-02,6\n")
    assert client.get(f"/datasets/{ds}/weekly").json()["reason"] == "not_linked"
    assert client.post(f"/datasets/{ds}/weekly", json={"metric": "amount"}).status_code == 400


# --------------------------------------------------------------------------
# Fix it: problems in the file, and the clean copy.
# --------------------------------------------------------------------------

def _orders():
    rows = ["order_no,date,shop,phone,amount"]
    shops = ["Park Street", "Salt Lake", "Gariahat"]
    for i in range(60):
        rows.append(f"{1000 + i},2026-11-{1 + i % 28:02d},{shops[i % 3]},0{9830012345 + i},{100 + i % 7 * 20}")
    rows[2] = rows[2].replace("Salt Lake", "Saltlake")
    rows[5] = rows[5].replace("Salt Lake", "salt  lake")
    rows[10] = rows[10].replace("Park Street", "Park Stret")
    rows[20] = rows[20].rsplit(",", 1)[0] + ","
    rows[30] = rows[30].rsplit(",", 1)[0] + ",50000"
    return "\n".join([*rows, rows[7]])


def _problems(ds):
    r = client.get(f"/datasets/{ds}/problems")
    assert r.status_code == 200, r.text
    return {p["id"].split(":")[0] + ":" + p.get("column", "") + (":guess" if p.get("sure") is False else ""): p
            for p in r.json()["problems"]}


def _clean(ds, **body):
    return client.post(f"/datasets/{ds}/clean", json=body)


def test_fix_it_finds_each_problem():
    p = _problems(_paste(_orders()))
    assert set(p) == {"repeats:", "names:shop", "names:shop:guess", "blank:amount", "odd:amount"}
    assert p["repeats:"]["count"] == 1 and p["repeats:"]["sure"]  # order_no tells real orders apart
    assert p["names:shop"]["to"] == "Salt Lake"
    assert [o["value"] for o in p["names:shop"]["options"][1:]] == ["Saltlake", "salt  lake"] or \
           {o["value"] for o in p["names:shop"]["options"][1:]} == {"Saltlake", "salt  lake"}
    assert p["names:shop:guess"]["options"][1]["value"] == "Park Stret"
    assert p["blank:amount"]["count"] == 1
    assert [r["amount"] for r in p["odd:amount"]["rows"]] == [50000]


def test_fix_it_applies_only_what_was_asked():
    text = _orders()
    ds = _paste(text)
    # Nothing asked: the copy is the file, phone numbers keeping their zero.
    assert _clean(ds).text.replace("\r\n", "\n").strip() == text
    p = _problems(ds)
    odd, blank = p["odd:amount"]["rows"][0], p["blank:amount"]["rows"][0]
    r = _clean(ds, remove_repeats=True,
               names=[{"column": "shop", "values": ["Saltlake", "salt  lake"], "to": "Salt Lake"}],
               edits=[{"row": odd["__rowid"], "column": "amount", "old": 50000, "value": "₹1,500.50"},
                      {"row": blank["__rowid"], "column": "amount", "old": None, "value": "120"}])
    before, after = text.split("\n"), r.text.replace("\r\n", "\n").strip().split("\n")
    assert len(after) == len(before) - 1
    changed = {i for i, (a, b) in enumerate(zip(before, after)) if a != b}
    assert changed == {2, 5, 20, 30}
    assert after[30].endswith(",1500.50") and after[20].endswith(",120")
    assert after[10] == before[10]                              # not asked, so not changed
    assert _problems(ds)["odd:amount"]["rows"][0]["amount"] == 50000   # the file itself is as it was


def test_fix_it_refuses_bad_values_and_changed_rows():
    ds = _paste(_orders())
    row = _problems(ds)["odd:amount"]["rows"][0]["__rowid"]
    edit = {"row": row, "column": "amount", "old": 50000, "value": "lots"}
    assert _clean(ds, edits=[edit]).status_code == 400
    assert _clean(ds, edits=[{**edit, "old": 7, "value": "5"}]).status_code == 409
    assert _clean(ds, edits=[{**edit, "column": 'x" FROM y --', "value": "5"}]).status_code == 409
    other = {"Authorization": f"Bearer {_token(sub='fix-other')}"}
    assert client.get(f"/datasets/{ds}/problems", headers=other).status_code == 403
    assert client.post(f"/datasets/{ds}/clean", json={}, headers=other).status_code == 403


def test_fix_it_says_when_equal_rows_may_be_real_sales():
    rows = ["date,item,price"] + [f"2026-11-{1 + i % 5:02d},Chai,20" for i in range(30)]
    p = _problems(_paste("\n".join(rows)))
    assert p["repeats::guess"]["count"] == 25


@pytest.mark.parametrize("a,b,same", [
    ("Salt Lake", "SALT-LAKE", True), ("চা", "চি", False), ("1.5 kg", "15 kg", False),
    ("Size 10", "size  10", True), ("Coca Cola", "Coca-Cola ", True), ("C++", "C", False),
])
def test_spelling_keys(a, b, same):
    assert (main.cleaning._spelling_key(a) == main.cleaning._spelling_key(b)) is same


@pytest.mark.parametrize("a,b,near", [
    ("park stret", "park street", True), ("gariahta", "gariahat", True), ("cotton shirt", "cotton shirts", False),
    ("cotton a", "cotton b", False), ("item 10", "item 11", False), ("north", "nroth", False),
])
def test_typos_are_long_words_one_letter_apart(a, b, near):
    assert main.cleaning._typo_of(a, 1, b, 100) is near


@pytest.mark.parametrize("when,expected", [("2026-11-{d:02d}", "day"), ("2026-11-{d:02d} 0{d}:30:00", "hour")])
def test_days_are_not_charted_by_the_hour(when, expected):
    ds = _paste("\n".join(["date,amount"] + [f"{when.format(d=d)},{d}" for d in range(1, 9)]))
    r = client.get(f"/datasets/{ds}/chart", params={"chart_type": "time_series", "column": "date"}).json()
    assert r["interval"] == expected


# --------------------------------------------------------------------------
# The owner's admin page.
# --------------------------------------------------------------------------

OWNER_ID, PERSON_ID = "00000000-0000-4000-8000-00000000000a", "00000000-0000-4000-8000-00000000000b"


@pytest.fixture
def owner(monkeypatch):
    """An owner on the list, and a stand-in for Supabase's admin API."""
    accounts = {
        OWNER_ID: {"id": OWNER_ID, "email": "owner@x.com", "email_confirmed_at": "2026-01-01T00:00:00Z",
                   "created_at": "2026-01-01T00:00:00Z", "app_metadata": {"providers": ["google"]}},
        PERSON_ID: {"id": PERSON_ID, "email": "p@x.com", "email_confirmed_at": "2026-02-01T00:00:00Z",
                    "created_at": "2026-02-01T00:00:00Z"},
    }

    def fake(method, path, body=None):
        if path.startswith("users?"):
            return {"users": list(accounts.values())}, {}
        account = accounts[path.split("/")[1]]
        if method == "PUT":
            account["banned_until"] = None if body["ban_duration"] == "none" else "2126-01-01T00:00:00Z"
        return account, {}

    monkeypatch.setattr(main.auth, "_admin", fake)
    monkeypatch.setattr(main, "ADMIN_EMAILS", {"owner@x.com"})
    head = lambda sub, email: {"Authorization": f"Bearer {_token(sub=sub, email=email)}"}  # noqa: E731
    return {"accounts": accounts, "owner": head(OWNER_ID, "owner@x.com"), "person": head(PERSON_ID, "p@x.com"),
            "faker": head(PERSON_ID, "owner@x.com")}


def test_only_the_owner_can_open_admin(owner, monkeypatch):
    assert client.get("/admin/me", headers=owner["owner"]).json() == {"admin": True}
    # Someone else, and someone whose token claims the owner's address.
    for who in ("person", "faker"):
        assert client.get("/admin/me", headers=owner[who]).json() == {"admin": False}
        assert client.get("/admin/users", headers=owner[who]).status_code == 404
        assert client.post(f"/admin/users/{OWNER_ID}/block", json={"blocked": True}, headers=owner[who]).status_code == 404
    assert TestClient(main.app).get("/admin/users").status_code == 401
    owner["accounts"][OWNER_ID]["email_confirmed_at"] = None
    assert client.get("/admin/users", headers=owner["owner"]).status_code == 404
    owner["accounts"][OWNER_ID]["email_confirmed_at"] = "2026-01-01T00:00:00Z"
    monkeypatch.setattr(main, "ADMIN_EMAILS", set())
    assert client.get("/admin/users", headers=owner["owner"]).status_code == 404


def test_admin_sees_counts_but_no_file_names_and_can_block(owner):
    ds = client.post("/datasets/text", json={"text": "date,v\n2026-01-01,1\n2026-01-02,2\n", "name": "secret-plan"},
                     headers=owner["person"]).json()["dataset_id"]
    main.db.save_share("f" * 32, PERSON_ID, ds, False, {})
    r = client.get("/admin/users", headers=owner["owner"])
    assert "secret-plan" not in r.text and r.headers["cache-control"] == "no-store"
    person = next(u for u in r.json()["users"] if u["id"] == PERSON_ID)
    assert (person["files"], person["shares"], person["blocked"]) == (1, 1, False)

    block = lambda uid, on: client.post(f"/admin/users/{uid}/block", json={"blocked": on}, headers=owner["owner"])  # noqa: E731
    assert block(OWNER_ID, True).status_code == 400
    assert block("../../x", True).status_code in (400, 404)
    assert block(PERSON_ID, True).json() == {"blocked": True}
    after = {u["id"]: u for u in client.get("/admin/users", headers=owner["owner"]).json()["users"]}
    assert after[PERSON_ID]["blocked"] and after[PERSON_ID]["shares"] == 0
    assert block(PERSON_ID, False).json() == {"blocked": False}
    client.delete("/account", headers=owner["person"])


def test_admin_says_so_when_the_key_is_missing(monkeypatch):
    monkeypatch.setattr(main, "ADMIN_EMAILS", {"a@example.com"})
    monkeypatch.setattr(main.auth, "SUPABASE_SERVICE_ROLE_KEY", "")
    assert client.get("/admin/me").json() == {"admin": False}
    assert client.get("/admin/users").status_code == 503


@pytest.mark.parametrize("pasted, fetched", [
    ("https://docs.google.com/spreadsheets/d/AB_c-1/edit?usp=sharing",
     "https://docs.google.com/spreadsheets/d/AB_c-1/export?format=csv"),
    ("https://docs.google.com/spreadsheets/d/AB_c-1/edit?gid=42#gid=42",
     "https://docs.google.com/spreadsheets/d/AB_c-1/export?format=csv&gid=42"),
    ("https://docs.google.com/spreadsheets/u/1/d/AB_c-1/edit#gid=7",
     "https://docs.google.com/spreadsheets/d/AB_c-1/export?format=csv&gid=7"),
    ("https://docs.google.com/spreadsheets/d/AB_c-1",
     "https://docs.google.com/spreadsheets/d/AB_c-1/export?format=csv"),
    ("https://docs.google.com/spreadsheets/d/e/2PACX-x/pubhtml?gid=3&single=true",
     "https://docs.google.com/spreadsheets/d/e/2PACX-x/pub?output=csv&gid=3&single=true"),
    # Already CSV, or not a Google Sheet: untouched.
    ("https://docs.google.com/spreadsheets/d/e/2PACX-x/pub?output=csv",) * 2,
    ("https://docs.google.com/spreadsheets/d/AB_c-1/export?format=csv&gid=0",) * 2,
    ("https://example.com/spreadsheets/d/AB_c-1/edit",) * 2,
])
def test_google_sheet_links_become_csv(pasted, fetched):
    assert main._sheet_csv_url(pasted) == fetched


def test_private_google_sheet_says_how_to_share(monkeypatch):
    class SignInPage:
        headers = {"Content-Type": "text/html; charset=utf-8"}
        def close(self): pass
    class Opener:
        def open(self, req, timeout): return SignInPage()
    monkeypatch.setattr(main, "_validate_public_url", lambda url: None)
    monkeypatch.setattr(main.urllib.request, "build_opener", lambda *a: Opener())
    r = client.post("/datasets/url", json={"url": "https://docs.google.com/spreadsheets/d/AB/edit"})
    assert r.status_code == 400 and "Anyone with the link" in r.json()["detail"]


def test_near_tie_is_not_dominant_and_single_outlier_says_most():
    rows = ["city,amount"] + [f"{['Kolkata', 'Delhi'][i % 2]},{9000 if i == 20 else 100 + i % 7 * 10}"
                              for i in range(60)]
    ds = _paste("\n".join(rows))
    found = {i["id"]: i for i in client.get(f"/datasets/{ds}/insights").json()["insights"]}
    assert "concentration_city" not in found, "30 against 30 is a tie"
    assert "while most are between" in found["anomaly_amount"]["explanation"]


def test_loading_is_limited_per_account(monkeypatch):
    monkeypatch.setattr(main, "LOADS_PER_MINUTE", 2)
    monkeypatch.setattr(main.time, "time", lambda now=time.time(): now)
    one, two = ({"Authorization": f"Bearer {_token(sub=s)}"} for s in ("busy-user", "calm-user"))
    body = {"text": "a,b\n1,2\n3,4"}
    codes = [client.post("/datasets/text", json=body, headers=one).status_code for _ in range(3)]
    assert codes == [200, 200, 429]
    assert client.post("/datasets/text", json=body, headers=two).status_code == 200
    assert client.get("/datasets", headers=one).status_code == 200, "reading still works"


def test_only_sign_in_tokens_are_accepted():
    def status(**claims):
        token = jwt.encode({"sub": "x", "exp": int(time.time()) + 60, **claims},
                           os.environ["SUPABASE_JWT_SECRET"], algorithm="HS256")
        return client.get("/datasets", headers={"Authorization": f"Bearer {token}"}).status_code
    assert status(aud="authenticated") == 200
    assert status() == 401 and status(aud="something-else") == 401
    forever = jwt.encode({"sub": "x", "aud": "authenticated"}, os.environ["SUPABASE_JWT_SECRET"], algorithm="HS256")
    assert client.get("/datasets", headers={"Authorization": f"Bearer {forever}"}).status_code == 401


def test_blocked_account_is_cut_off_at_once(monkeypatch):
    monkeypatch.setattr(main, "_blocked_now", {"bad-user"})
    r = client.get("/datasets", headers={"Authorization": f"Bearer {_token(sub='bad-user')}"})
    assert r.status_code == 403 and "blocked" in r.json()["detail"]


def test_owner_can_remove_an_account_with_everything_it_owns(monkeypatch):
    gone, other = ("00000000-0000-4000-8000-0000000000" + n for n in ("21", "22"))
    heads = {u: {"Authorization": f"Bearer {_token(sub=u)}"} for u in (gone, other)}
    for h in heads.values():
        assert client.post("/datasets/text", json={"text": "a,b\n1,2\n3,4"}, headers=h).status_code == 200
    assert client.delete(f"/admin/users/{other}", headers=heads[gone]).status_code in (404, 503), "owner only"
    owner = "00000000-0000-4000-8000-000000000020"
    monkeypatch.setattr(main, "_removed_now", set())
    monkeypatch.setitem(main.app.dependency_overrides, main.require_admin, lambda: owner)

    def refuse(user_id):
        raise main.auth.AdminUnavailable("no")
    monkeypatch.setattr(main.auth, "remove_user", refuse)
    assert client.delete(f"/admin/users/{gone}").status_code == 503
    assert len(client.get("/datasets", headers=heads[gone]).json()["datasets"]) == 1, "nothing lost"

    removed = []
    monkeypatch.setattr(main.auth, "remove_user", removed.append)
    assert client.delete(f"/admin/users/{owner}").status_code == 400
    assert client.delete("/admin/users/nonsense").status_code == 400
    assert client.delete(f"/admin/users/{gone}").json() == {"removed": True} and removed == [gone]
    assert client.get("/datasets", headers=heads[gone]).status_code == 401
    assert main.db.usage_by_user().get(gone) is None
    assert not [d for d in main._registry.values() if d.user_id == gone]
    assert len(client.get("/datasets", headers=heads[other]).json()["datasets"]) == 1, "others are untouched"


def test_someone_can_remove_their_own_file_only():
    mine, theirs = ({"Authorization": f"Bearer {_token(sub=u)}"} for u in ("remover", "stranger"))
    rows = "city,amount\n" + "\n".join(f"{'Delhi' if i % 4 else 'Pune'},{i % 7 + 1}" for i in range(60))
    one, two = (client.post("/datasets/text", json={"text": rows}, headers=mine).json()["dataset_id"] for _ in range(2))
    token = client.post(f"/datasets/{one}/share", json={"show_rows": False}, headers=mine).json()["url"].split("/")[-1]
    assert client.get(f"/shared/{token}").status_code == 200
    assert client.delete(f"/datasets/{one}", headers=theirs).status_code == 404
    assert client.get(f"/datasets/{one}/summary", headers=mine).status_code == 200, "a stranger can't remove it"
    assert client.delete(f"/datasets/{one}", headers=mine).json() == {"removed": True}
    assert client.get(f"/shared/{token}").status_code == 404, "its share link stops"
    assert client.get(f"/datasets/{one}/summary", headers=mine).status_code == 404
    assert [d["dataset_id"] for d in client.get("/datasets", headers=mine).json()["datasets"]] == [two]
    assert client.delete(f"/datasets/{one}", headers=mine).status_code == 404


def test_answers_are_never_cached():
    r = client.get("/datasets")
    assert r.headers["cache-control"] == "no-store" and r.headers["x-content-type-options"] == "nosniff"


def test_link_that_turns_private_after_the_check_is_refused(monkeypatch):
    # The name passes the first check, then the connection lands on a local address.
    monkeypatch.setattr(main, "_validate_public_url", lambda url: None)
    with _csv_server({"body": "a,b\n1,2\n"}) as url:
        r = client.post("/datasets/url", json={"url": url})
    assert r.status_code == 400 and "private" in r.json()["detail"]


def test_excel_that_unpacks_huge_is_refused(monkeypatch):
    import pandas as pd
    import io
    buf = io.BytesIO()
    pd.DataFrame({"a": [1, 2], "b": [3, 4]}).to_excel(buf, index=False)
    send = lambda: client.post("/datasets", files={"file": ("x.xlsx", buf.getvalue())})  # noqa: E731
    assert send().status_code == 200
    monkeypatch.setattr(main, "MAX_EXCEL_UNPACKED_BYTES", 100)
    assert send().status_code == 413


def _headlines(rows):
    return client.get(f"/datasets/{_paste(chr(10).join(rows))}/insights").json()["key_takeaways"]


def test_one_strong_finding_is_still_shown():
    rows = ["city,amount"] + [f"{['Kolkata', 'Delhi'][i % 2]},{9000 if i == 20 else 100 + i % 7 * 10}"
                              for i in range(60)]
    heads = _headlines(rows)
    assert len(heads) == 1 and "9,000" in heads[0]["text"]


def test_whole_rupee_amounts_are_not_taken_for_ids():
    amounts = [200 + i * 37 % 501 for i in range(60)]
    amounts[9] = 99000
    assert len(set(amounts)) == 60, "every amount differs, as in a real short file"
    assert any("99,000" in h["text"] for h in _headlines(["Amount"] + [str(a) for a in amounts]))
    assert not any("99,000" in h["text"] for h in _headlines(["Bill no"] + [str(a) for a in amounts]))


def _load(text, name="f.csv"):
    r = client.post("/datasets", files={"file": (name, text if isinstance(text, bytes) else text.encode())})
    assert r.status_code == 200, r.text
    d = r.json()
    rows = client.get(f"/datasets/{d['dataset_id']}/query", params={"page_size": 50}).json()["data"]
    return d, {c["name"]: c["type"] for c in d["columns"]}, rows


def test_shop_amounts_become_numbers():
    d, types, rows = _load('Item,Amount,Due,Code\nTea,"₹1,25,000",Rs. 50.50,007\nCake,₹80,(Rs. 20),012\nBun,"1,500/-",-₹5,100\n')
    assert types == {"Item": "text", "Amount": "number", "Due": "number", "Code": "text"}
    assert [r["Amount"] for r in rows] == [125000, 80, 1500]
    assert [r["Due"] for r in rows] == [50.5, -20, -5]
    assert rows[0]["Code"] == "007"
    _, types, _ = _load('Name\n"Sen, A"\n"Roy, B"\n')
    assert types == {"Name": "text"}


@pytest.mark.parametrize("written, day", [
    (["01/11/26", "02/11/26"], "2026-11-01"), (["11/01/26", "11/28/26"], "2026-11-01"),
    (["1 Nov 2026", "28 Nov 2026"], "2026-11-01"), (["01-Nov-26", "02-Nov-26"], "2026-11-01"),
    (["01/11/2026", "02/11/2026"], "2026-11-01")])
def test_dates_are_read_day_first_with_the_right_year(written, day):
    _, types, rows = _load("When,n\n" + "\n".join(f"{w},{i}" for i, w in enumerate(written)))
    assert types["When"] == "date" and rows[0]["When"][:10] == day


def test_title_and_total_rows_are_left_out_and_said():
    body = "\n".join(f"2026-11-{d:02d},Tea,{d}" for d in range(1, 21))
    d, types, rows = _load(f"My Shop,,\n,,\nDate,Item,Amount\n{body}\n,,\nTotal,,210\n")
    assert types == {"Date": "date", "Item": "text", "Amount": "number"} and d["row_count"] == 20
    assert d["notes"] == ["Skipped 2 lines above the headings", "Left out 1 total row at the end"]
    d, _, _ = _load(f"Date,Item,Amount\n{body}\n2026-11-21,Total,99\n")
    assert d["row_count"] == 21 and d["notes"] == [], "a full row is data, whatever the item is called"


def test_excel_keeps_phone_zeros_and_skips_the_title():
    import io
    import pandas as pd
    buf = io.BytesIO()
    pd.DataFrame([["My shop", None, None], ["Date", "Phone", "Qty"]]
                 + [[datetime(2026, 11, d), "0987654321", d] for d in range(1, 9)]).to_excel(buf, index=False, header=False)
    d, types, rows = _load(buf.getvalue(), "f.xlsx")
    assert types == {"Date": "date", "Phone": "text", "Qty": "number"} and d["row_count"] == 8
    assert rows[0]["Phone"] == "0987654321" and rows[0]["Date"][:10] == "2026-11-01"


def test_old_windows_and_utf16_files_open():
    for raw in ("Name,n\nCafé,1\nTea,2\n".encode("cp1252"), "Name,n\nCafé,1\nTea,2\n".encode("utf-16")):
        d, _, rows = _load(raw)
        assert rows[0] == {**rows[0], "Name": "Café", "n": 1} and d["row_count"] == 2


def test_columns_with_awkward_names_and_values_still_chart():
    body = "\n".join(f"2026-11-{1 + i % 28:02d},{i % 5},{'pq'[i % 2]},{['nan', 'inf', '1.5'][i % 3]},{i % 24:02d}:15:00" for i in range(60))
    for names in ("b,label,c,t", "bucket,count,lab,k", "value,d,m,label"):
        d, types, _ = _load(f"when,{names}\n{body}\n")
        i = d["dataset_id"]
        for name, kind in types.items():
            chart = {"number": "numeric_histogram", "date": "time_series", "text": "category_counts"}[kind]
            r = client.get(f"/datasets/{i}/chart", params={"chart_type": chart, "column": name})
            assert r.status_code == 200 and r.json()["data"], (names, name)
        found = client.get(f"/datasets/{i}/insights").json()["insights"]
        assert not [f["id"] for f in found if f["id"].endswith("_unavailable")]


def test_bad_filter_value_is_explained():
    d, _, _ = _load("when,n\n2026-11-01,1\n2026-11-02,2\n")
    for col, kind in (("n", "number"), ("when", "date")):
        r = client.get(f"/datasets/{d['dataset_id']}/query",
                       params={"filters": f'[{{"col":"{col}","op":"gte","value":"abc"}}]'})
        assert r.status_code == 400 and kind in r.json()["detail"]


# --- profile picture ---------------------------------------------------------

def test_profile_picture_is_private_checked_and_deleted_with_the_account():
    import base64
    a, b = ({"Authorization": f"Bearer {_token(sub=s, email=f'{s}@example.com')}"} for s in ("pic-a", "pic-b"))
    get = lambda h: client.get("/account/picture", headers=h).json()["picture"]  # noqa: E731
    put = lambda v, h=a: client.put("/account/picture", json={"picture": v}, headers=h)  # noqa: E731
    assert client.get("/account/picture", headers={"Authorization": ""}).status_code == 401
    assert get(a) is None
    assert put("panda").json() == {"picture": "panda"} and get(a) == "panda" and get(b) is None

    photo = "data:image/jpeg;base64," + base64.b64encode(b"\xff\xd8\xff\xe0" + b"x" * 900).decode()
    assert put(photo).status_code == 200 and get(a) == photo
    for bad in ("", "Panda!", "https://example.com/a.jpg", "javascript:alert(1)",
                "data:image/svg+xml;base64,PHN2Zz48L3N2Zz4=",
                "data:image/jpeg;base64," + base64.b64encode(b"<svg onload=x>").decode(),
                photo + "\n", photo + "A" * 70_000):
        assert put(bad).status_code == 400, bad[:40]
    assert get(a) == photo, "a refused picture must not replace the old one"

    assert client.delete("/account/picture", headers=a).json() == {"picture": None} and get(a) is None
    put("fox")
    client.delete("/account", headers=a)
    assert get(a) is None


# --- many people at once ----------------------------------------------------

def _crowd_person(sub):
    return {"Authorization": f"Bearer {_token(sub=sub, email=f'{sub}@x.com')}"}


def _crowd_shop_csv(rows=300):
    return "date,item,amount\n" + "\n".join(f"2025-01-{i % 28 + 1:02d},Item {i % 7},{i}" for i in range(rows))


def _crowd_open_file(sub, text=None):
    r = client.post("/datasets", headers=_crowd_person(sub), files={"file": (f"{sub}.csv", text or _crowd_shop_csv(), "text/csv")})
    assert r.status_code == 200, r.text
    return r.json()["dataset_id"]


def test_many_small_files_stay_open():
    opened = [(f"many-{i}", _crowd_open_file(f"many-{i}")) for i in range(40)]
    for sub, did in opened:
        assert client.get(f"/datasets/{did}/summary", headers=_crowd_person(sub)).status_code == 200


def test_full_memory_closes_a_persons_older_file_first(monkeypatch):
    waiting = _crowd_open_file("patient")           # the oldest file of all
    older, newer = _crowd_open_file("busy"), _crowd_open_file("busy")
    with main._lock:
        for did, ds in list(main._registry.items()):  # leave only these three in play
            if did not in (waiting, older, newer):
                main._drop_locked(did)
    monkeypatch.setattr(main, "MAX_OPEN_FILES", 2)
    with main._lock:
        main._evict_locked(newer)
    assert set(main._registry) == {waiting, newer}
    monkeypatch.setattr(main, "MAX_OPEN_FILES", 500)
    _crowd_open_file("big", _crowd_shop_csv(60_000))
    later = _crowd_open_file("later")
    monkeypatch.setattr(main, "MAX_OPEN_FILES", 3)
    with main._lock:
        main._evict_locked(later)
    assert set(main._registry) == {waiting, newer, later}, "one large file goes before small ones"
    monkeypatch.setattr(main, "MAX_OPEN_FILES", 500)
    monkeypatch.setattr(main, "MAX_OPEN_BYTES", 0)
    with main._lock:
        main._evict_locked(newer)
    assert set(main._registry) == {newer}               # the file just opened always stays
    assert client.get(f"/datasets/{waiting}/summary", headers=_crowd_person("patient")).status_code == 404


def test_others_keep_working_while_a_file_loads(monkeypatch):
    did = _crowd_open_file("reader")
    started, finish = threading.Event(), threading.Event()
    build = main._build_table

    def slow(*args, **kw):
        started.set()
        assert finish.wait(20)
        return build(*args, **kw)

    monkeypatch.setattr(main, "_build_table", slow)
    loading = threading.Thread(target=_crowd_open_file, args=("loader",))
    loading.start()
    try:
        assert started.wait(10)
        assert client.get(f"/datasets/{did}/summary", headers=_crowd_person("reader")).status_code == 200
        assert loading.is_alive()
    finally:
        finish.set()
        loading.join(20)


def test_excel_is_read_row_by_row_with_the_same_result():
    book = openpyxl.Workbook()
    sheet = book.active
    for row in (["item", "item", None, "when", "code"],
                ["a", 5.0, None, datetime(2025, 1, 2), "0987"],
                [],
                ["#N/A", 5.25, "x", datetime(2025, 1, 2, 3, 4), "l1\nl2"]):
        sheet.append(row)
    for n in range(60):
        sheet.append(["b", n])
    sheet.append(["c", 1, 2, None, 5, "wider"])
    sheet.append([None, None])
    with tempfile.TemporaryDirectory() as folder:
        book.save(f"{folder}/x.xlsx")
        out = main._excel_to_csv(f"{folder}/x.xlsx")
        with open(out, newline="") as f:
            rows = list(csv.reader(f))
        os.unlink(out)
    assert rows[0] == ["item", "item.1", "Unnamed: 2", "when", "code", "Unnamed: 5"]
    assert rows[1] == ["a", "5", "", "2025-01-02", "0987", ""]
    assert rows[2] == [""] * 6
    assert rows[3] == ["", "5.25", "x", "2025-01-02 03:04:00", "l1\nl2", ""]
    assert rows[-1] == ["c", "1", "2", "", "5", "wider"] and len(rows) == 65


def _findings(csv_text):
    ds = _paste(csv_text)
    body = client.get(f"/datasets/{ds}/insights", params={"mode": "founder"}).json()
    return {i["id"]: i for i in body["insights"]}


def _dated(first, second, shops=("A", "B")):
    """`first` and `second`: rows for each shop in the earlier and the later half."""
    rows = ["date,shop,amount", "2026-01-01,A,5", "2026-03-01,A,5"]
    for month, counts in (("01", first), ("02", second)):
        for shop, n in zip(shops, counts):
            rows += [f"2026-{month}-{i % 26 + 2:02d},{shop},{i % 9 + 1}" for i in range(n)]
    return "\n".join(rows)


def test_a_wobble_is_not_a_change():
    assert _findings(_dated((30, 30), (26, 33)))["what_changed"]["is_limitation"]
    real = _findings(_dated((30, 30), (90, 33)))["what_changed"]
    assert not real["is_limitation"] and real["title"] in ("A added the most rows", "A lost the most rows")


def test_sentence_and_card_round_the_same_way():
    text = _findings("shop,n\n" + "\n".join(["A,1"] * 137 + ["B,1"] * 63))["concentration_shop"]["explanation"]
    assert "69% of rows (137 of 200)" in text and "31% have B" in text  # 68.5 and 31.5: two groups make 100


def test_decimal_commas_are_numbers():
    r = client.post("/datasets/text", json={"text": "Artikel;Preis;Zahl;Code\nBrot;1.234,50;12,5;1,234\nMilch;-3,05 €;7;2,500"}).json()
    kinds = {c["name"]: c["type"] for c in r["columns"]}
    assert kinds["Preis"] == "number" and kinds["Zahl"] == "number"
    rows = client.get(f"/datasets/{r['dataset_id']}/query").json()["data"]
    assert [x["Preis"] for x in rows] == [1234.5, -3.05] and [x["Zahl"] for x in rows] == [12.5, 7]
    assert [x["Code"] for x in rows] == [1234, 2500]


# --- ask in plain words ----------------------------------------------------

def _shop_file():
    """60 days from January 1, 2026. Latte sells most, Tea is worth most in March."""
    rows = ["Bill,Date,Shop,Item,Quantity,Paid by,Amount"]
    bill = 1
    for d in range(75):
        day = date(2026, 1, 1) + timedelta(days=d)
        for shop, item, n, paid, amount in (("Main Street", "Latte", 3, "Card", 10), ("main street", "Tea", 1, "Cash", 4),
                                            ("Station", "Tea", 1, "Card", 20 if day.month == 3 else 4)):
            rows.append(f"{1000 + bill},{day},{shop},{item},{n},{paid},{amount}")
            bill += 1
    return _paste("\n".join(rows))


def _ask(ds, question):
    r = client.post(f"/datasets/{ds}/ask", json={"question": question})
    assert r.status_code == 200, r.text
    return r.json()


def test_ask_answers_from_the_file():
    ds = _shop_file()
    top = _ask(ds, "Which item sold the most?")
    assert top["answer"].startswith("Latte has the highest total Quantity: 225")
    march = _ask(ds, "which item brought in the most money in march?")
    assert march["answer"].startswith("Tea has the highest total Amount: 384") and "March 2026" in march["reading"]
    assert _ask(ds, "total amount for main street")["value"] == 1050  # both spellings
    assert _ask(ds, "how many shops do we have")["answer"] == "There are 2 different values in Shop."
    assert _ask(ds, "how many lattes in february")["answer"] == "28 rows match."
    assert _ask(ds, "What percent of rows are paid by cash?")["answer"] == "Cash is 33% of all rows: 75 of 225."
    pair = _ask(ds, "January vs February")
    assert [i["value"] for i in pair["items"]] == [558, 504] and pair["answer"].startswith("February 2026 is lower")
    assert _ask(ds, "which itm sold the most")["answer"] == top["answer"]  # a typing slip


def test_ask_says_when_it_cannot():
    ds = _shop_file()
    for question, words in (("sales in Delhi", "“Delhi”"), ("why did sales drop", "not why"), ("what will I sell next month", "the future"),
                            ("asdf qwerty", "didn't understand"), ("", "Type a question"), ("February 30", "no 30 February")):
        got = _ask(ds, question)
        assert not got["ok"] and words in got["answer"], (question, got)
        assert all(_ask(ds, q)["ok"] for q in got["examples"])
    assert client.post(f"/datasets/{ds}/ask", json={"question": "x" * 301}).status_code == 422


def test_ask_warns_about_one_huge_row():
    rows = ["Date,Item,Amount"] + [f"2026-01-{d:02d},Latte,{450 if d == 5 else 4.5}" for d in range(1, 31)]
    got = _ask(_paste("\n".join(rows)), "is amount going up?")
    assert "went down" in got["answer"] and got["note"].startswith("One row alone has 450")


def test_ask_never_breaks_on_odd_words():
    ds = _shop_file()
    for question in ("'; DROP TABLE x; --", "%%%", "\"Shop\"", "top 0 items", "over over 5", "amount under 0", "((((", "🙂 best 🙂", "1 may 9999"):
        assert "answer" in _ask(ds, question)
    assert client.get(f"/datasets/{ds}/summary").status_code == 200


def test_good_questions_all_have_answers():
    for ds in (_shop_file(), _paste("City,Status\n" + "\n".join(["Hull,Active", "York,Left", "York,Active"] * 5)), _paste("a\n1\n2\n3")):
        ideas = client.get(f"/datasets/{ds}/questions").json()["questions"]
        assert ideas
        for idea in ideas:
            assert _ask(ds, idea["question"])["answer"] == idea["answer"]
            assert "didn't use" not in (idea["note"] or "")


def test_one_wild_value_does_not_hide_a_link():
    rows = [f"2026-01-{i % 28 + 1:02d},{i % 20 + 5},{(i % 20 + 5) * 100 + i % 7 * 90}" for i in range(200)]
    rows[50] = "2026-01-20,6,500000"
    got = client.get(f"/datasets/{_paste('Date,Units,Revenue' + chr(10) + chr(10).join(rows))}/insights?mode=founder").json()
    link = next(i for i in got["insights"] if i["id"] == "correlation_top")
    assert "unrelated" not in link["title"] and "goes up too" in link["explanation"]


def test_days_are_counted_the_way_people_do():
    ds = _paste("Date,Amount\n" + "\n".join(f"2026-01-{d:02d},{d}" for d in range(1, 31)))
    got = client.get(f"/datasets/{ds}/insights?mode=founder").json()
    assert "(30 days)" in str(got)


def test_order_numbers_are_marked():
    ds = _paste("Order,Item,Amount\n" + "\n".join(f"{1000 + i},Tea,{i % 7}" for i in range(40)))
    cols = {c["name"]: c for c in client.get(f"/datasets/{ds}/summary").json()["columns"]}
    assert cols["Order"].get("identifier") and "identifier" not in cols["Amount"]


def test_every_page_counts_one_shop_the_same_way():
    rows = [f"2026-{i % 3 + 1:02d}-{i % 28 + 1:02d},{'main street' if i % 20 == 0 else ' Main Street' if i % 21 == 0 else 'Main Street' if i % 3 else 'Station'},{i % 9 + 1}"
            for i in range(200)]
    rows.append(rows[1])
    ds = _paste("Date,Shop,Amount\n" + "\n".join(rows))
    groups = client.get(f"/datasets/{ds}/compare", params={"agg": "sum", "metric_column": "Amount", "dimension_column": "Shop"}).json()
    totals = {d["label"]: d["value"] for d in groups["drivers"]}
    assert set(totals) == {"Main Street", "Station"}
    share = _ask(ds, "total amount for main street")
    assert share["value"] == totals["Main Street"]
    one = client.get(f"/datasets/{ds}/compare", params={"agg": "count", "dimension_column": "Shop", "date_column": "Date",
                     "filters": '[{"col":"Shop","op":"eq","value":"Main Street"}]'}).json()
    report = client.get(f"/datasets/{ds}/insights?mode=founder").json()
    top = next(i for i in report["insights"] if i["id"] == "concentration_Shop")["supporting_metrics"]
    assert top["count"] == one["total"] and top["runner_up_share_pct"] + round(100 * top["count"] / 201) == 100
    assert report["data_quality"]["duplicate_rows"] == 1
    shops = {c["name"]: c for c in client.get(f"/datasets/{ds}/summary").json()["columns"]}["Shop"]
    assert shops["distinct"] == 2
    raw = client.get(f"/datasets/{ds}/export").text
    assert "main street" in raw  # the file itself is not changed
    assert client.delete(f"/datasets/{ds}").status_code in (200, 204, 404, 405)
