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
    with patch("boto3.resource"), patch("boto3.client"):
        import index
    yield index
    sys.modules.pop("index", None)


def _ev(client="client-a"):
    return {"triggerSource": "PostConfirmation_ConfirmSignUp", "userName": "u",
            "callerContext": {"clientId": client},
            "request": {"userAttributes": {"sub": "sub-1", "email": "u@x"}}}


def test_sign_up_binds_the_clients_brand(mod, monkeypatch):
    monkeypatch.setattr(mod.brands, "registry", lambda t: {"aws-a": {"appClientIds": ["client-a"]}})
    calls = []
    monkeypatch.setattr(mod.brands, "bind", lambda t, s, b, src: calls.append((s, b, src)) or b)
    mod._bind_brand(_ev(), "sub-1")
    assert calls == [("sub-1", "aws-a", "signup:client-a")]


def test_a_client_of_no_brand_binds_nothing_and_failures_do_not_raise(mod, monkeypatch):
    monkeypatch.setattr(mod.brands, "registry", lambda t: {})
    monkeypatch.setattr(mod.brands, "bind", lambda *a: (_ for _ in ()).throw(AssertionError))
    mod._bind_brand(_ev("other"), "sub-1")
    monkeypatch.setattr(mod.brands, "registry", lambda t: (_ for _ in ()).throw(RuntimeError()))
    mod._bind_brand(_ev(), "sub-1")
