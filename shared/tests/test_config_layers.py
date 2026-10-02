"""The three configuration layers (shared/config_layers.py)."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import config_layers as cl  # noqa: E402


def test_layers_read_platform_then_brand_then_user():
    assert cl.scopes("aws-a", "sub-1") == ["__global__", "__brand_aws-a__", "sub-1"]


def test_no_brand_claim_reads_no_brand_layer():
    # Least privilege: a token without a brand gets no brand's persona or grants.
    assert cl.scopes("", "sub-1") == ["__global__", "sub-1"]


def test_a_malformed_brand_is_no_brand():
    # A claim that does not look like a registry id must not name a row, e.g. one
    # that would land on another reserved key.
    for bad in ("AWS-A", "aws a", "-x", "x" * 40, "__global__", "aws-a__"):
        assert cl.brand_scope(bad) == ""
        assert cl.scopes(bad, "sub-1") == ["__global__", "sub-1"]


def test_scopes_and_the_warmup_caller_are_not_users():
    for not_a_user in ("", "default", "__global__", "__brand_aws-b__", "__brand__"):
        assert not cl.is_user_key(not_a_user)
        assert cl.scopes("aws-a", not_a_user) == ["__global__", "__brand_aws-a__"]


def test_brand_scope_round_trips():
    assert cl.brand_of_scope(cl.brand_scope("aws-b")) == "aws-b"
    assert cl.is_brand_scope("__brand_aws-b__")
    assert not cl.is_brand_scope("__brand__")
    assert not cl.is_brand_scope("sub-1")
