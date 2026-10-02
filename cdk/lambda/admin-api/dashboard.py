"""Agent ops Dashboard aggregation — `GET /dashboard`.

Dispatched by `index.py` for `/dashboard`. Feeds the Overview page's ops
dashboard (6 metric groups; see spec
`docs/superpowers/specs/2026-07-29-overview-ops-dashboard-design.md`).

Two-stage by design:

  GET /dashboard?range=7d                    → fast part (~2s)
  GET /dashboard?range=7d&part=spans&dim=user → slow part (Logs Insights, 10-20s)

Both take `brand=<id>` to scope the page to one brand. Not every panel CAN be
scoped, and the payload says which (`brandFilter`):

  filtered      satisfaction (each vote records its brand), the release panel's
                tenant-override count, token trend/attribution/totals (spans carry
                `session.id`, the sessions table maps it to a brand), the budget
  not filtered  health, evaluations, A/B: CloudWatch metrics whose only dimensions
                are the runtime / service.name / eval config, with no brand
                dimension to select on; release versions and endpoints, which are
                platform objects; TTFT percentiles, because a percentile cannot be
                recombined from per-session rows after the fact (they stay
                all-brands and are labelled so)

A session row that predates `brand` resolves through the user's binding
`(<sub>, "__brand__")`; one keyed by an email (pre-sub rows) stays unattributed.

The fast part is CloudWatch GetMetricData + AgentCore control-plane calls.
The slow part is a Logs Insights query over `aws/spans` — TTFT is NOT
available as a CloudWatch metric (the `bedrock-agentcore` OTel namespace
lists `gen_ai.client.operation.duration` but returns zero datapoints), so
per-request latency + token split have to come from the Strands spans.

Results are cached in the existing `smarthome-skills` table under
`__dashboard_cache_{key}__` sort keys (same "reserved SK" pattern as
`optimization.py` / `tenant_env.py`, so no extra table) because Logs
Insights bills by bytes scanned and admins reload Overview often.

Every block degrades independently: a failing block yields `None`/`{}` for
its own card rather than a 500 for the whole page.
"""
import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone

import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

import brand_quotas
import brands
import config_layers

logger = logging.getLogger(__name__)

AWS_REGION = os.environ.get("AWS_REGION", "us-west-2")
SKILLS_TABLE_NAME = os.environ.get("SKILLS_TABLE_NAME", "smarthome-skills")
RUNTIME_SESSIONS_TABLE_NAME = os.environ.get(
    "RUNTIME_SESSIONS_TABLE_NAME", "smarthome-runtime-sessions"
)
FEEDBACK_TABLE_NAME = os.environ.get("FEEDBACK_TABLE_NAME", "smarthome-feedback")
RUNTIME_ARN = os.environ.get("AGENT_RUNTIME_ARN", "")
VOICE_RUNTIME_ARN = os.environ.get("VOICE_AGENT_RUNTIME_ARN", "")
# Comma-separated extra runtime ARNs to fold into the health block (A2A
# specialist runtimes, the bundles runtime, …). Set by setup-agentcore.py /
# a2a-agent-registry/deploy.py as those runtimes come and go.
EXTRA_RUNTIME_ARNS = os.environ.get("DASHBOARD_EXTRA_RUNTIME_ARNS", "")

# Where AgentCore Runtime writes its OTel spans.
#
# It used to be the account-wide `aws/spans` group, and this page read that. It
# is not any more: AgentCore moved trace export into each runtime's OWN log
# group (a `spans` stream inside
# `/aws/bedrock-agentcore/runtimes/{runtimeId}-DEFAULT`). The cutover was clean
# and completely silent — for the orchestrator, `aws/spans` stops at
# 2026-08-05 02:12 and the runtime-local stream starts at 02:28; the sub-agents
# followed on 2026-08-09. Nothing errored, no permission was denied, and the
# Logs Insights query kept succeeding: it simply matched zero records, so the
# TTFT and token-split cards read "no data" for six days as if the system were
# idle.
#
# `aws/spans` is kept in the list rather than replaced. Both are queried and the
# results merged, because a `range=30d` window still straddles the cutover, and
# dropping the old group would erase five of those weeks' history from a page
# whose entire purpose is a trend line.
LEGACY_SPANS_LOG_GROUP = "aws/spans"
SPANS_LOG_GROUP = LEGACY_SPANS_LOG_GROUP  # retained for callers that import it

# Cache rows live on the global partition of the skills table.
CACHE_PK = "__global__"
CACHE_SK_PREFIX = "__dashboard_cache_"
CACHE_SK_SUFFIX = "__"
CACHE_TTL_SECONDS = 300  # 5 minutes

# Total wall-clock budget shared by ALL Logs Insights queries in one request.
# API Gateway's integration timeout is a hard 29s and cannot be raised, so the
# two spans queries must finish (or give up) inside this budget and still leave
# room to serialise the response.
SPANS_QUERY_BUDGET_SECONDS = 22

# Widened to 90d on 2026-08-11. Measured before doing it: a single 90d Logs
# Insights query takes 3.2s against the 22s budget below, and scanning grows only
# 8% from 30d to 90d (798k -> 865k records) because the older weeks hold little
# data. So no chunking, no query rewrite, nothing to optimise.
#
# Chunking the window (e.g. 18 x 5d in parallel) was measured too: it saves 0.6s
# and introduces two failure modes, both reproduced against this account.
#   1. A chunk lying ENTIRELY outside a group's retention is a hard 400
#      (MalformedQueryException), not an empty result. `aws/spans` keeps 30 days,
#      so every chunk older than that fails outright. One wide window is fine,
#      because it overlaps retention and CloudWatch clips it itself.
#   2. Guarding against (1) by dropping `aws/spans` from the older chunks
#      SILENTLY loses data held only there — measured: a d-30..d-25 chunk
#      returned 1 real day with the group and 0 without it, no error either way.
# `tests/test_dashboard_ranges.py` asserts one start_query per query regardless of
# window length, so this cannot be "optimised" back into a data-loss bug.
RANGES = {"24h": 1, "7d": 7, "30d": 30, "60d": 60, "90d": 90}
DIMS = ("user", "tenant", "agent", "brand")

# The bucket for tokens or votes whose brand (or user) could not be resolved: an
# email-keyed session row from before the sub migration, or a session the sessions
# table never saw. Reported as its own bucket rather than dropped, so the per-brand
# totals visibly do not add up to the fleet total instead of silently not doing so.
UNATTRIBUTED = "(unattributed)"

# Panels the `brand` filter cannot scope, and why. Returned in `brandFilter` so the
# console can label them rather than imply they were filtered.
NOT_BRAND_FILTERABLE = {
    "health": "CloudWatch runtime metrics have no brand dimension",
    "evaluations": "evaluation metrics are dimensioned by service.name only",
    "abComparison": "A/B metrics are dimensioned by eval config and service.name only",
    "release": "runtime versions, endpoints and A/B tests are platform-wide; only the "
               "tenant-override count is per brand",
}
TTFT_NOT_FILTERABLE = ("TTFT percentiles cannot be recombined per brand from "
                       "per-session rows; they are for all brands")

# What a BRAND administrator (admin_roles.py) is not shown at all. A platform admin
# filtering by brand gets these panels labelled as all-brands; a brand admin would be
# reading platform-wide numbers, so they are removed instead. Keyed like
# `brandFilter.notFiltered`: a top-level panel, or `spans.ttft`.
BRAND_ADMIN_OMITTED = {**NOT_BRAND_FILTERABLE, "spans.ttft": TTFT_NOT_FILTERABLE}

# The satisfaction card's bucket for votes on turns that consulted nothing: the
# orchestrator answered from its own model, with no A2A specialist and no tool.
# Phrased as a statement about the turn, not as a null marker — the previous
# "(no delegation)" read like a missing field, and a label that looks like a data
# problem gets investigated as one.
NO_DELEGATION_LABEL = "No Sub-Agent Delegation"

# The 11 online evaluators actually emitting for this project. Each is its
# own metric name in the `Bedrock-AgentCore/Evaluations` namespace.
# `smarthome_SmartHomeQuality` uses a Numerical rating scale (observed mean
# ~3.47), not 0-1, so the UI must not render it as a percentage.
EVALUATORS = [
    "Builtin.Correctness",
    "Builtin.Helpfulness",
    "Builtin.InstructionFollowing",
    "Builtin.ToolSelectionAccuracy",
    "Builtin.GoalSuccessRate",
    "Builtin.Conciseness",
    "Builtin.ResponseRelevance",
    "Builtin.Refusal",
    "Builtin.Harmfulness",
    "Builtin.Stereotyping",
    "smarthome_SmartHomeQuality",
]
NON_RATIO_EVALUATORS = {"smarthome_SmartHomeQuality"}

