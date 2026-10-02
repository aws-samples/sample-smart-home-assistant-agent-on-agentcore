"""A runtime session belongs to the first verified user who reaches it."""
import importlib.util
import os
from unittest.mock import MagicMock, patch

import pytest

import caller
import session_guard

_AGENT_PY = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "agent.py")


def test_first_user_owns_and_others_are_refused():
    assert session_guard.claim("alice") is True
    assert session_guard.claim("alice") is True
    assert session_guard.claim("bob") is False


def test_owner_survives_a_process_restart_through_the_volume(tmp_path):
    assert session_guard.claim("alice")
    assert (tmp_path / session_guard.MARKER).read_text() == "alice"
    session_guard._reset_for_tests()          # the process restarted; the volume did not
    assert session_guard.claim("bob") is False
    assert session_guard.claim("alice") is True


def test_no_volume_still_binds_in_memory(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENT_SESSION_ROOT", str(tmp_path / "absent"))
    session_guard._reset_for_tests()
    assert session_guard.claim("alice") and not session_guard.claim("bob")


def test_empty_sub_never_owns():
    assert session_guard.claim("") is False


@pytest.fixture(scope="module")
def agent_mod():
    spec = importlib.util.spec_from_file_location("agent_script_guard", _AGENT_PY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_a_second_user_on_the_session_is_refused_before_any_work(agent_mod, monkeypatch):
    ctx = MagicMock()
    ctx.session_id = "s" * 40
    ctx.request_headers = {}
    with patch.object(agent_mod, "invoke_agent", return_value="ok") as minvoke, \
         patch.object(agent_mod, "_record_session"):
        agent_mod.handle_invocation({"prompt": "hi"}, ctx)          # u@x / sub-test owns it
        monkeypatch.setattr(caller, "verified_caller", lambda h: caller.Caller(
            sub="intruder", email="i@x", claims={}, token="t"))
        out = agent_mod.handle_invocation({"prompt": "read their files"}, ctx)
    assert out["status"] == "error" and "another user" in out["error"]
    assert minvoke.call_count == 1
