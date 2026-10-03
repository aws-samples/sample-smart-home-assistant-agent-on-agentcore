"""Who may administer what: a platform admin, a brand admin, or nobody.

Three roles, resolved once per request from the verified `cognito:groups` claim
(spec 2026-10-02-identity-and-multi-brand-foundation-design.md §3.5):

    platform   member of `admin`. Every route, exactly as before. Wins over any
               `brand-admin-*` membership the same account also holds.
    brand      member of one or more `brand-admin-<id>` groups whose <id> is an
               ACTIVE brand in the registry (brands.py). A platform account, not a
               brand user: the pre-token trigger keeps non-`a2a-` groups in the
               claim, so the group reaches the token.
    (none)     anyone else: the self routes only, as before.

A brand admin reaches only the routes `BRAND_ADMIN_ROUTES` allows, and only for
their brands. That table is the ONE declaration: every route `_dispatch` serves is
in it (tests/test_brand_admin_routes.py derives the route list from the dispatch
code and fails on a route with no decision here), and each entry is one of

    self_route   served before the admin gate, to every signed-in caller, for the
                 caller's own data. Listed so the table is complete.
    platform     platform administrators only: a brand admin gets 403.
    read/write   allowed, after every target check on the entry passes. A target
                 check that cannot be made (a directory error, an email several
                 users share, a user Cognito does not know) is a 403, never a pass.

Allowed entries can also carry a `prepare` (rewrite the request before the
handler, e.g. force the dashboard's brand) and a `listing` (filter a 200 body to
the caller's brands, e.g. the user list). Both run for brand admins only, so a
platform admin's request and response are untouched.

Besides the entry's own targets, any `userId` the request carries (path, query or
body) is checked as a scope or user too. The entry's targets are what the handler
reads; this catch-all is there so a request whose shape picks one entry while the
handler reads another identifier still cannot name a foreign user.

Reads of the platform layer (`__global__`) are allowed on the configuration views
(skills, prompts, settings, grants): a brand inherits that layer, and the brand
pages show it beside the brand's own. Writes to it are platform-only.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Callable, Iterable
from urllib.parse import unquote

import brand_quotas
import config_layers
import dashboard
import kb_scopes
import user_keys

ADMIN_GROUP = "admin"
BRAND_ADMIN_PREFIX = "brand-admin-"

PLATFORM = "platform"
BRAND = "brand"

# The 403 body's `role`, per the console contract.
ROLE_LABEL = "brand-admin"

# Decisions an entry can carry.
SELF = "self"
PLATFORM_ONLY = "platform-only"
READ = "read"
WRITE = "write"


# ---------------------------------------------------------------------------
# Roles
# ---------------------------------------------------------------------------

def brand_admin_group(brand_id: str) -> str:
    """The Cognito group whose members administer `brand_id`."""
    return f"{BRAND_ADMIN_PREFIX}{brand_id}"


def brand_of_group(group: str) -> str:
    """The brand id a `brand-admin-<id>` group names, or "" for any other group."""
    group = group or ""
    if not group.startswith(BRAND_ADMIN_PREFIX):
        return ""
    brand = group[len(BRAND_ADMIN_PREFIX):]
    return brand if config_layers.valid_brand_id(brand) else ""


@dataclass(frozen=True)
class Role:
    kind: str = ""                   # PLATFORM | BRAND | ""
    brands: tuple[str, ...] = ()     # sorted; a brand admin's brands, else ()

    @property
    def is_platform(self) -> bool:
        return self.kind == PLATFORM

    @property
    def is_brand(self) -> bool:
        return self.kind == BRAND and bool(self.brands)


def resolve_role(groups: Iterable[str], registry: Callable[[], dict]) -> Role:
    """The caller's role from their exact group names.

    `registry` returns {brandId: row} for the ACTIVE brands and is called only for a
    non-admin who holds a `brand-admin-*` group. It may raise: "could not read the
    registry" is not "no brands", so the error reaches the caller rather than
    quietly demoting them.
    """
    groups = set(groups or ())
    if ADMIN_GROUP in groups:
        return Role(PLATFORM)
    claimed = {brand_of_group(g) for g in groups} - {""}
    if not claimed:
        return Role()
    held = tuple(sorted(claimed & set(registry())))
    return Role(BRAND, held) if held else Role()


def admin_role_of(groups: Iterable[str], active_brands: Iterable[str]) -> tuple[str, list[str]]:
    """(`adminRole`, `adminBrands`) for the users listing: "platform" | "brand" | "".

    `adminBrands` lists every active brand the user administers, also for a platform
    admin (whose role is still "platform": it wins), so the console can show the
    memberships it would edit.
    """
    groups = set(groups or ())
    active = set(active_brands or ())
    held = sorted({brand_of_group(g) for g in groups} & active)
    if ADMIN_GROUP in groups:
        return PLATFORM, held
    return (BRAND if held else ""), held


def forbidden_body(role: Role, reason: str) -> dict:
    """The 403 a brand admin gets: `{error, role: "brand-admin", brands}`."""
    return {"error": f"Forbidden for a brand administrator: {reason}",
            "role": ROLE_LABEL, "brands": list(role.brands)}


# ---------------------------------------------------------------------------
# Reading a request the way the handlers do
# ---------------------------------------------------------------------------

# The fields the handlers `unquote` before use (API Gateway hands path parameters
# over still percent-encoded: an email arrives as `a%40b.com`). Everything else is
# used as given, so it is checked as given: a check must see the value the handler
# acts on, not a cleaner one.
_UNQUOTED = {"path.userId", "path.actorId", "query.userId"}


def _body(event) -> dict:
    try:
        body = json.loads(event.get("body") or "{}")
    except (TypeError, ValueError):
        return {}
    return body if isinstance(body, dict) else {}


def _raw(event, source: str):
    kind, _, name = source.partition(".")
    if kind == "path":
        return (event.get("pathParameters") or {}).get(name)
    if kind == "query":
        return (event.get("queryStringParameters") or {}).get(name)
    if kind == "body":
        return _body(event).get(name)
    raise ValueError(f"unknown request field {source!r}")


@dataclass
class _Request:
    event: dict
    role: Role
    ctx: object
    write: bool

    def value(self, source: str) -> str | None:
        """The field as the handler reads it, stripped; None when absent or empty."""
        raw = _raw(self.event, source)
        if raw is None:
            return None
        value = str(raw)
        if source in _UNQUOTED:
            value = unquote(value)
        return value.strip() or None


# ---------------------------------------------------------------------------
# Target checks. Each returns None when the target is one of the caller's, else
# the reason it is not (which becomes the 403's `error`).
# ---------------------------------------------------------------------------

REQUIRED = object()   # the field must be present
OPTIONAL = object()   # absent: nothing to check (the handler reads another field)


def _user_reason(req: _Request, ident: str) -> str | None:
    """A user identifier (sub, username, email) names one user bound to a caller brand."""
    try:
        resolved = req.ctx.resolve(ident)
    except user_keys.UserKeyError:
        return f"{ident!r} does not name exactly one user of your brands"
    if user_keys.layer(resolved.key) != "user":
        return f"{ident!r} is not a user"
    if req.ctx.binding(resolved.key) not in req.role.brands:
        return f"{ident!r} is not a user of your brands"
    return None


def _scope_reason(req: _Request, ident: str, *, platform_read: bool) -> str | None:
    if ident == config_layers.PLATFORM_SCOPE:
        if req.write:
            return "the platform layer (__global__) is changed by platform administrators only"
        if not platform_read:
            return "this view of the platform layer (__global__) covers every brand"
        return None
    brand = config_layers.brand_of_scope(ident)
    if brand:
        return None if brand in req.role.brands else f"{ident} is not one of your brands"
    if ident.startswith("__"):
        return f"{ident!r} is not one of your brands' scopes"
    return _user_reason(req, ident)


@dataclass(frozen=True)
class Scope:
    """A configuration scope or a user: `__global__`, `__brand_<id>__`, or a user."""

    source: str
    default: object = REQUIRED    # a value the handler falls back to, REQUIRED or OPTIONAL
    platform_read: bool = True    # may a brand admin READ `__global__` through this route

    def check(self, req: _Request) -> str | None:
        ident = req.value(self.source)
        if ident is None:
            if self.default is OPTIONAL:
                return None
            if self.default is REQUIRED:
                return f"{self.source} must name one of your brands or their users"
            ident = str(self.default)
        return _scope_reason(req, ident, platform_read=self.platform_read)


@dataclass(frozen=True)
class PlatformSkill:
    """On `__global__`, a skill only, never a reserved `__x__` row.

    The generic skill routes read any sort key verbatim, and the `__global__`
    partition is not only the platform layer: it also holds every user's
    `__tenant_env_<sub>__` row, the dashboard cache (platform-wide numbers) and the
    A/B test rows. Within a brand's or a user's partition every row is theirs.
    """

    scope_source: str = "path.userId"
    name_source: str = "path.skillName"

    def check(self, req: _Request) -> str | None:
        if (req.value(self.scope_source) == config_layers.PLATFORM_SCOPE
                and (req.value(self.name_source) or "").startswith("__")):
            return "the platform layer's reserved rows are not skills"
        return None


@dataclass(frozen=True)
class User:
    """A user (never a scope) bound to one of the caller's brands."""

    source: str
    not_staff: bool = False   # also refuse an administrator account

    def check(self, req: _Request) -> str | None:
        ident = req.value(self.source)
        if ident is None:
            return f"{self.source} must name a user of your brands"
        if ident.startswith("__"):
            return f"{ident!r} is a configuration scope, not a user"
        reason = _user_reason(req, ident)
        if reason or not self.not_staff:
            return reason
        # Platform accounts can be bound to a brand too (setup-brands.py binds every
        # non-brand-admin account to AWS-A, the platform admin included), so the
        # binding alone does not make an account the brand admin's to remove.
        username = req.ctx.resolve(ident).username or ident
        if req.ctx.is_staff(username):
            return f"{ident!r} is an administrator account"
        return None


