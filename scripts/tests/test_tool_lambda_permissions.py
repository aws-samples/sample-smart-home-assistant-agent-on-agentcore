"""The tool Lambdas' resource policies: never a bare service principal.

`Principal: {"Service": "bedrock-agentcore.amazonaws.com"}` with no condition names
an AWS service, not our gateway: whatever that service does on anyone's behalf may
invoke the function. The five Lambdas behind the tools gateway carried exactly that
until 2026-12-22. The stack is TypeScript and has no synth test, so this reads it as
text, the way `test_the_exchange_names_are_the_ones_the_stack_creates` does.
"""
import os
import re

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
SERVICE = "bedrock-agentcore.amazonaws.com"


def _read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as fh:
        return fh.read()


STACK = _read("cdk", "lib", "smarthome-stack.ts")


def _add_permission_calls():
    """(statement id, argument text) of every `.addPermission(...)` in the stack."""
    return re.findall(r"\.addPermission\(\s*\"([^\"]+)\"\s*,\s*([^;]+?)\);", STACK, flags=re.S)


def test_no_lambda_permission_names_the_service_without_a_source():
    calls = _add_permission_calls()
    assert calls, "the stack no longer grants any Lambda permission; this test reads nothing"
    for sid, arg in calls:
        if SERVICE in arg:
            assert "sourceArn" in arg and "sourceAccount" in arg, (
                f"addPermission({sid!r}) lets the whole {SERVICE} service invoke the "
                "function; bind it with sourceAccount and sourceArn")


def test_the_five_tool_lambdas_share_the_one_bounded_grant():
    shared = [sid for sid, arg in _add_permission_calls() if arg.strip() == "toolsGatewayInvoke"]
    assert len(shared) == 5, shared
    block = STACK[STACK.index("const toolsGatewayInvoke"):]
    block = block[:block.index("};")]
    assert SERVICE in block
    assert "sourceAccount: cdk.Aws.ACCOUNT_ID" in block
    assert re.search(r"sourceArn: `arn:aws:bedrock-agentcore:\$\{cdk\.Aws\.REGION\}:"
                     r"\$\{cdk\.Aws\.ACCOUNT_ID\}:gateway/smarthome-smarthomegateway-\*`", block)


def test_the_source_pattern_is_the_gateway_the_setup_script_creates():
    """The gateway is created after the stack, so the stack names it by pattern: the
    AgentCore project name, the gateway's name in lower case, a random suffix. A
    rename on either side would leave a condition that matches nothing."""
    setup = _read("scripts", "setup-agentcore.py")
    assert "agentcore add gateway --name SmartHomeGateway " in setup
    assert f"gateway/smarthome-{'SmartHomeGateway'.lower()}-*" in STACK
