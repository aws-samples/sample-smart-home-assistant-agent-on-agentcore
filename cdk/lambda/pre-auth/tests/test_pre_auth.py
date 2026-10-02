import os
import sys
from unittest.mock import MagicMock

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
LAMBDA_DIR = os.path.dirname(HERE)


@pytest.fixture()
def mod(monkeypatch):
    if sys.path[0] != LAMBDA_DIR:
        sys.path.insert(0, LAMBDA_DIR)
    sys.modules.pop("index", None)
    sys.modules.pop("brands", None)
    import index
    monkeypatch.setattr(index, "_skills_table", lambda: MagicMock())
    monkeypatch.setattr(index.brands, "registry", lambda t: {
        "aws-a": {"appClientIds": ["client-a"]},
        "aws-c": {"appClientIds": ["client-c"]}})
    yield index
    sys.modules.pop("index", None)


def _ev(client="client-c", sub="s1"):
    return {"callerContext": {"clientId": client},
            "request": {"userAttributes": {"sub": sub}}}


def test_a_user_bound_to_another_brand_is_refused(mod, monkeypatch):
    monkeypatch.setattr(mod.brands, "binding", lambda t, s: "aws-a")
    with pytest.raises(Exception, match="cannot sign in to this app"):
        mod.handler(_ev(client="client-c"))


def test_own_brand_and_unbound_users_pass(mod, monkeypatch):
    monkeypatch.setattr(mod.brands, "binding", lambda t, s: "aws-c")
    assert mod.handler(_ev(client="client-c"))
    monkeypatch.setattr(mod.brands, "binding", lambda t, s: None)
    assert mod.handler(_ev(client="client-c"))


def test_a_client_without_a_brand_does_not_refuse(mod, monkeypatch):
    monkeypatch.setattr(mod.brands, "binding", lambda t, s: "aws-a")
    assert mod.handler(_ev(client="some-tool-client"))


def test_a_lookup_failure_fails_open(mod, monkeypatch):
    def boom(t, s):
        raise RuntimeError("ddb down")
    monkeypatch.setattr(mod.brands, "binding", boom)
    assert mod.handler(_ev())
