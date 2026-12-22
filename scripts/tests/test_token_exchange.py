"""Token exchange: the settings and shapes every writer shares, and that they are one-way."""
import inspect
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import runtime_inbound  # noqa: E402
import token_exchange as tx  # noqa: E402

OUT = {"OboAudienceTools": "smarthome-tools", "OboAudienceA2a": "smarthome-a2a",
       "OboAudienceAgents": "smarthome-agents", "OboAgentClientId": "agent-c",
       "OboA2aGatewayClientId": "gw-c", "OboSubAgentClientId": "sub-c"}
S = tx.settings(OUT)
JWT = {"discoveryUrl": "https://x/.well-known/openid-configuration", "allowedAudience": ["app1"],
       "customClaims": [{"inboundTokenClaimName": "cognito:groups"}]}


def test_settings_come_from_the_stack_outputs():
    assert S == tx.Settings("smarthome-tools", "smarthome-a2a", "smarthome-agents",
                            "agent-c", "gw-c", "sub-c")


def test_a_stack_without_the_outputs_is_an_error_not_a_mode():
    """There is no "exchange off": the agents have no other source of identity."""
    with pytest.raises(tx.NotProvisioned, match="OboAudienceTools"):
        tx.settings({"UserPoolId": "p"})


def test_a_half_provisioned_stack_is_an_error_too():
    with pytest.raises(tx.NotProvisioned, match="OboSubAgentClientId"):
        tx.settings({k: v for k, v in OUT.items() if k != "OboSubAgentClientId"})


def test_no_writer_has_a_switch_back_to_the_idtoken():
    """The rollback switches are gone by name; a new one should have to be argued for."""
    assert not hasattr(tx, "FORWARD_IDTOKEN_ENV")
    assert list(inspect.signature(tx.settings).parameters) == ["cdk_out"]
    # `gateway_arn` narrows the door further (to the gateway itself); it has no value
    # that widens it back to a browser-held token.
    assert list(inspect.signature(tx.sub_agent_authorizer).parameters) == [
        "jwt", "s", "gateway_arn"]
    assert list(inspect.signature(tx.gateway_audiences).parameters) == ["s", "kind"]
    assert list(inspect.signature(tx.a2a_target_credentials).parameters) == ["s", "provider_arn"]
    for fn in (runtime_inbound.update_runtime, runtime_inbound.inbound_problems,
               runtime_inbound.verify_inbound):
        assert "forward_user_token" not in inspect.signature(fn).parameters
    scripts = os.path.dirname(HERE)
    for name in ("setup-obo.py", "restore-text-runtime-config.py", "setup-agentcore.py"):
        with open(os.path.join(scripts, name), encoding="utf-8") as fh:
            text = fh.read()
        for switch in ("add_argument(\"--accept-idtoken\"", "\"--unlock\"",
                       "add_argument(\"--targets\"", "forward_user_token",
                       "os.environ.get(\"SMARTHOME_FORWARD_IDTOKEN"):
            assert switch not in text, (name, switch)


def test_each_runtime_trusts_only_the_client_that_mints_what_it_reads():
    orch, sub = tx.orchestrator_env(S), tx.sub_agent_env(S)
    assert orch["OBO_PROVIDER"] == tx.AGENT_PROVIDER and orch["OBO_CLIENT_IDS"] == "agent-c"
    assert sub["OBO_PROVIDER"] == tx.SUB_AGENT_PROVIDER and sub["OBO_CLIENT_IDS"] == "gw-c"
    assert sub["OBO_AUD_SELF"] == "smarthome-agents" and "OBO_AUD_A2A" not in sub
    assert set(orch) | set(sub) <= set(tx.ENV_KEYS)


def test_a_sub_agents_door_takes_only_the_gateways_token():
    out = tx.sub_agent_authorizer(JWT, S)
    assert out["allowedAudience"] == ["smarthome-agents"]
    assert out["allowedClients"] == ["gw-c"]
    assert out["customClaims"] == JWT["customClaims"] and out["discoveryUrl"] == JWT["discoveryUrl"]
    assert JWT["allowedAudience"] == ["app1"]  # not modified


