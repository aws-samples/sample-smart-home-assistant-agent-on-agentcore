"""Holds every copy of the span-attribution helper byte-identical.

The orchestrator and the sub-agents are packaged from their own directories, so each
carries a copy. A copy that drifted would name the attribute differently in one
runtime, and a trace query grouping by `smarthome.brand` would silently drop that
runtime's spans: nothing errors, the numbers are just smaller.
"""
import os

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
CANONICAL = os.path.join(REPO, "shared", "usage_span.py")
COPIES = [os.path.join(REPO, d, "usage_span.py")
          for d in ("agent", "a2a-agent-registry/common")]


@pytest.mark.parametrize("copy_path", COPIES, ids=lambda p: os.path.relpath(p, REPO))
def test_copy_matches_canonical(copy_path):
    assert os.path.exists(copy_path), copy_path
    assert open(copy_path, "rb").read() == open(CANONICAL, "rb").read()
