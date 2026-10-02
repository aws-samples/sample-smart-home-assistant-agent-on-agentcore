"""Knowledge-base document scopes: where a document is stored, what its metadata
says, and which callers may retrieve it.

One Bedrock knowledge base and one S3 data source over the whole documents bucket
serve every brand. Isolation is by METADATA, not by index: every document has a
sidecar `<key>.metadata.json` that the ingestion job reads, and every retrieval
carries a filter the kb-query Lambda builds for the verified caller. So the sidecar
the admin API writes and the filter the Lambda applies must agree on every key and
value. A drift between them either hides a brand's documents from its own users or
shows them to another brand, and neither raises an error anywhere. That is why the
admin API, the kb-query Lambda and the migration script all read this one module.

    scope      sidecar metadataAttributes             stored at
    platform   {"scope": "platform"}                  platform/<file>
    brand      {"scope": "brand", "brand": "<id>"}    brands/<id>/<file>
    user       {"scope": "user", "owner": "<sub>"}    users/<sub>/<file>

Retrieval (`retrieval_filter`): platform, OR (brand AND the caller's brand), OR
(user AND owned by the caller's sub). The brand is the caller's BINDING, read server
side, never a tool argument. A caller with no brand gets the platform documents plus
their own; a caller with no sub gets the platform documents only.

The owner is the SUB, not the email: two brands can each have a user with the same
email, and an email-scoped document would be retrievable by both of them.

The key layout is for people and for the console's grouping. Access is decided by
the metadata alone (the data source has no inclusion prefixes), which is why a
document moved between prefixes needs its sidecar rewritten too.

On the wire (admin API and console) a scope is one string: `platform`,
`brand:<id>` or `user:<sub>`.

Canonical copy. cdk/lambda/admin-api/ and cdk/lambda/kb-query/ hold byte-identical
copies below the body anchor, held identical by shared/tests/test_kb_scopes_parity.py.

Body anchor: every line from here on must match the canonical file.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

PLATFORM = "platform"
BRAND = "brand"
USER = "user"
KINDS = (PLATFORM, BRAND, USER)

METADATA_SUFFIX = ".metadata.json"

PLATFORM_PREFIX = "platform/"
BRANDS_PREFIX = "brands/"
USERS_PREFIX = "users/"

# The brand registry's id shape (config_layers._BRAND_ID; a test holds them equal).
_BRAND_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
# A Cognito sub is a UUID. Narrow on purpose: the owner is an S3 path segment and a
# filter value, and anything else in its place (an email, a `<brand>_<sub>` Memory
# actor) is a caller who should see no user documents at all rather than a guess.
_OWNER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,63}$")
_MAX_FILENAME = 255


def valid_brand(brand) -> bool:
    return isinstance(brand, str) and bool(_BRAND_ID.match(brand))


def valid_owner(owner) -> bool:
    return isinstance(owner, str) and bool(_OWNER.match(owner))


@dataclass(frozen=True)
class Scope:
    """One of the three scopes. Construction validates, so a Scope is always one the
    filter can match: a brand scope with a malformed id would be a document no
    caller ever retrieves."""

    kind: str
    brand: str = ""
    owner: str = ""

    def __post_init__(self):
        if self.kind == PLATFORM:
            ok = not self.brand and not self.owner
        elif self.kind == BRAND:
            ok = valid_brand(self.brand) and not self.owner
        elif self.kind == USER:
            ok = valid_owner(self.owner) and not self.brand
        else:
            ok = False
        if not ok:
            raise ValueError(f"not a knowledge-base scope: {self!r}")

    @property
    def prefix(self) -> str:
        if self.kind == BRAND:
            return f"{BRANDS_PREFIX}{self.brand}/"
        if self.kind == USER:
            return f"{USERS_PREFIX}{self.owner}/"
        return PLATFORM_PREFIX

    def key(self, name: str) -> str:
        """Where a document called `name` in this scope is stored."""
        return self.prefix + name

    def attributes(self) -> dict:
        """The sidecar's `metadataAttributes`, and the scope as the API describes it."""
        attrs = {"scope": self.kind}
        if self.kind == BRAND:
            attrs["brand"] = self.brand
        elif self.kind == USER:
            attrs["owner"] = self.owner
        return attrs

    def sidecar(self) -> dict:
        return {"metadataAttributes": self.attributes()}

    def token(self) -> str:
        """The wire form: `platform`, `brand:<id>` or `user:<sub>`."""
        if self.kind == BRAND:
            return f"{BRAND}:{self.brand}"
        if self.kind == USER:
            return f"{USER}:{self.owner}"
        return PLATFORM


def parse_token(token) -> tuple[str, str]:
    """`platform` | `brand:<id>` | `user:<ident>` -> (kind, value). Raises ValueError.

    The user value is returned as given, not checked as a sub: the admin API also
    accepts an email there and resolves it to the one sub it names first.
    """
    if not isinstance(token, str):
        raise ValueError("a scope is a string: platform, brand:<id> or user:<sub>")
    token = token.strip()
    if token == PLATFORM:
        return PLATFORM, ""
    kind, sep, value = token.partition(":")
    value = value.strip()
    if sep and kind == BRAND and valid_brand(value):
        return BRAND, value
    if sep and kind == USER and value:
        return USER, value
    raise ValueError(f"unknown scope {token!r}: expected platform, brand:<id> or user:<sub>")


def of_key(key) -> tuple[Scope, str] | None:
    """(scope, document name) for a document key in the layout, else None.

    None for a sidecar, a folder marker, and anything outside the three prefixes:
    those are not documents of a scope, and the migration script reports them.
    """
    if not isinstance(key, str) or key.endswith("/") or key.endswith(METADATA_SUFFIX):
        return None
    if key.startswith(PLATFORM_PREFIX):
        name = key[len(PLATFORM_PREFIX):]
        return (Scope(PLATFORM), name) if name else None
    for prefix, kind in ((BRANDS_PREFIX, BRAND), (USERS_PREFIX, USER)):
        if not key.startswith(prefix):
            continue
        segment, _, name = key[len(prefix):].partition("/")
        if not name:
            return None
        try:
            scope = Scope(BRAND, brand=segment) if kind == BRAND else Scope(USER, owner=segment)
        except ValueError:
            return None
        return scope, name
    return None


def sidecar_key(key: str) -> str:
    return key + METADATA_SUFFIX


def valid_filename(name) -> bool:
    """One path segment the console may upload under a scope prefix."""
    return (isinstance(name, str) and 0 < len(name) <= _MAX_FILENAME
            and name == name.strip() and name not in (".", "..")
            and "/" not in name and "\\" not in name
            and not name.endswith(METADATA_SUFFIX)
            and all(ch.isprintable() for ch in name))


def _equals(key: str, value: str) -> dict:
    return {"equals": {"key": key, "value": value}}


def retrieval_filter(sub, brand) -> dict:
    """The Bedrock `RetrievalFilter` for a caller: platform OR own brand OR own docs.

    One level of nesting (andAll groups inside one orAll), which is what Bedrock
    allows. A malformed `brand` is no brand and a malformed `sub` is no sub, so a bad
    value can only narrow what is returned, never widen it.
    """
    platform = _equals("scope", PLATFORM)
    if not valid_owner(sub):
        return platform
    clauses = [platform]
    if valid_brand(brand):
        clauses.append({"andAll": [_equals("scope", BRAND), _equals("brand", brand)]})
    clauses.append({"andAll": [_equals("scope", USER), _equals("owner", sub)]})
    return {"orAll": clauses}
