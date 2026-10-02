"""Any user identifier the console sends -> the key per-user rows are stored under.

Every per-user row in `smarthome-skills` — skills, `__skill_policy__`,
`__settings__`, `__prompt_<type>__`, `__a2a_permissions__`, `__permissions__`,
`__tenant_env_<key>__`, per-user optimization rows — is keyed by the user's Cognito
SUB. Not the email: several brands share one user pool, and a brand that federates
its own IdP can produce a user with the SAME email as another brand's user. Keyed by
email, those two people would share skills, settings, prompts and sub-agent grants.
`sub` is immutable and unique in the pool; email is display only.

The console still sends whatever it has — a sub, a Cognito username, or an email —
so `resolve` turns each into the sub:

  - `__global__` (the platform layer) passes through.
  - `__brand_<id>__` (a brand layer, config_layers.py) passes through only when
    `<id>` has config_layers' shape AND names a brand in the registry (brands.py).
    A malformed or unknown brand is REFUSED (400). Before, any
    `__brand_<letters_and_underscores>__` passed, which is a shape config_layers
    does not read: an admin could save a brand's prompt under a key no agent ever
    looks at, and be told it worked.
  - any other reserved `__x__` key (`__system__`, `__skill_scan__`, ...) is REFUSED
    (400). Those partitions hold the platform's own bookkeeping; falling through to
    the username lookup below turned them into "a deleted user", so an admin page
    could read and write them as a person's rows.
  - an email resolves through `ListUsers` `email = "..."`. Exactly one user: that
    user's sub. Several (possible across brands): REFUSED with `AmbiguousEmail`,
    never a guess — picking one would hand that user's rows to whoever asked.
    None: `UnknownUser`, rather than writing a row under the email that nothing
    reads any more.
  - anything else is a sub or a username (both looked up with `ListUsers`, the
    one Cognito read the admin Lambda's role has). Either maps to that user's sub. One Cognito does not know is returned as-is: it is how an
    admin addresses the rows of a user who has since been deleted, whose sub the
    Skills page still lists from the table.
  - a directory (or brand registry) failure is `DirectoryUnavailable`, not a
    fallback. Falling back to the literal value is how an email-keyed row would be
    written again.

Each error carries the HTTP status the admin API answers with.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

import brands
import config_layers

logger = logging.getLogger(__name__)

GLOBAL_SCOPE = config_layers.PLATFORM_SCOPE
_BRAND_PREFIX = "__brand_"


class UserKeyError(ValueError):
    """The identifier cannot be turned into a row key. `status` is the HTTP code."""

    status = 400


class UnknownUser(UserKeyError):
    status = 404


class UnknownBrand(UserKeyError):
    """A brand scope that is malformed or names no brand in the registry."""

    status = 400


class NotAUser(UserKeyError):
    """A reserved `__x__` key that is neither the platform nor a brand scope."""

    status = 400


class AmbiguousEmail(UserKeyError):
    status = 409


class DirectoryUnavailable(UserKeyError):
    status = 503


@dataclass(frozen=True)
class ResolvedUser:
    """`key` is the DynamoDB `userId` (a sub, or a scope). `username` is what
    Cognito's admin APIs take — for a federated user it is NOT the sub."""

    key: str
    username: str = ""
    email: str = ""


def is_scope(value: str) -> bool:
    """`__global__` or a well-formed `__brand_<id>__` — a storage scope, not a person.

    The brand shape is config_layers', so this module and every reader agree on what
    a brand key is. Whether that brand EXISTS needs the registry, which is
    `resolve`'s job.
    """
    return value == GLOBAL_SCOPE or config_layers.is_brand_scope(value or "")


def layer(key: str) -> str:
    """Which configuration layer a resolved row key is: platform, brand or user."""
    if key == GLOBAL_SCOPE:
        return "platform"
    if config_layers.is_brand_scope(key or ""):
        return "brand"
    return "user"


def _is_reserved(value: str) -> bool:
    """`__x__`, or anything that starts like a brand scope."""
    return value.startswith(_BRAND_PREFIX) or (
        value.startswith("__") and value.endswith("__"))


def known_brand(table, brand: str) -> bool:
    """Whether `brand` is an active brand in the registry.

    Re-reads the registry once on a miss: it is cached for a minute per container,
    and a brand added a moment ago must not be refused as unknown until the cache
    happens to expire. Raises `DirectoryUnavailable` when the registry cannot be
    read, because "no such brand" and "could not look" are not the same answer.
    """
    if table is None:
        raise DirectoryUnavailable("the brand registry cannot be read here, so a "
                                   "brand cannot be checked")
    try:
        if brand in brands.registry(table):
            return True
        return brand in brands.registry(table, refresh=True)
    except Exception as exc:  # noqa: BLE001
        raise DirectoryUnavailable(
            f"could not read the brand registry ({_error_code(exc)})") from exc


