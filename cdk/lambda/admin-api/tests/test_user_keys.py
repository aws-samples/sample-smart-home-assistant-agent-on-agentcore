"""Any identifier -> the Cognito sub every per-user row is keyed by.

Brands share one user pool, and a federated brand can bring a user whose email
equals another brand's user's. So an email resolves only when exactly one user has
it; several is refused (never guessed), none is refused (never written under the
email), and a directory failure is refused (never a fallback to the literal).
"""
import re
from unittest.mock import MagicMock

import pytest

import user_keys as uk


class _Directory:
    """`list_users` filters and `admin_get_user` over a fixed set of users."""

    def __init__(self, *users, page=60):
        # users: (username, sub, email)
        self.users = users
        self.page = page
        self.calls = []

    def list_users(self, **kw):
        self.calls.append(("list_users", kw))
        field, value = re.match(r'(\w+) = "(.*)"', kw["Filter"]).groups()
        hits = [{"Username": u, "Attributes": [{"Name": "sub", "Value": s},
                                               {"Name": "email", "Value": e}]}
                for u, s, e in self.users
                if {"sub": s, "email": e, "username": u}.get(field) == value]
        start = int(kw.get("PaginationToken") or 0)
        out = {"Users": hits[start:start + self.page]}
        if start + self.page < len(hits):
            out["PaginationToken"] = str(start + self.page)
        return out


def test_a_unique_email_resolves_to_its_sub():
    d = _Directory(("alice", "sub-a", "alice@x.com"))
    r = uk.resolve(d, "pool", "alice@x.com")
    assert (r.key, r.username, r.email) == ("sub-a", "alice", "alice@x.com")


def test_an_email_several_users_share_is_refused():
    d = _Directory(("alice", "sub-a", "same@x.com"), ("AWS-B_alice", "sub-b", "same@x.com"))
    with pytest.raises(uk.AmbiguousEmail) as exc:
        uk.resolve(d, "pool", "same@x.com")
    assert exc.value.status == 409
    assert "sub-a" in str(exc.value) and "sub-b" in str(exc.value)


def test_ambiguity_is_seen_across_pages():
    d = _Directory(("a", "sub-a", "same@x.com"), ("b", "sub-b", "same@x.com"), page=1)
    with pytest.raises(uk.AmbiguousEmail):
        uk.resolve(d, "pool", "same@x.com")


def test_an_email_nobody_has_is_refused():
    with pytest.raises(uk.UnknownUser) as exc:
        uk.resolve(_Directory(), "pool", "ghost@x.com")
    assert exc.value.status == 404


def test_a_directory_failure_is_refused_not_guessed():
    d = MagicMock()
    d.list_users.side_effect = RuntimeError("TooManyRequestsException")
    with pytest.raises(uk.DirectoryUnavailable) as exc:
        uk.resolve(d, "pool", "alice@x.com")
    assert exc.value.status == 503
    with pytest.raises(uk.DirectoryUnavailable):
        uk.resolve(d, "pool", "sub-a")


def test_an_email_without_a_pool_is_refused():
    with pytest.raises(uk.DirectoryUnavailable):
        uk.resolve(MagicMock(), "", "alice@x.com")


def test_a_sub_resolves_to_itself_with_its_username():
    d = _Directory(("AWS-B_alice", "sub-b", "same@x.com"))
    r = uk.resolve(d, "pool", "sub-b")
    assert (r.key, r.username) == ("sub-b", "AWS-B_alice")


def test_a_username_resolves_to_its_sub():
    """A federated user's username is not their sub; the row key is the sub."""
    d = _Directory(("AWS-B_alice", "sub-b", "same@x.com"))
    r = uk.resolve(d, "pool", "AWS-B_alice")
    assert (r.key, r.username) == ("sub-b", "AWS-B_alice")
    # Only ListUsers: the admin Lambda's role holds no AdminGetUser.
    assert {c[0] for c in d.calls} == {"list_users"}


def test_an_unknown_non_email_is_kept_literally():
    """The sub of a deleted user: still the key their rows were written under."""
    r = uk.resolve(_Directory(), "pool", "sub-of-a-deleted-user")
    assert r.key == "sub-of-a-deleted-user"


class _Registry:
    """The skills table as brands.registry reads it: `("__brand__", <id>)` rows."""

    def __init__(self, *brand_ids, inactive=()):
        self.rows = [{"userId": "__brand__", "skillName": b, "status": "active"}
                     for b in brand_ids]
        self.rows += [{"userId": "__brand__", "skillName": b, "status": "disabled"}
                      for b in inactive]
        self.queries = 0

    def query(self, **_kw):
        self.queries += 1
        return {"Items": list(self.rows)}


