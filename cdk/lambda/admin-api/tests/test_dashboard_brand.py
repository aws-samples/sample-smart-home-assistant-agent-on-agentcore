"""The dashboard per brand: attribution dims, the brand filter, and the real budget.

Spans carry `session.id` and nothing about the brand, so every per-brand token
figure is a join: session.id -> the sessions-table row's `brand` -> else the user's
binding. These tests pin that join and the panels it feeds, and the ones it cannot
feed (CloudWatch metrics, TTFT percentiles), which must say so rather than pretend.
"""
import importlib
import json
import os
from datetime import datetime, timezone
from decimal import Decimal

import pytest

REGISTRY = {
    "aws-a": {"skillName": "aws-a", "displayName": "AWS-A"},
    "aws-b": {"skillName": "aws-b", "displayName": "AWS-B",
              "tokenBudgetMonthly": Decimal("1000")},
}

SESSIONS = [
    {"userId": "sub-a1", "sessionKey": "text#s-a1", "sessionId": "s-a1",
     "email": "same@x.com", "brand": "aws-a"},
    {"userId": "sub-b1", "sessionKey": "text#s-b1", "sessionId": "s-b1",
     "email": "same@x.com", "brand": "aws-b"},
    # Written before `brand` existed: resolved through the user's binding.
    {"userId": "sub-b2", "sessionKey": "voice#s-b2", "sessionId": "s-b2",
     "email": "b2@x.com"},
    # Keyed by email (pre-sub): no binding can be read, so it stays unattributed.
    {"userId": "old@x.com", "sessionKey": "text#s-old", "sessionId": "s-old",
     "email": "old@x.com"},
]
BINDINGS = {"sub-a1": "aws-a", "sub-b1": "aws-b", "sub-b2": "aws-b"}


class _Table:
    def __init__(self, items=(), rows=None):
        self.items = list(items)
        self.rows = dict(rows or {})

    def scan(self, **_kw):
        return {"Items": [dict(i) for i in self.items]}

    def get_item(self, Key, **_kw):
        item = self.rows.get((Key["userId"], Key["skillName"]))
        return {"Item": dict(item)} if item else {}

    def query(self, KeyConditionExpression=None, **_kw):
        return {"Items": [dict(v, userId=u, skillName=s)
                          for (u, s), v in self.rows.items()
                          if _matches(KeyConditionExpression, {"userId": u, "skillName": s})]}


def _matches(cond, item):
    """Evaluate the boto3 key conditions dashboard.py builds."""
    op, vals = cond.expression_operator, cond._values
    if op == "AND":
        return _matches(vals[0], item) and _matches(vals[1], item)
    value = item.get(vals[0].name)
    if op == "=":
        return value == vals[1]
    if op == "begins_with":
        return isinstance(value, str) and value.startswith(vals[1])
    raise NotImplementedError(op)


@pytest.fixture
def dash(monkeypatch):
    os.environ["AGENT_RUNTIME_ARN"] = ""
    import dashboard
    mod = importlib.reload(dashboard)
    skills = _Table(rows={
        ("__global__", "__tenant_env_sub-a1__"): {"mode": "ab-bundles"},
        ("__brand_aws-b__", "__tenant_env__"): {"mode": "ab-targets"},
    })
    tables = {mod.RUNTIME_SESSIONS_TABLE_NAME: _Table(SESSIONS),
              mod.FEEDBACK_TABLE_NAME: _Table(), None: skills}
    monkeypatch.setattr(mod, "_table", lambda name=None: tables.get(name, skills))
    monkeypatch.setattr(mod, "_brand_registry", lambda: dict(REGISTRY))
    lookups = []

    def bindings(subs):
        subs = list(subs)
        lookups.append(sorted(subs))
        return {s: BINDINGS[s] for s in subs if s in BINDINGS}

    monkeypatch.setattr(mod, "_brand_bindings", bindings)
    mod._test_tables = tables
    mod._test_lookups = lookups
    return mod


def _row(sid, tin, tout, model="m", svc="smarthome_smarthome.DEFAULT", day=None):
    r = {"sessionId": sid, "inTok": str(tin), "outTok": str(tout), "model": model,
         "svc": svc, "n": "1"}
    if day:
        r["day"] = day
    return r