@dataclass(frozen=True)
class Brand:
    """A brand id field (`PUT /brands` id, a new user's brand)."""

    source: str
    optional: bool = False

    def check(self, req: _Request) -> str | None:
        brand = req.value(self.source)
        if brand is None:
            return None if self.optional else f"{self.source} must be one of your brands"
        return None if brand in req.role.brands else f"brand {brand!r} is not one of yours"


@dataclass(frozen=True)
class PlatformFields:
    """Body fields only a platform administrator may send on this route."""

    fields: tuple[str, ...]

    def check(self, req: _Request) -> str | None:
        given = sorted(set(self.fields) & set(_body(req.event)))
        if not given:
            return None
        verb = "is" if len(given) == 1 else "are"
        return f"{', '.join(given)} {verb} set by platform administrators only"


@dataclass(frozen=True)
class KbScope:
    """A knowledge-base wire scope: `brand:<own id>` or `user:<user of own brand>`.

    With `listing`, an absent scope or `all` passes: the listing is then filtered
    to the caller's scopes (`_kb_documents_of_brands`).
    """

    source: str
    listing: bool = False

    def check(self, req: _Request) -> str | None:
        token = req.value(self.source)
        if self.listing and token in (None, "all"):
            return None
        if token is None:
            return "a knowledge-base scope (brand:<id> or user:<sub>) is required"
        try:
            kind, value = kb_scopes.parse_token(token)
        except ValueError:
            return f"{token!r} is not a knowledge-base scope of your brands"
        if kind == kb_scopes.BRAND:
            return None if value in req.role.brands else f"{token} is not one of your brands"
        if kind == kb_scopes.USER:
            return _user_reason(req, value)
        return f"{token} documents are managed by platform administrators"


