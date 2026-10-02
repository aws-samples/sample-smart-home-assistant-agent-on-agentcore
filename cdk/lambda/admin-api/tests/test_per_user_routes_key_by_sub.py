"""Every per-user admin route writes and reads its row under the user's SUB.

The console sends an email for most of them. Brands share the pool and two users
of different brands can share an email, so the route resolves the identifier to a
sub (user_keys.py) and keys the row by that — the same key the agent, the voice
path, the pre-token trigger and the sub-agents read.
"""
import json
from unittest.mock import MagicMock, patch

import pytest

import index

SUBS = {"alice@example.com": "sub-alice", "bob@example.com": "sub-bob"}


@pytest.fixture
def table():
    t = MagicMock()
    t.get_item.return_value = {}
    with patch.object(index, "table", t), \
         patch.object(index, "_resolve_ddb_user_key",
                      side_effect=lambda ident: SUBS.get(ident, ident)):
        yield t


def _admin(event):
    event.setdefault("requestContext", {"authorizer": {"claims": {
        "email": "admin@example.com", "sub": "admin-sub", "cognito:groups": "admin"}}})
    return event


def test_settings_are_written_and_read_by_sub(table):
    with patch.object(index.model_catalog, "endpoint_for", return_value="runtime"):
        resp = index.update_settings(_admin({
            "pathParameters": {"userId": "alice%40example.com"},
            "body": json.dumps({"modelId": "m", "timezone": "Asia/Shanghai"})}))
    assert resp["statusCode"] == 200, resp["body"]
    assert table.put_item.call_args.kwargs["Item"]["userId"] == "sub-alice"

    table.get_item.return_value = {"Item": {"userId": "sub-alice", "modelId": "m"}}
    body = json.loads(index.get_settings(_admin(
        {"pathParameters": {"userId": "alice@example.com"}}))["body"])
    table.get_item.assert_called_with(Key={"userId": "sub-alice", "skillName": "__settings__"})
    assert body["userKey"] == "sub-alice"
    assert body["userId"] == "alice@example.com"  # what the console asked for


def test_a_per_user_prompt_is_saved_and_deleted_by_sub(table):
    with patch.object(index, "_valid_agent_type", return_value=True):
        resp = index.save_prompt_record(_admin({"body": json.dumps({
            "userId": "bob@example.com", "skillName": "__prompt_text__",
            "promptBody": "be brief"})}))
        assert resp["statusCode"] == 200, resp["body"]
        assert table.put_item.call_args.kwargs["Item"]["userId"] == "sub-bob"

        index.delete_prompt_record(_admin({"pathParameters": {
            "userId": "bob@example.com", "skillName": "__prompt_text__"}}))
    table.delete_item.assert_called_once_with(
        Key={"userId": "sub-bob", "skillName": "__prompt_text__"})


def test_a_per_user_skill_is_created_under_the_sub(table):
    resp = index.create_skill(_admin({"body": json.dumps({
        "userId": "alice@example.com", "skillName": "my-skill",
        "description": "d", "instructions": "i"})}))
    assert resp["statusCode"] == 201, resp["body"]
    assert table.put_item.call_args.kwargs["Item"]["userId"] == "sub-alice"


def test_listing_a_users_skills_queries_the_sub(table):
    table.query.return_value = {"Items": []}
    index.list_skills(_admin({"queryStringParameters": {"userId": "alice@example.com"}}))
    assert table.query.call_args.kwargs["KeyConditionExpression"]._values[1] == "sub-alice"


def test_tool_permissions_are_keyed_by_sub(table):
    with patch.object(index, "GATEWAY_ID", ""):
        index.update_user_permissions(_admin({
            "pathParameters": {"userId": "alice@example.com"},
            "body": json.dumps({"allowedTools": ["calculator"]})}))
    assert table.put_item.call_args.kwargs["Item"]["userId"] == "sub-alice"


def test_user_listing_hides_rows_the_migration_already_copied(table):
    table.scan.return_value = {"Items": [
        {"userId": "sub-alice"},
        {"userId": "alice@example.com", "migratedTo": "sub-alice"},
        {"userId": "legacy@example.com"},
        {"userId": "__global__"},
    ]}
    body = json.loads(index.list_users({})["body"])
    assert body["userIds"] == ["legacy@example.com", "sub-alice"]


def test_a_registry_import_for_one_user_lands_under_their_sub(table):
    control = MagicMock()
    control.get_registry_record.return_value = {
        "status": "APPROVED", "displayName": "weather-lookup", "description": "d"}
    with patch.object(index, "REGISTRY_ID", "reg"), \
         patch.object(index, "registry_control", control), \
         patch.object(index.registry_ns, "read_skill_definition",
                      return_value=("{}", "---\ndescription: d\n---\nbody")):
        resp = index.import_registry_records(_admin({"body": json.dumps({
            "recordIds": ["rec-1"], "userId": "bob@example.com"})}))
    assert resp["statusCode"] == 200, resp["body"]
    assert table.put_item.call_args.kwargs["Item"]["userId"] == "sub-bob"
