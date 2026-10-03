"""The front-door helpers: the workload restriction, and the read-only network field."""
import importlib.util
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.dirname(HERE)
sys.path.insert(0, SCRIPTS)

import runtime_inbound  # noqa: E402

_spec = importlib.util.spec_from_file_location("close_front_doors", os.path.join(SCRIPTS, "close-front-doors.py"))
cfd = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cfd)

GW = "arn:aws:bedrock-agentcore:us-west-2:123456789012:gateway/a2a"
JWT = {"discoveryUrl": "https://x/.well-known/openid-configuration", "allowedAudience": ["c1"],
       "customClaims": [{"inboundTokenClaimName": "cognito:groups"}]}


def test_closing_adds_the_gateway_and_keeps_every_other_field():
    out = cfd.restricted(JWT, GW, open_door=False)
    assert out["allowedWorkloadConfiguration"] == {"hostingEnvironments": [{"arn": GW}]}
    assert {k: v for k, v in out.items() if k != "allowedWorkloadConfiguration"} == JWT


def test_opening_removes_only_the_restriction():
    closed = cfd.restricted(JWT, GW, open_door=False)
    assert cfd.restricted(closed, GW, open_door=True) == JWT


def test_the_read_only_network_field_is_not_echoed_back():
    """'Agents created after 2026-06-11 cannot modify requireServiceS3Endpoint' —
    even passing back the value GetAgentRuntime returned."""
    kwargs = {"networkConfiguration": {"networkMode": "VPC", "networkModeConfig": {
        "subnets": ["s"], "securityGroups": ["g"], "requireServiceS3Endpoint": False}}}
    runtime_inbound._drop_read_only_network_fields(kwargs)
    assert kwargs["networkConfiguration"]["networkModeConfig"] == {"subnets": ["s"], "securityGroups": ["g"]}
    public = {"networkConfiguration": {"networkMode": "PUBLIC"}}
    runtime_inbound._drop_read_only_network_fields(public)
    assert public == {"networkConfiguration": {"networkMode": "PUBLIC"}}