# Service name as it appears on spans/eval metrics for the text runtime.
# Kept as its own constant because the A/B block's per-variant dimensions are
# text-runtime-only (the control/treatment endpoints hang off this runtime).
# The orchestrator's own service.name. Kept as a constant because two things
# genuinely are orchestrator-specific rather than fleet-wide:
#
#  - the A/B evaluation metrics, which are emitted by the online-eval configs
#    attached to the text runtime and to no other (verified against
#    Bedrock-AgentCore/Evaluations: only this service.name has them);
#  - the fallback entry in `_service_names()`, so the fleet filter still names the
#    orchestrator even if the ARN env vars are empty.
#
# Everything that IS fleet-wide derives its list from the runtime ARNs instead —
# see `_service_names()` — so a new sub-agent needs no code change here.
ORCHESTRATOR_SERVICE_NAME = "smarthome_smarthome.DEFAULT"


def service_name_for(agent_id: str) -> str:
    """The `service.name` a given fleet agentId reports spans under.

    Derived from the configured runtime ARNs, so it answers for any deployed
    agent rather than only the orchestrator. Returns "" for an unknown id, which
    callers treat as "no per-agent data" rather than silently falling back to the
    orchestrator's — attributing one agent's metrics to another is worse than
    showing none.
    """
    if not agent_id:
        return ""
    for arn in _all_runtime_arns():
        svc = _service_name_from_arn(arn)
        name = svc.split(".")[0]
        head, _, tail = name.partition("_")
        candidate = (name if tail and tail != head else head) or name
        if candidate == agent_id:
            return svc
    return ""

_clients = {}


def _client(service):
    if service not in _clients:
        _clients[service] = boto3.client(service, region_name=AWS_REGION)
    return _clients[service]


def _table(name=None):
    return boto3.resource("dynamodb", region_name=AWS_REGION).Table(
        name or SKILLS_TABLE_NAME
    )


def _resp(status, body):
    return {
        "statusCode": status,
        "headers": {
            "Content-Type": "application/json",
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Headers": "Content-Type,Authorization",
            "Access-Control-Allow-Methods": "GET,POST,PUT,DELETE,OPTIONS",
        },
        "body": json.dumps(body, default=str),
    }


def _runtime_id_from_arn(arn):
    """`...:runtime/smarthome_smarthome-ee97ToCthI` → `smarthome_smarthome-ee97ToCthI`."""
    if not arn or ":" not in arn:
        return ""
    tail = arn.split(":")[-1]
    return tail.split("/", 1)[1] if "/" in tail else tail


def _runtime_name_from_arn(arn):
    """Runtime id minus its random suffix → `smarthome_smarthome`."""
    rid = _runtime_id_from_arn(arn)
    return rid.rsplit("-", 1)[0] if "-" in rid else rid


# ---------------------------------------------------------------------------
# Service-name allowlist
#
# Every runtime OTel-tags its spans and eval metrics with
# `service.name = <agentRuntimeName>.<endpointName>`. The spans queries used to
# filter `like /smarthome/`, which silently excluded the A2A specialist
# runtimes (`sha2aenergy_sha2aenergy.DEFAULT` and friends) — their tokens are
# real spend but never reached this dashboard.
#
# An exact allowlist rather than a widened regex: this AWS account is shared
# with unrelated projects (midea-langgraph, hermes-agent, demo0731, …), and a
# prefix regex would eventually pull a stranger's traffic into these numbers.
# ---------------------------------------------------------------------------

def _service_name_from_arn(arn, endpoint="DEFAULT"):
    """`...:runtime/smarthome_smarthome-ee97ToCthI` → `smarthome_smarthome.DEFAULT`."""
    name = _runtime_name_from_arn(arn)
    return f"{name}.{endpoint}" if name else ""


def _extra_runtime_arns():
    return [a.strip() for a in EXTRA_RUNTIME_ARNS.split(",") if a.strip()]


# The Registry-derived half of the allowlist, cached per container.
#
# `DASHBOARD_EXTRA_RUNTIME_ARNS` is a hand-maintained list, and every failure it has
# ever had is the same one: a sub-agent exists, nobody added it, and its tokens are
# missing from a page that gives no sign anything is missing. It is also
# script-patched env, which `cdk deploy` silently wipes whenever the CDK-DECLARED
# environment map changes — so the list can go from correct to empty with no error.
#
# An APPROVED Registry record already names its runtime, in the card's `url`. Deriving
# from it means a third-party team that registers an agent is on the dashboard with no
# cross-team step at all. The env var is KEPT and unioned rather than replaced: it also
# carries the bundles/voice runtimes, which have no Registry record.
_REGISTRY_ARNS_TTL_SECONDS = 300
_registry_arns_cache = {"at": 0.0, "arns": []}


def _registry_runtime_arns():
    """Runtime ARNs named by APPROVED AGENT records, or the last known list.

    Never raises and never returns a SHORTER list on failure: on an error it serves the
    previous answer. Dropping a runtime from this allowlist does not error anywhere — it
    silently removes that agent's data from every spans card, which is the failure this
    function exists to stop, so a Registry blip must not cause it.
    """
    now = time.time()
    if now - _registry_arns_cache["at"] < _REGISTRY_ARNS_TTL_SECONDS:
        return list(_registry_arns_cache["arns"])
    try:
        import a2a_runtimes
        import agent_registry as registry_ns

        registry_id = os.environ.get("REGISTRY_ID", "")
        if not registry_id or registry_id.startswith("PLACEHOLDER"):
            return list(_registry_arns_cache["arns"])
        client = registry_ns.registry_client(AWS_REGION)
        control = _client("bedrock-agentcore-control")
        arns, token = [], None
        while True:
            kwargs = {"registryId": registry_id, "maxResults": 50,
                      "filters": [{"name": "recordType",
                                   "values": [registry_ns.RECORD_TYPE_AGENT]}]}
            if token:
                kwargs["nextToken"] = token
            page = client.list_registry_records(**kwargs)
            for record in page.get("registryRecords", []):
                if (record.get("status") or "") != registry_ns.STATUS_APPROVED:
                    continue
                record_id = record.get("recordId", "")
                if not record_id:
                    continue
                detail = client.get_registry_record(
                    registryId=registry_id, recordId=record_id)
                raw = registry_ns.read_agent_card(detail)
                if not raw:
                    continue
                url = (json.loads(raw) or {}).get("url") or ""
                arn = a2a_runtimes.resolve_arn(url, control)
                if arn and arn not in arns:
                    arns.append(arn)
            token = page.get("nextToken")
            if not token:
                break
        _registry_arns_cache.update({"at": now, "arns": arns})
        logger.info("dashboard allowlist: %d runtime ARN(s) from the Registry",
                    len(arns))
        return list(arns)
    except Exception as e:  # noqa: BLE001
        logger.warning("could not derive runtime ARNs from the Registry (%s); "
                       "using the last known list of %d", e,
                       len(_registry_arns_cache["arns"]))
        return list(_registry_arns_cache["arns"])


def _all_runtime_arns():
    """Text + voice + Registry-derived sub-agents + any manual extras.

    De-duplicated, order preserved, and the union is on purpose: the Registry covers
    every registered A2A agent automatically, while the env var still carries the
    runtimes that have no Registry record (voice, bundles) and any manual override.
    """
    out = []
    for arn in [RUNTIME_ARN, VOICE_RUNTIME_ARN,
                *_registry_runtime_arns(), *_extra_runtime_arns()]:
        if arn and arn not in out:
            out.append(arn)
    return out


def _service_names():
    """Exact service.name values this project owns.

    Derived from the configured runtime ARNs so a newly deployed A2A agent is
    covered by setting DASHBOARD_EXTRA_RUNTIME_ARNS — no code change needed.
    """
    out = []
    for arn in _all_runtime_arns():
        svc = _service_name_from_arn(arn)
        if svc and svc not in out:
            out.append(svc)
    if ORCHESTRATOR_SERVICE_NAME not in out:
        out.insert(0, ORCHESTRATOR_SERVICE_NAME)
    return out


def _spans_service_filter():
    """Logs Insights clause restricting spans to this project's runtimes.

    `in [...]` is an exact match — verified against aws/spans, where it
    returned only our runtimes and excluded every unrelated project.

    Still applied when querying the per-runtime groups, where it is redundant by
    construction. Cheap, and it keeps one query string correct for both sources
    rather than forking it.
    """
    names = ", ".join(f'"{n}"' for n in _service_names())
    return f"| filter resource.attributes.service.name in [{names}]\n"


def _runtime_span_log_groups():
    """The per-runtime span log groups for every runtime this project owns.

    One group per runtime, which is where AgentCore writes spans now. Empty if no
    runtime ARN is configured, in which case the caller falls back to the legacy
    account-wide group alone.
    """
    out = []
    for arn in _all_runtime_arns():
        runtime_id = _runtime_id_from_arn(arn)
        if runtime_id:
            group = f"/aws/bedrock-agentcore/runtimes/{runtime_id}-DEFAULT"
            if group not in out:
                out.append(group)
    return out