def test_a_door_that_took_idtokens_is_closed_by_the_next_write():
    """Whatever it held (app clients, both, a stale client), the result is the same."""
    for before in ({**JWT, "allowedAudience": ["app1", "app2"]},
                   {**JWT, "allowedAudience": ["app1", "smarthome-agents"]},
                   {**JWT, "allowedAudience": ["smarthome-agents"], "allowedClients": ["old"]}):
        assert tx.sub_agent_authorizer(before, S) == {
            **JWT, "allowedAudience": ["smarthome-agents"], "allowedClients": ["gw-c"]}


GW_ARN = "arn:aws:bedrock-agentcore:us-west-2:123:gateway/smarthome-a2a-gw-abc"


def test_a_door_is_pinned_to_the_gateway_that_fronts_it():
    """`allowedClients` says who minted the token; this says who must present it."""
    out = tx.sub_agent_authorizer(JWT, S, GW_ARN)
    assert out == {**JWT, "allowedAudience": ["smarthome-agents"], "allowedClients": ["gw-c"],
                   "allowedWorkloadConfiguration": {"hostingEnvironments": [{"arn": GW_ARN}]}}
    assert "allowedWorkloadConfiguration" not in JWT  # not modified


def test_the_pin_is_rewritten_not_merged():
    """A door pinned to a gateway that no longer exists refuses every delegation, so
    the write names THE gateway rather than adding it to whatever was there."""
    stale = {**JWT, "allowedWorkloadConfiguration": {
        "hostingEnvironments": [{"arn": GW_ARN + "-old"}], "workloadIdentities": ["x"]}}
    assert tx.sub_agent_authorizer(stale, S, GW_ARN)["allowedWorkloadConfiguration"] == \
        tx.gateway_only(GW_ARN)


def test_without_a_gateway_the_door_carries_no_pin_at_all():
    """Fresh install: the sub-agents are deployed before the gateway exists. A pin
    copied from the last read would name something this writer never chose."""
    stale = {**JWT, "allowedWorkloadConfiguration": tx.gateway_only(GW_ARN)}
    assert "allowedWorkloadConfiguration" not in tx.sub_agent_authorizer(stale, S)
    with pytest.raises(ValueError):
        tx.gateway_only("")


def test_the_pin_has_one_shape_in_both_modules_that_write_or_judge_it():
    """`scripts/` writes the door, `shared/` judges it and publishes it; neither can
    import the other. A drift here is a door the deploy writes and the check rejects."""
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(HERE)), "shared"))
    import a2a_conformance
    assert tx.gateway_only(GW_ARN) == a2a_conformance.gateway_only(GW_ARN)
    assert a2a_conformance.pinned_gateways(tx.sub_agent_authorizer(JWT, S, GW_ARN)) == \
        ([GW_ARN], [])


def test_the_door_summary_says_when_no_gateway_is_pinned():
    assert "smarthome-a2a-gw-abc" in tx.door_summary(tx.sub_agent_authorizer(JWT, S, GW_ARN))
    assert "ANY caller" in tx.door_summary(tx.sub_agent_authorizer(JWT, S))


def test_gateways_behind_the_entry_points_take_their_exchange_audience_only():
    assert tx.gateway_audiences(S, "tools") == ["smarthome-tools"]
    assert tx.gateway_audiences(S, "a2a") == ["smarthome-a2a"]
    with pytest.raises(ValueError):
        tx.gateway_audiences(S, "agents")