@pytest.fixture(autouse=True)
def _fresh_brand_cache():
    import brands
    brands._reset_cache_for_tests()
    yield
    brands._reset_cache_for_tests()


def test_the_platform_scope_passes_through_without_a_lookup():
    d = _Directory()
    assert uk.resolve(d, "pool", "__global__").key == "__global__"
    assert d.calls == []


def test_a_registered_brand_scope_passes_through_without_a_directory_lookup():
    d = _Directory()
    r = uk.resolve(d, "pool", "__brand_aws-b__", table=_Registry("aws-a", "aws-b"))
    assert r.key == "__brand_aws-b__"
    assert d.calls == []


@pytest.mark.parametrize("scope", ["__brand_acme_1__", "__brand_AWS-B__", "__brand___",
                                   "__brand__", "__brand_-x__", "__brand_aws-b"])
def test_a_brand_scope_in_a_shape_config_layers_does_not_read_is_refused(scope):
    """The old pattern let `__brand_acme_1__` through, a key no reader merges: a
    save there was reported as working and changed nothing."""
    with pytest.raises(uk.UnknownBrand) as exc:
        uk.resolve(_Directory(), "pool", scope, table=_Registry("aws-b"))
    assert exc.value.status == 400


def test_a_well_formed_brand_the_registry_does_not_know_is_refused():
    with pytest.raises(uk.UnknownBrand) as exc:
        uk.resolve(_Directory(), "pool", "__brand_aws-z__", table=_Registry("aws-a", "aws-b"))
    assert exc.value.status == 400


def test_an_inactive_brand_is_not_a_scope_an_admin_can_write():
    with pytest.raises(uk.UnknownBrand):
        uk.resolve(_Directory(), "pool", "__brand_old__",
                   table=_Registry("aws-a", inactive=("old",)))


def test_a_brand_added_since_the_cache_filled_is_found_on_one_refresh():
    reg = _Registry("aws-a")
    uk.resolve(_Directory(), "pool", "__brand_aws-a__", table=reg)
    reg.rows.append({"userId": "__brand__", "skillName": "aws-b", "status": "active"})
    assert uk.resolve(_Directory(), "pool", "__brand_aws-b__", table=reg).key == "__brand_aws-b__"
    assert reg.queries == 2


def test_an_unreadable_brand_registry_is_a_503_not_unknown():
    broken = MagicMock()
    broken.query.side_effect = RuntimeError("ProvisionedThroughputExceededException")
    with pytest.raises(uk.DirectoryUnavailable) as exc:
        uk.resolve(_Directory(), "pool", "__brand_aws-b__", table=broken)
    assert exc.value.status == 503


def test_a_brand_scope_without_the_table_is_refused_not_waved_through():
    with pytest.raises(uk.DirectoryUnavailable):
        uk.resolve(_Directory(), "pool", "__brand_aws-b__")


@pytest.mark.parametrize("key", ["__system__", "__skill_scan__", "__erp_owner__", "____"])
def test_other_reserved_keys_are_not_users(key):
    """They used to fall through to the username lookup and come back as "a deleted
    user", so the platform's own bookkeeping could be read and written as a person's
    rows."""
    d = _Directory()
    with pytest.raises(uk.NotAUser) as exc:
        uk.resolve(d, "pool", key, table=_Registry("aws-b"))
    assert exc.value.status == 400
    assert d.calls == []


def test_layer_names_the_configuration_layer_of_a_row_key():
    assert uk.layer("__global__") == "platform"
    assert uk.layer("__brand_aws-b__") == "brand"
    assert uk.layer("sub-a") == "user"
    assert uk.is_scope("__brand_aws-b__") and not uk.is_scope("__brand_acme_1__")


@pytest.mark.parametrize("bad", ["", "   ", 'a"b@x.com', "a\\b"])
def test_unusable_identifiers_are_refused(bad):
    with pytest.raises(uk.UserKeyError):
        uk.resolve(_Directory(), "pool", bad)


def test_email_for_sub_is_display_only_and_soft():
    d = _Directory(("alice", "sub-a", "alice@x.com"))
    assert uk.email_for_sub(d, "pool", "sub-a") == "alice@x.com"
    assert uk.email_for_sub(d, "pool", "nobody") == ""
    broken = MagicMock()
    broken.list_users.side_effect = RuntimeError("down")
    assert uk.email_for_sub(broken, "pool", "sub-a") == ""