def _reserved_scope(table, ident: str) -> ResolvedUser:
    """A reserved-shape identifier -> a brand scope that exists, or a refusal."""
    brand = config_layers.brand_of_scope(ident)
    if not brand:
        if ident.startswith(_BRAND_PREFIX):
            raise UnknownBrand(
                f"{ident!r} is not a brand scope: a brand id is 1-32 lower-case "
                f"letters, digits and hyphens, e.g. __brand_aws-b__")
        raise NotAUser(
            f"{ident!r} is a reserved key, not a user; the configuration scopes are "
            f"{GLOBAL_SCOPE} and __brand_<id>__")
    if not known_brand(table, brand):
        raise UnknownBrand(f"no active brand {brand!r} in the brand registry")
    return ResolvedUser(key=ident)


def _attr(user: dict, name: str) -> str:
    for attr in user.get("Attributes") or user.get("UserAttributes") or []:
        if attr.get("Name") == name:
            return attr.get("Value") or ""
    return ""


def _error_code(exc: Exception) -> str:
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        return str((response.get("Error") or {}).get("Code") or "")
    return type(exc).__name__


def _list_users(cognito, pool_id: str, filter_expr: str) -> list[dict]:
    """Every user matching a `ListUsers` filter, paginated."""
    users: list[dict] = []
    kwargs = {"UserPoolId": pool_id, "Filter": filter_expr, "Limit": 60}
    while True:
        resp = cognito.list_users(**kwargs)
        users.extend(u for u in (resp.get("Users") or []) if isinstance(u, dict))
        token = resp.get("PaginationToken")
        if not isinstance(token, str) or not token:
            return users
        kwargs["PaginationToken"] = token


def resolve(cognito, pool_id: str, identifier: str, *, table=None) -> ResolvedUser:
    """The row key (and Cognito username) for a sub, username, email or scope.

    `table` is the skills table, where the brand registry lives; without it a brand
    scope is refused as uncheckable rather than waved through.
    """
    ident = (identifier or "").strip()
    if not ident:
        raise UserKeyError("a user identifier is required")
    if ident == GLOBAL_SCOPE:
        return ResolvedUser(key=ident)
    if _is_reserved(ident):
        return _reserved_scope(table, ident)
    if '"' in ident or "\\" in ident:
        # Cannot be quoted into a ListUsers filter, and no real sub, username or
        # email this pool issues contains either.
        raise UserKeyError(f"invalid user identifier {ident!r}")
    if "@" in ident:
        return _by_email(cognito, pool_id, ident)
    return _by_sub_or_username(cognito, pool_id, ident)


def _by_email(cognito, pool_id: str, email: str) -> ResolvedUser:
    if not pool_id:
        raise DirectoryUnavailable(
            "COGNITO_USER_POOL_ID is not configured, so an email cannot be resolved "
            "to the sub per-user rows are keyed by")
    try:
        users = _list_users(cognito, pool_id, f'email = "{email}"')
    except Exception as exc:  # noqa: BLE001
        raise DirectoryUnavailable(
            f"could not look up {email} in Cognito ({_error_code(exc)})") from exc
    by_sub: dict[str, dict] = {}
    for user in users:
        sub = _attr(user, "sub")
        if sub:
            by_sub[sub] = user
    if not by_sub:
        raise UnknownUser(f"no user has the email {email}")
    if len(by_sub) > 1:
        raise AmbiguousEmail(
            f"{len(by_sub)} users share the email {email} (users of different "
            f"brands can); pass the user's sub instead of the email. Candidates: "
            f"{', '.join(sorted(by_sub))}")
    sub, user = next(iter(by_sub.items()))
    return ResolvedUser(key=sub, username=user.get("Username") or sub, email=email)


def _by_sub_or_username(cognito, pool_id: str, ident: str) -> ResolvedUser:
    if not pool_id:
        # Nothing to check against; a non-email identifier is taken to be a sub,
        # which is what the console sends.
        return ResolvedUser(key=ident, username=ident)
    # Both through ListUsers, which is the one Cognito read the admin Lambda's role
    # holds (no AdminGetUser): first as a sub, then as a username — a federated
    # user's is `<provider>_<id>`, which is not their sub.
    for field in ("sub", "username"):
        try:
            users = _list_users(cognito, pool_id, f'{field} = "{ident}"')
        except Exception as exc:  # noqa: BLE001
            raise DirectoryUnavailable(
                f"could not look up {ident} in Cognito ({_error_code(exc)})") from exc
        for user in users:
            sub = _attr(user, "sub")
            if sub and (field == "username" or sub == ident):
                return ResolvedUser(key=sub, username=user.get("Username") or ident,
                                    email=_attr(user, "email"))
    # A user Cognito no longer has. The literal is still the right key: it is the
    # sub their rows were written under, which the Skills page lists from the table.
    return ResolvedUser(key=ident, username=ident)


def email_for_sub(cognito, pool_id: str, sub: str) -> str:
    """A sub's email (else username) for DISPLAY, or "" if it cannot be had.

    Never a row key — an email is not unique across brands.
    """
    if not pool_id or not sub:
        return ""
    try:
        resp = cognito.list_users(UserPoolId=pool_id, Filter=f'sub = "{sub}"', Limit=1)
    except Exception as exc:  # noqa: BLE001
        logger.warning("could not resolve sub %s... for display: %s",
                       sub[:8], _error_code(exc))
        return ""
    for user in resp.get("Users") or []:
        if not isinstance(user, dict):
            continue
        return _attr(user, "email") or user.get("Username") or ""
    return ""