def test_a_target_exchanges_the_orchestrators_access_token_and_nothing_else():
    arn = "arn:aws:bedrock-agentcore:us-west-2:1:token-vault/default/oauth2credentialprovider/p"
    creds = tx.a2a_target_credentials(S, arn)
    oauth = creds[0]["credentialProvider"]["oauthCredentialProvider"]
    assert oauth["providerArn"] == arn and oauth["grantType"] == "TOKEN_EXCHANGE"
    assert oauth["customParameters"] == {
        "subject_token_type": "urn:ietf:params:oauth:token-type:access_token",
        "audience": "smarthome-agents"}
    assert tx.target_mode(creds) == tx.EXCHANGING == "exchange:access_token"
    with pytest.raises(ValueError):
        tx.a2a_target_credentials(S, "")


def test_target_mode_still_reads_the_states_it_no_longer_writes():
    """setup-obo.py has to recognise a passthrough or id_token target to convert it."""
    assert tx.target_mode([{"credentialProviderType": "JWT_PASSTHROUGH"}]) == "passthrough"
    id_subject = [{"credentialProviderType": "OAUTH", "credentialProvider": {
        "oauthCredentialProvider": {"grantType": "TOKEN_EXCHANGE", "customParameters": {
            "subject_token_type": "urn:ietf:params:oauth:token-type:id_token"}}}}]
    assert tx.target_mode(id_subject) == "exchange:id_token"
    assert tx.target_mode([{"credentialProviderType": "GATEWAY_IAM_ROLE"}]) == "other"
    assert tx.target_mode(None) == "other"


def test_a_role_reaches_its_own_provider_and_identities_only():
    wi = ["arn:aws:bedrock-agentcore:us-west-2:1:workload-identity-directory/default/workload-identity/b",
          "arn:aws:bedrock-agentcore:us-west-2:1:workload-identity-directory/default/workload-identity/a"]
    doc = tx.role_policy("us-west-2", "1", wi, tx.AGENT_PROVIDER, "arn:secret")
    exchange, secret = doc["Statement"]
    assert exchange["Action"] == ["bedrock-agentcore:GetResourceOauth2Token"]
    assert sorted(wi) == [r for r in exchange["Resource"] if "/workload-identity/" in r]
    providers = [r for r in exchange["Resource"] if "oauth2credentialprovider" in r]
    assert providers == [f"arn:aws:bedrock-agentcore:us-west-2:1:token-vault/default/"
                         f"oauth2credentialprovider/{tx.AGENT_PROVIDER}"]
    assert not any("*" in r for r in exchange["Resource"])
    assert secret == {"Sid": "ReadOwnExchangeClientSecret", "Effect": "Allow",
                      "Action": "secretsmanager:GetSecretValue", "Resource": "arn:secret"}


def test_only_a_gateway_turns_an_inbound_token_into_a_workload_token():
    doc = tx.role_policy("us-west-2", "1", ["arn:wi"], tx.GATEWAY_PROVIDER, "arn:secret",
                         for_gateway=True)
    assert "bedrock-agentcore:GetWorkloadAccessTokenForJWT" in doc["Statement"][0]["Action"]


# --- the header allowlist and its read-back --------------------------------

AUTH = {"customJWTAuthorizer": {"discoveryUrl": "d", "allowedAudience": ["app1"]}}


def _info(allow):
    info = {"status": "READY", "authorizerConfiguration": AUTH}
    if allow is not None:
        info["requestHeaderConfiguration"] = {"requestHeaderAllowlist": allow}
    return info


def test_an_orchestrator_runtime_never_allowlists_a_bearer_header():
    legacy = "X-Amzn-Bedrock-AgentCore-Runtime-Custom-AuthToken"
    assert runtime_inbound.header_allowlist(None) == []
    assert runtime_inbound.header_allowlist(["Authorization"]) == []
    assert runtime_inbound.header_allowlist(["X-Other", legacy, "authorization"]) == ["X-Other"]


def test_only_a_sub_agent_keeps_authorization_for_the_gateways_derived_token():
    legacy = "X-Amzn-Bedrock-AgentCore-Runtime-Custom-AuthToken"
    assert runtime_inbound.header_allowlist(None, receives_bearer=True) == ["Authorization"]
    assert runtime_inbound.header_allowlist(["X-Other", legacy, "authorization"],
                                            receives_bearer=True) == ["Authorization", "X-Other"]