@dataclass(frozen=True)
class KbKey:
    """A knowledge-base document key in a brand or user scope of the caller's."""

    source: str

    def check(self, req: _Request) -> str | None:
        key = req.value(self.source)
        found = kb_scopes.of_key(key) if key else None
        if not found or ".." in key.split("/"):
            return "only documents in your brands' scopes can be changed"
        scope, _name = found
        if scope.kind == kb_scopes.BRAND and scope.brand in req.role.brands:
            return None
        if scope.kind == kb_scopes.USER and req.ctx.binding(scope.owner) in req.role.brands:
            return None
        return "only documents in your brands' scopes can be changed"


def _actor_parts(actor: str) -> tuple[str, str]:
    """`<brand>_<sub>` (memory_actor.memory_actor_id) -> (brand, sub), else ("", "").

    A brand id has no `_`, so the first one splits it. The rest must look like a sub:
    a legacy email actor (`user_example_com`) is nobody's to show a brand admin.
    """
    brand, sep, sub = (actor or "").partition("_")
    if sep and config_layers.valid_brand_id(brand) and kb_scopes.valid_owner(sub):
        return brand, sub
    return "", ""


@dataclass(frozen=True)
class Actor:
    """A Memory actor `<brand>_<sub>` of a caller brand, whose sub is bound to it."""

    source: str

    def check(self, req: _Request) -> str | None:
        brand, sub = _actor_parts(req.value(self.source) or "")
        if brand and brand in req.role.brands and req.ctx.binding(sub) == brand:
            return None
        return "only the memories of your brands' users can be read"


