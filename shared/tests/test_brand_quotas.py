"""Brand quota rules: validation, the rate limits a registry implies, and the plan.

The rate limits are a pure function of the brand registry, so every save can be a
full reconcile: whatever a previous failed save left behind is corrected by the next.
"""
import os
import sys
from decimal import Decimal

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import brand_quotas as bq  # noqa: E402

BRAND = "$.context.jwt.brand"
SUB = "$.context.jwt.sub"


def _by_id(limits):
    return {l["rateLimitId"]: l for l in limits}


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

def test_a_quota_keeps_only_the_fields_given():
    assert bq.validate_quota({"requestsPerMinute": 600}) == {"requestsPerMinute": 600}
    assert bq.validate_quota({"requestsPerMinute": "600",
                              "perUserRequestsPerMinute": 60}) == {
        "requestsPerMinute": 600, "perUserRequestsPerMinute": 60}


@pytest.mark.parametrize("value", [None, {}, {"requestsPerMinute": None},
                                   {"requestsPerMinute": "", "perUserRequestsPerMinute": None}])
def test_an_empty_quota_means_remove_it(value):
    assert bq.validate_quota(value) is None


@pytest.mark.parametrize("bad", [0, -1, 1.5, "ten", True, [5], 10_000_001])
def test_a_rate_must_be_a_whole_number_from_1_to_the_service_cap(bad):
    with pytest.raises(bq.QuotaError):
        bq.validate_quota({"requestsPerMinute": bad})


def test_zero_is_refused_because_it_suspends_the_brand_rather_than_limiting_it():
    with pytest.raises(bq.QuotaError, match="at least 1"):
        bq.validate_quota({"perUserRequestsPerMinute": 0})


def test_an_unknown_quota_field_is_refused_rather_than_silently_dropped():
    with pytest.raises(bq.QuotaError, match="unknown"):
        bq.validate_quota({"requestsPerHour": 5})


def test_a_quota_must_be_an_object():
    with pytest.raises(bq.QuotaError):
        bq.validate_quota(600)


def test_a_budget_is_a_positive_whole_number_or_none():
    assert bq.validate_budget(2_000_000) == 2_000_000
    assert bq.validate_budget(None) is None
    for bad in (0, -5, "lots", 2.5):
        with pytest.raises(bq.QuotaError):
            bq.validate_budget(bad)


def test_stored_values_are_read_through_dynamodb_decimals():
    row = {"quota": {"requestsPerMinute": Decimal("600")},
           "tokenBudgetMonthly": Decimal("5000000")}
    assert bq.quota_of(row) == {"requestsPerMinute": 600}
    assert bq.budget_of(row) == 5_000_000


def test_a_malformed_stored_value_reads_as_no_limit_not_an_error():
    """One hand-edited row must not fail every registry read."""
    assert bq.quota_of({"quota": {"requestsPerMinute": "lots"}}) == {}
    assert bq.quota_of({"quota": "600"}) == {}
    assert bq.budget_of({"tokenBudgetMonthly": -1}) is None
    assert bq.quota_of(None) == {} and bq.budget_of({}) is None


# ---------------------------------------------------------------------------
# The rate limits a registry implies
# ---------------------------------------------------------------------------

REGISTRY = {
    "aws-b": {"quota": {"requestsPerMinute": 300, "perUserRequestsPerMinute": 30}},
    "aws-a": {"quota": {"requestsPerMinute": 600}},
    "aws-c": {},
}


def test_the_pool_is_one_shared_bucket_per_brand_keyed_on_the_brand_claim():
    pool = _by_id(bq.desired_rate_limits(REGISTRY))["brand-pool"]
    assert pool["dimensionKeys"] == [BRAND]
    assert pool["entries"] == [
        {"dimensions": {BRAND: "aws-a"}, "requests": [{"rate": 600, "period": "minute"}]},
        {"dimensions": {BRAND: "aws-b"}, "requests": [{"rate": 300, "period": "minute"}]},
    ]


def test_the_per_user_limit_gives_each_sub_of_a_brand_its_own_bucket():
    user = _by_id(bq.desired_rate_limits(REGISTRY))["brand-user"]
    # brand first: `*` is legal only in trailing positions.
    assert user["dimensionKeys"] == [BRAND, SUB]
    assert user["entries"] == [
        {"dimensions": {BRAND: "aws-b", SUB: "*"},
         "requests": [{"rate": 30, "period": "minute"}]},
    ]


