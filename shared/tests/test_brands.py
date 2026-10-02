"""Brand registry, bindings and sign-in mapping."""
import json
import os
import sys
from unittest.mock import MagicMock

import pytest
from botocore.exceptions import ClientError

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import brands  # noqa: E402

REG = {
    "aws-a": {"skillName": "aws-a", "appClientIds": ["client-a"], "login": "password"},
    "aws-b": {"skillName": "aws-b", "appClientIds": ["client-b"], "login": "oidc:AWS-B",
              "idpName": "AWS-B"},
}


def test_client_and_provider_resolution():
    assert brands.brand_for_client(REG, "client-b") == "aws-b"
    assert brands.brand_for_client(REG, "nope") is None
    assert brands.brand_for_provider(REG, "AWS-B") == "aws-b"
    assert brands.brand_for_provider(REG, "Google") is None


def test_federated_provider_from_identities_attribute():
    attrs = {"identities": json.dumps([{"providerName": "AWS-B", "userId": "x"}])}
    assert brands.federated_provider(attrs) == "AWS-B"
    assert brands.federated_provider({}) is None
    assert brands.federated_provider({"identities": "not json"}) is None


def test_bind_is_conditional_and_never_moves_a_user():
    table = MagicMock()
    assert brands.bind(table, "s1", "aws-a", "test") == "aws-a"
    kw = table.put_item.call_args.kwargs
    assert kw["ConditionExpression"] == "attribute_not_exists(userId)"
    assert kw["Item"]["skillName"] == brands.BINDING_SORT_KEY
    # Already bound to aws-b: the existing binding is returned, not overwritten.
    table.put_item.side_effect = ClientError(
        {"Error": {"Code": "ConditionalCheckFailedException"}}, "PutItem")
    table.get_item.return_value = {"Item": {"brand": "aws-b"}}
    assert brands.bind(table, "s1", "aws-a", "test") == "aws-b"


def test_bind_refuses_empty_inputs():
    with pytest.raises(ValueError):
        brands.bind(MagicMock(), "", "aws-a", "t")


def test_registry_filters_inactive_and_raises_on_read_failure():
    brands._reset_cache_for_tests()
    table = MagicMock()
    table.query.return_value = {"Items": [
        {"userId": "__brand__", "skillName": "aws-a"},
        {"userId": "__brand__", "skillName": "old", "status": "retired"}]}
    assert list(brands.registry(table)) == ["aws-a"]
    brands._reset_cache_for_tests()
    table.query.side_effect = RuntimeError("ddb down")
    with pytest.raises(RuntimeError):
        brands.registry(table)
    brands._reset_cache_for_tests()
