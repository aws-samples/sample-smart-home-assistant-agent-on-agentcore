import json
import os
import sys
from unittest.mock import patch, MagicMock

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("SKILLS_TABLE_NAME", "smarthome-skills-test")
    yield


# Rows are keyed by the user's Cognito sub; the console sends an email. The resolver
# itself is tested in test_a2a_permissions.py / test_user_keys.py, so here it is a
# stand-in that maps every email to a recognisable sub.
@pytest.fixture(autouse=True)
def subs(monkeypatch):
    import tenant_env
    monkeypatch.setattr(tenant_env, "_user_key",
                        lambda ident: ident if "@" not in ident else "sub-" + ident.split("@")[0])
    monkeypatch.setattr(tenant_env, "_display",
                        lambda key: key.replace("sub-", "") + "@x.com" if key.startswith("sub-") else key)


def _event(method="GET", path_params=None, query=None, body=None, claims=None):
    return {
        "httpMethod": method,
        "pathParameters": path_params or {},
        "queryStringParameters": query or {},
        "body": json.dumps(body) if body is not None else None,
        "requestContext": {
            "authorizer": {"claims": claims or {"email": "admin@example.com",
                                                  "cognito:groups": "admin"}}
        },
    }


def test_list_returns_all_overrides():
    import tenant_env
    table = MagicMock()
    table.query.return_value = {
        "Items": [
            {"userId": "__global__", "skillName": "__tenant_env_sub-alice__",
             "mode": "ab-bundles", "updatedAt": "2026-06-13", "updatedBy": "admin@x.com"},
            {"userId": "__global__", "skillName": "__tenant_env_sub-bob__",
             "mode": "ab-targets", "updatedAt": "2026-06-12", "updatedBy": "admin@x.com"},
            # A legacy email-keyed row the key migration already copied: hidden.
            {"userId": "__global__", "skillName": "__tenant_env_alice@x.com__",
             "mode": "ab-bundles", "migratedTo": "sub-alice"},
        ]
    }
    with patch.object(tenant_env, "_table", return_value=table):
        resp = tenant_env.list_tenant_envs(_event())
    body = json.loads(resp["body"])
    assert resp["statusCode"] == 200
    assert len(body["overrides"]) == 2
    assert {o["userId"] for o in body["overrides"]} == {"sub-alice", "sub-bob"}
    # The email is display only.
    assert {o["email"] for o in body["overrides"]} == {"alice@x.com", "bob@x.com"}


def test_get_returns_default_when_row_absent():
    import tenant_env
    table = MagicMock()
    table.get_item.return_value = {}
    with patch.object(tenant_env, "_table", return_value=table):
        resp = tenant_env.get_tenant_env(_event(query={"tenantEnv": "1", "userId": "alice@x.com"}))
    assert resp["statusCode"] == 200
    assert json.loads(resp["body"])["mode"] == "default"
    table.get_item.assert_called_once_with(
        Key={"userId": "__global__", "skillName": "__tenant_env_sub-alice__"})


def test_put_blocks_when_per_user_prompt_exists_without_ack():
    import tenant_env
    table = MagicMock()
    table.get_item.side_effect = [
        {"Item": {"userId": "sub-alice", "skillName": "__prompt_text__", "promptBody": "..."}},
    ]
    body = {"mode": "ab-bundles"}
    with patch.object(tenant_env, "_table", return_value=table):
        resp = tenant_env.put_tenant_env(
            _event(method="PUT", path_params={"userId": "alice@x.com"}, body=body))
    assert resp["statusCode"] == 409
    assert json.loads(resp["body"])["error"] == "PerUserPromptWillBeMasked"
    # The per-user prompt it checks is the one the agent reads: by sub.
    table.get_item.assert_called_once_with(
        Key={"userId": "sub-alice", "skillName": "__prompt_text__"})


def test_put_succeeds_with_ack():
    import tenant_env
    table = MagicMock()
    table.get_item.return_value = {"Item": {"promptBody": "x"}}
    body = {"mode": "ab-bundles", "acknowledgeMaskedOverride": True}
    with patch.object(tenant_env, "_table", return_value=table):
        resp = tenant_env.put_tenant_env(
            _event(method="PUT", path_params={"userId": "alice@x.com"}, body=body))
    assert resp["statusCode"] == 200
    table.put_item.assert_called_once()
    item = table.put_item.call_args.kwargs["Item"]
    assert item["userId"] == "__global__"
    assert item["skillName"] == "__tenant_env_sub-alice__"


def test_put_succeeds_with_no_existing_prompt_row():
    import tenant_env
    table = MagicMock()
    table.get_item.return_value = {}
    body = {"mode": "ab-bundles"}
    with patch.object(tenant_env, "_table", return_value=table):
        resp = tenant_env.put_tenant_env(
            _event(method="PUT", path_params={"userId": "alice@x.com"}, body=body))
    assert resp["statusCode"] == 200
    table.put_item.assert_called_once()


