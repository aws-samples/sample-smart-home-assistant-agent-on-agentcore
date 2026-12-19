"""The two guards scripts/migrate-agentcore-projects.py puts around `agentcore migrate`:
clearing the state a rolled-back stack refactor leaves, and putting back a
gateway's policy engine when a stack update detached it."""
import importlib.util
import json
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
_spec = importlib.util.spec_from_file_location(
    "migrate_agentcore_projects", SCRIPTS / "migrate-agentcore-projects.py")
mig = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mig)

STACK = "AgentCore-sha2asecurity-default"


class _ClientError(Exception):
    pass


class _FakeCfn:
    exceptions = type("E", (), {"ClientError": _ClientError})

    def __init__(self, status, last_update_reason, resources=()):
        self.status, self.reason, self.resources = status, last_update_reason, list(resources)
        self.updates, self.waited = [], []

    def describe_stacks(self, StackName):
        return {"Stacks": [{
            "StackStatus": self.status, "Capabilities": ["CAPABILITY_NAMED_IAM"],
            "Parameters": [{"ParameterKey": "BootstrapVersion", "ParameterValue": "x"}]}]}

    def get_paginator(self, name):
        assert name == "describe_stack_events"
        outer = self

        class _P:
            def paginate(self, StackName):
                # Newest first, as the API returns them. The start of the update
                # is on the SECOND page: a stack with many resources fills the
                # first with per-resource events (the orchestrator's did).
                return [
                    {"StackEvents": [
                        {"LogicalResourceId": STACK, "ResourceStatus": outer.status},
                        {"LogicalResourceId": "SomeRuntime", "ResourceStatus": "IMPORT_FAILED"}]},
                    {"StackEvents": [
                        {"LogicalResourceId": STACK, "ResourceStatus": "UPDATE_IN_PROGRESS",
                         "ResourceStatusReason": outer.reason},
                        {"LogicalResourceId": STACK, "ResourceStatus": "UPDATE_IN_PROGRESS",
                         "ResourceStatusReason": "User Initiated"}]},
                ]

        return _P()

    def get_template(self, StackName, TemplateStage):
        return {"TemplateBody": {"Resources": {"R": {"Type": "AWS::IAM::Role"}},
                                 "Outputs": {"StackNameOutput": {"Value": STACK}}}}

    def update_stack(self, **kwargs):
        self.updates.append(kwargs)

    def get_waiter(self, name):
        outer = self

        class _W:
            def wait(self, **kwargs):
                outer.waited.append(name)

        return _W()

    def describe_stack_resources(self, StackName):
        return {"StackResources": self.resources}


def test_rollback_left_by_a_refactor_is_cleared_without_touching_a_resource():
    cf = _FakeCfn("UPDATE_ROLLBACK_COMPLETE", "Stack Refactor 8ea6944a initiated.")
    assert mig.clear_refactor_rollback(cf, STACK) is True
    (sent,) = cf.updates
    template = json.loads(sent["TemplateBody"])
    assert template["Resources"] == {"R": {"Type": "AWS::IAM::Role"}}
    assert set(template["Outputs"]) == {"StackNameOutput", "RefactorRetryMarker"}
    assert sent["Parameters"] == [{"ParameterKey": "BootstrapVersion", "UsePreviousValue": True}]
    assert sent["Capabilities"] == ["CAPABILITY_NAMED_IAM"]
    assert cf.waited == ["stack_update_complete"]


def test_rollback_left_by_a_failed_deploy_is_not_touched():
    cf = _FakeCfn("UPDATE_ROLLBACK_COMPLETE", "User Initiated")
    assert mig.clear_refactor_rollback(cf, STACK) is False
    assert cf.updates == []


def test_a_healthy_stack_is_not_touched():
    cf = _FakeCfn("UPDATE_COMPLETE", "Stack Refactor 8ea6944a initiated.")
    assert mig.clear_refactor_rollback(cf, STACK) is False
    assert cf.updates == []


class _FakeAc:
    def __init__(self, gateways):
        self.gateways = gateways

    def get_gateway(self, gatewayIdentifier):
        return dict(self.gateways[gatewayIdentifier])


ENGINE = {"arn": "arn:aws:bedrock-agentcore:r:1:policy-engine/Perms-1", "mode": "ENFORCE"}


def test_gateway_engines_reads_only_the_stacks_gateways_that_have_one():
    cf = _FakeCfn("UPDATE_COMPLETE", "", resources=[
        {"ResourceType": "AWS::BedrockAgentCore::Gateway",
         "PhysicalResourceId": "arn:aws:bedrock-agentcore:r:1:gateway/gw-with"},
        {"ResourceType": "AWS::BedrockAgentCore::Gateway", "PhysicalResourceId": "gw-without"},
        {"ResourceType": "AWS::BedrockAgentCore::Runtime", "PhysicalResourceId": "rt-1"}])
    ac = _FakeAc({"gw-with": {"policyEngineConfiguration": ENGINE}, "gw-without": {}})
    assert mig.gateway_engines(cf, ac, STACK) == {"gw-with": ENGINE}


def test_engine_detached_by_the_stack_update_is_attached_again(monkeypatch):
    calls = []
    monkeypatch.setattr(mig.runtime_inbound, "attach_policy_engine",
                        lambda ac, gid, arn, mode: calls.append((gid, arn, mode)))
    ac = _FakeAc({"gw-kept": {"policyEngineConfiguration": ENGINE}, "gw-lost": {}})
    lines = mig.restore_engines(ac, {"gw-kept": ENGINE, "gw-lost": ENGINE})
    assert calls == [("gw-lost", ENGINE["arn"], "ENFORCE")]
    assert len(lines) == 1 and "gw-lost" in lines[0] and "attached again" in lines[0]
