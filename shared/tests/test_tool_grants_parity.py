"""Holds the admin API's copy of the tool-grant rules byte-identical to shared/.

The admin API writes a tool's policies on a permission save, and the deploy
back-fill and the layer migration write the same policies from scripts/. A copy
that drifts compiles the same rows into a different statement, and whichever ran
last wins: a deploy would quietly drop the brand permits an admin saved.
"""
import os

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
CANONICAL = os.path.join(REPO, "shared", "tool_grants.py")
COPY = os.path.join(REPO, "cdk", "lambda", "admin-api", "tool_grants.py")


def test_admin_api_copy_matches_canonical():
    assert os.path.exists(COPY), COPY
    assert open(COPY, "rb").read() == open(CANONICAL, "rb").read()
