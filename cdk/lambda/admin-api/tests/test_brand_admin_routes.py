"""Brand administrators: the route allowlist (admin_roles.py), enforced in `_dispatch`.

Spec §3.5 and §5 ("品牌路由白名单，以及未登记路由返回 403"). Three layers of test:

1. The ROUTE LIST is derived from the dispatch code, not written here: every
   `return <handler>(...)` in `_dispatch` / `_dispatch_admin` is a route, and each
   must be reached by exactly the entry of `BRAND_ADMIN_ROUTES` that names it. A new
   route with no decision in the table fails `test_every_dispatch_route_has_a_decision`.
2. Every entry, as every kind of caller: a brand admin gets 403 on each platform
   route, reaches each allowed one only with their own brand's target, and is refused
   (403, handler never called) for another brand's, which the test generates from the
   entry's declared target checks; a platform admin's request and response pass
   through untouched; a signed-in non-admin gets the gate's 403.
3. The behaviour behind the allowed routes, through the real handlers: the filtered
   listings, the forced dashboard brand and its omitted panels, user creation and
   deletion, PUT /brands, the knowledge base, and set-brand-admin.
"""
import ast
import contextlib
import copy
import json
import re
import sys
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from botocore.exceptions import ClientError

import admin_roles

from .test_brand_layer_routes import FakeCognito, FakeResource, FakeTable, REGISTRY


# ---------------------------------------------------------------------------
# Directory: two brands, their users, and two kinds of staff
# ---------------------------------------------------------------------------

USERS = [
    ("alice", "sub-alice", "alice@x.com"),           # aws-a
    ("AWSB-IdP_bob", "sub-bob", "bob@x.com"),         # aws-b
    ("AWSB-IdP_carol", "sub-carol", "carol@x.com"),   # aws-b
    ("dave", "sub-dave", "dave@x.com"),               # unbound
    ("staffer", "sub-staffer", "staffer@x.com"),      # aws-a, and a platform admin
    ("ba", "sub-ba", "ba@x.com"),                     # unbound, brand admin of aws-a
]

BINDINGS = [
    {"userId": "sub-alice", "skillName": "__brand__", "brand": "aws-a", "source": "admin"},
    {"userId": "sub-bob", "skillName": "__brand__", "brand": "aws-b", "source": "federated"},
    {"userId": "sub-carol", "skillName": "__brand__", "brand": "aws-b", "source": "federated"},
    # setup-brands.py binds every account that is not a brand admin, staff included.
    {"userId": "sub-staffer", "skillName": "__brand__", "brand": "aws-a",
     "source": "migration"},
]

# The runtime sessions table, as `_resolve_user_for_session` reads it.
SESSION_OWNERS = {("sess-alice", "text"): "sub-alice",
                  ("sess-alice-voice", "voice"): "sub-alice",
                  ("sess-bob", "text"): "sub-bob"}

PLATFORM = {"sub": "admin-sub", "email": "admin@x.com", "cognito:groups": "admin"}
BRAND_A = {"sub": "sub-ba", "email": "ba@x.com", "cognito:groups": "brand-admin-aws-a"}
BRAND_B = {"sub": "sub-bb", "email": "bb@x.com", "cognito:groups": "[brand-admin-aws-b]"}
BRAND_AB = {"sub": "sub-bab", "email": "bab@x.com",
            "cognito:groups": "[brand-admin-aws-a brand-admin-aws-b]"}
BOTH = {"sub": "sub-both", "email": "both@x.com",
        "cognito:groups": "[admin brand-admin-aws-b]"}
USER = {"sub": "sub-alice", "email": "alice@x.com", "brand": "aws-a"}


class Table(FakeTable):
    def update_item(self, Key, UpdateExpression, ExpressionAttributeNames,
                    ExpressionAttributeValues, ConditionExpression=None, **_kw):
        key = (Key["userId"], Key["skillName"])
        if ConditionExpression and key not in self.items:
            raise ClientError({"Error": {"Code": "ConditionalCheckFailedException"}},
                              "UpdateItem")
        item = self.items.setdefault(key, dict(Key))
        expr, _, rem = UpdateExpression.partition(" REMOVE ")
        for clause in expr[len("SET "):].split(", "):
            name, value = (p.strip() for p in clause.split(" = "))
            item[ExpressionAttributeNames[name]] = copy.deepcopy(ExpressionAttributeValues[value])
        for name in filter(None, (r.strip() for r in rem.split(","))):
            item.pop(ExpressionAttributeNames[name], None)
        return {"Attributes": copy.deepcopy(item)}


class Cognito(FakeCognito):
    def __init__(self, users):
        super().__init__(users)
        self.groups = {"admin", "brand-admin-aws-a"}
        self.members["staffer"].add("admin")
        self.members["ba"].add("brand-admin-aws-a")
        self.group_listings: list = []
        self.deleted: list = []

    def _known(self, username):
        if username not in {u[0] for u in self.users}:
            raise self.exceptions.UserNotFoundException(username)

    def list_users_in_group(self, GroupName, **_kw):
        self.group_listings.append(GroupName)
        if GroupName not in self.groups:
            raise ClientError({"Error": {"Code": "ResourceNotFoundException"}},
                              "ListUsersInGroup")
        return {"Users": [self._out(*u) for u in self.users if GroupName in self.members[u[0]]]}

    def admin_list_groups_for_user(self, Username, **kw):
        self._known(Username)
        return super().admin_list_groups_for_user(Username, **kw)

    def admin_delete_user(self, Username, **_kw):
        self._known(Username)
        self.deleted.append(Username)