def test_read_back_fails_when_the_container_would_be_handed_the_idtoken():
    problems = runtime_inbound.inbound_problems(_info(["Authorization"]), AUTH)
    assert len(problems) == 1 and "handed the user's idToken" in problems[0]
    legacy = "x-amzn-bedrock-agentcore-runtime-custom-authtoken"
    assert len(runtime_inbound.inbound_problems(_info([legacy]), AUTH)) == 1
    assert runtime_inbound.inbound_problems(_info(None), AUTH) == []
    assert runtime_inbound.inbound_problems(_info(["X-Other"]), AUTH) == []


class _FakeControl:
    """UpdateAgentRuntime's input members, and a record of what was sent."""

    class meta:  # noqa: N801
        class service_model:  # noqa: N801
            @staticmethod
            def operation_model(_name):
                class shape:  # noqa: N801
                    members = ["agentRuntimeId", "roleArn", "environmentVariables",
                               "authorizerConfiguration", "requestHeaderConfiguration"]
                return type("op", (), {"input_shape": shape})

    def __init__(self):
        self.sent = None

    def update_agent_runtime(self, **kwargs):
        self.sent = kwargs


def _runtime(allow):
    return {**_info(allow), "roleArn": "r",
            "environmentVariables": {"KEEP": "1", "OBO_PROVIDER": "old", "OBO_AUD_A2A": "x"}}


def test_the_update_takes_authorization_off_and_sends_no_empty_allowlist():
    ac = _FakeControl()
    runtime_inbound.update_runtime(ac, "rt", authorizer=AUTH, info=_runtime(["Authorization"]))
    assert "requestHeaderConfiguration" not in ac.sent
    assert ac.sent["authorizerConfiguration"] == AUTH


def test_the_update_keeps_other_headers_and_existing_env():
    ac = _FakeControl()
    runtime_inbound.update_runtime(ac, "rt", authorizer=AUTH,
                                   info=_runtime(["Authorization", "X-Other"]),
                                   env_updates={"OBO_PROVIDER": "new"})
    assert ac.sent["requestHeaderConfiguration"] == {"requestHeaderAllowlist": ["X-Other"]}
    assert ac.sent["environmentVariables"] == {"KEEP": "1", "OBO_PROVIDER": "new",
                                               "OBO_AUD_A2A": "x"}


def test_a_sub_agent_update_keeps_its_bearer_header():
    ac = _FakeControl()
    runtime_inbound.update_runtime(ac, "rt", authorizer=AUTH, info=_runtime(None),
                                   receives_bearer=True)
    assert ac.sent["requestHeaderConfiguration"] == {"requestHeaderAllowlist": ["Authorization"]}


def test_without_an_authorizer_the_allowlist_is_left_alone():
    ac = _FakeControl()
    runtime_inbound.update_runtime(ac, "rt", authorizer=None, info=_runtime(["X-Other"]))
    assert ac.sent["requestHeaderConfiguration"] == {"requestHeaderAllowlist": ["X-Other"]}


def test_exchange_only_is_read_from_the_live_authorizer():
    assert tx.exchange_only(["smarthome-tools"], ["app1", "app2"])
    assert not tx.exchange_only(["app1", "smarthome-tools"], ["app1", "app2"])   # migration state
    assert not tx.exchange_only(["app1"], ["app1", "app2"])                       # an entry gateway
    assert not tx.exchange_only([], ["app1"])                                     # not set up yet


def test_the_update_drops_the_app_client_list_nothing_reads_any_more():
    ac = _FakeControl()
    info = _runtime(None)
    info["environmentVariables"]["COGNITO_APP_CLIENT_IDS"] = "app1,app2"
    runtime_inbound.update_runtime(ac, "rt", authorizer=AUTH, info=info,
                                   overrides={"environmentVariables": {
                                       "KEEP": "1", "COGNITO_APP_CLIENT_ID": "app1"}})
    assert ac.sent["environmentVariables"] == {"KEEP": "1"}


