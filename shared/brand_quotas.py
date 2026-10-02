"""Brand quotas and budgets: registry fields -> AgentCore Gateway rate limits. Pure.

A brand registry row `("__brand__", <id>)` (shared/brands.py) may carry

    quota               {requestsPerMinute, perUserRequestsPerMinute}   ints, each optional
    tokenBudgetMonthly  int, tokens per calendar month (UTC)            optional

Absent means none: no rate limit, no budget. The budget is a REPORTING figure (the
dashboard shows month-to-date tokens against it); nothing enforces it. The quota is
ENFORCED, by the gateways' customer rate limits, which this module derives.

The two rate limits, identical on the tool gateway and on the A2A gateway:

    brand-pool  dimensionKeys [$.context.jwt.brand]
                one entry per brand with requestsPerMinute: {brand: <id>}, so every
                user of the brand draws from ONE shared bucket.
    brand-user  dimensionKeys [$.context.jwt.brand, $.context.jwt.sub]
                one entry per brand with perUserRequestsPerMinute: {brand: <id>,
                sub: "*"}. `*` gives each distinct sub its own bucket at that rate,
                so one user cannot drain the brand's pool. `*` is legal only in
                trailing positions, which is why `brand` comes first.

Both are evaluated (AND); the most specific entry wins; a request no entry matches is
not limited by that rate limit. A request is counted per GATEWAY call, so an MCP
`tools/list` counts like a tool call: the numbers are gateway requests, not chat
turns.

No `*` default entries, on purpose:
  - `{brand: "*"}` would put an implicit limit on every brand that has none, which
    contradicts "absent = no quota".
  - It would not catch the callers it might seem to be for. A token with no `brand`
    claim (an unbound staff account) leaves the dimension unresolved, and the gateway
    then SKIPS the rate limit (fail-open). No entry can match an absent claim.
So a brand is limited exactly when its row says so, and an unbound caller is limited
by the service quotas only.

The gateway caps one rate limit at 1,000 entries, and a rate's range is 0 to
10,000,000. Zero blocks all matching traffic, which is a suspension rather than a
quota, so this module accepts 1 and up only.

Canonical copy. cdk/lambda/admin-api/brand_quotas.py is a byte-identical copy (the
admin Lambda is packaged from its own directory), held identical by
shared/tests/test_brand_quotas_parity.py.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Iterable, Mapping

POOL_LIMIT_ID = "brand-pool"
USER_LIMIT_ID = "brand-user"
BRAND_KEY = "$.context.jwt.brand"
SUB_KEY = "$.context.jwt.sub"
WILDCARD = "*"
PERIOD = "minute"

MAX_RATE = 10_000_000
MAX_ENTRIES = 1000
# A month of tokens for a large tenant is in the billions; this cap only refuses a
# typo with a dozen extra digits.
MAX_BUDGET_TOKENS = 10 ** 13

POOL_FIELD = "requestsPerMinute"
USER_FIELD = "perUserRequestsPerMinute"
QUOTA_FIELDS = (POOL_FIELD, USER_FIELD)
BUDGET_FIELD = "tokenBudgetMonthly"

# ASCII only: these land in an AWS resource description.
_POOL_DESCRIPTION = (
    "SmartHome brand pool: one shared requests-per-minute bucket per brand. "
    "Managed by the admin API from the brand registry (PUT /brands); "
    "edits made directly here are overwritten.")
_USER_DESCRIPTION = (
    "SmartHome per-user limit within a brand: one requests-per-minute bucket per "
    "user (sub) of each brand. Managed by the admin API from the brand registry "
    "(PUT /brands); edits made directly here are overwritten.")


class QuotaError(ValueError):
    """A quota or budget value the API refuses (HTTP 400)."""


def _as_int(value: Any, field: str, maximum: int) -> int | None:
    """None/"" -> None; a whole number in [1, maximum] -> int; anything else raises."""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise QuotaError(f"{field} must be a whole number, not {value!r}")
    if isinstance(value, str):
        value = value.strip()
        if not value.isdigit():
            raise QuotaError(f"{field} must be a whole number, not {value!r}")
        number = int(value)
    elif isinstance(value, (int, Decimal, float)):
        if isinstance(value, (Decimal, float)) and value != int(value):
            raise QuotaError(f"{field} must be a whole number, not {value!r}")
        number = int(value)
    else:
        raise QuotaError(f"{field} must be a whole number, not {type(value).__name__}")
    if number < 1:
        raise QuotaError(
            f"{field} must be at least 1; to lift the limit, leave it empty")
    if number > maximum:
        raise QuotaError(f"{field} must be at most {maximum:,}")
    return number


def validate_quota(value: Any) -> dict[str, int] | None:
    """A `quota` from a request body -> the dict to store, or None to remove it.

    The quota is one value: a PUT that names `quota` replaces it whole, and a field
    left out (or null) inside it means "no limit of that kind". None, or a quota with
    no field set, removes the quota.
    """
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise QuotaError("quota must be an object {requestsPerMinute, "
                         "perUserRequestsPerMinute} or null")
    unknown = sorted(set(value) - set(QUOTA_FIELDS))
    if unknown:
        raise QuotaError(f"quota has unknown field(s) {unknown}; "
                         f"the fields are {list(QUOTA_FIELDS)}")
    out = {}
    for field in QUOTA_FIELDS:
        number = _as_int(value.get(field), field, MAX_RATE)
        if number is not None:
            out[field] = number
    return out or None


def validate_budget(value: Any) -> int | None:
    """A `tokenBudgetMonthly` from a request body -> the int to store, or None."""
    return _as_int(value, BUDGET_FIELD, MAX_BUDGET_TOKENS)


def quota_of(row: Mapping[str, Any] | None) -> dict[str, int]:
    """The quota a registry row carries, tolerating DynamoDB Decimals.

    A malformed stored value counts as no limit rather than raising: a registry
    read must never fail because one brand's row was hand-edited, and "no limit"
    is the documented meaning of an absent quota.
    """
    raw = (row or {}).get("quota")
    if not isinstance(raw, Mapping):
        return {}
    out = {}
    for field in QUOTA_FIELDS:
        try:
            number = _as_int(raw.get(field), field, MAX_RATE)
        except QuotaError:
            number = None
        if number is not None:
            out[field] = number
    return out


def budget_of(row: Mapping[str, Any] | None) -> int | None:
    """The monthly token budget a registry row carries, or None (no budget)."""
    try:
        return _as_int((row or {}).get(BUDGET_FIELD), BUDGET_FIELD, MAX_BUDGET_TOKENS)
    except QuotaError:
        return None


def _requests(rate: int) -> list[dict]:
    return [{"rate": rate, "period": PERIOD}]


def desired_rate_limits(registry: Mapping[str, Mapping[str, Any]]) -> list[dict]:
    """The two rate limits the registry implies, for one gateway.

    `registry` is {brandId: row} (brands.registry: ACTIVE brands only, so a disabled
    brand's quota drops out). A limit whose `entries` is empty must NOT exist: the
    API requires at least one entry, and "no brand has this quota" means delete.
    Entries are sorted by brand so the same registry always yields the same request.
    """
    pool, per_user = [], []
    for brand in sorted(registry):
        quota = quota_of(registry[brand])
        if POOL_FIELD in quota:
            pool.append({"dimensions": {BRAND_KEY: brand},
                         "requests": _requests(quota[POOL_FIELD])})
        if USER_FIELD in quota:
            per_user.append({"dimensions": {BRAND_KEY: brand, SUB_KEY: WILDCARD},
                             "requests": _requests(quota[USER_FIELD])})
    if len(pool) > MAX_ENTRIES or len(per_user) > MAX_ENTRIES:
        raise QuotaError(f"more than {MAX_ENTRIES} brands carry a quota; one gateway "
                         f"rate limit holds at most {MAX_ENTRIES} entries")
    return [
        {"rateLimitId": POOL_LIMIT_ID, "description": _POOL_DESCRIPTION,
         "dimensionKeys": [BRAND_KEY], "entries": pool},
        {"rateLimitId": USER_LIMIT_ID, "description": _USER_DESCRIPTION,
         "dimensionKeys": [BRAND_KEY, SUB_KEY], "entries": per_user},
    ]


def normalize_entries(entries: Iterable[Mapping[str, Any]] | None) -> tuple:
    """A comparable form of a rate limit's entries: order-free, rates as floats.

    The service returns rates as doubles and may return entries in any order, so a
    plain `==` against what was sent would report every unchanged limit as changed
    and re-issue an Update on each save.
    """
    out = []
    for entry in entries or []:
        dims = tuple(sorted((str(k), str(v))
                            for k, v in (entry.get("dimensions") or {}).items()))
        metrics = []
        for metric in ("requests", "tokens", "connections"):
            for cfg in entry.get(metric) or []:
                metrics.append((metric, float(cfg.get("rate", 0)),
                                str(cfg.get("period", ""))))
        out.append((dims, tuple(sorted(metrics))))
    return tuple(sorted(out))


def plan(desired: list[dict], existing: Iterable[Mapping[str, Any]]) -> list[dict]:
    """What to do on one gateway to reach `desired`, given its current rate limits.

    One step per desired limit, `action` in:
      create     not there yet
      update     there, same keys, different entries (dimension keys are immutable)
      unchanged  there and identical
      delete     there, and no brand needs it any more
      absent     not there and not needed
      conflict   cannot proceed without a human: our id holds different dimension
                 keys, or another rate limit already uses our keys (the service
                 allows one rate limit per key set). Never resolved by deleting
                 someone else's limit.
    Rate limits with other ids are otherwise left alone.
    """
    current = {str(r.get("rateLimitId")): r for r in existing or []}
    steps = []
    for spec in desired:
        rid = spec["rateLimitId"]
        keys = list(spec["dimensionKeys"])
        have = current.get(rid)
        if not spec["entries"]:
            steps.append({"action": "delete" if have else "absent",
                          "rateLimitId": rid, "spec": spec})
            continue
        if have is None:
            other = next((r for r in current.values()
                          if list(r.get("dimensionKeys") or []) == keys), None)
            if other is not None:
                steps.append({
                    "action": "conflict", "rateLimitId": rid, "spec": spec,
                    "reason": (f"rate limit {other.get('rateLimitId')!r} already uses "
                               f"dimension keys {keys}; the gateway allows one rate "
                               f"limit per key set. Delete it, then save again.")})
            else:
                steps.append({"action": "create", "rateLimitId": rid, "spec": spec})
            continue
        if list(have.get("dimensionKeys") or []) != keys:
            steps.append({
                "action": "conflict", "rateLimitId": rid, "spec": spec,
                "reason": (f"rate limit {rid!r} exists with dimension keys "
                           f"{list(have.get('dimensionKeys') or [])}, not {keys}; "
                           f"dimension keys cannot be changed in place. Delete it, "
                           f"then save again.")})
            continue
        same = (normalize_entries(have.get("entries")) == normalize_entries(spec["entries"])
                and (have.get("description") or "") == spec["description"])
        steps.append({"action": "unchanged" if same else "update",
                      "rateLimitId": rid, "spec": spec})
    return steps