@dataclass(frozen=True)
class Session:
    """A runtime session whose owner (the sessions-table row) is a caller-brand user."""

    source: str = "path.sessionId"
    kind_source: str = "query.kind"

    def check(self, req: _Request) -> str | None:
        session_id = req.value(self.source)
        kind = (req.value(self.kind_source) or "text").lower()
        owner = req.ctx.session_owner(session_id, kind) if session_id else ""
        if owner and req.ctx.binding(owner) in req.role.brands:
            return None
        return "only the sessions of your brands' users can be stopped"


# Checked on every allowed route, beside the entry's own targets. See the module doc.
_ANY_USER_ID = (Scope("path.userId", default=OPTIONAL),
                Scope("query.userId", default=OPTIONAL),
                Scope("body.userId", default=OPTIONAL))


# ---------------------------------------------------------------------------
# Preparing a request, filtering a listing (brand admins only)
# ---------------------------------------------------------------------------

def _with_body(event, body: dict) -> dict:
    return {**event, "body": json.dumps(body)}


def _new_user_brand(event, role: Role) -> dict:
    """A user a brand admin creates is bound to their brand: the first, if unnamed."""
    body = _body(event)
    if not str(body.get("brand") or "").strip():
        return _with_body(event, {**body, "brand": role.brands[0]})
    return event


def _dashboard_brand(event, role: Role) -> dict:
    """The dashboard is always one of the caller's brands: the one asked for if it is
    theirs, else their first. Another brand, or none, gets their own."""
    qs = dict(event.get("queryStringParameters") or {})
    asked = str(qs.get("brand") or "").strip()
    qs["brand"] = asked if asked in role.brands else role.brands[0]
    return {**event, "queryStringParameters": qs}


def _support_brand(event, role: Role) -> dict:
    """The ticket list is always one of the caller's brands: the one asked for (the
    entry's Brand check has refused any other), else their first. Never every brand."""
    qs = dict(event.get("queryStringParameters") or {})
    asked = str(qs.get("brand") or "").strip()
    qs["brand"] = asked if asked in role.brands else role.brands[0]
    return {**event, "queryStringParameters": qs}


def _tickets_of_brands(body: dict, role: Role, _ctx) -> dict:
    # Each ticket carries the brand it was opened under (the sub-agent's verified claim).
    body["tickets"] = [t for t in body.get("tickets") or [] if t.get("brand") in role.brands]
    body["brands"] = [b for b in body.get("brands") or [] if b in role.brands]
    return body


def _own_brands(body: dict, role: Role, _ctx) -> dict:
    body["brands"] = [b for b in body.get("brands") or [] if b.get("id") in role.brands]
    if body.get("defaultBrand") not in role.brands:
        body["defaultBrand"] = role.brands[0]
    return body


def _users_of_brands(body: dict, role: Role, _ctx) -> dict:
    # Each user already carries their bound `brand`.
    body["users"] = [u for u in body.get("users") or [] if u.get("brand") in role.brands]
    return body


def _bound_to(ctx, role: Role, keys: Iterable[str]) -> set:
    """The keys (subs) bound to one of the caller's brands, in one batch read."""
    keys = [k for k in keys if isinstance(k, str) and k]
    bound = ctx.bindings(keys) if keys else {}
    return {k for k in keys if bound.get(k) in role.brands}


def _user_ids_of_brands(body: dict, role: Role, ctx) -> dict:
    mine = _bound_to(ctx, role, body.get("userIds") or [])
    body["userIds"] = [u for u in body.get("userIds") or [] if u in mine]
    return body


def _sessions_of_brands(body: dict, role: Role, ctx) -> dict:
    rows = body.get("sessions") or []
    mine = _bound_to(ctx, role, (r.get("userId") for r in rows))
    body["sessions"] = [r for r in rows if r.get("userId") in mine]
    return body