@pytest.fixture
def env():
    import brands
    import index

    brands._reset_cache_for_tests()
    table = Table(REGISTRY + BINDINGS)
    resource = FakeResource(table, index.TABLE_NAME)
    cognito = Cognito(USERS)
    with patch.multiple(index, table=table, dynamodb=resource, cognito_client=cognito,
                        COGNITO_USER_POOL_ID="pool", GATEWAY_ID=""), \
            patch.object(index, "_resolve_user_for_session",
                         lambda sid, kind: SESSION_OWNERS.get((sid, kind), "")):
        yield SimpleNamespace(index=index, table=table, cognito=cognito)
    brands._reset_cache_for_tests()


def event(method, resource, claims, path=None, query=None, body=None):
    return {"httpMethod": method, "resource": resource, "pathParameters": path or {},
            "queryStringParameters": query or None,
            "body": json.dumps(body) if body is not None else None,
            "requestContext": {"authorizer": {"claims": dict(claims)}}}


def call(env, method, resource, claims, path=None, query=None, body=None):
    resp = env.index.handler(event(method, resource, claims, path, query, body), None)
    return resp["statusCode"], json.loads(resp["body"])


# ---------------------------------------------------------------------------
# The routes, from the dispatch code
# ---------------------------------------------------------------------------

# Calls in a `return` that are not a route's handler: the response builders, and the
# gate's hand-off.
NOT_HANDLERS = {"response", "optimization._resp", "_dispatch_admin", "admin_roles.serve"}


def _call_name(call_node):
    f = call_node.func
    if isinstance(f, ast.Name):
        return f.id
    if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name):
        return f"{f.value.id}.{f.attr}"
    return None


def dispatch_sites():
    """{(function, first line, last line): handler} for every handler `return` in the
    dispatch functions. In `_dispatch`, only past `method = ...`: the two before it
    are the scheduled sweep and the Registry EventBridge event, which carry no HTTP
    envelope, so no API Gateway request can reach them."""
    import index

    tree = ast.parse(open(index.__file__).read())
    funcs = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
    sites = {}
    for fname in ("_dispatch", "_dispatch_admin"):
        fn = funcs[fname]
        start = fn.lineno
        if fname == "_dispatch":
            start = next(n.lineno for n in ast.walk(fn) if isinstance(n, ast.Assign)
                         and getattr(n.targets[0], "id", "") == "method")
        for node in ast.walk(fn):
            if isinstance(node, ast.Return) and isinstance(node.value, ast.Call):
                name = _call_name(node.value)
                if name and name not in NOT_HANDLERS and node.lineno > start:
                    sites[(fname, node.lineno, node.end_lineno)] = name
    return sites


SITES = dispatch_sites()
HANDLERS = sorted(set(SITES.values()))


class Recorder:
    """Stands in for every handler; records which dispatch line called it, and with
    what event."""

    def __init__(self):
        self.calls = []

    def fake(self, name):
        def handler(ev, *_a, **_kw):
            frame = sys._getframe(1)
            self.calls.append((name, frame.f_code.co_name, frame.f_lineno, ev))
            return {"statusCode": 200, "headers": {}, "body": json.dumps({"handler": name})}
        return handler

    def site(self, i=-1):
        name, fname, line, _ev = self.calls[i]
        return next(s for s in SITES if s[0] == fname and s[1] <= line <= s[2])


@contextlib.contextmanager
def recorded():
    import index
    import tenant_env

    owners = {"": index, "tenant_env": tenant_env, "dashboard": index.dashboard,
              "optimization": index.optimization}
    rec = Recorder()
    with contextlib.ExitStack() as stack:
        for name in HANDLERS:
            mod, _, attr = name.rpartition(".")
            stack.enter_context(patch.object(owners[mod], attr, rec.fake(name)))
        yield rec


PATH_SAMPLE = {"userId": "__brand_aws-a__", "skillName": "my-skill",
               "actorId": "aws-a_sub-alice", "sessionId": "sess-alice", "recId": "rec-1",
               "bundleArn": "bundle-1", "testId": "test-1"}
ABSENT = object()


def _set(ev, field, value):
    kind, _, name = field.partition(".")
    part = {"path": "pathParameters", "query": "queryStringParameters", "body": "body"}[kind]
    if value is ABSENT:
        ev[part].pop(name, None)
    else:
        ev[part][name] = value


def sample(spec, claims, fields=None):
    """A request for `spec`, with `fields` ({`query.x`: value}) set on top."""
    route = admin_roles.Route.parse(spec)
    ev = {"httpMethod": route.method, "resource": route.resource,
          "pathParameters": {p: PATH_SAMPLE[p] for p in re.findall(r"{(\w+)}", route.resource)},
          "queryStringParameters": {}, "body": {},
          "requestContext": {"authorizer": {"claims": dict(claims)}}}
    for field, want in route.when:
        _set(ev, field, "x" if want == "*" else want.replace("*", "text__"))
    for field, value in (fields or {}).items():
        _set(ev, field, value)
    ev["body"] = json.dumps(ev["body"]) if ev["body"] else None
    return ev


SPECS = list(admin_roles.BRAND_ADMIN_ROUTES)
BY_DECISION = {d: [s for s, r in admin_roles.BRAND_ADMIN_ROUTES.items() if r.decision == d]
               for d in (admin_roles.SELF, admin_roles.PLATFORM_ONLY,
                         admin_roles.READ, admin_roles.WRITE)}
ALLOWED = BY_DECISION[admin_roles.READ] + BY_DECISION[admin_roles.WRITE]


def test_the_dispatch_code_yields_routes_to_check():
    # A parse that found nothing would make every assertion below vacuous.
    assert len(SITES) > 80
    assert "set_brand_admin" in HANDLERS and "dashboard.get_dashboard" in HANDLERS


