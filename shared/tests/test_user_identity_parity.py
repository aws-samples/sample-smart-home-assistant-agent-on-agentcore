"""Holds every copy of the user-token verifier byte-identical below its anchor.

The orchestrator and the sub-agents are packaged from their own directories and
cannot import shared/. The verifier is the authorization boundary on every hop, so
a copy that drifts does not raise: it accepts a token another copy refuses.
"""
import os

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

CANONICAL = os.path.join(REPO, "shared", "user_identity.py")
COPIES = [
    os.path.join(REPO, "a2a-agent-registry", "common", "user_identity.py"),
    os.path.join(REPO, "agent", "user_identity.py"),
]
BODY_ANCHOR = "Body anchor: every line from here on must match the canonical file."


def _body(path: str) -> str:
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    assert BODY_ANCHOR in text, f"{path} no longer contains the body anchor"
    return text[text.index(BODY_ANCHOR):]


@pytest.mark.parametrize("copy_path", COPIES, ids=lambda p: os.path.relpath(p, REPO))
def test_copy_matches_canonical(copy_path):
    assert os.path.exists(copy_path), f"missing copy {copy_path}"
    assert _body(copy_path) == _body(CANONICAL), (
        f"{os.path.relpath(copy_path, REPO)} drifted from shared/user_identity.py; "
        f"copy the canonical body over it")