# ---------------------------------------------------------------------------
# lock_door: the one writer of a sub-agent's door on an existing runtime
# ---------------------------------------------------------------------------

class _LiveRuntime(_FakeControl):
    """A runtime that applies what it is sent, the way the service does (a full PUT:
    a field left out of the update is gone afterwards)."""

    def __init__(self, jwt, allow=("Authorization",), lose_header=False):
        super().__init__()
        self.info = {"status": "READY", "roleArn": "r", "environmentVariables": {},
                     "authorizerConfiguration": {"customJWTAuthorizer": dict(jwt)}}
        if allow:
            self.info["requestHeaderConfiguration"] = {"requestHeaderAllowlist": list(allow)}
        self.lose_header = lose_header

    def get_agent_runtime(self, agentRuntimeId):
        return dict(self.info)

    def update_agent_runtime(self, **kwargs):
        super().update_agent_runtime(**kwargs)
        self.info = {"status": "READY", **{k: v for k, v in kwargs.items()
                                           if k != "agentRuntimeId"}}
        if self.lose_header:
            self.info.pop("requestHeaderConfiguration", None)


ENTRY = {"agent": "energy-optimization", "runtimeId": "rt"}


def _lock(ac, apply, gateway=None):
    import exchange_ops
    return exchange_ops.lock_door(ac, ENTRY, S, GW_ARN if gateway is None else gateway, apply)


def test_a_dry_run_says_what_would_change_and_sends_nothing():
    ac = _LiveRuntime(tx.sub_agent_authorizer(JWT, S))
    line = _lock(ac, apply=False)
    assert "would be locked" in line and "ANY caller" in line and "smarthome-a2a-gw-abc" in line
    assert ac.sent is None


def test_locking_pins_the_gateway_and_keeps_the_bearer_header():
    ac = _LiveRuntime(tx.sub_agent_authorizer(JWT, S))
    assert "now locked" in _lock(ac, apply=True)
    assert ac.sent["authorizerConfiguration"] == {
        "customJWTAuthorizer": tx.sub_agent_authorizer(JWT, S, GW_ARN)}
    assert ac.sent["requestHeaderConfiguration"] == {"requestHeaderAllowlist": ["Authorization"]}


def test_a_locked_door_is_left_alone():
    """Every update costs the agent a few minutes of refused delegations."""
    ac = _LiveRuntime(tx.sub_agent_authorizer(JWT, S, GW_ARN))
    assert "already locked" in _lock(ac, apply=True)
    assert ac.sent is None


def test_a_door_that_lost_its_bearer_header_is_an_error_not_a_success():
    """Measured 2026-12-21: an update that dropped `Authorization` from the allowlist
    left the door correct and the agent answering HTTP 200 "no skill grant" to every
    delegation. The door reading back right is not enough to call it locked."""
    ac = _LiveRuntime(tx.sub_agent_authorizer(JWT, S), lose_header=True)
    with pytest.raises(RuntimeError, match="Authorization"):
        _lock(ac, apply=True)


def test_the_read_only_network_field_is_not_echoed_back():
    """'Agents created after 2026-06-11 cannot modify requireServiceS3Endpoint' —
    even passing back the value GetAgentRuntime returned. Every door update goes
    through this, and one of the ten sub-agents (user-files) is a VPC runtime."""
    kwargs = {"networkConfiguration": {"networkMode": "VPC", "networkModeConfig": {
        "subnets": ["s"], "securityGroups": ["g"], "requireServiceS3Endpoint": False}}}
    runtime_inbound._drop_read_only_network_fields(kwargs)
    assert kwargs["networkConfiguration"]["networkModeConfig"] == {"subnets": ["s"], "securityGroups": ["g"]}
    public = {"networkConfiguration": {"networkMode": "PUBLIC"}}
    runtime_inbound._drop_read_only_network_fields(public)
    assert public == {"networkConfiguration": {"networkMode": "PUBLIC"}}