ROWS = [_row("s-a1", 100, 10), _row("s-b1", 200, 20), _row("s-b2", 300, 30),
        _row("s-old", 50, 5), _row("s-unknown", 7, 1)]


# ---------------------------------------------------------------------------
# Session -> brand
# ---------------------------------------------------------------------------

def test_a_session_without_a_brand_resolves_through_the_binding(dash):
    owners = dash._session_owners()
    assert owners["s-a1"]["brand"] == "aws-a"
    assert owners["s-b2"]["brand"] == "aws-b"
    # An email-keyed row cannot have a binding; it is never even looked up.
    assert owners["s-old"]["brand"] == ""
    assert dash._test_lookups == [["sub-b2"]]


# ---------------------------------------------------------------------------
# Attribution dims
# ---------------------------------------------------------------------------

def test_dim_brand_buckets_by_the_sessions_brand_with_its_display_name(dash):
    out = {b["key"]: b for b in dash._attribute(ROWS, "brand")}
    assert out["aws-b"]["inputTokens"] == 500 and out["aws-b"]["sessions"] == 2
    assert out["aws-b"]["label"] == "AWS-B"
    assert out["aws-a"]["inputTokens"] == 100
    # Old and unknown sessions are a visible bucket, not silently dropped.
    assert out[dash.UNATTRIBUTED]["inputTokens"] == 57


def test_dim_user_keeps_two_brands_users_with_one_email_apart(dash):
    out = {b["key"]: b for b in dash._attribute(ROWS, "user")}
    assert out["sub-a1"]["inputTokens"] == 100 and out["sub-a1"]["label"] == "same@x.com"
    assert out["sub-b1"]["inputTokens"] == 200 and out["sub-b1"]["label"] == "same@x.com"
    assert out["sub-b1"]["brand"] == "aws-b"
    # A legacy email-keyed session buckets under that email.
    assert "old@x.com" in out


def test_dim_tenant_is_the_users_row_else_the_brands_row_else_default(dash):
    out = {b["key"]: b["inputTokens"] for b in dash._attribute(ROWS, "tenant")}
    assert out["ab-bundles"] == 100          # sub-a1's own row
    assert out["ab-targets"] == 500          # aws-b's brand row, for sub-b1 and sub-b2
    assert out["default"] == 57


def test_a_users_own_default_row_holds_them_back_from_the_brands_mode(dash):
    dash._test_tables[None].rows[("__global__", "__tenant_env_sub-b1__")] = {"mode": "default"}
    out = {b["key"]: b["inputTokens"] for b in dash._attribute(ROWS, "tenant")}
    assert out["ab-targets"] == 300 and out["default"] == 257


def test_dim_agent_needs_no_session_lookup(dash, monkeypatch):
    monkeypatch.setattr(dash, "_session_owners", lambda: pytest.fail("no scan for agent"))
    assert dash._attribute(ROWS, "agent")[0]["key"] == "smarthome_smarthome.DEFAULT"


# ---------------------------------------------------------------------------
# The spans part under a brand filter
# ---------------------------------------------------------------------------

def _fake_logs(dash, monkeypatch, daily, per_day=(), mtd=None):
    calls = []

    def run(query, days, deadline=None, start_time=None):
        calls.append({"query": query, "start_time": start_time})
        if "by bin(1d) as day\n" in query:
            return list(daily)
        if "by bin(1d) as day, attributes.session.id" in query:
            return None if per_day is None else list(per_day)
        if start_time is not None:
            return mtd
        return list(ROWS)

    monkeypatch.setattr(dash, "_run_logs_insights", run)
    return calls


DAILY = [{"day": "2026-10-01 00:00:00.000", "n": "9", "ttftP95": "900", "ttftP99": "990",
          "inTok": "650", "outTok": "65"},
         {"day": "2026-10-02 00:00:00.000", "n": "1", "ttftP95": "800", "ttftP99": "880",
          "inTok": "7", "outTok": "1"}]
