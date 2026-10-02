"""`check_admin` matches the group name exactly, whatever shape the claim takes."""
import os
import sys

import pytest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)


@pytest.fixture(scope="module")
def mod():
    os.environ.setdefault("AWS_REGION", "us-west-2")
    import index
    return index


def _ev(groups):
    return {"requestContext": {"authorizer": {"claims": {"cognito:groups": groups}}}}


@pytest.mark.parametrize("groups", [
    "admin", "[admin]", "[admin a2a-device-control]", '["a2a-x","admin"]',
    "a2a-x,admin", ["admin", "a2a-x"],
])
def test_admin_in_any_claim_shape(mod, groups):
    assert mod.check_admin(_ev(groups)) is True


@pytest.mark.parametrize("groups", [
    "brand-admin-aws-b", "[brand-admin-aws-a a2a-x]", "administrators", "notadmin",
    '["brand-admin-aws-b"]', "", None,
])
def test_a_name_that_merely_contains_admin_is_not_admin(mod, groups):
    assert mod.check_admin(_ev(groups)) is False


def test_caller_groups_splits_exact_names(mod):
    assert mod.caller_groups(_ev("[admin brand-admin-aws-b]")) == {"admin", "brand-admin-aws-b"}
