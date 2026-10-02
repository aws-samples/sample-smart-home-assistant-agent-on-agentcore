"""Holds every copy of the brand rules byte-identical below its anchor.

A copy that drifts decides a different brand for the same user: the claim says one
brand while the admin API scopes by another, or the device Lambdas serve one brand's
catalog while the orchestrator's brief describes another's.
"""
import os

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
CANONICAL = os.path.join(REPO, "shared", "brands.py")
COPIES = [os.path.join(REPO, "cdk", "lambda", d, "brands.py")
          for d in ("pre-token", "user-init", "admin-api", "pre-auth",
                    # The device tools read the caller's brand from its binding.
                    "iot-discovery", "iot-control", "iot-query")]
COPIES.append(os.path.join(REPO, "agent", "brands.py"))
ANCHOR = "Body anchor: every line from here on must match the canonical file."


def _body(path):
    text = open(path, encoding="utf-8").read()
    assert ANCHOR in text, path
    return text[text.index(ANCHOR):]


@pytest.mark.parametrize("copy_path", COPIES, ids=lambda p: os.path.relpath(p, REPO))
def test_copy_matches_canonical(copy_path):
    assert os.path.exists(copy_path), copy_path
    assert _body(copy_path) == _body(CANONICAL)