def test_no_wildcard_default_is_added_so_a_brand_without_a_quota_is_unlimited():
    for limit in bq.desired_rate_limits(REGISTRY):
        brands_named = {e["dimensions"][BRAND] for e in limit["entries"]}
        assert "*" not in brands_named
        assert "aws-c" not in brands_named


def test_no_brand_with_a_quota_means_both_limits_must_not_exist():
    """The API needs at least one entry; an empty limit is a delete."""
    assert all(not l["entries"] for l in bq.desired_rate_limits({"aws-a": {}}))


def test_descriptions_are_ascii_without_em_dashes():
    for limit in bq.desired_rate_limits(REGISTRY):
        assert limit["description"].isascii()
        assert "—" not in limit["description"]
        assert len(limit["description"]) <= 512


def test_rate_limit_ids_fit_the_service_pattern():
    import re
    pattern = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9\-_\.]{0,62}[a-zA-Z0-9]$")
    assert all(pattern.match(l["rateLimitId"]) for l in bq.desired_rate_limits({}))


# ---------------------------------------------------------------------------
# The plan
# ---------------------------------------------------------------------------

def _existing(spec, **over):
    out = {"rateLimitId": spec["rateLimitId"], "dimensionKeys": list(spec["dimensionKeys"]),
           "description": spec["description"], "status": "ACTIVE",
           # The service hands rates back as doubles, in its own order.
           "entries": [dict(e, requests=[{"rate": float(e["requests"][0]["rate"]),
                                          "period": "minute"}])
                       for e in reversed(spec["entries"])]}
    out.update(over)
    return out


def _actions(steps):
    return {s["rateLimitId"]: s["action"] for s in steps}


def test_a_fresh_gateway_creates_what_is_needed_and_nothing_else():
    desired = bq.desired_rate_limits({"aws-a": {"quota": {"requestsPerMinute": 600}}})
    assert _actions(bq.plan(desired, [])) == {"brand-pool": "create", "brand-user": "absent"}


def test_an_identical_limit_is_left_alone_despite_float_rates_and_order():
    desired = bq.desired_rate_limits(REGISTRY)
    existing = [_existing(s) for s in desired]
    assert _actions(bq.plan(desired, existing)) == {
        "brand-pool": "unchanged", "brand-user": "unchanged"}


def test_a_changed_rate_is_an_update():
    desired = bq.desired_rate_limits(REGISTRY)
    stale = _existing(desired[0], entries=[
        {"dimensions": {BRAND: "aws-a"}, "requests": [{"rate": 1.0, "period": "minute"}]}])
    assert _actions(bq.plan(desired, [stale]))["brand-pool"] == "update"


def test_a_limit_no_brand_needs_any_more_is_deleted():
    before = bq.desired_rate_limits(REGISTRY)
    existing = [_existing(s) for s in before]
    after = bq.desired_rate_limits({"aws-a": {"quota": {"requestsPerMinute": 600}}})
    assert _actions(bq.plan(after, existing)) == {
        "brand-pool": "update", "brand-user": "delete"}


def test_our_id_with_other_dimension_keys_is_a_conflict_not_a_silent_delete():
    desired = bq.desired_rate_limits(REGISTRY)
    wrong = _existing(desired[0], dimensionKeys=["$.context.jwt.sub"])
    step = next(s for s in bq.plan(desired, [wrong]) if s["rateLimitId"] == "brand-pool")
    assert step["action"] == "conflict" and "cannot be changed" in step["reason"]


def test_someone_elses_limit_on_our_keys_is_a_conflict_and_is_never_touched():
    desired = bq.desired_rate_limits(REGISTRY)
    theirs = _existing(desired[0], rateLimitId="hand-made")
    steps = bq.plan(desired, [theirs])
    step = next(s for s in steps if s["rateLimitId"] == "brand-pool")
    assert step["action"] == "conflict" and "hand-made" in step["reason"]
    assert all(s["rateLimitId"] != "hand-made" for s in steps)


def test_other_rate_limits_on_the_gateway_are_ignored():
    desired = bq.desired_rate_limits(REGISTRY)
    unrelated = {"rateLimitId": "per-target", "dimensionKeys": ["targetName"],
                 "entries": [{"dimensions": {"targetName": "*"},
                              "requests": [{"rate": 5, "period": "second"}]}]}
    steps = bq.plan(desired, [unrelated])
    assert _actions(steps) == {"brand-pool": "create", "brand-user": "create"}