def _actors_of_brands(body: dict, role: Role, ctx) -> dict:
    actors = body.get("actors") or []
    parts = {a: _actor_parts(a) for a in actors if isinstance(a, str)}
    subs = [sub for brand, sub in parts.values() if brand in role.brands]
    bound = ctx.bindings(subs) if subs else {}
    body["actors"] = [a for a, (brand, sub) in parts.items()
                      if brand in role.brands and bound.get(sub) == brand]
    return body


def _tenant_envs_of_brands(body: dict, role: Role, ctx) -> dict:
    rows = body.get("overrides") or []
    mine = _bound_to(ctx, role, (r.get("userId") for r in rows))
    body["overrides"] = [r for r in rows if r.get("userId") in mine]
    body["brands"] = [b for b in body.get("brands") or [] if b.get("brand") in role.brands]
    return body


def _kb_mine(entries: list, role: Role, ctx) -> list:
    """Brand-scope entries of the caller's brands, user-scope entries of their users.
    Platform and legacy entries are dropped."""
    owners = _bound_to(ctx, role, (e.get("owner") for e in entries
                                   if e.get("scope") == kb_scopes.USER))
    return [e for e in entries
            if (e.get("scope") == kb_scopes.BRAND and e.get("brand") in role.brands)
            or (e.get("scope") == kb_scopes.USER and e.get("owner") in owners)]


def _kb_status_of_brands(body: dict, role: Role, ctx) -> dict:
    body["scopes"] = _kb_mine(body.get("scopes") or [], role, ctx)
    return body


def _kb_documents_of_brands(body: dict, role: Role, ctx) -> dict:
    body["documents"] = _kb_mine(body.get("documents") or [], role, ctx)
    return body


def _dashboard_view(body: dict, role: Role, _ctx) -> dict:
    return dashboard.for_brand_admin(body, role.brands)


# ---------------------------------------------------------------------------
# The declaration
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Rule:
    handler: str                      # what `_dispatch` calls for this route
    decision: str                     # SELF | PLATFORM_ONLY | READ | WRITE
    targets: tuple = ()
    prepare: Callable | None = None   # (event, role) -> event
    listing: Callable | None = None   # (200 body, role, ctx) -> body


def self_route(handler: str) -> Rule:
    return Rule(handler, SELF)


def platform(handler: str) -> Rule:
    return Rule(handler, PLATFORM_ONLY)


def read(handler: str, *targets, prepare=None, listing=None) -> Rule:
    return Rule(handler, READ, tuple(targets), prepare, listing)


def write(handler: str, *targets, prepare=None, listing=None) -> Rule:
    return Rule(handler, WRITE, tuple(targets), prepare, listing)


_PATH_SCOPE = Scope("path.userId")

