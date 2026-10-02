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


@pytest.mark.parametrize("scope", ["__global__", "__brand_aws-b__", "__brand_acme_1__"])
def test_scopes_pass_through_without_a_lookup(scope):
    d = _Directory()
    assert uk.resolve(d, "pool", scope).key == scope
    assert d.calls == []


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
