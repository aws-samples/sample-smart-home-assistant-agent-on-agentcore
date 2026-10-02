"""The user_id binding: schema declaration and the Cedar forbid it relies on."""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))), "scripts"))
import tool_binding as tb  # noqa: E402

GW = "arn:aws:bedrock-agentcore:us-west-2:1:gateway/g"


def test_scoped_tools_get_user_id_declared_and_others_do_not():
    tools = [
        {"name": "control_device", "inputSchema": {"type": "object",
                                                   "properties": {"device_id": {}}}},
        {"name": "discover_devices", "inputSchema": {"type": "object", "properties": {}}},
        {"name": "navigate_to_page", "inputSchema": {"type": "object", "properties": {}}},
    ]
    out = tb.with_user_id(tools)
    assert "user_id" in out[0]["inputSchema"]["properties"]
    assert "device_id" in out[0]["inputSchema"]["properties"]
    assert "user_id" in out[1]["inputSchema"]["properties"]
    assert "user_id" not in out[2]["inputSchema"]["properties"]
    # Not required: a missing user_id is denied by the forbid, not rejected by
    # schema validation before Cedar sees the call.
    assert "user_id" not in out[0]["inputSchema"].get("required", [])
    # The input list is not mutated.
    assert "user_id" not in tools[0]["inputSchema"]["properties"]


def test_prefixed_names_are_recognised():
    assert tb.is_scoped("SmartHomeDeviceQuery___query_device_state") == "query_device_state"
    assert tb.is_scoped("SmartHomeNavigation___navigate_to_page") is None


def test_sub_binding_shape():
    stmt = tb.binding_statement("T___control_device", GW, "sub")
    assert stmt.startswith("forbid(")
    assert "principal is AgentCore::OAuthUser" in stmt
    assert f'resource == AgentCore::Gateway::"{GW}"' in stmt
    # The `has` guard is mandatory or CreatePolicy fails.
    assert "context.input has user_id && context.input.user_id == principal.id" in stmt
    assert "unless" in stmt


def test_the_knowledge_base_binds_to_the_sub_like_the_device_tools():
    """An email is not unique across brands, so the KB no longer partitions by it."""
    assert tb.SCOPED_TOOLS["query_knowledge_base"] == "sub"
    stmt = tb.binding_statement("T___query_knowledge_base", GW, "sub")
    assert "context.input has user_id && context.input.user_id == principal.id" in stmt
    assert "email" not in stmt


def test_every_scoped_tool_binds_to_the_sub_and_nothing_else_is_accepted():
    assert set(tb.SCOPED_TOOLS.values()) == {"sub"}
    for identity in ("email", "username"):
        with pytest.raises(ValueError):
            tb.binding_statement("a", GW, identity)


class _Control:
    def __init__(self, existing=None, final="ACTIVE"):
        self.existing = existing or []
        self.created, self.updated = [], []
        self.final = final

    def list_policies(self, **kw):
        return {"policies": self.existing}

    def create_policy(self, **kw):
        self.created.append(kw)
        return {"policyId": f"p-{len(self.created)}"}

    def update_policy(self, **kw):
        self.updated.append(kw)

    def get_policy(self, **kw):
        return {"status": self.final, "statusReasons": ["boom"]}


def test_creates_then_updates_idempotently():
    c = _Control()
    tb.ensure_binding_policies(c, "e", GW, {"control_device": "T___control_device"},
                               "LOG_ONLY", wait=lambda e, p: "ACTIVE")
    assert c.created[0]["enforcementMode"] == "LOG_ONLY"
    assert c.created[0]["name"] == "UserIdBinding_control_device"
    c2 = _Control(existing=[{"name": "UserIdBinding_control_device", "policyId": "x"}])
    tb.ensure_binding_policies(c2, "e", GW, {"control_device": "T___control_device"},
                               "ACTIVE", wait=lambda e, p: "ACTIVE")
    assert not c2.created and c2.updated[0]["enforcementMode"] == "ACTIVE"


def test_a_failed_policy_raises_instead_of_reporting_success():
    c = _Control()
    with pytest.raises(RuntimeError, match="FAILED"):
        tb.ensure_binding_policies(c, "e", GW, {"control_device": "T___control_device"},
                                   "ACTIVE", wait=lambda e, p: "CREATE_FAILED")
