"""Holds every copy of the token-exchange module byte-identical.

The orchestrator and the sub-agents are packaged from their own directories and
cannot import shared/. A copy that drifts does not raise: one unit would ask for a
token with less life than the next hop needs, or read the workload token from a
header the other no longer looks at.
"""
import os

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

CANONICAL = os.path.join(REPO, "shared", "obo.py")
COPIES = [
    os.path.join(REPO, "a2a-agent-registry", "common", "obo.py"),
    os.path.join(REPO, "agent", "obo.py"),
]


@pytest.mark.parametrize("copy_path", COPIES, ids=lambda p: os.path.relpath(p, REPO))
def test_copy_matches_canonical(copy_path):
    assert os.path.exists(copy_path), f"missing copy {copy_path}"
    with open(copy_path, encoding="utf-8") as a, open(CANONICAL, encoding="utf-8") as b:
        assert a.read() == b.read(), (
            f"{os.path.relpath(copy_path, REPO)} drifted from shared/obo.py; "
            f"copy the canonical file over it")
