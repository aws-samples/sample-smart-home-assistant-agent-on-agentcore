"""Holds every copy of the knowledge-base scope rules byte-identical below its anchor.

A copy that drifts writes a sidecar the retrieval filter does not match: the admin
API stores a brand's document under one shape while kb-query looks for another, and
the document is silently invisible (or, worse, visible to the wrong callers).
"""
import os

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
CANONICAL = os.path.join(REPO, "shared", "kb_scopes.py")
COPIES = [os.path.join(REPO, "cdk", "lambda", d, "kb_scopes.py")
          for d in ("admin-api", "kb-query")]
ANCHOR = "Body anchor: every line from here on must match the canonical file."


def _body(path):
    text = open(path, encoding="utf-8").read()
    assert ANCHOR in text, path
    return text[text.index(ANCHOR):]


@pytest.mark.parametrize("copy_path", COPIES, ids=lambda p: os.path.relpath(p, REPO))
def test_copy_matches_canonical(copy_path):
    assert os.path.exists(copy_path), copy_path
    assert _body(copy_path) == _body(CANONICAL)
