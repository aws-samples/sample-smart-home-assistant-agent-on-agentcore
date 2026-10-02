"""The knowledge-base scope rules: layout, sidecar, wire form and retrieval filter.

The sidecar the admin API writes and the filter kb-query applies come from these
functions, so the tests pin both halves against each other: whatever a scope writes,
exactly the callers it is meant for match it.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
import config_layers  # noqa: E402
import kb_scopes as ks  # noqa: E402

SUB = "1b2c3d4e-0000-4000-8000-00000000a11c"
OTHER = "9f8e7d6c-0000-4000-8000-0000000000b0"


def _matches(flt, attrs):
    """Evaluate a RetrievalFilter against one document's metadata, like Bedrock does."""
    if "equals" in flt:
        return attrs.get(flt["equals"]["key"]) == flt["equals"]["value"]
    if "andAll" in flt:
        assert len(flt["andAll"]) >= 2
        return all(_matches(f, attrs) for f in flt["andAll"])
    if "orAll" in flt:
        assert len(flt["orAll"]) >= 2
        return any(_matches(f, attrs) for f in flt["orAll"])
    raise AssertionError(flt)


DOCS = {
    "platform": ks.Scope(ks.PLATFORM).attributes(),
    "brand-a": ks.Scope(ks.BRAND, brand="aws-a").attributes(),
    "brand-b": ks.Scope(ks.BRAND, brand="aws-b").attributes(),
    "mine": ks.Scope(ks.USER, owner=SUB).attributes(),
    "theirs": ks.Scope(ks.USER, owner=OTHER).attributes(),
    # What the old code wrote. Neither is retrievable until migrated.
    "legacy-shared": {"scope": "__shared__"},
    "legacy-email": {"scope": "alice@example.com"},
}


def _visible(sub, brand):
    flt = ks.retrieval_filter(sub, brand)
    return {name for name, attrs in DOCS.items() if _matches(flt, attrs)}


def test_a_bound_caller_sees_platform_their_brand_and_their_own():
    assert _visible(SUB, "aws-a") == {"platform", "brand-a", "mine"}


def test_another_brands_documents_and_another_users_are_never_matched():
    assert "brand-b" not in _visible(SUB, "aws-a")
    assert "theirs" not in _visible(SUB, "aws-b")


def test_no_brand_means_platform_and_own_documents():
    assert _visible(SUB, None) == {"platform", "mine"}
    assert _visible(SUB, "") == {"platform", "mine"}


def test_no_sub_means_platform_only_even_with_a_brand():
    assert ks.retrieval_filter(None, "aws-a") == {"equals": {"key": "scope", "value": "platform"}}
    assert _visible("", "aws-a") == {"platform"}


@pytest.mark.parametrize("sub", ["alice@example.com", f"aws-a_{SUB}", "a/b", " x", 7])
def test_a_value_that_is_not_a_sub_is_no_sub(sub):
    assert _visible(sub, "aws-a") == {"platform"}


def test_a_malformed_brand_only_narrows():
    assert _visible(SUB, "AWS-A") == {"platform", "mine"}


def test_legacy_sidecars_are_not_retrievable():
    for sub, brand in ((SUB, "aws-a"), (SUB, None), (None, None)):
        assert not _visible(sub, brand) & {"legacy-shared", "legacy-email"}


def test_layout_and_sidecar_per_scope():
    p = ks.Scope(ks.PLATFORM)
    b = ks.Scope(ks.BRAND, brand="aws-b")
    u = ks.Scope(ks.USER, owner=SUB)
    assert (p.key("a.pdf"), b.key("a.pdf"), u.key("a.pdf")) == (
        "platform/a.pdf", "brands/aws-b/a.pdf", f"users/{SUB}/a.pdf")
    assert p.sidecar() == {"metadataAttributes": {"scope": "platform"}}
    assert b.sidecar() == {"metadataAttributes": {"scope": "brand", "brand": "aws-b"}}
    assert u.sidecar() == {"metadataAttributes": {"scope": "user", "owner": SUB}}
    assert (p.token(), b.token(), u.token()) == ("platform", "brand:aws-b", f"user:{SUB}")


@pytest.mark.parametrize("kind,brand,owner", [
    ("platform", "aws-a", ""), ("brand", "", ""), ("brand", "Bad Id", ""),
    ("user", "", ""), ("user", "", "alice@example.com"), ("user", "aws-a", SUB),
    ("shared", "", ""), ("__shared__", "", ""),
])
def test_a_scope_no_filter_could_match_cannot_be_built(kind, brand, owner):
    with pytest.raises(ValueError):
        ks.Scope(kind, brand=brand, owner=owner)


def test_every_key_the_layout_writes_classifies_back_to_its_scope():
    for scope in (ks.Scope(ks.PLATFORM), ks.Scope(ks.BRAND, brand="aws-a"),
                  ks.Scope(ks.USER, owner=SUB)):
        assert ks.of_key(scope.key("x/y.txt")) == (scope, "x/y.txt")


@pytest.mark.parametrize("key", [
    "platform/", "platform/a.pdf.metadata.json", "brands/aws-a/", "brands/Bad/x.pdf",
    "brands/aws-a", "users/a@b.c/x.pdf", "users/x.pdf", "__shared__/a.pdf",
    "alice@example.com/a.pdf", "a.pdf", "", None,
])
def test_keys_outside_the_layout_are_not_documents_of_a_scope(key):
    assert ks.of_key(key) is None


@pytest.mark.parametrize("token,expected", [
    ("platform", ("platform", "")), (" platform ", ("platform", "")),
    ("brand:aws-b", ("brand", "aws-b")),
    (f"user:{SUB}", ("user", SUB)), ("user:alice@example.com", ("user", "alice@example.com")),
])
def test_wire_tokens(token, expected):
    assert ks.parse_token(token) == expected


@pytest.mark.parametrize("token", [
    "", "__shared__", "alice@example.com", "brand:", "brand:AWS B", "user:", "global",
    "brand", "user", "tenant:aws-a", None, 3,
])
def test_unknown_tokens_are_refused(token):
    with pytest.raises(ValueError):
        ks.parse_token(token)


@pytest.mark.parametrize("name,ok", [
    ("guide.pdf", True), ("说明书.txt", True), ("a b.txt", True),
    ("", False), ("a/b.pdf", False), ("a\\b.pdf", False), (".", False), ("..", False),
    ("x.pdf.metadata.json", False), (" x.pdf", False), ("x\n.pdf", False), ("a" * 256, False),
])
def test_upload_filenames(name, ok):
    assert ks.valid_filename(name) is ok


def test_the_brand_id_shape_is_the_registrys():
    assert ks._BRAND_ID.pattern == config_layers._BRAND_ID.pattern