def test_every_dispatch_route_has_a_decision(env):
    """Each entry reaches exactly its handler, and every handler `return` in the
    dispatch code is reached by some entry. A route added to `_dispatch` without an
    entry in BRAND_ADMIN_ROUTES leaves its line unreached and fails here."""
    reached = {}
    with recorded() as rec:
        for spec in SPECS:
            rec.calls.clear()
            resp = env.index.handler(sample(spec, PLATFORM), None)
            assert resp["statusCode"] == 200 and len(rec.calls) == 1, spec
            rule = admin_roles.BRAND_ADMIN_ROUTES[spec]
            assert rec.calls[0][0] == rule.handler, (spec, rec.calls[0][0])
            reached.setdefault(rec.site(), []).append(spec)
    missing = {site: name for site, name in SITES.items() if site not in reached}
    assert not missing, f"dispatch routes with no BRAND_ADMIN_ROUTES entry: {missing}"
    # Self routes are the ones served before the gate, and only those.
    for site, specs in reached.items():
        for spec in specs:
            is_self = admin_roles.BRAND_ADMIN_ROUTES[spec].decision == admin_roles.SELF
            assert (site[0] == "_dispatch") == is_self, spec


@pytest.mark.parametrize("spec", SPECS)
def test_each_entry_classifies_its_own_request(spec):
    assert admin_roles.classify(sample(spec, PLATFORM))[0] == spec


def test_an_unknown_route_or_action_is_refused_to_a_brand_admin(env):
    with recorded() as rec:
        for method, resource, body in [("GET", "/nowhere", None),
                                       ("POST", "/users", {"action": "bogus"}),
                                       ("POST", "/knowledge-bases", {"action": "bogus"})]:
            status, out = call(env, method, resource, BRAND_A, body=body)
            assert status == 403 and out["role"] == "brand-admin", (method, resource)
        assert rec.calls == []


# ---------------------------------------------------------------------------
# Every entry, as every kind of caller
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("claims", [PLATFORM, BOTH], ids=["platform", "platform+brand"])
@pytest.mark.parametrize("spec", SPECS)
def test_a_platform_admin_is_unaffected(env, spec, claims):
    """admin_roles is never consulted, the handler gets the request as sent and its
    answer goes back as given, whatever brand groups the admin also holds."""
    ev = sample(spec, claims)
    with recorded() as rec, \
            patch.object(admin_roles, "serve", side_effect=AssertionError("consulted")), \
            patch.object(admin_roles, "resolve_role", side_effect=AssertionError("consulted")):
        resp = env.index.handler(copy.deepcopy(ev), None)
    assert len(rec.calls) == 1
    got = rec.calls[0][3]
    # The query is compared too, except where the dispatch itself rewrites it (the
    # `__tenant_env__` path form is served by the query-form handler).
    fields = ["httpMethod", "resource", "pathParameters", "body", "requestContext"]
    if "__tenant_env__" not in spec or not spec.startswith("GET"):
        fields.append("queryStringParameters")
    assert {f: got[f] for f in fields} == {f: ev[f] for f in fields}
    assert json.loads(resp["body"]) == {"handler": admin_roles.BRAND_ADMIN_ROUTES[spec].handler}


@pytest.mark.parametrize("spec", BY_DECISION[admin_roles.PLATFORM_ONLY])
def test_a_brand_admin_gets_403_on_every_platform_route(env, spec):
    with recorded() as rec:
        resp = env.index.handler(sample(spec, BRAND_A), None)
    body = json.loads(resp["body"])
    assert resp["statusCode"] == 403, spec
    assert set(body) == {"error", "role", "brands"}
    assert body["role"] == "brand-admin" and body["brands"] == ["aws-a"]
    assert "platform administrators" in body["error"]
    assert rec.calls == []


@pytest.mark.parametrize("spec", BY_DECISION[admin_roles.SELF])
def test_a_brand_admin_keeps_the_self_routes(env, spec):
    with recorded() as rec:
        env.index.handler(sample(spec, BRAND_A), None)
    assert [c[0] for c in rec.calls] == [admin_roles.BRAND_ADMIN_ROUTES[spec].handler]


@pytest.mark.parametrize("spec", [s for s in SPECS
                                  if admin_roles.BRAND_ADMIN_ROUTES[s].decision != admin_roles.SELF])
def test_a_signed_in_user_who_is_no_admin_gets_the_gate_403(env, spec):
    with recorded() as rec:
        resp = env.index.handler(sample(spec, USER), None)
    assert resp["statusCode"] == 403
    assert json.loads(resp["body"]) == {"error": "Forbidden: admin group required"}
    assert rec.calls == []


# The values each kind of target check is tried with: (own, foreign), each a list of
# {field: value} overrides. The first `own` is the base every other variant is
# applied over. Generated per declared target, so a new allowed entry is tested for
# cross-brand refusal without a line here.

def _scope_values(t, write):
    own = [{t.source: v} for v in ("__brand_aws-a__", "alice", "sub-alice", "alice@x.com")]
    foreign = [{t.source: v} for v in ("__brand_aws-b__", "AWSB-IdP_bob", "sub-bob",
                                       "bob@x.com", "dave", "nobody", "__system__",
                                       "__brand_retired__", "__brand_AWS_A__")]
    platform = {t.source: "__global__"}
    (foreign if write or not t.platform_read else own).append(platform)
    if t.default is admin_roles.OPTIONAL:
        own.insert(0, {t.source: ABSENT})
    elif t.default is admin_roles.REQUIRED:
        foreign.append({t.source: ABSENT})
    else:  # falls back to a value, which is then what is checked
        (foreign if write else own).append({t.source: ABSENT})
    return own, foreign


