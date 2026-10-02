"""The three configuration layers: platform, then brand, then user.

Every layered object in `smarthome-skills` (prompts, skills, `__skill_policy__`,
`__settings__`, `__a2a_permissions__`, `__tenant_env__`) is stored under one
of three userIds:

    platform   `__global__`
    brand      `__brand_<id>__`    (one per brand in the registry, brands.py)
    user       `<sub>`              (the caller's Cognito sub, never the email)

The brand comes from the verified token's `brand` claim (pre-token writes it from
the user's server-side binding), never from the request. A caller with no brand
reads the platform and user layers only, which is the least privilege the spec
asks for: no brand's persona, grants or skills.

How each object merges the layers is the reader's business (a prompt appends, a
model choice takes the most specific), so this module only names them, in order.

Canonical copy; agent/, cdk/lambda/admin-api/ and cdk/lambda/pre-token/ hold
byte-identical copies (shared/tests/test_config_layers_parity.py).
"""

from __future__ import annotations

import re

PLATFORM_SCOPE = "__global__"
_BRAND_PREFIX = "__brand_"
_BRAND_SUFFIX = "__"

# The same shape the brand registry's ids have: short, lower-case, hyphenated.
_BRAND_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")

# Keys that are never a user: storage scopes, and `default`, the AgentCore
# warm-up caller.
_NOT_A_USER = ("", "default", PLATFORM_SCOPE)


def valid_brand_id(brand: str) -> bool:
    return bool(_BRAND_ID.match(brand or ""))


def brand_scope(brand: str) -> str:
    """The userId of `brand`'s layer, or "" for no (or a malformed) brand."""
    brand = (brand or "").strip()
    return f"{_BRAND_PREFIX}{brand}{_BRAND_SUFFIX}" if valid_brand_id(brand) else ""


def brand_of_scope(key: str) -> str:
    """The brand id a `__brand_<id>__` key names, or "" when it is not one."""
    key = key or ""
    if key.startswith(_BRAND_PREFIX) and key.endswith(_BRAND_SUFFIX):
        brand = key[len(_BRAND_PREFIX):-len(_BRAND_SUFFIX)]
        return brand if valid_brand_id(brand) else ""
    return ""


def is_brand_scope(key: str) -> bool:
    return bool(brand_of_scope(key))


def is_user_key(key: str) -> bool:
    """True for a real user's key: not a scope, not the warm-up caller."""
    key = key or ""
    return key not in _NOT_A_USER and not is_brand_scope(key) and not (
        key.startswith("__") and key.endswith("__"))


def scopes(brand: str, user_key: str) -> list[str]:
    """The userIds to read, least specific first: platform, brand, user.

    A layer that does not apply (no brand claim, no real user) is left out, so a
    reader can merge whatever comes back in order without special cases.
    """
    out = [PLATFORM_SCOPE]
    b = brand_scope(brand)
    if b:
        out.append(b)
    if is_user_key(user_key):
        out.append(user_key)
    return out