# "METHOD /resource [field=value ...]". A field is `query.x`, `body.x` or `path.x`;
# `*` means present and non-empty, a trailing `*` a prefix. The most specific match
# wins (the most fields), which is how `_dispatch` reads them too: the branch on an
# action before the fall-through.
BRAND_ADMIN_ROUTES: dict[str, Rule] = {
    # -- Self routes: before the admin gate, for the caller's own data ----------
    "GET /sessions query.action=browser-active": self_route("handle_browser_sessions_active"),
    "GET /sessions query.action=code-active": self_route("handle_code_sessions_active"),
    "GET /sessions query.action=history": self_route("handle_chat_history"),
    "GET /sessions query.action=tenant-env": self_route("tenant_env.get_own_tenant_env"),
    "GET /sessions query.action=support-handoffs": self_route("handle_support_handoffs"),
    "POST /sessions query.action=feedback": self_route("handle_submit_feedback"),
    "POST /sessions query.action=support-handoff-start": self_route(
        "handle_support_handoff_start"),
    "GET /sessions query.action=my-files": self_route("handle_my_files"),
    "GET /sessions query.action=my-file-url": self_route("handle_my_files"),
    "POST /sessions query.action=my-file-upload": self_route("handle_my_files"),

    # -- Support tickets: one of the caller's brands. Another brand named is a 403;
    #    none named is their first, like the dashboard.
    "GET /support/tickets": read("list_support_tickets", Brand("query.brand", optional=True),
                                 prepare=_support_brand, listing=_tickets_of_brands),

    # -- Overview dashboard: one of the caller's brands, all-brands panels omitted
    "GET /dashboard": read("dashboard.get_dashboard",
                           prepare=_dashboard_brand, listing=_dashboard_view),

    # -- Brands: the caller's own; devices only (quota and budget are platform's)
    "GET /brands": read("list_brands", listing=_own_brands),
    "PUT /brands": write("update_brand", Brand("body.id"),
                         PlatformFields(("quota", brand_quotas.BUDGET_FIELD))),

    # -- Users of the caller's brands
    "GET /users": read("list_cognito_users", listing=_users_of_brands),
    "POST /users body.action=create": write("create_cognito_user",
                                            Brand("body.brand", optional=True),
                                            prepare=_new_user_brand),
    "POST /users body.action=delete": write("delete_cognito_user",
                                            User("body.username", not_staff=True)),
    "POST /users body.action=add-to-admin": platform("add_user_to_admin_group"),
    "POST /users body.action=remove-from-admin": platform("remove_user_from_admin_group"),
    "POST /users body.action=set-brand-admin": platform("set_brand_admin"),
    "GET /skills/users": read("list_users", listing=_user_ids_of_brands),
    # The tool catalog (names, descriptions, gateways): no tenant's data in it, and
    # the Tool Policy page cannot render without it.
    "GET /tools": read("list_gateway_tools"),

    # -- Per-scope grants: tool grants, sub-agent grants, skill policy ----------
    "GET /users/{userId}/permissions": read("get_user_permissions", _PATH_SCOPE),
    "GET /users/{userId}/permissions query.action=a2a": read("get_user_a2a_permissions",
                                                             _PATH_SCOPE),
    # On `__global__` the reconcile walks every user of every brand.
    "GET /users/{userId}/permissions query.action=a2a-reconcile": read(
        "reconcile_a2a_grants", Scope("path.userId", platform_read=False)),
    "GET /users/{userId}/permissions query.action=skills": read("get_user_skill_policy",
                                                                _PATH_SCOPE),
    "PUT /users/{userId}/permissions": write("update_user_permissions", _PATH_SCOPE),
    "PUT /users/{userId}/permissions query.action=a2a": write("update_user_a2a_permissions",
                                                              _PATH_SCOPE),
    "PUT /users/{userId}/permissions query.action=a2a-reconcile": write("repair_a2a_grants",
                                                                        _PATH_SCOPE),
    "PUT /users/{userId}/permissions query.action=skills": write("update_user_skill_policy",
                                                                 _PATH_SCOPE),

    # -- Skills, prompts and entry environment, per scope -----------------------
    # list_skills, and its `promptBundle=1` variant: both read `userId`, default
    # `__global__`.
    "GET /skills": read("list_skills", Scope("query.userId", default="__global__")),
    "GET /skills query.tenantEnv=1": read("tenant_env.list_tenant_envs",
                                          listing=_tenant_envs_of_brands),
    "GET /skills query.tenantEnv=1 query.userId=*": read("tenant_env.get_tenant_env",
                                                         Scope("query.userId")),
    "POST /skills": write("create_skill", Scope("body.userId", default="__global__")),
    "POST /skills body.skillName=__prompt_*": write("save_prompt_record", Scope("body.userId")),
    "GET /skills/{userId}/{skillName}": read("get_skill", _PATH_SCOPE, PlatformSkill()),
    "GET /skills/{userId}/{skillName} path.skillName=__tenant_env__": read(
        "tenant_env.get_tenant_env", _PATH_SCOPE),
    "GET /skills/{userId}/{skillName} path.skillName=__prompt_*": read("get_prompt_record",
                                                                       _PATH_SCOPE),
    "PUT /skills/{userId}/{skillName}": write("update_skill", _PATH_SCOPE),
    "PUT /skills/{userId}/{skillName} path.skillName=__tenant_env__": write(
        "tenant_env.put_tenant_env", _PATH_SCOPE),
    # save_prompt_record writes under the body's userId when there is one, else the
    # path's: both are checked.
    "PUT /skills/{userId}/{skillName} path.skillName=__prompt_*": write(
        "save_prompt_record", _PATH_SCOPE, Scope("body.userId", default=OPTIONAL)),
    "DELETE /skills/{userId}/{skillName}": write("delete_skill", _PATH_SCOPE),
    "DELETE /skills/{userId}/{skillName} path.skillName=__tenant_env__": write(
        "tenant_env.delete_tenant_env", _PATH_SCOPE),
    "DELETE /skills/{userId}/{skillName} path.skillName=__prompt_*": write(
        "delete_prompt_record", _PATH_SCOPE),
    "GET /skills/{userId}/{skillName}/files": read("list_skill_files", _PATH_SCOPE,
                                                   PlatformSkill()),
    "DELETE /skills/{userId}/{skillName}/files": write("delete_skill_file", _PATH_SCOPE),
    "POST /skills/{userId}/{skillName}/files/upload-url": write("get_upload_url", _PATH_SCOPE),
    "POST /skills/{userId}/{skillName}/files/download-url": read("get_download_url",
                                                                 _PATH_SCOPE, PlatformSkill()),

    # -- Model settings ---------------------------------------------------------
    "GET /settings/{userId}": read("get_settings", _PATH_SCOPE),
    # The model catalog ignores {userId} (the console sends `__global__`).
    "GET /settings/{userId} query.action=catalog": read("get_model_catalog"),
    "PUT /settings/{userId}": write("update_settings", _PATH_SCOPE),

    # -- Memories and runtime sessions of the caller's brands' users ------------
    "GET /memories": read("list_memory_actors", listing=_actors_of_brands),
    "GET /memories/{actorId}": read("get_memory_records", Actor("path.actorId")),
    "GET /sessions": read("list_sessions", listing=_sessions_of_brands),
    "POST /sessions/{sessionId}/stop": write("stop_session", Session()),

    # -- Knowledge base: brand:<own> and user:<own brand's user> scopes ---------
    # Status and sync are knowledge-base wide (one data source for every scope).
    "GET /knowledge-bases": read("get_kb_status", listing=_kb_status_of_brands),
    "GET /knowledge-bases query.action=documents": read(
        "list_kb_documents", KbScope("query.scope", listing=True),
        listing=_kb_documents_of_brands),
    "GET /knowledge-bases query.action=sync-status": read("get_kb_sync_status"),
    "POST /knowledge-bases body.action=upload-url": write("get_kb_upload_url",
                                                          KbScope("body.scope")),
    "POST /knowledge-bases body.action=delete": write("delete_kb_document", KbKey("body.key")),
    "POST /knowledge-bases body.action=sync": write("start_kb_sync"),

    # -- Registry, integrations, scenarios, A2A operations: platform only -------
    "GET /registry/records": platform("list_registry_records"),
    "GET /registry/records query.action=a2a-list": platform("list_a2a_agents"),
    "GET /registry/records query.action=a2a-conformance": platform("check_a2a_conformance"),
    "GET /registry/records query.action=a2a-manifest": platform("get_a2a_manifest"),
    "GET /registry/records query.action=a2a-gateway-reconcile": platform(
        "reconcile_a2a_gateway_targets"),
    "GET /registry/records query.action=a2a-grants": platform("list_a2a_grants_for_record"),
    "GET /registry/records query.action=skill-list": platform("list_registry_skills"),
    "GET /registry/records query.action=skill-scan": platform("list_skill_scans"),
    "GET /registry/records query.action=events": platform("list_registry_events"),
    "GET /registry/records query.action=fleet": platform("list_agent_fleet"),
    "GET /registry/records query.action=scenarios": platform("list_scenarios"),
    "GET /registry/records query.action=sync-schedules": platform("sync_scenario_schedules"),
    "GET /registry/records query.action=export-scenes": platform("export_scenarios"),
    "POST /registry/records": platform("review_registry_record"),
    "POST /registry/records query.action=sync-schedules": platform("sync_scenario_schedules"),
    "POST /registry/records query.action=import-scenes": platform("import_scenarios"),
    "POST /registry/records query.action=a2a-sweep": platform("sweep_a2a_revocations"),
    "POST /registry/records query.action=a2a-gateway-reconcile": platform(
        "reconcile_a2a_gateway_targets"),
    "POST /registry/records query.action=skill-scan": platform("scan_skill_record"),
    "POST /registry/import": platform("import_registry_records"),

    # -- Optimization and A/B tests: platform only ------------------------------
    "GET /optimization/ab-toggle": platform("optimization.get_ab_toggle"),
    "PUT /optimization/ab-toggle": platform("optimization.put_ab_toggle"),
    "GET /optimization/recommendations": platform("optimization.list_recommendations"),
    "POST /optimization/recommendations": platform("optimization.start_recommendation"),
    "GET /optimization/recommendations/{recId}": platform("optimization.get_recommendation"),
    "DELETE /optimization/recommendations/{recId}": platform(
        "optimization.delete_recommendation"),
    "POST /optimization/recommendations/{recId}/apply": platform(
        "optimization.apply_recommendation"),
    "GET /optimization/bundles": platform("optimization.list_bundles"),
    "POST /optimization/bundles": platform("optimization.create_bundle"),
    "GET /optimization/bundles/{bundleArn}": platform("optimization.get_bundle_versions"),
    "DELETE /optimization/bundles/{bundleArn}": platform("optimization.delete_bundle"),
    "GET /optimization/ab-tests": platform("optimization.list_ab_tests"),
    "POST /optimization/ab-tests": platform("optimization.start_ab_test"),
    "GET /optimization/ab-tests/{testId}": platform("optimization.get_ab_test"),
    "POST /optimization/ab-tests/{testId}/stop": platform("optimization.stop_ab_test"),
}


