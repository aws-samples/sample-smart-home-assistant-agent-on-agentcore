"""The tool Lambdas carry no resource policy for the AgentCore service.

A gateway invokes a Lambda target with its own execution role, so what lets the
tools gateway reach its five functions is that role's identity policy. Until
2026-12-22 each function ALSO allowed `bedrock-agentcore.amazonaws.com` in its
resource policy, at first with no condition: a grant that names an AWS service
rather than our gateway (the confused-deputy shape), and that the service was
measured never to use. The stack is TypeScript and has no synth test, so this reads
it as text, the way `test_the_exchange_names_are_the_ones_the_stack_creates` does.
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
# Comments explain the removed grant by name; only code can grant anything.
CODE = re.sub(r"//[^\n]*", "", STACK)


def _add_permission_calls():
    """(statement id, argument text) of every `.addPermission(...)` in the stack."""
    return re.findall(r"\.addPermission\(\s*\"([^\"]+)\"\s*,\s*([^;]+?)\);", CODE, flags=re.S)


def test_no_lambda_grants_the_agentcore_service_principal():
    calls = _add_permission_calls()
    assert calls, "the stack no longer grants any Lambda permission; this test reads nothing"
    for sid, arg in calls:
        assert SERVICE not in arg and "toolsGatewayInvoke" not in arg, (
            f"addPermission({sid!r}) lets the {SERVICE} service invoke a function. A "
            "gateway uses its execution role for Lambda targets; grant the role instead")
    assert "AgentCoreGatewayInvoke" not in CODE


def test_the_service_principal_is_only_ever_a_role_trust_or_a_passrole_condition():
    """Where the stack still names the service, it is as the party that may ASSUME a
    role or be PASSED one, both of which are scoped by the role, not as a principal
    in a resource policy."""
    for m in re.finditer(re.escape(SERVICE), CODE):
        before = CODE[max(0, m.start() - 120):m.start()]
        assert "assumedBy" in before or "iam:PassedToService" in before, before[-120:]


def test_the_gateways_role_is_what_the_setup_script_grants():
    """With no resource policy, the role's identity policy is the only way in, and
    CreateGatewayTarget checks it up front. The script must grant before it adds a
    target the AgentCore CLI's own stack does not know about."""
    setup = _read("scripts", "setup-agentcore.py")
    assert 'PolicyName="ToolTargetLambdaInvoke"' in setup
    assert '"Action": "lambda:InvokeFunction"' in setup
    assert "def _ensure_gateway_can_invoke(" in setup
    assert setup.count("_ensure_gateway_can_invoke(") >= 2, "defined but never called"
