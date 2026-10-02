"""Holds the admin API's copy of the quota rules byte-identical to shared/.

The admin Lambda is packaged from its own directory, so it carries a copy. A copy
that drifted would apply rate limits the shared rules (and their tests) do not
describe, and nothing would error: a brand would just be limited differently from
what its registry row says.
"""
import os

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
CANONICAL = os.path.join(REPO, "shared", "brand_quotas.py")
COPY = os.path.join(REPO, "cdk", "lambda", "admin-api", "brand_quotas.py")


def test_admin_api_copy_matches_canonical():
    assert os.path.exists(COPY), COPY
    assert open(COPY, "rb").read() == open(CANONICAL, "rb").read()
