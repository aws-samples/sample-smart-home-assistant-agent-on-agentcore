"""Holds every copy of the configuration-layer rules byte-identical.

A copy that drifts reads a different layer than the one an admin wrote: the
console saves a brand's prompt under one key while the agent looks under another,
and nothing errors — the brand simply never sees its persona.
"""
import os

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
CANONICAL = os.path.join(REPO, "shared", "config_layers.py")
COPIES = [os.path.join(REPO, d, "config_layers.py")
          for d in ("agent", "cdk/lambda/admin-api", "cdk/lambda/pre-token")]


@pytest.mark.parametrize("copy_path", COPIES, ids=lambda p: os.path.relpath(p, REPO))
def test_copy_matches_canonical(copy_path):
    assert os.path.exists(copy_path), copy_path
    assert open(copy_path, "rb").read() == open(CANONICAL, "rb").read()