def _existing_log_groups(names):
    """Filter `names` down to the groups that exist, preserving order.

    Necessary, not defensive: `StartQuery` rejects the WHOLE request with
    ResourceNotFoundException if any single named group is missing, so one
    torn-down sub-agent runtime still listed in DASHBOARD_EXTRA_RUNTIME_ARNS
    would take the entire dashboard down with it. Verified against the live
    account by naming one real group and one fake one.

    A describe failure returns the list unfiltered rather than empty: losing the
    ability to check is not evidence that nothing exists, and the query's own
    error handling is the backstop.
    """
    logs = _client("logs")
    found = []
    for name in names:
        try:
            resp = logs.describe_log_groups(logGroupNamePrefix=name, limit=50)
        except Exception as e:  # noqa: BLE001
            logger.warning("describe_log_groups failed for %s: %s", name, e)
            return list(names)
        if any(g.get("logGroupName") == name for g in resp.get("logGroups", [])):
            found.append(name)
        else:
            logger.info("span log group %s does not exist; skipping", name)
    return found


def _spans_log_groups():
    """Every log group that could hold this project's spans, newest source first.

    Both sources are queried together because a 30d window straddles the
    2026-08-05 cutover described at LEGACY_SPANS_LOG_GROUP. Logs Insights unions
    the groups itself, and the `service.name` filter keeps other projects out of
    the legacy one.
    """
    return _existing_log_groups(
        [*_runtime_span_log_groups(), LEGACY_SPANS_LOG_GROUP]
    )


def _spans_data_from(trend, days):
    """Where this window's span data actually starts, or None if it spans it all.

    Reported so a 90d view can say "span data begins <date>" rather than leaving
    the reader to assume the empty first half was a quiet period. Derived from the
    FIRST DAY THAT RETURNED DATA, not from log-group creation time: an earlier
    attempt used the oldest group's creation date and got 2026-04-12 — true (the
    group existed) but useless, because the group held no spans until July. That
    reading also suppressed the note in exactly the case it exists for, since any
    old group makes the horizon look older than the window.

    None when the data reaches the start of the window, because then there is
    nothing to caveat.
    """
    if not trend:
        return None
    first = str(trend[0].get("day", ""))[:10]
    if not first:
        return None
    try:
        first_dt = datetime.fromisoformat(first).replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    window_start = datetime.now(timezone.utc) - timedelta(days=days)
    # One day of slack: a window starting mid-day would otherwise flag a note on
    # every range whose first bin happens to sit just inside it.
    if first_dt <= window_start + timedelta(days=1):
        return None
    return first_dt.isoformat().replace("+00:00", "Z")


# ---------------------------------------------------------------------------
# Cache
# ---------------------------------------------------------------------------

def _cache_sk(key):
    return f"{CACHE_SK_PREFIX}{key}{CACHE_SK_SUFFIX}"


def _cache_get(key):
    """Return the cached payload dict, or None on miss/expiry/error."""
    try:
        item = _table().get_item(
            Key={"userId": CACHE_PK, "skillName": _cache_sk(key)}
        ).get("Item")
    except Exception as e:  # noqa: BLE001 — cache must never break the request
        logger.warning("dashboard cache read failed for %s: %s", key, e)
        return None
    if not item:
        return None
    try:
        if int(item.get("expiresAt", 0)) < int(time.time()):
            return None
        payload = json.loads(item["payload"])
    except (KeyError, ValueError, TypeError) as e:
        logger.warning("dashboard cache row unusable for %s: %s", key, e)
        return None
    payload["cached"] = True
    payload["cachedAt"] = item.get("cachedAt", "")
    return payload


def _cache_put(key, payload):
    now = int(time.time())
    try:
        _table().put_item(Item={
            "userId": CACHE_PK,
            "skillName": _cache_sk(key),
            "payload": json.dumps(payload, default=str),
            "cachedAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "expiresAt": now + CACHE_TTL_SECONDS,
        })
    except Exception as e:  # noqa: BLE001
        logger.warning("dashboard cache write failed for %s: %s", key, e)


# ---------------------------------------------------------------------------
# Brand attribution
# ---------------------------------------------------------------------------

def _brand_registry():
    """{brandId: registry row} (brands.py, ACTIVE only), or {} when unreadable.

    {} degrades the page (no labels, no budgets) rather than failing it: every
    panel here is independent, and the registry is decoration for most of them.
    """
    try:
        return dict(brands.registry(_table()))
    except Exception as e:  # noqa: BLE001
        logger.warning("brand registry unreadable: %s", e)
        return {}


def _ddb_resource():
    return boto3.resource("dynamodb", region_name=AWS_REGION)


def _brand_bindings(subs):
    """{sub: bound brand} for many users at once (BatchGetItem, 100 keys a call).

    Only for rows that do not carry their own `brand`: session and feedback rows
    written before the field existed. Unbound subs are left out; a failure returns
    what was read so far, because an unattributed bucket is an honest answer and a
    500 is not.
    """
    out = {}
    keys = [{"userId": s, "skillName": brands.BINDING_SORT_KEY}
            for s in dict.fromkeys(subs) if s]
    if not keys:
        return out
    try:
        resource = _ddb_resource()
        for start in range(0, len(keys), 100):
            request = {SKILLS_TABLE_NAME: {"Keys": keys[start:start + 100],
                                           "ProjectionExpression": "userId, brand"}}
            for _attempt in range(5):
                resp = resource.batch_get_item(RequestItems=request)
                for item in (resp.get("Responses") or {}).get(SKILLS_TABLE_NAME, []):
                    bound = str(item.get("brand") or "")
                    if config_layers.valid_brand_id(bound):
                        out[item["userId"]] = bound
                request = resp.get("UnprocessedKeys") or {}
                if not request:
                    break
    except Exception as e:  # noqa: BLE001
        logger.warning("brand bindings unreadable: %s", e)
    return out


def _resolvable_sub(key):
    """Whether a row key can have a binding: a real user key that is not an email."""
    return bool(key) and "@" not in key and config_layers.is_user_key(key)


def _fill_brands(rows, key_field="userId"):
    """Give each row (a dict with `brand` possibly "") its user's bound brand."""
    missing = {r.get(key_field, "") for r in rows
               if not r.get("brand") and _resolvable_sub(r.get(key_field, ""))}
    if not missing:
        return
    bound = _brand_bindings(missing)
    for r in rows:
        if not r.get("brand"):
            r["brand"] = bound.get(r.get(key_field, ""), "")


def _brand_entry_modes(brand_ids):
    """{brand: entryEnvironment mode} for brands that have a brand-level row.

    The row is `("__brand_<id>__", "__tenant_env__")` (tenant_env.py). A brand with
    no row is left out: it follows the platform default.
    """
    out = {}
    t = _table()
    for brand in brand_ids:
        scope = config_layers.brand_scope(brand)
        if not scope:
            continue
        try:
            item = t.get_item(Key={"userId": scope, "skillName": "__tenant_env__"}).get("Item")
        except Exception as e:  # noqa: BLE001
            logger.warning("brand tenant_env read failed for %s: %s", brand, e)
            continue
        if item:
            out[brand] = item.get("mode", "default")
    return out


def _memo(fn):
    """Call `fn` at most once; the spans part and the budget share one scan."""
    box = {}

    def get():
        if "value" not in box:
            box["value"] = fn()
        return box["value"]
    return get


# ---------------------------------------------------------------------------
# Block 1 — health (CloudWatch metrics)
# ---------------------------------------------------------------------------

def _runtime_dims(arn):
    """Per-runtime dimension set for AWS/Bedrock-AgentCore Invocations etc."""
    return [
        {"Name": "Resource", "Value": arn},
        {"Name": "Operation", "Value": "InvokeAgentRuntime"},
        {"Name": "Name", "Value": f"{_runtime_name_from_arn(arn)}::DEFAULT"},
    ]