# ---------------------------------------------------------------------------
# Matching a request to its entry
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Route:
    method: str
    resource: str
    when: tuple[tuple[str, str], ...] = ()   # ((field, expected), ...)

    @classmethod
    def parse(cls, spec: str) -> "Route":
        method, resource, *fields = spec.split()
        when = []
        for f in fields:
            name, sep, want = f.partition("=")
            if not sep or name.partition(".")[0] not in ("query", "body", "path"):
                raise ValueError(f"bad route field {f!r} in {spec!r}")
            when.append((name, want))
        return cls(method, resource, tuple(when))

    def matches(self, event) -> bool:
        if event.get("httpMethod") != self.method or event.get("resource") != self.resource:
            return False
        for name, want in self.when:
            got = _raw(event, name)
            if want == "*":
                ok = bool(got)
            elif want.endswith("*"):
                ok = str(got if got is not None else "").startswith(want[:-1])
            else:
                ok = got == want
            if not ok:
                return False
        return True


ROUTES: list[tuple[str, Route, Rule]] = [
    (spec, Route.parse(spec), rule) for spec, rule in BRAND_ADMIN_ROUTES.items()]


def classify(event) -> tuple[str, Rule] | tuple[None, None]:
    """The entry for this request: the most specific match. None for no match, and
    for two equally specific matches (which the table must never produce)."""
    best, best_n, tied = None, -1, False
    for spec, route, rule in ROUTES:
        if not route.matches(event):
            continue
        n = len(route.when)
        if n > best_n:
            best, best_n, tied = (spec, rule), n, False
        elif n == best_n:
            tied = True
    if best is None or tied:
        return None, None
    return best