def _values(target, write):
    t = target
    if isinstance(t, admin_roles.Scope):
        return _scope_values(t, write)
    if isinstance(t, admin_roles.User):
        own = [{t.source: v} for v in ("alice", "sub-alice", "alice@x.com")]
        foreign = [{t.source: v} for v in ("AWSB-IdP_bob", "sub-bob", "bob@x.com", "dave",
                                           "ba", "nobody", "__brand_aws-a__", ABSENT)]
        if t.not_staff:
            foreign.append({t.source: "staffer"})
        return own, foreign
    if isinstance(t, admin_roles.Brand):
        own = [{t.source: "aws-a"}] + ([{t.source: ABSENT}] if t.optional else [])
        foreign = [{t.source: v} for v in ("aws-b", "retired", "AWS_A")]
        return own, foreign + ([] if t.optional else [{t.source: ABSENT}])
    if isinstance(t, admin_roles.PlatformFields):
        return [{}], [{f"body.{f}": 1} for f in t.fields]
    if isinstance(t, admin_roles.KbScope):
        own = [{t.source: v} for v in ("brand:aws-a", "user:sub-alice", "user:alice@x.com")]
        foreign = [{t.source: v} for v in ("brand:aws-b", "user:sub-bob", "user:dave",
                                           "platform", "legacy", "nonsense")]
        if t.listing:
            own += [{t.source: ABSENT}, {t.source: "all"}]
        else:
            foreign.append({t.source: ABSENT})
        return own, foreign
    if isinstance(t, admin_roles.KbKey):
        own = [{t.source: v} for v in ("brands/aws-a/doc.pdf", "users/sub-alice/doc.pdf")]
        foreign = [{t.source: v} for v in ("brands/aws-b/doc.pdf", "users/sub-bob/doc.pdf",
                                           "platform/doc.pdf", "__shared__/doc.pdf",
                                           "alice@x.com/doc.pdf",
                                           "brands/aws-a/../aws-b/doc.pdf", ABSENT)]
        return own, foreign
    if isinstance(t, admin_roles.PlatformSkill):
        return ([{}, {t.scope_source: "__global__", t.name_source: "my-skill"},
                 {t.scope_source: "__brand_aws-a__", t.name_source: "__settings__"}],
                [{t.scope_source: "__global__", t.name_source: sk}
                 for sk in ("__tenant_env_sub-bob__", "__dashboard_cache_7d#fast__",
                            "__optimization_ab_toggle__")])
    if isinstance(t, admin_roles.Actor):
        return ([{t.source: "aws-a_sub-alice"}],
                [{t.source: v} for v in ("aws-b_sub-bob", "aws-a_sub-bob", "alice_x_com",
                                         "sub-alice", "aws-a_")])
    if isinstance(t, admin_roles.Session):
        return ([{t.source: "sess-alice"},
                 {t.source: "sess-alice-voice", t.kind_source: "voice"}],
                [{t.source: "sess-bob"}, {t.source: "sess-gone"},
                 {t.source: "sess-alice", t.kind_source: "voice"}])
    raise AssertionError(f"no test values for target {t!r}; add them above")


def _cases(spec):
    """(own base, [own variants], [foreign variants]) for one allowed entry."""
    rule = admin_roles.BRAND_ADMIN_ROUTES[spec]
    write = rule.decision == admin_roles.WRITE
    base, own, foreign = {}, [], []
    for target in rule.targets:
        o, f = _values(target, write)
        base.update(o[0])
        own += o
        foreign += f
    # The catch-all: another brand's user named in any `userId` the request carries.
    resource = admin_roles.Route.parse(spec).resource
    foreign.append({"query.userId": "AWSB-IdP_bob"})
    if "{userId}" in resource:
        foreign.append({"path.userId": "AWSB-IdP_bob"})
    if admin_roles.Route.parse(spec).method != "GET":
        foreign.append({"body.userId": "AWSB-IdP_bob"})
    # Removing a field the route is selected by makes it another route's request.
    selectors = {f for f, _ in admin_roles.Route.parse(spec).when}
    keep = lambda v: not any(f in selectors and x is ABSENT for f, x in v.items())  # noqa: E731
    return base, [v for v in own if keep(v)], [v for v in foreign if keep(v)]


ALLOWED_CASES = [(spec, i, "own") for spec in ALLOWED for i in range(len(_cases(spec)[1]) or 1)]
FOREIGN_CASES = [(spec, i) for spec in ALLOWED for i in range(len(_cases(spec)[2]))]


@pytest.mark.parametrize("spec,i,_kind", ALLOWED_CASES)
def test_a_brand_admin_reaches_an_allowed_route_for_their_brand(env, spec, i, _kind):
    base, own, _ = _cases(spec)
    fields = {**base, **(own[i] if own else {})}
    with recorded() as rec:
        resp = env.index.handler(sample(spec, BRAND_A, fields), None)
    assert resp["statusCode"] == 200, (spec, fields, resp["body"])
    assert [c[0] for c in rec.calls] == [admin_roles.BRAND_ADMIN_ROUTES[spec].handler]


@pytest.mark.parametrize("spec,i", FOREIGN_CASES)
def test_an_allowed_route_refuses_another_brands_target(env, spec, i):
    base, _, foreign = _cases(spec)
    fields = {**base, **foreign[i]}
    with recorded() as rec:
        resp = env.index.handler(sample(spec, BRAND_A, fields), None)
    body = json.loads(resp["body"])
    assert resp["statusCode"] == 403, (spec, fields)
    assert body["role"] == "brand-admin" and body["brands"] == ["aws-a"]
    assert rec.calls == [], (spec, fields)


def test_every_allowed_entry_is_tried_against_another_brand():
    assert all(_cases(spec)[2] for spec in ALLOWED)


# ---------------------------------------------------------------------------
# Who is a brand admin
# ---------------------------------------------------------------------------

def test_role_resolution():
    reg = lambda: {"aws-a": {}, "aws-b": {}}  # noqa: E731
    assert admin_roles.resolve_role({"admin", "brand-admin-aws-a"}, reg).is_platform
    assert admin_roles.resolve_role({"brand-admin-aws-b", "brand-admin-aws-a", "a2a-x"},
                                    reg) == admin_roles.Role("brand", ("aws-a", "aws-b"))
    # An inactive or unknown brand, or a malformed group, makes nobody an admin.
    for groups in ({"brand-admin-retired"}, {"brand-admin-AWS_A"}, {"brand-admin-"},
                   {"brand-admins"}, {"a2a-x"}, set()):
        assert admin_roles.resolve_role(groups, reg) == admin_roles.Role(), groups