def _fetch_health(days):
    """Invocations / errors / throttles / sessions from CloudWatch.

    Covers every configured runtime (text + voice + extras), not just text —
    the per-runtime dimensions are exact, so querying one ARN hid the voice and
    A2A runtimes' invocations and errors entirely. Per-runtime totals are also
    returned so the UI can break the fleet down.

    ActiveSessionCount only exists at ACCOUNT level (dimension
    Service=AgentCore.Runtime) — there is no per-runtime variant — so the UI
    labels that tile as account-wide.
    """
    if not RUNTIME_ARN:
        return {"available": False, "reason": "AGENT_RUNTIME_ARN not configured"}

    end = datetime.now(timezone.utc)
    start = end - timedelta(days=days)
    # One datapoint per day for 7d/30d; hourly for 24h so the sparkline moves.
    period = 3600 if days <= 1 else 86400
    arns = _all_runtime_arns()

    per_runtime_metrics = (
        ("invocations", "Invocations", "Sum"),
        ("userErrors", "UserErrors", "Sum"),
        ("systemErrors", "SystemErrors", "Sum"),
        ("throttles", "Throttles", "Sum"),
        ("sessions", "Sessions", "Sum"),
        ("latencyP95", "Latency", "p95"),
    )

    mdq = []
    for ai, arn in enumerate(arns):
        dims = _runtime_dims(arn)
        for mi, (label, mn, stat) in enumerate(per_runtime_metrics):
            mdq.append({
                "Id": f"m{ai}_{mi}",
                # Label carries the runtime so results can be split apart.
                "Label": f"{label}|{_runtime_name_from_arn(arn)}",
                "ReturnData": True,
                "MetricStat": {
                    "Metric": {"Namespace": "AWS/Bedrock-AgentCore",
                               "MetricName": mn, "Dimensions": dims},
                    "Period": period,
                    "Stat": stat,
                },
            })
    mdq.append({
        "Id": "acct_sessions",
        "Label": "activeSessions|__account__",
        "ReturnData": True,
        "MetricStat": {
            "Metric": {"Namespace": "AWS/Bedrock-AgentCore",
                       "MetricName": "ActiveSessionCount",
                       "Dimensions": [{"Name": "Service",
                                       "Value": "AgentCore.Runtime"}]},
            "Period": period,
            "Stat": "Maximum",
        },
    })

    try:
        res = _client("cloudwatch").get_metric_data(
            MetricDataQueries=mdq, StartTime=start, EndTime=end,
            ScanBy="TimestampAscending",
        )
    except ClientError as e:
        logger.warning("GetMetricData (health) failed: %s", e)
        return {"available": False, "reason": str(e)}

    # Fold per-runtime results into fleet-wide series (summed timestamp-wise,
    # max for the p95 envelope) while keeping a per-runtime breakdown.
    series = {}
    by_runtime = {}
    for r in res.get("MetricDataResults", []):
        label, _, runtime = r["Label"].partition("|")
        vals = [float(v) for v in r.get("Values", [])]
        stamps = [t.isoformat() for t in r.get("Timestamps", [])]
        if runtime != "__account__":
            slot = by_runtime.setdefault(runtime, {})
            slot[label] = sum(vals) if label != "latencyP95" else (
                max(vals) if vals else None)
        agg = series.setdefault(label, {})
        for ts, v in zip(stamps, vals):
            if label == "latencyP95":
                agg[ts] = max(agg.get(ts, v), v)
            else:
                agg[ts] = agg.get(ts, 0.0) + v
    series = {
        label: {
            "timestamps": [ts for ts, _ in sorted(points.items())],
            "values": [v for _, v in sorted(points.items())],
        }
        for label, points in series.items()
    }

    def total(name):
        return sum(series.get(name, {}).get("values") or [])

    invocations = total("invocations")
    errors = total("userErrors") + total("systemErrors")
    window_seconds = days * 86400
    latency_vals = series.get("latencyP95", {}).get("values") or []
    active_vals = series.get("activeSessions", {}).get("values") or []

    return {
        "available": True,
        "invocations": invocations,
        "sessions": total("sessions"),
        "userErrors": total("userErrors"),
        "systemErrors": total("systemErrors"),
        "throttles": total("throttles"),
        # Error rate as a share of invocations; None when there is no traffic
        # (0/0 would render a misleading 0%).
        "errorRate": (errors / invocations) if invocations else None,
        "qps": invocations / window_seconds if window_seconds else 0,
        "latencyP95Ms": max(latency_vals) if latency_vals else None,
        "activeSessionsAccount": active_vals[-1] if active_vals else None,
        "series": series,
        # Fleet breakdown: which runtimes these fleet-wide totals came from.
        "runtimes": [
            {"name": name, **totals}
            for name, totals in sorted(by_runtime.items())
        ],
    }


# ---------------------------------------------------------------------------
# Block 4 — evaluation scores (CloudWatch metrics)
# ---------------------------------------------------------------------------