# ---------------------------------------------------------------------------
# Serving a brand admin
# ---------------------------------------------------------------------------

def authorize(event, role: Role, ctx) -> tuple[str | None, Rule | None, str | None]:
    """(route, rule, None) when a brand admin may make this request, else
    (route, rule, reason)."""
    spec, rule = classify(event)
    label = spec or f"{event.get('httpMethod', '')} {event.get('resource', '')}"
    if rule is None:
        return spec, None, f"{label} is not a brand administrator route"
    if rule.decision != READ and rule.decision != WRITE:
        return spec, rule, f"{label} is for platform administrators"
    req = _Request(event, role, ctx, write=rule.decision == WRITE)
    for target in rule.targets + _ANY_USER_ID:
        reason = target.check(req)
        if reason:
            return spec, rule, reason
    return spec, rule, None


def serve(event, role: Role, ctx, dispatch: Callable[[dict], dict],
          respond: Callable[[int, dict], dict]) -> dict:
    """A brand admin's request: authorize, prepare, dispatch, filter the listing."""
    _spec, rule, reason = authorize(event, role, ctx)
    if reason:
        return respond(403, forbidden_body(role, reason))
    if rule.prepare:
        event = rule.prepare(event, role)
    resp = dispatch(event)
    if rule.listing and resp.get("statusCode") == 200:
        body = json.loads(resp.get("body") or "{}")
        resp = {**resp, "body": json.dumps(rule.listing(body, role, ctx))}
    return resp