def test_the_registry_is_read_only_for_a_caller_holding_a_brand_admin_group():
    def boom():
        raise AssertionError("registry read")
    assert admin_roles.resolve_role({"admin"}, boom).is_platform
    assert admin_roles.resolve_role({"a2a-x"}, boom) == admin_roles.Role()


def test_a_group_of_an_inactive_brand_is_the_gate_403(env):
    claims = {"sub": "s", "cognito:groups": "brand-admin-retired"}
    status, body = call(env, "GET", "/brands", claims)
    assert status == 403 and body == {"error": "Forbidden: admin group required"}


def test_an_unreadable_registry_is_a_503_not_a_demotion(env):
    with patch.object(env.index.brands, "registry", side_effect=RuntimeError("ddb down")):
        status, body = call(env, "GET", "/brands", BRAND_A)
    assert status == 503 and body["error"] == "BrandRegistryUnavailable"


# ---------------------------------------------------------------------------
# Users
# ---------------------------------------------------------------------------

def test_the_user_listing_carries_admin_roles_from_one_listing_per_admin_group(env):
    status, body = call(env, "GET", "/users", PLATFORM)
    assert status == 200
    roles = {u["username"]: (u["adminRole"], u["adminBrands"]) for u in body["users"]}
    assert roles == {"alice": ("", []), "AWSB-IdP_bob": ("", []), "AWSB-IdP_carol": ("", []),
                     "dave": ("", []), "staffer": ("platform", []), "ba": ("brand", ["aws-a"])}
    # `admin` and one group per active brand; aws-b's does not exist yet.
    assert env.cognito.group_listings == ["admin", "brand-admin-aws-a", "brand-admin-aws-b"]


def test_a_platform_admin_who_also_administers_a_brand_is_platform(env):
    env.cognito.groups.add("brand-admin-aws-b")
    env.cognito.members["staffer"].add("brand-admin-aws-b")
    _, body = call(env, "GET", "/users", PLATFORM)
    staffer = next(u for u in body["users"] if u["username"] == "staffer")
    assert (staffer["adminRole"], staffer["adminBrands"]) == ("platform", ["aws-b"])


def test_admin_roles_fall_back_to_each_users_groups(env):
    with patch.object(env.cognito, "list_users_in_group",
                      side_effect=ClientError({"Error": {"Code": "AccessDenied"}}, "L")):
        _, body = call(env, "GET", "/users", PLATFORM)
    roles = {u["username"]: (u["adminRole"], u["adminBrands"]) for u in body["users"]}
    assert roles["ba"] == ("brand", ["aws-a"]) and roles["staffer"] == ("platform", [])


def test_a_brand_admin_lists_only_their_brands_users(env):
    status, body = call(env, "GET", "/users", BRAND_A)
    assert status == 200
    assert sorted(u["username"] for u in body["users"]) == ["alice", "staffer"]
    status, body = call(env, "GET", "/users", BRAND_B)
    assert sorted(u["username"] for u in body["users"]) == ["AWSB-IdP_bob", "AWSB-IdP_carol"]


def test_a_brand_admins_new_user_is_bound_to_their_brand(env):
    status, body = call(env, "POST", "/users", BRAND_B, body={"action": "create",
                                                              "email": "n@x.com"})
    assert status == 200 and body["brand"] == "aws-b"
    assert env.table.row(body["sub"], "__brand__")["brand"] == "aws-b"
    status, body = call(env, "POST", "/users", BRAND_AB,
                        body={"action": "create", "email": "m@x.com", "brand": "aws-b"})
    assert status == 200 and body["brand"] == "aws-b"


def test_a_brand_admin_cannot_create_a_user_in_another_brand(env):
    status, body = call(env, "POST", "/users", BRAND_A,
                        body={"action": "create", "email": "z@x.com", "brand": "aws-b"})
    assert status == 403 and body["brands"] == ["aws-a"]
    assert env.cognito.created == []


def test_a_brand_admin_deletes_their_brands_user_but_no_one_else(env):
    for username in ("AWSB-IdP_bob", "staffer", "ba", "dave"):
        status, _ = call(env, "POST", "/users", BRAND_A,
                         body={"action": "delete", "username": username})
        assert status == 403, username
    status, _ = call(env, "POST", "/users", BRAND_A, body={"action": "delete",
                                                           "username": "alice"})
    assert status == 200 and env.cognito.deleted == ["alice"]


def test_a_brand_admin_sees_only_their_brands_users_in_the_skills_user_list(env):
    status, body = call(env, "GET", "/skills/users", BRAND_A)
    assert status == 200 and body["userIds"] == ["sub-alice", "sub-staffer"]
    _, everyone = call(env, "GET", "/skills/users", PLATFORM)
    assert "sub-bob" in everyone["userIds"]


def test_an_encoded_email_in_the_path_is_checked_as_the_handler_reads_it(env):
    status, body = call(env, "GET", "/settings/{userId}", BRAND_A, {"userId": "alice%40x.com"})
    assert status == 200 and body["userKey"] == "sub-alice"
    status, _ = call(env, "GET", "/settings/{userId}", BRAND_A, {"userId": "bob%40x.com"})
    assert status == 403


def test_an_email_two_brands_share_is_refused_rather_than_resolved(env):
    env.cognito.users.append(("AWSB-IdP_alice", "sub-alice-b", "alice@x.com"))
    status, body = call(env, "GET", "/settings/{userId}", BRAND_A, {"userId": "alice@x.com"})
    # A 403, and no candidate subs: the 409 a platform admin gets lists them.
    assert status == 403 and "sub-alice-b" not in json.dumps(body)


# ---------------------------------------------------------------------------
# set-brand-admin
# ---------------------------------------------------------------------------