def _fetch_evaluations(days):
    """Per-evaluator average + daily series from Bedrock-AgentCore/Evaluations.

    Queried once per (evaluator, service.name) pair: the dimension is an exact
    match, so a single value would hide every non-text runtime's scores. Series
    for the same evaluator are merged timestamp-wise below.
    """
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=days)
    period = 3600 if days <= 1 else 86400
    services = _service_names()

    # GetMetricData caps a request at 500 queries; 11 evaluators x N runtimes
    # stays far below that, but clamp so a long extras list can't 400 the page.
    max_services = max(1, 500 // len(EVALUATORS))
    if len(services) > max_services:
        logger.warning(
            "evaluations: %d service names exceeds the GetMetricData budget; "
            "querying the first %d only", len(services), max_services)
        services = services[:max_services]

    mdq = []
    for si, svc in enumerate(services):
        for ei, name in enumerate(EVALUATORS):
            mdq.append({
                "Id": f"e{si}_{ei}",
                "Label": f"{name}|{svc}",
                "ReturnData": True,
                "MetricStat": {
                    "Metric": {
                        "Namespace": "Bedrock-AgentCore/Evaluations",
                        "MetricName": name,
                        "Dimensions": [{"Name": "service.name", "Value": svc}],
                    },
                    "Period": period,
                    "Stat": "Average",
                },
            })

    try:
        res = _client("cloudwatch").get_metric_data(
            MetricDataQueries=mdq, StartTime=start, EndTime=end,
            ScanBy="TimestampAscending",
        )
    except ClientError as e:
        logger.warning("GetMetricData (evaluations) failed: %s", e)
        return {"available": False, "reason": str(e), "evaluators": []}

    # Merge the per-service series back into one row per evaluator. Values at
    # the same timestamp are averaged, which matches the previous single-runtime
    # semantics when only the text runtime has data.
    merged = {}
    for r in res.get("MetricDataResults", []):
        label = r["Label"]
        name, _, svc = label.partition("|")
        vals = [float(v) for v in r.get("Values", [])]
        if not vals:
            continue
        slot = merged.setdefault(name, {})
        for ts, v in zip(r.get("Timestamps", []), vals):
            slot.setdefault(ts, []).append(v)

    evaluators = []
    for name, by_ts in merged.items():
        ordered = sorted(by_ts.items())
        r = {
            "Label": name,
            "Timestamps": [ts for ts, _ in ordered],
            "Values": [sum(vs) / len(vs) for _, vs in ordered],
        }
        vals = r["Values"]
        if not vals:
            continue
        # "Drift" = second-half mean minus first-half mean over the window.
        half = len(vals) // 2
        drift = None
        if half:
            first = sum(vals[:half]) / half
            second = sum(vals[half:]) / len(vals[half:])
            drift = second - first
        evaluators.append({
            "name": r["Label"],
            "average": sum(vals) / len(vals),
            "latest": vals[-1],
            "drift": drift,
            "isRatio": r["Label"] not in NON_RATIO_EVALUATORS,
            "timestamps": [t.isoformat() for t in r.get("Timestamps", [])],
            "values": vals,
        })
    evaluators.sort(key=lambda e: e["name"])
    return {"available": bool(evaluators), "evaluators": evaluators}


def _eval_config_id(arn_or_id):
    """`...:online-evaluation-config/smarthome_x-AbC123` → `smarthome_x-AbC123`."""
    if not arn_or_id:
        return ""
    return arn_or_id.rsplit("/", 1)[-1] if "/" in arn_or_id else arn_or_id


def _fetch_ab_comparison(days):
    """Per-variant eval scores for the A/B pair, when they have data.

    The control/treatment online-eval configs exist and are ACTIVE, but the
    A/B tests are STOPPED and these dimensions currently return zero
    datapoints. Returns available=False so the UI shows an empty state
    instead of a fabricated curve.
    """
    # setup-agentcore.py sets these as full ARNs; the CloudWatch dimension
    # wants the trailing config id.
    control = _eval_config_id(os.environ.get("CONTROL_ONLINE_EVAL_ARN", ""))
    treatment = _eval_config_id(os.environ.get("TREATMENT_ONLINE_EVAL_ARN", ""))
    if not control and not treatment:
        return {"available": False, "reason": "no per-variant eval configs set"}

    end = datetime.now(timezone.utc)
    start = end - timedelta(days=days)
    mdq = []
    for vi, (variant, cfg) in enumerate((("C", control), ("T1", treatment))):
        if not cfg:
            continue
        for ei, name in enumerate(EVALUATORS[:4]):
            mdq.append({
                "Id": f"ab{vi}_{ei}",
                "Label": f"{variant}|{name}",
                "ReturnData": True,
                "MetricStat": {
                    "Metric": {
                        "Namespace": "Bedrock-AgentCore/Evaluations",
                        "MetricName": name,
                        "Dimensions": [
                            {"Name": "onlineEvaluationConfigId", "Value": cfg},
                            # The A/B evaluators are attached to the
                            # orchestrator's runtime and to no other, so this
                            # dimension is correctly orchestrator-specific rather
                            # than a missed parameterisation. Confirmed against
                            # Bedrock-AgentCore/Evaluations, where only this
                            # service.name carries evaluation metrics.
                            {"Name": "service.name",
                             "Value": ORCHESTRATOR_SERVICE_NAME},
                        ],
                    },
                    "Period": 86400,
                    "Stat": "Average",
                },
            })
    if not mdq:
        return {"available": False, "reason": "no per-variant eval configs set"}

    try:
        res = _client("cloudwatch").get_metric_data(
            MetricDataQueries=mdq, StartTime=start, EndTime=end)
    except ClientError as e:
        logger.warning("GetMetricData (ab) failed: %s", e)
        return {"available": False, "reason": str(e)}

    rows = []
    for r in res.get("MetricDataResults", []):
        vals = [float(v) for v in r.get("Values", [])]
        if not vals:
            continue
        variant, _, name = r["Label"].partition("|")
        rows.append({"variant": variant, "evaluator": name,
                     "average": sum(vals) / len(vals), "n": len(vals)})
    return {"available": bool(rows), "rows": rows}


# ---------------------------------------------------------------------------
# Block 5 — versions, endpoints, rollout stage, rollback history
# ---------------------------------------------------------------------------

def _rollout_stage(ab_running, tenant_override_count):
    """Derive a rollout stage — AgentCore has no native field for this.

    This project's gradual rollout is implemented with Gateway A/B tests plus
    per-tenant routing in the `tenant_env` rows, so the stage is inferred
    from those two. Shadow has no implementation here and is never returned.
    The UI labels this as a project-specific derivation.
    """
    if not ab_running:
        return "Full"
    return "Canary" if tenant_override_count > 0 else "Percentage"


def _user_tenant_rows(include_migrated: bool = False):
    """{row key: item} for every per-USER entry-environment row.

    Only keys that name a person. A brand's row lives in the brand's own partition
    (tenant_env.py), but a scope-shaped key under `__global__` (one written before
    that, or by hand) would otherwise be counted as a user canary. Rows the key
    migration copied to their sub (`migratedTo`) are left out of a COUNT, since the
    copy is what routes and counting both counts one user twice; a join by key may
    keep them, for old sessions still recorded under the email.
    """
    resp = _table().query(
        KeyConditionExpression=Key("userId").eq("__global__")
        & Key("skillName").begins_with("__tenant_env_")
    )
    out = {}
    for item in resp.get("Items", []):
        sk = item.get("skillName", "")
        key = sk[len("__tenant_env_"):-len("__")] if sk.endswith("__") else ""
        if not key or not config_layers.is_user_key(key):
            continue
        if include_migrated or not item.get("migratedTo"):
            out[key] = item
    return out


def _count_tenant_overrides():
    try:
        return len(_user_tenant_rows())
    except Exception as e:  # noqa: BLE001
        logger.warning("tenant_env count failed: %s", e)
        return 0


def _tenant_override_counts(brand=""):
    """(per-user canaries, brand-level canaries), optionally for one brand.

    A brand-level entry environment (`("__brand_<id>__", "__tenant_env__")`) other
    than "default" puts every user of that brand on the canary, so it is a tenant
    override too; it is counted separately because it is one row for many users.
    With `brand`, only that brand's users (by binding) and that brand's row count.
    """
    try:
        user_rows = _user_tenant_rows()
    except Exception as e:  # noqa: BLE001
        logger.warning("tenant_env count failed: %s", e)
        user_rows = {}
    if brand:
        bound = _brand_bindings(k for k in user_rows if _resolvable_sub(k))
        users = sum(1 for k in user_rows if bound.get(k) == brand)
        brand_ids = [brand]
    else:
        users = len(user_rows)
        brand_ids = sorted(_brand_registry())
    modes = _brand_entry_modes(brand_ids)
    return users, {b: m for b, m in modes.items() if m and m != "default"}


def _fetch_release(brand=""):
    if not RUNTIME_ARN:
        return {"available": False, "reason": "AGENT_RUNTIME_ARN not configured"}
    runtime_id = _runtime_id_from_arn(RUNTIME_ARN)
    control = _client("bedrock-agentcore-control")

    endpoints, latest_version = [], None
    try:
        resp = control.list_agent_runtime_endpoints(agentRuntimeId=runtime_id)
        for ep in resp.get("runtimeEndpoints", []):
            endpoints.append({
                "name": ep.get("name", ""),
                "liveVersion": ep.get("liveVersion", ""),
                "status": ep.get("status", ""),
                "description": ep.get("description", ""),
                "lastUpdatedAt": str(ep.get("lastUpdatedAt", "")),
            })
    except Exception as e:  # noqa: BLE001
        logger.warning("list_agent_runtime_endpoints failed: %s", e)

    try:
        resp = control.list_agent_runtime_versions(
            agentRuntimeId=runtime_id, maxResults=1)
        versions = resp.get("agentRuntimes", [])
        if versions:
            latest_version = versions[0].get("agentRuntimeVersion")
    except Exception as e:  # noqa: BLE001
        logger.warning("list_agent_runtime_versions failed: %s", e)

    # A/B tests live on the DATA plane client, not control (see optimization.py).
    ab_tests, ab_running = [], False
    try:
        resp = _client("bedrock-agentcore").list_ab_tests()
        for t in resp.get("abTests", []):
            name = t.get("name", "")
            # Only this project's tests; the account hosts unrelated ones.
            if not (name.startswith("abtest_") or "smarthome" in name.lower()):
                continue
            exec_status = t.get("executionStatus", "")
            if exec_status == "RUNNING":
                ab_running = True
            ab_tests.append({
                "name": name,
                "status": t.get("status", ""),
                "executionStatus": exec_status,
                "updatedAt": str(t.get("updatedAt", "")),
            })
    except Exception as e:  # noqa: BLE001
        logger.warning("list_ab_tests failed: %s", e)

    tenant_overrides, brand_overrides = _tenant_override_counts(brand)

    # Rollback / version-switch history. CloudTrail retains 90 days, so this
    # is a recent-history view, not a full audit log.
    history = []
    try:
        resp = _client("cloudtrail").lookup_events(
            LookupAttributes=[{
                "AttributeKey": "EventName",
                "AttributeValue": "UpdateAgentRuntimeEndpoint",
            }],
            StartTime=datetime.now(timezone.utc) - timedelta(days=90),
            EndTime=datetime.now(timezone.utc),
            MaxResults=20,
        )
        for ev in resp.get("Events", []):
            try:
                detail = json.loads(ev.get("CloudTrailEvent", "{}"))
                params = detail.get("requestParameters") or {}
            except (ValueError, TypeError):
                params = {}
            if params.get("agentRuntimeId") and params["agentRuntimeId"] != runtime_id:
                continue
            history.append({
                "eventTime": str(ev.get("EventTime", "")),
                "username": ev.get("Username", ""),
                "endpointName": params.get("endpointName", ""),
                "targetVersion": params.get("agentRuntimeVersion", ""),
            })
    except Exception as e:  # noqa: BLE001
        logger.warning("CloudTrail lookup_events failed: %s", e)

    return {
        "available": bool(endpoints) or latest_version is not None,
        "runtimeId": runtime_id,
        "latestVersion": latest_version,
        "endpoints": endpoints,
        "abTests": ab_tests,
        "abRunning": ab_running,
        "tenantOverrides": tenant_overrides,
        # {brand: mode} for brands whose whole user base is on a non-default
        # entry environment. With `brand`, at most that one brand.
        "brandOverrides": brand_overrides,
        "brand": brand or None,
        "rolloutStage": _rollout_stage(ab_running, tenant_overrides + len(brand_overrides)),
        "rollbackHistory": history,
        "historyRetentionDays": 90,
    }


# ---------------------------------------------------------------------------
# Block 2 — TTFT + token split (Logs Insights over aws/spans)
# ---------------------------------------------------------------------------

def _run_logs_insights(query, days, deadline=None, start_time=None):
    """Start a Logs Insights query and poll to completion.

    The window is the last `days`, or from `start_time` (epoch seconds) to now when
    given: the budget's month-to-date does not line up with any range.

    Mirrors the polling shape of index.py's `_fetch_token_totals_7d`: bounded
    wait, stop_query on timeout, empty result on any failure so the caller can
    degrade instead of erroring.

    `deadline` is an absolute `time.time()` value SHARED across all queries in
    one request. API Gateway's integration timeout is a hard 29s, so the two
    queries in `_fetch_spans` must share one budget — giving each its own
    20s would risk a 40s worst case and a 504 with no usable response.
    """
    if deadline is None:
        deadline = time.time() + SPANS_QUERY_BUDGET_SECONDS
    logs = _client("logs")
    if time.time() >= deadline:
        logger.warning("Logs Insights budget exhausted before start_query")
        return None
    end_time = int(time.time())
    start_time = int(start_time) if start_time is not None else end_time - days * 86400
    groups = _spans_log_groups()
    if not groups:
        logger.info("no span log group exists; spans block unavailable")
        return None
    try:
        start = logs.start_query(
            # logGroupNames (plural): spans live in one group per runtime now,
            # plus the legacy account-wide group for history before the cutover.
            logGroupNames=groups,
            startTime=start_time,
            endTime=end_time,
            queryString=query,
        )
        query_id = start["queryId"]
    except logs.exceptions.ResourceNotFoundException:
        # Should not happen — `_spans_log_groups` already filtered to existing
        # groups — but a group deleted between the check and the call lands here.
        logger.info("span log group vanished between check and query: %s", groups)
        return None
    except Exception as e:  # noqa: BLE001
        logger.warning("start_query failed: %s", e)
        return None

    while time.time() < deadline:
        try:
            res = logs.get_query_results(queryId=query_id)
        except Exception as e:  # noqa: BLE001
            logger.warning("get_query_results failed: %s", e)
            return None
        status = res.get("status", "")
        if status in ("Complete", "Failed", "Cancelled", "Timeout"):
            if status != "Complete":
                logger.warning("Logs Insights ended status=%s", status)
                return None
            return [
                {f["field"]: f["value"] for f in row}
                for row in res.get("results", [])
            ]
        time.sleep(0.5)

    logger.warning("Logs Insights query %s timed out client-side", query_id)
    try:
        logs.stop_query(queryId=query_id)
    except Exception:  # noqa: BLE001
        pass
    return None


def _num(row, key, default=0.0):
    try:
        return float(row.get(key, default) or default)
    except (TypeError, ValueError):
        return default


# Common head of every spans query: Strands model-call spans of this project's
# runtimes. The TTFT presence filter is what selects model-call spans (the ones
# that carry gen_ai.usage), so every token figure on the page, the budget's
# included, counts the same spans.
def _span_query_head():
    return ('filter scope.name = "strands.telemetry.tracer"\n'
            '| filter ispresent(attributes.gen_ai.server.time_to_first_token)\n'
            + _spans_service_filter())


_TOKEN_SUMS = (' sum(attributes.gen_ai.usage.input_tokens) as inTok,'
               ' sum(attributes.gen_ai.usage.output_tokens) as outTok')


def _session_brand(owners, session_id):
    return (owners.get(session_id) or {}).get("brand") or ""


def _fold_by_session(rows):
    """Per-(day, session, model, svc) rows -> per-(session, model, svc) rows."""
    folded = {}
    for r in rows:
        key = (r.get("sessionId", ""), r.get("model", ""), r.get("svc", ""))
        slot = folded.setdefault(key, {"sessionId": key[0], "model": key[1], "svc": key[2],
                                       "n": 0.0, "inTok": 0.0, "outTok": 0.0})
        slot["n"] += _num(r, "n")
        slot["inTok"] += _num(r, "inTok")
        slot["outTok"] += _num(r, "outTok")
    return list(folded.values())


def _fetch_spans(days, dim, brand="", deadline=None, owners=None):
    """Daily TTFT percentiles + input/output token split, plus attribution.

    Two queries because Logs Insights can't group by both a time bin and a
    session id in one `stats` and still give clean per-day rows. Both share one
    deadline so the pair can never blow the API Gateway 29s ceiling.

    With `brand`, the second query is grouped by day AND session instead, so the
    token trend, totals and attribution can keep only that brand's sessions (via
    `owners`: session.id -> the sessions-table row's brand). The TTFT percentiles
    still come from the first query, for all brands, and `ttftAllBrands` says so:
    a p95 cannot be rebuilt from per-session rows.
    """
    if deadline is None:
        deadline = time.time() + SPANS_QUERY_BUDGET_SECONDS
    if owners is None:
        owners = _memo(_session_owners)
    head = _span_query_head()
    daily = _run_logs_insights(
        head +
        '| stats count(*) as n,'
        ' pct(attributes.gen_ai.server.time_to_first_token, 95) as ttftP95,'
        ' pct(attributes.gen_ai.server.time_to_first_token, 99) as ttftP99,'
        + _TOKEN_SUMS +
        ' by bin(1d) as day\n'
        '| sort day asc\n'
        '| limit 100',
        days,
        deadline,
    )
    if daily is None:
        return {"available": False, "reason": "spans query failed or unavailable",
                "brand": brand or None}

    trend = [{
        "day": r.get("day", ""),
        "n": int(_num(r, "n")),
        "ttftP95": _num(r, "ttftP95"),
        "ttftP99": _num(r, "ttftP99"),
        "inputTokens": int(_num(r, "inTok")),
        "outputTokens": int(_num(r, "outTok")),
    } for r in daily]

    if brand:
        per_day = _run_logs_insights(
            head +
            '| stats count(*) as n,' + _TOKEN_SUMS +
            ' by bin(1d) as day, attributes.session.id as sessionId,'
            ' attributes.gen_ai.request.model as model,'
            ' resource.attributes.service.name as svc\n'
            '| limit 10000',
            days,
            deadline,
        )
        if per_day is None:
            # Not zeros: the fleet trend above would then read as "this brand
            # used nothing", which is the measured-zero / no-data confusion.
            return {"available": False, "reason": "per-brand spans query failed or "
                                                  "unavailable", "brand": brand}
        sessions = owners()
        mine = [r for r in per_day
                if _session_brand(sessions, r.get("sessionId", "")) == brand]
        by_day = {}
        for r in mine:
            slot = by_day.setdefault(str(r.get("day", "")), [0, 0, 0])
            slot[0] += int(_num(r, "n"))
            slot[1] += int(_num(r, "inTok"))
            slot[2] += int(_num(r, "outTok"))
        for point in trend:
            n, tin, tout = by_day.get(str(point["day"]), (0, 0, 0))
            point.update(n=n, inputTokens=tin, outputTokens=tout)
        overall = _fold_by_session(mine)
    else:
        overall = _run_logs_insights(
            head +
            '| stats count(*) as n,'
            ' pct(attributes.gen_ai.server.time_to_first_token, 95) as ttftP95,'
            ' pct(attributes.gen_ai.server.time_to_first_token, 99) as ttftP99,'
            + _TOKEN_SUMS +
            ' by attributes.session.id as sessionId,'
            ' attributes.gen_ai.request.model as model,'
            ' resource.attributes.service.name as svc\n'
            '| limit 1000',
            days,
            deadline,
        ) or []

    attribution = _attribute(overall, dim, owners=owners)

    tot_in = sum(t["inputTokens"] for t in trend)
    tot_out = sum(t["outputTokens"] for t in trend)
    ttfts_p95 = [t["ttftP95"] for t in trend if t["ttftP95"]]
    ttfts_p99 = [t["ttftP99"] for t in trend if t["ttftP99"]]

    return {
        "available": bool(trend),
        "trend": trend,
        "attribution": attribution,
        "dim": dim,
        "brand": brand or None,
        # The TTFT figures are fleet-wide even under a brand filter; see above.
        "ttftAllBrands": bool(brand),
        # Where span history actually begins. The UI notes it rather than
        # rendering the pre-horizon days as zeros: "no telemetry yet" and
        # "measured zero" look identical on a chart and mean opposite things.
        "dataFrom": _spans_data_from(trend, days),
        "totals": {
            "inputTokens": tot_in,
            "outputTokens": tot_out,
            "spans": sum(t["n"] for t in trend),
            # Max-of-daily-p95 is an upper envelope, not a true window
            # percentile — Logs Insights can't merge percentiles across bins.
            "ttftP95Ms": max(ttfts_p95) if ttfts_p95 else None,
            "ttftP99Ms": max(ttfts_p99) if ttfts_p99 else None,
        },
    }


def _month_start(now=None):
    now = now or datetime.now(timezone.utc)
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def _fetch_budget(brand="", deadline=None, owners=None, registry=None):
    """Per-brand month-to-date tokens against the registry's `tokenBudgetMonthly`.

    Month-to-date in UTC, whatever the page's range: a monthly budget is read
    against the calendar month, and a 7d window would understate it. One more Logs
    Insights query (tokens per session since the 1st), attributed to brands the
    same way as the token panels (session.id -> session row brand -> binding).

    Every active brand is listed, with `budgetTokens: null` when it has no budget,
    so the card can say "no budget set" rather than hiding the brand. A budget is a
    REPORTING line: nothing enforces it (the enforced limit is the request quota).
    When the query fails the brands are still listed with `usedTokens: null` and
    `available: false`: "usage unknown" is not "nothing used".
    """
    if deadline is None:
        deadline = time.time() + SPANS_QUERY_BUDGET_SECONDS
    if owners is None:
        owners = _memo(_session_owners)
    if registry is None:
        registry = _brand_registry()
    start = _month_start()
    rows = _run_logs_insights(
        _span_query_head() +
        '| stats' + _TOKEN_SUMS + ' by attributes.session.id as sessionId\n'
        '| limit 10000',
        0, deadline, start_time=int(start.timestamp()),
    )
    used, unattributed = {}, 0
    if rows is not None:
        sessions = owners()
        for r in rows:
            b = _session_brand(sessions, r.get("sessionId", ""))
            tin, tout = int(_num(r, "inTok")), int(_num(r, "outTok"))
            if not b:
                unattributed += tin + tout
                continue
            slot = used.setdefault(b, [0, 0])
            slot[0] += tin
            slot[1] += tout
    ids = sorted(set(registry) | set(used))
    if brand:
        ids = [brand]
    out = []
    for b in ids:
        budget = brand_quotas.budget_of(registry.get(b))
        tin, tout = used.get(b, (0, 0))
        total = tin + tout if rows is not None else None
        out.append({
            "brand": b,
            "displayName": (registry.get(b) or {}).get("displayName") or b,
            "budgetTokens": budget,
            "usedTokens": total,
            "inputTokens": tin if rows is not None else None,
            "outputTokens": tout if rows is not None else None,
            "ratio": (total / budget) if (budget and total is not None) else None,
        })
    result = {
        "available": rows is not None,
        "month": start.strftime("%Y-%m"),
        "from": start.isoformat().replace("+00:00", "Z"),
        "brand": brand or None,
        "brands": out,
    }
    if rows is None:
        result["reason"] = "spans query failed or unavailable"
    if not brand:
        result["unattributedTokens"] = unattributed if rows is not None else None
    return result


def _fetch_satisfaction(days, brand=""):
    """Real thumbs up/down, aggregated from the feedback table.

    Replaced a hardcoded `MOCK_SATISFACTION` block in the console. The card was
    invented because until now the only feedback path was the `user-feedback`
    skill writing JSON files into a runtime's workspace — inspectable one file at
    a time, never aggregatable.

    `available: False` when nobody has voted, and the UI renders "no feedback
    yet". It must NOT fall back to a zero CSAT: an empty table and universal
    dissatisfaction look the same on a gauge and mean opposite things.

    Each vote's brand is the row's own `brand` (recorded from the voter's verified
    claim), else the voter's binding; an email-keyed row from before either stays
    unattributed. `byBrand` always covers every brand; `brand` keeps only one.
    """
    start = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    items = []
    try:
        t = _table(FEEDBACK_TABLE_NAME)
        kwargs = {}
        while True:
            # A scan, not a query: the aggregate spans all users, so there is no
            # single partition to query. Bounded by the table's own size, which
            # is one row per vote — orders of magnitude smaller than the spans it
            # sits beside on this page.
            resp = t.scan(**kwargs)
            items.extend(resp.get("Items", []))
            key = resp.get("LastEvaluatedKey")
            if not key:
                break
            kwargs["ExclusiveStartKey"] = key
    except ClientError as e:
        logger.warning("feedback scan failed: %s", e)
        return {"available": False, "reason": "feedback table unreadable"}

    rows = [dict(i) for i in items if str(i.get("ts", "")) >= start]
    for r in rows:
        r["brand"] = str(r.get("brand") or "")
    _fill_brands(rows)

    per_brand = {}
    for r in rows:
        bucket = per_brand.setdefault(r["brand"] or UNATTRIBUTED, {"up": 0, "down": 0})
        bucket["up" if r.get("vote") == "up" else "down"] += 1
    by_brand = [{"brand": b, "up": v["up"], "down": v["down"]}
                for b, v in sorted(per_brand.items(),
                                   key=lambda kv: -(kv[1]["up"] + kv[1]["down"]))]

    if brand:
        rows = [r for r in rows if r["brand"] == brand]
    if not rows:
        return {"available": False, "reason": "no feedback in window",
                "brand": brand or None, "byBrand": by_brand}

    up = sum(1 for r in rows if r.get("vote") == "up")
    down = sum(1 for r in rows if r.get("vote") == "down")
    total = up + down
    sim = sum(1 for r in rows if r.get("source") == "sim")

    per_day = {}
    for r in rows:
        day = str(r.get("ts", ""))[:10]
        if not day:
            continue
        bucket = per_day.setdefault(day, {"up": 0, "down": 0})
        bucket["up" if r.get("vote") == "up" else "down"] += 1

    # Which specialist or tool drew the vote. A turn that consulted several counts
    # once for each, because the question being answered is "does this correlate
    # with dissatisfaction", not "who is to blame".
    #
    # The empty bucket is named for what it MEANS rather than for the absent field.
    # `agentDim` is the turn's tool trace, so an empty list is a turn the
    # orchestrator answered with no specialist and no tool — "(no delegation)" read
    # as a missing value or a data problem, which is exactly the ambiguity that
    # sends someone looking for a bug that is not there.
    per_agent = {}
    for r in rows:
        for agent in (r.get("agentDim") or [NO_DELEGATION_LABEL]):
            bucket = per_agent.setdefault(str(agent), {"up": 0, "down": 0})
            bucket["up" if r.get("vote") == "up" else "down"] += 1

    recent = sorted(
        (r for r in rows if r.get("reason")),
        key=lambda r: str(r.get("ts", "")),
        reverse=True,
    )[:10]

    return {
        "available": True,
        "brand": brand or None,
        "thumbsUp": up,
        "thumbsDown": down,
        # A 1-5 CSAT derived from a two-way vote, stated as such. Reporting the
        # share directly would be honest too, but the card this replaces was a
        # 5-point scale and admins read it against past screenshots.
        "csat": round(1 + 4 * (up / total), 1) if total else None,
        "csatScale": 5,
        "simulatedShare": round(sim / len(rows), 3) if rows else 0,
        "trend": [
            {"day": d, "up": v["up"], "down": v["down"],
             "downRate": round(v["down"] / (v["up"] + v["down"]), 4)
             if (v["up"] + v["down"]) else 0}
            for d, v in sorted(per_day.items())
        ],
        "byAgent": [
            {"agent": a, "up": v["up"], "down": v["down"]}
            for a, v in sorted(per_agent.items(), key=lambda kv: -(kv[1]["up"] + kv[1]["down"]))
        ],
        "byBrand": by_brand,
        "recentReasons": [
            {"ts": str(r.get("ts", "")), "vote": r.get("vote", ""),
             "reason": str(r.get("reason", ""))[:400],
             "source": r.get("source", "user"), "brand": r["brand"] or None}
            for r in recent
        ],
    }


def _session_owners():
    """Map runtime sessionId → {"userId", "email", "brand"} from the sessions table.

    `userId` is the row key — the user's sub for rows the agent writes now, an
    email for older ones — and is what joins to `__tenant_env_<key>__`. `email` is
    for display only: users of different brands can share one. `brand` is the
    row's own (written from the verified claim), else the user's binding, else "".
    """
    mapping = {}
    try:
        t = _table(RUNTIME_SESSIONS_TABLE_NAME)
        kwargs = {}
        while True:
            resp = t.scan(**kwargs)
            for item in resp.get("Items", []):
                sid = item.get("sessionId")
                if sid:
                    mapping[sid] = {"userId": item.get("userId", ""),
                                    "email": item.get("email", ""),
                                    "brand": str(item.get("brand") or "")}
            token = resp.get("LastEvaluatedKey")
            if not token:
                break
            kwargs["ExclusiveStartKey"] = token
    except Exception as e:  # noqa: BLE001
        logger.warning("runtime-sessions scan failed: %s", e)
    _fill_brands(list(mapping.values()))
    return mapping


def _tenant_modes():
    """Map row key (sub) → entryEnvironment mode from the per-user tenant_env rows."""
    try:
        return {key: item.get("mode", "default")
                for key, item in _user_tenant_rows(include_migrated=True).items()}
    except Exception as e:  # noqa: BLE001
        logger.warning("tenant_env query failed: %s", e)
        return {}


def _bucket(buckets, key, label, **extra):
    return buckets.setdefault(key, {"key": key, "label": label, "inputTokens": 0,
                                    "outputTokens": 0, "sessions": 0, **extra})


def _attribute(rows, dim, owners=None):
    """Roll per-session token sums up to the requested dimension.

    dim=user   → bucketed by the user's row KEY (their sub), labelled with their
                 email: two brands' users can share an email, and bucketing by it
                 merged them. Legacy email-keyed sessions bucket under that email.
    dim=tenant → the user's own entryEnvironment row, else their BRAND's row
                 (`("__brand_<id>__", "__tenant_env__")`), else "default" — the
                 same precedence the chatbot routes by (tenant_env.py)
    dim=brand  → the session's brand, labelled with the brand's display name
    dim=agent  → the runtime that emitted the span (its service.name), with the
                 model id kept alongside for context

    `dim=agent` used to bucket by model id, which answered "which model burned
    tokens", not "which agent". With A2A specialist runtimes running their own
    models that distinction matters: the text agent and a delegate can share a
    model, and one runtime can change models between versions.

    There is no per-FEATURE attribution: the agent emits no feature-level
    telemetry, so that dimension is deliberately absent (see spec §2.3).
    """
    if dim == "agent":
        buckets = {}
        for r in rows:
            # Fall back to the model id for spans predating the svc field.
            key = r.get("svc") or r.get("model") or "unknown"
            b = _bucket(buckets, key, key, models=[])
            b["inputTokens"] += int(_num(r, "inTok"))
            b["outputTokens"] += int(_num(r, "outTok"))
            b["sessions"] += 1
            model = r.get("model")
            if model and model not in b["models"]:
                b["models"].append(model)
        return sorted(buckets.values(),
                      key=lambda b: -(b["inputTokens"] + b["outputTokens"]))[:20]

    sess_map = (owners or _session_owners)()
    tenant_map = _tenant_modes() if dim == "tenant" else {}
    registry = _brand_registry() if dim == "brand" else {}
    brand_modes = {}
    if dim == "tenant":
        brand_modes = _brand_entry_modes(sorted({o.get("brand") for o in sess_map.values()
                                                 if o.get("brand")}))
    buckets = {}
    for r in rows:
        owner = sess_map.get(r.get("sessionId", "")) or {}
        user_key = owner.get("userId", "")
        brand = owner.get("brand", "")
        if dim == "tenant":
            # Joined on the row KEY (sub), never the email, for the same reason
            # the rows are keyed that way. A user's own row (even one saying
            # "default") wins over their brand's.
            if user_key and user_key in tenant_map:
                key = tenant_map[user_key]
            else:
                key = brand_modes.get(brand, "default")
            b = _bucket(buckets, key, key)
        elif dim == "brand":
            key = brand or UNATTRIBUTED
            label = (registry.get(brand) or {}).get("displayName") or key
            b = _bucket(buckets, key, label)
        else:
            key = user_key or UNATTRIBUTED
            b = _bucket(buckets, key, owner.get("email") or key, brand=brand or None)
        b["inputTokens"] += int(_num(r, "inTok"))
        b["outputTokens"] += int(_num(r, "outTok"))
        b["sessions"] += 1
    return sorted(buckets.values(),
                  key=lambda b: -(b["inputTokens"] + b["outputTokens"]))[:20]


def _brand_filter_note(brand, part):
    """What the `brand` filter did and did not scope, for the console's labels."""
    if not brand:
        return None
    if part == "spans":
        return {"brand": brand,
                "filtered": ["spans.trend.tokens", "spans.totals.tokens",
                             "spans.attribution", "budget"],
                "notFiltered": {"spans.ttft": TTFT_NOT_FILTERABLE}}
    return {"brand": brand,
            "filtered": ["satisfaction", "release.tenantOverrides"],
            "notFiltered": dict(NOT_BRAND_FILTERABLE)}


def for_brand_admin(payload: dict, brands) -> dict:
    """A brand-filtered payload with everything all-brands taken out, for a brand admin.

    The caller (admin_roles.py) has already forced `brand=` to one of `brands`, so the
    filtered panels hold that brand only. Removed, and listed in `omittedPanels`
    ({panel: reason}):
      fast   `health`, `evaluations`, `abComparison`, `release` (whole panels);
             `satisfaction.byBrand` keeps only `brands` (it lists every brand and the
             unattributed bucket otherwise)
      spans  the TTFT percentiles, set to null: `spans.trend[].ttftP95|ttftP99` and
             `spans.totals.ttftP95Ms|ttftP99Ms` (`spans.ttftOmitted: true`);
             `budget.brands` keeps only `brands` and `unattributedTokens` goes
    `brandFilter` then names only what is in the payload.
    """
    out = dict(payload)
    brands = set(brands or ())
    omitted = {}
    if out.get("part") == "spans":
        spans = out.get("spans")
        if isinstance(spans, dict):
            spans = dict(spans)
            if isinstance(spans.get("trend"), list):
                spans["trend"] = [{**p, "ttftP95": None, "ttftP99": None}
                                  for p in spans["trend"] if isinstance(p, dict)]
            if isinstance(spans.get("totals"), dict):
                spans["totals"] = {**spans["totals"], "ttftP95Ms": None, "ttftP99Ms": None}
            spans["ttftOmitted"] = True
            spans.pop("ttftAllBrands", None)
            out["spans"] = spans
        budget = out.get("budget")
        if isinstance(budget, dict):
            budget = {k: v for k, v in budget.items() if k != "unattributedTokens"}
            budget["brands"] = [b for b in budget.get("brands") or []
                                if isinstance(b, dict) and b.get("brand") in brands]
            out["budget"] = budget
        omitted["spans.ttft"] = BRAND_ADMIN_OMITTED["spans.ttft"]
    else:
        for panel in ("health", "evaluations", "abComparison", "release"):
            out.pop(panel, None)
            omitted[panel] = BRAND_ADMIN_OMITTED[panel]
        sat = out.get("satisfaction")
        if isinstance(sat, dict) and isinstance(sat.get("byBrand"), list):
            out["satisfaction"] = {**sat, "byBrand": [
                b for b in sat["byBrand"] if isinstance(b, dict) and b.get("brand") in brands]}
    note = out.get("brandFilter")
    if isinstance(note, dict):
        out["brandFilter"] = {
            **note,
            "filtered": [f for f in note.get("filtered") or []
                         if f.split(".")[0] not in omitted],
            "notFiltered": {k: v for k, v in (note.get("notFiltered") or {}).items()
                            if k not in omitted},
        }
    out["omittedPanels"] = omitted
    return out


# ---------------------------------------------------------------------------
# Handler
# ---------------------------------------------------------------------------

def get_dashboard(event):
    """GET /dashboard?range=24h|7d|30d|60d|90d[&part=spans][&dim=user|tenant|agent|brand][&brand=<id>]"""
    qs = event.get("queryStringParameters") or {}
    rng = qs.get("range", "7d")
    if rng not in RANGES:
        return _resp(400, {"error": f"range must be one of {list(RANGES)}"})
    part = qs.get("part", "fast")
    if part not in ("fast", "spans"):
        return _resp(400, {"error": "part must be 'fast' or 'spans'"})
    dim = qs.get("dim", "user")
    if dim not in DIMS:
        return _resp(400, {"error": f"dim must be one of {list(DIMS)}"})
    brand = (qs.get("brand") or "").strip()
    if brand and not config_layers.valid_brand_id(brand):
        return _resp(400, {"error": f"brand {brand!r} is not a brand id"})

    days = RANGES[rng]
    # dim only affects the spans part; keep it out of the fast cache key so
    # switching dimensions doesn't needlessly miss the fast cache.
    cache_key = (f"{rng}#{part}" + (f"#{dim}" if part == "spans" else "")
                 + (f"#b={brand}" if brand else ""))
    if qs.get("refresh") != "1":
        cached = _cache_get(cache_key)
        if cached:
            return _resp(200, cached)

    now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

    if part == "spans":
        # One budget for every Logs Insights query in the request (the 29s API
        # Gateway ceiling), and one sessions-table scan shared by the token panels
        # and the budget.
        deadline = time.time() + SPANS_QUERY_BUDGET_SECONDS
        owners = _memo(_session_owners)
        payload = {
            "range": rng,
            "part": "spans",
            "generatedAt": now_iso,
            "cached": False,
            "brand": brand or None,
            "brandFilter": _brand_filter_note(brand, "spans"),
            "spans": _fetch_spans(days, dim, brand=brand, deadline=deadline, owners=owners),
            "budget": _fetch_budget(brand=brand, deadline=deadline, owners=owners),
        }
    else:
        payload = {
            "range": rng,
            "part": "fast",
            "generatedAt": now_iso,
            "cached": False,
            "brand": brand or None,
            "brandFilter": _brand_filter_note(brand, "fast"),
            "health": _fetch_health(days),
            "evaluations": _fetch_evaluations(days),
            "abComparison": _fetch_ab_comparison(days),
            "satisfaction": _fetch_satisfaction(days, brand=brand),
            "release": _fetch_release(brand=brand),
        }

    _cache_put(cache_key, payload)
    return _resp(200, payload)