PER_DAY = [_row("s-b1", 200, 20, day="2026-10-01 00:00:00.000"),
           _row("s-b2", 100, 10, day="2026-10-01 00:00:00.000"),
           _row("s-b2", 200, 20, day="2026-10-02 00:00:00.000"),
           _row("s-a1", 100, 10, day="2026-10-01 00:00:00.000")]


def test_a_brand_filter_keeps_only_that_brands_tokens(dash, monkeypatch):
    _fake_logs(dash, monkeypatch, DAILY, PER_DAY)
    out = dash._fetch_spans(7, "user", brand="aws-b")
    by_day = {p["day"][:10]: p for p in out["trend"]}
    assert by_day["2026-10-01"]["inputTokens"] == 300
    assert by_day["2026-10-02"]["inputTokens"] == 200
    assert out["totals"]["inputTokens"] == 500
    assert {b["key"] for b in out["attribution"]} == {"sub-b1", "sub-b2"}
    # A session spanning two days is still one session.
    assert {b["key"]: b["sessions"] for b in out["attribution"]}["sub-b2"] == 1


def test_under_a_brand_filter_ttft_is_labelled_all_brands(dash, monkeypatch):
    _fake_logs(dash, monkeypatch, DAILY, PER_DAY)
    out = dash._fetch_spans(7, "user", brand="aws-b")
    assert out["ttftAllBrands"] is True
    assert out["trend"][0]["ttftP95"] == 900.0      # the fleet's, by construction
    assert dash._fetch_spans(7, "user")["ttftAllBrands"] is False


def test_a_failed_per_brand_query_is_unavailable_not_zero_tokens(dash, monkeypatch):
    """The fleet trend with zeroed tokens would read as "this brand used nothing"."""
    _fake_logs(dash, monkeypatch, DAILY, per_day=None)
    out = dash._fetch_spans(7, "user", brand="aws-b")
    assert out["available"] is False and "trend" not in out


def test_unfiltered_spans_keep_the_original_two_queries(dash, monkeypatch):
    calls = _fake_logs(dash, monkeypatch, DAILY)
    out = dash._fetch_spans(7, "brand")
    assert len(calls) == 2
    assert "by attributes.session.id as sessionId" in calls[1]["query"]
    assert out["totals"]["inputTokens"] == 657


# ---------------------------------------------------------------------------
# The budget
# ---------------------------------------------------------------------------

MTD = [_row("s-a1", 100, 10), _row("s-b1", 400, 40), _row("s-b2", 500, 60),
       _row("s-old", 3, 0)]


def test_the_budget_is_month_to_date_tokens_against_the_registry_budget(dash, monkeypatch):
    calls = _fake_logs(dash, monkeypatch, DAILY, mtd=MTD)
    out = dash._fetch_budget()
    assert out["available"] is True
    by = {b["brand"]: b for b in out["brands"]}
    assert by["aws-b"]["budgetTokens"] == 1000
    assert by["aws-b"]["usedTokens"] == 1000 and by["aws-b"]["ratio"] == 1.0
    # A brand with no budget is listed, with no budget, not hidden.
    assert by["aws-a"]["budgetTokens"] is None and by["aws-a"]["usedTokens"] == 110
    assert by["aws-a"]["ratio"] is None
    assert out["unattributedTokens"] == 3
    start = datetime.fromtimestamp(calls[0]["start_time"], tz=timezone.utc)
    assert (start.day, start.hour, start.minute) == (1, 0, 0)
    assert out["month"] == start.strftime("%Y-%m")


def test_a_failed_usage_query_is_unknown_usage_not_zero(dash, monkeypatch):
    _fake_logs(dash, monkeypatch, DAILY, mtd=None)
    out = dash._fetch_budget()
    assert out["available"] is False
    assert all(b["usedTokens"] is None for b in out["brands"])
    assert {b["brand"]: b["budgetTokens"] for b in out["brands"]}["aws-b"] == 1000


def test_a_brand_filtered_budget_lists_only_that_brand(dash, monkeypatch):
    _fake_logs(dash, monkeypatch, DAILY, mtd=MTD)
    out = dash._fetch_budget(brand="aws-a")
    assert [b["brand"] for b in out["brands"]] == ["aws-a"]
    assert "unattributedTokens" not in out


# ---------------------------------------------------------------------------
# Satisfaction and release
# ---------------------------------------------------------------------------