def _set_brand_admin(env, claims, **body):
    return call(env, "POST", "/users", claims, body={"action": "set-brand-admin", **body})


def test_set_brand_admin_creates_the_group_and_adds_the_user(env):
    status, body = _set_brand_admin(env, PLATFORM, userId="dave@x.com", brands=["aws-b"])
    assert status == 200
    assert body == {"userId": "dave@x.com", "username": "dave", "sub": "sub-dave",
                    "adminRole": "brand", "adminBrands": ["aws-b"],
                    "added": ["aws-b"], "removed": []}
    assert "brand-admin-aws-b" in env.cognito.groups
    assert env.cognito.members["dave"] == {"brand-admin-aws-b"}


def test_set_brand_admin_replaces_the_set_and_an_empty_list_removes_all(env):
    status, body = _set_brand_admin(env, PLATFORM, userId="sub-ba", brands=["aws-b"])
    assert status == 200 and (body["added"], body["removed"]) == (["aws-b"], ["aws-a"])
    assert env.cognito.members["ba"] == {"brand-admin-aws-b"}
    status, body = _set_brand_admin(env, PLATFORM, userId="ba", brands=[])
    assert status == 200 and body["adminRole"] == "" and body["adminBrands"] == []
    assert env.cognito.members["ba"] == set()


def test_set_brand_admin_leaves_platform_admin_and_other_groups_alone(env):
    env.cognito.members["staffer"].add("a2a-energy")
    status, body = _set_brand_admin(env, PLATFORM, userId="staffer", brands=["aws-a"])
    assert status == 200 and body["adminRole"] == "platform"
    assert env.cognito.members["staffer"] == {"admin", "a2a-energy", "brand-admin-aws-a"}


@pytest.mark.parametrize("payload,status", [
    ({"brands": ["aws-a"]}, 400),                         # no user
    ({"userId": "dave", "brands": "aws-a"}, 400),         # not a list
    ({"userId": "dave", "brands": [1]}, 400),
    ({"userId": "dave", "brands": ["aws-z"]}, 400),       # no such brand
    ({"userId": "dave", "brands": ["retired"]}, 400),     # inactive
    ({"userId": "__brand_aws-a__", "brands": []}, 400),   # a scope
    ({"userId": "nobody", "brands": ["aws-a"]}, 404),
])
def test_set_brand_admin_refusals(env, payload, status):
    got, _ = _set_brand_admin(env, PLATFORM, **payload)
    assert got == status
    assert env.cognito.members["dave"] == set()


def test_set_brand_admin_is_for_platform_admins_only(env):
    status, body = _set_brand_admin(env, BRAND_A, userId="alice", brands=["aws-a"])
    assert status == 403 and body["role"] == "brand-admin"
    status, _ = _set_brand_admin(env, USER, userId="alice", brands=["aws-a"])
    assert status == 403
    assert env.cognito.members["alice"] == set()


# ---------------------------------------------------------------------------
# Brands
# ---------------------------------------------------------------------------

def test_a_brand_admin_lists_only_their_brands(env):
    status, body = call(env, "GET", "/brands", BRAND_B)
    assert status == 200
    assert [b["id"] for b in body["brands"]] == ["aws-b"]
    assert body["defaultBrand"] == "aws-b" and body["deviceCatalog"]
    _, body = call(env, "GET", "/brands", BRAND_AB)
    assert [b["id"] for b in body["brands"]] == ["aws-a", "aws-b"]
    assert body["defaultBrand"] == "aws-a"


def test_a_brand_admin_sets_their_brands_devices_and_nothing_else(env):
    status, body = call(env, "PUT", "/brands", BRAND_B,
                        body={"id": "aws-b", "deviceIds": ["living-strip-1"]})
    assert status == 200 and body["brand"]["deviceIds"] == ["living-strip-1"]
    for extra in ({"quota": {"requestsPerSecond": 5}}, {"tokenBudgetMonthly": 1000}):
        status, body = call(env, "PUT", "/brands", BRAND_B,
                            body={"id": "aws-b", "deviceIds": [], **extra})
        assert status == 403 and "platform administrators" in body["error"]
    status, _ = call(env, "PUT", "/brands", BRAND_B, body={"id": "aws-a", "deviceIds": []})
    assert status == 403
    assert env.table.row("__brand__", "aws-a").get("deviceIds") is None


# ---------------------------------------------------------------------------
# Configuration layers
# ---------------------------------------------------------------------------

def test_a_brand_admin_reads_the_platform_layer_but_cannot_write_it(env):
    status, _ = call(env, "GET", "/settings/{userId}", BRAND_A, {"userId": "__global__"})
    assert status == 200
    status, body = call(env, "PUT", "/settings/{userId}", BRAND_A, {"userId": "__global__"},
                        body={"modelId": "m"})
    assert status == 403 and "__global__" in body["error"]
    assert env.table.row("__global__", "__settings__") is None


def test_a_brand_admin_writes_their_brand_layer(env):
    with patch.object(env.index.model_catalog, "endpoint_for", return_value="runtime"):
        status, _ = call(env, "PUT", "/settings/{userId}", BRAND_A,
                         {"userId": "__brand_aws-a__"}, body={"modelId": "m"})
    assert status == 200 and env.table.row("__brand_aws-a__", "__settings__")["modelId"] == "m"
    status, _ = call(env, "PUT", "/settings/{userId}", BRAND_A,
                     {"userId": "__brand_aws-b__"}, body={"modelId": "m"})
    assert status == 403 and env.table.row("__brand_aws-b__", "__settings__") is None


