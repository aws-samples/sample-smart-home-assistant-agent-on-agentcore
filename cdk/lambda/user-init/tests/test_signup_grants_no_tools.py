"""Self sign-up binds the brand and grants no tools of its own.

The brand's permit covers a new user as soon as they are bound (the pre-token
trigger turns the binding into the `brand` claim the permit matches). This trigger
used to write every gateway tool into the user's `__permissions__` row and rebuild
each tool's policy from user rows alone, which on every sign-up would have dropped
every brand permit and every block.
"""
import os
import sys
from unittest.mock import MagicMock, patch

import pytest

LAMBDA_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture()
def mod():
    if sys.path[0] != LAMBDA_DIR:
        sys.path.insert(0, LAMBDA_DIR)
    for m in ("index", "brands"):
        sys.modules.pop(m, None)
    os.environ.setdefault("AWS_REGION", "us-west-2")
    with patch("boto3.resource"), patch("boto3.client") as client:
        import index
    index.table = MagicMock()
    index._clients_created = [c.args[0] if c.args else c.kwargs.get("service_name")
                              for c in client.call_args_list]
    yield index
    sys.modules.pop("index", None)


def _ev(trigger="PostConfirmation_ConfirmSignUp", sub="sub-1"):
    return {"triggerSource": trigger, "userName": "u",
            "callerContext": {"clientId": "client-a"},
            "request": {"userAttributes": {"sub": sub, "email": "u@x"}}}


def test_sign_up_binds_the_brand_and_writes_no_permissions_row(mod, monkeypatch):
    monkeypatch.setattr(mod.brands, "registry", lambda t: {"aws-a": {"appClientIds": ["client-a"]}})
    bound = []
    monkeypatch.setattr(mod.brands, "bind", lambda t, s, b, src: bound.append((s, b)) or b)
    assert mod.handler(_ev(), None)["userName"] == "u"
    assert bound == [("sub-1", "aws-a")]
    written = [c.kwargs.get("Item", {}).get("skillName") for c in mod.table.put_item.call_args_list]
    assert "__permissions__" not in written


def test_the_trigger_holds_no_policy_client_and_no_cedar_builder(mod):
    """A policy write from here could only be the user-rows-only rebuild."""
    assert "bedrock-agentcore-control" not in mod._clients_created
    for name in ("rebuild_tool_policy", "build_cedar_statement", "ensure_policy_engine"):
        assert not hasattr(mod, name), name


def test_sign_up_creates_no_email_keyed_kb_folder(mod, monkeypatch):
    """It used to create `<email>/`; an email is not unique across brands, and a
    user's documents are owned by sub (shared/kb_scopes.py), written on upload."""
    monkeypatch.setattr(mod.brands, "registry", lambda t: {})
    assert mod.handler(_ev(), None)["userName"] == "u"
    assert "s3" not in mod._clients_created
    for name in ("_create_kb_folder", "s3_client", "KB_DOCS_BUCKET"):
        assert not hasattr(mod, name), name


def test_other_triggers_and_a_missing_sub_do_nothing(mod, monkeypatch):
    calls = []
    monkeypatch.setattr(mod, "_bind_brand", lambda e, s: calls.append(s))
    mod.handler(_ev(trigger="PostConfirmation_ConfirmForgotPassword"), None)
    mod.handler(_ev(sub=""), None)
    assert calls == []