def _vote(user, vote, brand=None):
    row = {"userId": user, "feedbackKey": f"s#{user}{vote}",
           "ts": datetime.now(timezone.utc).isoformat(), "vote": vote, "source": "user"}
    if brand:
        row["brand"] = brand
    return row


def test_satisfaction_filters_by_brand_and_resolves_old_rows_by_binding(dash):
    dash._test_tables[dash.FEEDBACK_TABLE_NAME].items = [
        _vote("sub-a1", "up", "aws-a"), _vote("sub-b1", "down", "aws-b"),
        _vote("sub-b2", "up"),             # pre-brand row: binding says aws-b
        _vote("old@x.com", "down"),        # email-keyed: unattributed
    ]
    out = dash._fetch_satisfaction(7, brand="aws-b")
    assert (out["thumbsUp"], out["thumbsDown"]) == (1, 1)
    by = {b["brand"]: (b["up"], b["down"]) for b in out["byBrand"]}
    assert by == {"aws-a": (1, 0), "aws-b": (1, 1), dash.UNATTRIBUTED: (0, 1)}


def test_satisfaction_for_a_brand_with_no_votes_is_unavailable_not_zero(dash):
    dash._test_tables[dash.FEEDBACK_TABLE_NAME].items = [_vote("sub-a1", "up", "aws-a")]
    out = dash._fetch_satisfaction(7, brand="aws-b")
    assert out["available"] is False and "csat" not in out


def test_tenant_overrides_per_brand_count_its_users_and_its_brand_row(dash):
    users, brand_rows = dash._tenant_override_counts("aws-a")
    assert (users, brand_rows) == (1, {})
    users, brand_rows = dash._tenant_override_counts("aws-b")
    assert (users, brand_rows) == (0, {"aws-b": "ab-targets"})
    users, brand_rows = dash._tenant_override_counts()
    assert (users, brand_rows) == (1, {"aws-b": "ab-targets"})


# ---------------------------------------------------------------------------
# The handler
# ---------------------------------------------------------------------------

def _get(dash, monkeypatch, **qs):
    monkeypatch.setattr(dash, "_cache_get", lambda key: None)
    keys = []
    monkeypatch.setattr(dash, "_cache_put", lambda key, payload: keys.append(key))
    resp = dash.get_dashboard({"queryStringParameters": qs})
    return resp["statusCode"], json.loads(resp["body"]), keys


def test_a_malformed_brand_is_a_400(dash, monkeypatch):
    status, _, _ = _get(dash, monkeypatch, range="7d", brand="AWS_B")
    assert status == 400


def test_dim_brand_is_accepted(dash, monkeypatch):
    _fake_logs(dash, monkeypatch, DAILY, mtd=MTD)
    status, body, _ = _get(dash, monkeypatch, range="7d", part="spans", dim="brand")
    assert status == 200 and body["spans"]["dim"] == "brand"
    assert body["budget"]["available"] is True


def test_the_brand_is_part_of_the_cache_key(dash, monkeypatch):
    _fake_logs(dash, monkeypatch, DAILY, PER_DAY, mtd=MTD)
    _, _, keys = _get(dash, monkeypatch, range="7d", part="spans", dim="user", brand="aws-b")
    assert keys == ["7d#spans#user#b=aws-b"]


def test_the_fast_part_says_which_panels_a_brand_filter_cannot_scope(dash, monkeypatch):
    for name in ("_fetch_health", "_fetch_evaluations", "_fetch_ab_comparison"):
        monkeypatch.setattr(dash, name, lambda days: {"available": False})
    monkeypatch.setattr(dash, "_fetch_release", lambda brand="": {"brand": brand})
    status, body, _ = _get(dash, monkeypatch, range="7d", brand="aws-b")
    assert status == 200
    note = body["brandFilter"]
    assert note["brand"] == "aws-b"
    assert {"health", "evaluations", "abComparison"} <= set(note["notFiltered"])
    assert "satisfaction" in note["filtered"]
    assert body["release"] == {"brand": "aws-b"}
    # No filter, no note.
    _, body, _ = _get(dash, monkeypatch, range="7d")
    assert body["brandFilter"] is None