def test_the_platform_partitions_other_rows_are_not_readable_as_skills(env):
    """`__global__` also holds every user's entry-environment row and the dashboard
    cache; the generic skill read would return them verbatim."""
    env.table.items[("__global__", "__tenant_env_sub-bob__")] = {
        "userId": "__global__", "skillName": "__tenant_env_sub-bob__", "mode": "ab-targets"}
    env.table.items[("__global__", "real-skill")] = {
        "userId": "__global__", "skillName": "real-skill", "description": "d"}
    status, _ = call(env, "GET", "/skills/{userId}/{skillName}", BRAND_A,
                     {"userId": "__global__", "skillName": "__tenant_env_sub-bob__"})
    assert status == 403
    status, body = call(env, "GET", "/skills/{userId}/{skillName}", BRAND_A,
                        {"userId": "__global__", "skillName": "real-skill"})
    assert status == 200 and body["description"] == "d"


def test_a_skill_with_no_userid_is_a_platform_skill_and_refused(env):
    status, _ = call(env, "POST", "/skills", BRAND_A,
                     body={"skillName": "s", "description": "d"})
    assert status == 403 and env.table.row("__global__", "s") is None


def test_a_prompt_saved_under_the_bodys_user_is_checked_against_the_body(env):
    status, _ = call(env, "PUT", "/skills/{userId}/{skillName}", BRAND_A,
                     {"userId": "__brand_aws-a__", "skillName": "__prompt_text__"},
                     body={"userId": "__brand_aws-b__", "promptBody": "hi"})
    assert status == 403 and env.table.row("__brand_aws-b__", "__prompt_text__") is None


def test_the_tenant_env_listing_keeps_the_brands_users_and_brand_rows(env):
    import tenant_env

    env.table.items.update({
        ("__global__", "__tenant_env_sub-alice__"): {"userId": "__global__",
                                                     "skillName": "__tenant_env_sub-alice__",
                                                     "mode": "ab-bundles"},
        ("__global__", "__tenant_env_sub-bob__"): {"userId": "__global__",
                                                   "skillName": "__tenant_env_sub-bob__",
                                                   "mode": "ab-targets"},
    })
    with patch.object(tenant_env, "_table", lambda: env.table):
        status, body = call(env, "GET", "/skills", BRAND_A, query={"tenantEnv": "1"})
    assert status == 200
    assert [o["userId"] for o in body["overrides"]] == ["sub-alice"]
    assert [b["brand"] for b in body["brands"]] == ["aws-a"]


# ---------------------------------------------------------------------------
# Memories and sessions
# ---------------------------------------------------------------------------

def test_a_brand_admin_lists_only_their_brands_memory_actors(env):
    actors = ["aws-a_sub-alice", "aws-b_sub-bob", "aws-a_sub-bob", "alice_x_com",
              "aws-a_sub-staffer"]
    client = SimpleNamespace(list_actors=lambda **_kw: {
        "actorSummaries": [{"actorId": a} for a in actors]})
    with patch.multiple(env.index, MEMORY_ID="mem", agentcore_client=client):
        status, body = call(env, "GET", "/memories", BRAND_A)
        assert status == 200 and body["actors"] == ["aws-a_sub-alice", "aws-a_sub-staffer"]
        _, body = call(env, "GET", "/memories", PLATFORM)
        assert body["actors"] == actors


def test_a_brand_admin_lists_only_their_brands_sessions(env):
    rows = [{"userId": "sub-alice", "sessionId": "s1"}, {"userId": "sub-bob", "sessionId": "s2"},
            {"userId": "old@x.com", "sessionId": "s3"}]
    sessions = SimpleNamespace(scan=lambda **_kw: {"Items": rows})
    with patch.multiple(env.index, runtime_sessions_table=sessions,
                        _fetch_token_totals_7d=lambda: {}):
        status, body = call(env, "GET", "/sessions", BRAND_A)
        assert status == 200 and [s["sessionId"] for s in body["sessions"]] == ["s1"]
        _, body = call(env, "GET", "/sessions", PLATFORM)
        assert len(body["sessions"]) == 3


# ---------------------------------------------------------------------------
# Knowledge base
# ---------------------------------------------------------------------------

class S3:
    KEYS = ["platform/a.pdf", "brands/aws-a/b.pdf", "brands/aws-b/c.pdf",
            "users/sub-alice/d.pdf", "users/sub-bob/e.pdf", "__shared__/f.pdf",
            "alice@x.com/g.pdf"]

    def __init__(self):
        self.puts, self.deletes = [], []

    def list_objects_v2(self, Prefix="", **_kw):
        stamp = datetime(2026, 10, 2, tzinfo=timezone.utc)
        return {"Contents": [{"Key": k, "Size": 1, "LastModified": stamp}
                             for k in self.KEYS if k.startswith(Prefix)]}

    def put_object(self, Key, **_kw):
        self.puts.append(Key)

    def generate_presigned_url(self, _op, Params, **_kw):
        return f"https://s3/{Params['Key']}"

    def delete_objects(self, Delete, **_kw):
        self.deletes.extend(o["Key"] for o in Delete["Objects"])


@pytest.fixture
def kb(env):
    s3 = S3()
    with patch.multiple(env.index, KB_DOCS_BUCKET="kb", s3_client=s3):
        yield SimpleNamespace(env=env, s3=s3)


def test_a_brand_admin_sees_their_brands_documents_only(kb):
    status, body = call(kb.env, "GET", "/knowledge-bases", BRAND_A,
                        query={"action": "documents"})
    assert status == 200
    assert sorted(d["key"] for d in body["documents"]) == ["brands/aws-a/b.pdf",
                                                           "users/sub-alice/d.pdf"]
    status, body = call(kb.env, "GET", "/knowledge-bases", BRAND_A)
    assert status == 200
    assert [(s["scope"], s.get("brand") or s.get("owner")) for s in body["scopes"]] == [
        ("brand", "aws-a"), ("user", "sub-alice")]
    _, body = call(kb.env, "GET", "/knowledge-bases", PLATFORM, query={"action": "documents"})
    assert len(body["documents"]) == len(S3.KEYS)


