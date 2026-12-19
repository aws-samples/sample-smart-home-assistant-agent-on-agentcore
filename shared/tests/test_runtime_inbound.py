"""The runtime inbound helper keeps every field it was not asked to change.

`UpdateAgentRuntime` is a full PUT, and a field left out is cleared. These tests
pin the pass-through, the JWT block and the read-back check.
"""
import os
import sys

import boto3
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))), "scripts"))
import runtime_inbound as ri  # noqa: E402

AUTH = ri.jwt_authorizer("us-west-2", "us-west-2_P", ["c-a", "c-b"])


class _FakeAc:
    def __init__(self, info):
        self.info = info
        self.sent = None
        self.meta = boto3.client("bedrock-agentcore-control",
                                 region_name="us-west-2").meta

    def get_agent_runtime(self, agentRuntimeId):
        return self.info

    def update_agent_runtime(self, agentRuntimeId, **kwargs):
        self.sent = kwargs


def _info(**over):
    info = {
        "agentRuntimeId": "rt-1", "status": "READY", "platformVersion": "V2",
        "agentRuntimeArtifact": {"codeConfiguration": {"x": 1}},
        "roleArn": "arn:role", "networkConfiguration": {"networkMode": "PUBLIC"},
        "environmentVariables": {"KEEP": "1"},
        "protocolConfiguration": {"serverProtocol": "HTTP"},
        "filesystemConfigurations": [{"sessionStorage": {"mountPath": "/mnt/workspace"}}],
        "metadataConfiguration": {"requireMMDSV2": True},
        "lifecycleConfiguration": {"idleRuntimeSessionTimeout": 900},
        "requestHeaderConfiguration": {"requestHeaderAllowlist": [
            "X-Amzn-Bedrock-AgentCore-Runtime-Custom-AuthToken"]},
    }
    info.update(over)
    return info


def test_jwt_block_uses_audience_not_clients():
    jwt = AUTH["customJWTAuthorizer"]
    assert jwt["allowedAudience"] == ["c-a", "c-b"]
    assert "allowedClients" not in jwt
    assert jwt["discoveryUrl"].endswith("/us-west-2_P/.well-known/openid-configuration")


def test_jwt_block_refuses_to_be_built_empty():
    with pytest.raises(ValueError):
        ri.jwt_authorizer("us-west-2", "us-west-2_P", ["", None])


def test_update_passes_through_untouched_fields():
    ac = _FakeAc(_info())
    ri.update_runtime(ac, "rt-1", authorizer=AUTH, env_updates={"NEW": "2"})
    sent = ac.sent
    assert sent["filesystemConfigurations"][0]["sessionStorage"]["mountPath"] == "/mnt/workspace"
    assert sent["metadataConfiguration"] == {"requireMMDSV2": True}
    assert sent["lifecycleConfiguration"] == {"idleRuntimeSessionTimeout": 900}
    assert sent["environmentVariables"] == {"KEEP": "1", "NEW": "2"}
    assert "platformVersion" not in sent and "agentRuntimeId" not in sent
    assert sent["authorizerConfiguration"] == AUTH


def test_an_orchestrator_update_drops_every_user_token_header():
    """The legacy header goes, and `Authorization` is not put in its place: the
    idToken stops at the edge. An empty allowlist is left out, not sent as []."""
    ac = _FakeAc(_info())
    ri.update_runtime(ac, "rt-1", authorizer=AUTH)
    assert "requestHeaderConfiguration" not in ac.sent


def test_only_a_sub_agent_update_allowlists_authorization():
    ac = _FakeAc(_info())
    ri.update_runtime(ac, "rt-1", authorizer=AUTH, receives_bearer=True)
    assert ac.sent["requestHeaderConfiguration"] == {
        "requestHeaderAllowlist": ["Authorization"]}


def test_no_authorizer_leaves_inbound_alone():
    ac = _FakeAc(_info())
    ri.update_runtime(ac, "rt-1", authorizer=None)
    assert "authorizerConfiguration" not in ac.sent
    assert ac.sent["requestHeaderConfiguration"]["requestHeaderAllowlist"] == [
        "X-Amzn-Bedrock-AgentCore-Runtime-Custom-AuthToken"]


def test_read_back_flags_a_runtime_that_reverted_to_iam():
    problems = ri.inbound_problems(_info(), AUTH)
    assert any("AWS_IAM" in p for p in problems)
    # ...and the AWS_IAM-era token header it still allowlists is reported too.
    assert any("idToken" in p for p in problems)


def test_read_back_accepts_the_config_it_set():
    good = _info(authorizerConfiguration=AUTH)
    good.pop("requestHeaderConfiguration", None)
    assert ri.inbound_problems(good, AUTH) == []


def test_read_back_refuses_a_runtime_that_is_handed_the_idtoken():
    bad = _info(authorizerConfiguration=AUTH, requestHeaderConfiguration={
        "requestHeaderAllowlist": ["Authorization"]})
    problems = ri.inbound_problems(bad, AUTH)
    assert len(problems) == 1 and "idToken" in problems[0]


def test_read_back_catches_a_wrong_audience_or_clients():
    bad = _info(authorizerConfiguration={"customJWTAuthorizer": {
        "discoveryUrl": AUTH["customJWTAuthorizer"]["discoveryUrl"],
        "allowedAudience": ["c-a"], "allowedClients": ["c-a"]}},
        requestHeaderConfiguration={"requestHeaderAllowlist": ["Authorization"]})
    problems = ri.inbound_problems(bad, AUTH)
    assert any("allowedAudience" in p for p in problems)
    assert any("allowedClients" in p for p in problems)


def test_client_ids_include_brand_clients():
    out = {"UserPoolClientId": "p", "BrandAppClientIdAwsB": "b", "Other": "x"}
    assert ri.client_ids_from_outputs(out) == ["p", "b"]