def test_put_rejects_invalid_mode():
    import tenant_env
    body = {"mode": "bogus"}
    resp = tenant_env.put_tenant_env(
        _event(method="PUT", path_params={"userId": "alice@x.com"}, body=body))
    assert resp["statusCode"] == 400


def test_delete_removes_row():
    import tenant_env
    table = MagicMock()
    with patch.object(tenant_env, "_table", return_value=table):
        resp = tenant_env.delete_tenant_env(
            _event(method="DELETE", path_params={"userId": "alice@x.com"}))
    assert resp["statusCode"] == 200
    table.delete_item.assert_called_once_with(
        Key={"userId": "__global__", "skillName": "__tenant_env_sub-alice__"})


def test_own_mode_is_keyed_by_the_verified_sub_and_ignores_the_query():
    """The chatbot's route: what is MY mode. A `userId` naming someone else is
    ignored — the key is the token's sub."""
    import tenant_env
    table = MagicMock()
    table.get_item.return_value = {"Item": {"mode": "ab-targets"}}
    ev = _event(query={"action": "tenant-env", "userId": "victim@x.com"},
                claims={"sub": "sub-me", "email": "me@x.com"})
    with patch.object(tenant_env, "_table", return_value=table):
        resp = tenant_env.get_own_tenant_env(ev)
    assert resp["statusCode"] == 200
    assert json.loads(resp["body"])["mode"] == "ab-targets"
    table.get_item.assert_called_once_with(
        Key={"userId": "__global__", "skillName": "__tenant_env_sub-me__"})


def test_own_mode_without_a_sub_is_refused():
    import tenant_env
    resp = tenant_env.get_own_tenant_env(_event(claims={"email": "me@x.com"}))
    assert resp["statusCode"] == 401


def test_own_mode_is_reachable_by_a_non_admin():
    """Every chatbot user needs their own mode, so it is answered before the
    admin gate — the admin route returned 403 to all of them."""
    import index, tenant_env
    with patch.object(tenant_env, "get_own_tenant_env",
                      return_value={"statusCode": 200, "body": "{}"}) as h:
        event = {"resource": "/sessions", "httpMethod": "GET",
                 "queryStringParameters": {"action": "tenant-env"},
                 "pathParameters": {}, "body": None,
                 "requestContext": {"authorizer": {"claims": {"sub": "s", "email": "u@x"}}}}
        resp = index.handler(event, None)
    assert resp["statusCode"] == 200
    h.assert_called_once()


def test_an_email_two_users_share_is_refused_with_409(monkeypatch):
    """Through the real resolver: picking one of two users would set the other's
    routing."""
    import index, tenant_env
    monkeypatch.undo()  # drop the stand-in resolver for this test
    monkeypatch.setenv("SKILLS_TABLE_NAME", "smarthome-skills-test")
    monkeypatch.setenv("COGNITO_USER_POOL_ID", "pool")
    cognito = MagicMock()
    cognito.list_users.return_value = {"Users": [
        {"Username": "a", "Attributes": [{"Name": "sub", "Value": "sub-a"}]},
        {"Username": "AWS-B_a", "Attributes": [{"Name": "sub", "Value": "sub-b"}]}]}
    table = MagicMock()
    with patch.object(tenant_env, "_cognito", return_value=cognito), \
         patch.object(tenant_env, "_table", return_value=table):
        resp = index.handler({
            "resource": "/skills/{userId}/{skillName}", "httpMethod": "PUT",
            "queryStringParameters": None,
            "pathParameters": {"userId": "same@x.com", "skillName": "__tenant_env__"},
            "body": '{"mode":"ab-targets"}',
            "requestContext": {"authorizer": {"claims": {
                "email": "admin@x", "cognito:groups": "admin"}}}}, None)
    assert resp["statusCode"] == 409, resp["body"]
    table.put_item.assert_not_called()


def test_index_dispatches_get_when_query_flag_set():
    import index, tenant_env
    with patch.object(tenant_env, "list_tenant_envs", return_value={"statusCode": 200, "body": "{}"}) as h:
        event = {"resource": "/skills", "httpMethod": "GET",
                 "queryStringParameters": {"tenantEnv": "1"},
                 "pathParameters": {}, "body": None,
                 "requestContext": {"authorizer": {"claims": {"email": "x@y", "cognito:groups": "admin"}}}}
        index.handler(event, None)
    h.assert_called_once()


def test_index_dispatches_put_for_tenant_env_sk():
    import index, tenant_env
    with patch.object(tenant_env, "put_tenant_env", return_value={"statusCode": 200, "body": "{}"}) as h:
        event = {"resource": "/skills/{userId}/{skillName}", "httpMethod": "PUT",
                 "queryStringParameters": None,
                 "pathParameters": {"userId": "alice@x.com", "skillName": "__tenant_env__"},
                 "body": '{"mode":"default"}',
                 "requestContext": {"authorizer": {"claims": {"email": "x@y", "cognito:groups": "admin"}}}}
        index.handler(event, None)
    h.assert_called_once()