def test_a_brand_admin_uploads_and_deletes_in_their_scopes_only(kb):
    status, body = call(kb.env, "POST", "/knowledge-bases", BRAND_A,
                        body={"action": "upload-url", "scope": "user:alice@x.com",
                              "filename": "n.pdf"})
    assert status == 200 and body["key"] == "users/sub-alice/n.pdf"
    for scope in ("brand:aws-b", "platform", "user:sub-bob"):
        status, _ = call(kb.env, "POST", "/knowledge-bases", BRAND_A,
                         body={"action": "upload-url", "scope": scope, "filename": "n.pdf"})
        assert status == 403, scope
    status, _ = call(kb.env, "POST", "/knowledge-bases", BRAND_A,
                     body={"action": "delete", "key": "brands/aws-b/c.pdf"})
    assert status == 403
    status, _ = call(kb.env, "POST", "/knowledge-bases", BRAND_A,
                     body={"action": "delete", "key": "brands/aws-a/b.pdf"})
    assert status == 200
    assert kb.s3.deletes == ["brands/aws-a/b.pdf", "brands/aws-a/b.pdf.metadata.json"]
    assert kb.s3.puts == ["users/sub-alice/n.pdf.metadata.json"]


# ---------------------------------------------------------------------------
# Dashboard
# ---------------------------------------------------------------------------

@pytest.fixture
def dash(env):
    import dashboard
    asked = []

    def satisfaction(days, brand=""):
        asked.append(brand)
        return {"available": True, "brand": brand, "thumbsUp": 3,
                "byBrand": [{"brand": "aws-a", "up": 3, "down": 0},
                            {"brand": "aws-b", "up": 9, "down": 9},
                            {"brand": "(unattributed)", "up": 1, "down": 1}]}

    def spans(days, dim, brand="", deadline=None, owners=None):
        asked.append(brand)
        return {"available": True, "brand": brand, "ttftAllBrands": True,
                "trend": [{"day": "d1", "n": 2, "ttftP95": 900.0, "ttftP99": 1200.0,
                           "inputTokens": 10, "outputTokens": 1}],
                "totals": {"inputTokens": 10, "outputTokens": 1, "spans": 2,
                           "ttftP95Ms": 900.0, "ttftP99Ms": 1200.0}}

    def budget(brand="", deadline=None, owners=None, registry=None):
        return {"available": True, "brand": brand,
                "brands": [{"brand": "aws-a", "usedTokens": 1}, {"brand": "aws-b",
                                                                 "usedTokens": 2}],
                "unattributedTokens": 5}

    with patch.multiple(dashboard, _cache_get=lambda key: None,
                        _cache_put=lambda key, payload: None,
                        _fetch_health=lambda days: {"runtimes": ["all"]},
                        _fetch_evaluations=lambda days: {"evaluators": ["all"]},
                        _fetch_ab_comparison=lambda days: {"tests": ["all"]},
                        _fetch_release=lambda brand="": {"endpoints": ["all"]},
                        _fetch_satisfaction=satisfaction, _fetch_spans=spans,
                        _fetch_budget=budget):
        yield SimpleNamespace(env=env, asked=asked)


@pytest.mark.parametrize("claims,asked,got", [
    (BRAND_A, "aws-b", "aws-a"),      # another brand: their own
    (BRAND_A, None, "aws-a"),         # no brand: their own
    (BRAND_AB, "aws-b", "aws-b"),     # one of theirs: that one
    (BRAND_AB, None, "aws-a"),        # several, none asked: the first
])
def test_the_dashboard_is_forced_to_the_brand_admins_brand(dash, claims, asked, got):
    query = {"range": "7d", **({"brand": asked} if asked else {})}
    status, body = call(dash.env, "GET", "/dashboard", claims, query=query)
    assert status == 200 and body["brand"] == got and dash.asked == [got]


def test_the_dashboard_omits_all_brands_panels_for_a_brand_admin(dash):
    status, body = call(dash.env, "GET", "/dashboard", BRAND_A, query={"range": "7d"})
    assert status == 200
    for panel in ("health", "evaluations", "abComparison", "release"):
        assert panel not in body
    assert set(body["omittedPanels"]) == {"health", "evaluations", "abComparison", "release"}
    assert [b["brand"] for b in body["satisfaction"]["byBrand"]] == ["aws-a"]
    assert body["brandFilter"]["notFiltered"] == {}
    assert body["brandFilter"]["filtered"] == ["satisfaction"]

    status, body = call(dash.env, "GET", "/dashboard", BRAND_A,
                        query={"range": "7d", "part": "spans", "dim": "brand"})
    assert status == 200 and body["omittedPanels"] == {
        "spans.ttft": "TTFT percentiles cannot be recombined per brand from per-session "
                      "rows; they are for all brands"}
    spans = body["spans"]
    assert spans["ttftOmitted"] is True and "ttftAllBrands" not in spans
    assert spans["trend"][0]["ttftP95"] is None and spans["trend"][0]["ttftP99"] is None
    assert spans["trend"][0]["inputTokens"] == 10
    assert spans["totals"]["ttftP95Ms"] is None and spans["totals"]["ttftP99Ms"] is None
    assert [b["brand"] for b in body["budget"]["brands"]] == ["aws-a"]
    assert "unattributedTokens" not in body["budget"]
    assert body["brandFilter"]["notFiltered"] == {}


def test_the_dashboard_is_unchanged_for_a_platform_admin(dash):
    _, body = call(dash.env, "GET", "/dashboard", PLATFORM,
                   query={"range": "7d", "brand": "aws-b"})
    assert body["brand"] == "aws-b" and "omittedPanels" not in body
    assert body["health"] == {"runtimes": ["all"]} and len(body["satisfaction"]["byBrand"]) == 3
    _, body = call(dash.env, "GET", "/dashboard", PLATFORM, query={"range": "7d"})
    assert body["brand"] is None and dash.asked[-1] == ""
