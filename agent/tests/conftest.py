"""pytest config — adds the agent dir to sys.path so tests can `import vision`."""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
AGENT_DIR = os.path.dirname(HERE)
if AGENT_DIR not in sys.path:
    sys.path.insert(0, AGENT_DIR)

os.environ.setdefault("AWS_REGION", "us-west-2")
os.environ.setdefault("DISABLE_ADOT", "1")


import pytest  # noqa: E402

# The verified caller every handler test runs as. The real path verifies a
# Cognito idToken (caller.py); tests that exercise refusal opt out with the
# `unverified` marker.
TEST_EMAIL = "u@x"
TEST_SUB = "sub-test"
TEST_TOKEN = "tok"
TEST_BRAND = "aws-a"
# The Memory actor that caller gets: memory_actor.memory_actor_id(sub, brand).
TEST_ACTOR = f"{TEST_BRAND}_{TEST_SUB}"


def pytest_configure(config):
    config.addinivalue_line(
        "markers", "unverified: run without the default verified-caller stub")


@pytest.fixture(autouse=True)
def _verified_caller(request, monkeypatch):
    if request.node.get_closest_marker("unverified"):
        yield
        return
    import caller
    monkeypatch.setattr(caller, "verified_caller", lambda headers: caller.Caller(
        sub=TEST_SUB, email=TEST_EMAIL,
        claims={"sub": TEST_SUB, "email": TEST_EMAIL, "brand": TEST_BRAND}, token=TEST_TOKEN))
    yield


@pytest.fixture(autouse=True)
def _fresh_session_owner(tmp_path, monkeypatch):
    """Every test starts on an unowned session with its own volume."""
    import session_guard
    monkeypatch.setenv("AGENT_SESSION_ROOT", str(tmp_path))
    session_guard._reset_for_tests()
    yield
    session_guard._reset_for_tests()
