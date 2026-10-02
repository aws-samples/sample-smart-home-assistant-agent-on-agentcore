"""scripts/setup-agentcore.py's new-tool back-fill compiles through shared/tool_grants.py.

The back-fill used to replay one user's permission save through the admin Lambda.
Once saves rebuilt only the tools whose membership moved, that replay rebuilt
nothing; and a back-fill that compiled from user rows alone would drop every brand
permit and block on the next deploy. These pin that it writes the rows the layer
rules say, and policies identical to what the admin API compiles from those rows.
"""
import importlib.util
import os
import sys

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_spec = importlib.util.spec_from_file_location(
    "setup_agentcore", os.path.join(REPO, "scripts", "setup-agentcore.py"))
setup = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(setup)

import tool_grants as tg  # noqa: E402  (shared/, put on sys.path by the script)

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from tool_grants_fakes import FakeControl, FakeTable  # noqa: E402

SUB_A, SUB_B, SUB_C = "sub-a", "sub-b", "sub-c"
NEW = {"navigate_to_page": "SmartHomeNavigation"}


def _row(key, allowed=None, denied=None):
    row = {"userId": key, "skillName": "__permissions__"}
    if allowed is not None:
        row["allowedTools"] = allowed
    if denied is not None:
        row["deniedTools"] = denied
    return row


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr(tg, "_POLL_SECONDS", 0)


def _table():
    return FakeTable([
        _row("__global__", ["control_device"]),
        _row("__brand_aws-a__", ["control_device"]),
        _row("__brand_aws-b__", ["control_device"], ["navigate_to_page"]),
        _row(SUB_A, ["control_device"]),
        _row(SUB_B, None, ["control_device"]),   # holds nothing of their own
        _row(SUB_C, ["control_device", "navigate_to_page"]),
    ])


def test_new_tools_reach_the_layers_that_hold_the_gateway_tools_and_no_others():
    table = _table()
    assert setup._grant_new_tools(FakeControl(), "gw-tools", table, NEW) is True
    assert "navigate_to_page" in table.row("__brand_aws-a__")["allowedTools"]
    assert "navigate_to_page" in table.row(SUB_A)["allowedTools"]
    # Not the platform (it reaches everyone), not a brand that denies it, not a
    # user who holds nothing of their own.
    assert table.row("__global__")["allowedTools"] == ["control_device"]
    assert table.row("__brand_aws-b__")["allowedTools"] == ["control_device"]
    assert "allowedTools" not in table.row(SUB_B)


def test_the_policies_are_the_ones_the_admin_api_compiles_from_the_same_rows():
    table, control = _table(), FakeControl()
    setup._grant_new_tools(control, "gw-tools", table, NEW)
    rows = tg.scan_rows(table)
    gw = control.get_gateway("gw-tools")["gatewayArn"]
    layers = tg.layers_for("navigate_to_page", rows)
    action = "SmartHomeNavigation___navigate_to_page"
    assert control.by_name("ToolPolicy_navigate_to_page")["statement"] == \
        tg.permit_statement(layers, action, gw)
    assert control.by_name("ToolBlock_navigate_to_page")["statement"] == \
        tg.forbid_statement(layers, action, gw)
    permit = control.by_name("ToolPolicy_navigate_to_page")["statement"]
    assert 'principal.getTag("brand") == "aws-a"' in permit
    assert 'principal.getTag("brand") == "aws-b"' not in permit


def test_a_policy_that_fails_to_attach_is_reported(capsys):
    table, control = _table(), FakeControl()
    control.outcome["ToolPolicy_navigate_to_page"] = ("CREATE_FAILED", ["no InvokeGateway"])
    assert setup._grant_new_tools(control, "gw-tools", table, NEW) is False
    assert "VERIFY FAIL: ToolPolicy_navigate_to_page is CREATE_FAILED" in capsys.readouterr().out


def test_no_engine_attached_writes_the_rows_and_no_policy(capsys):
    table, control = _table(), FakeControl()
    control.get_gateway = lambda gatewayIdentifier: {"gatewayArn": "arn:gw"}
    assert setup._grant_new_tools(control, "gw-tools", table, NEW) is True
    assert control.writes() == []
    assert "No policy engine is attached" in capsys.readouterr().out


def test_a_second_run_changes_nothing():
    table, control = _table(), FakeControl()
    setup._grant_new_tools(control, "gw-tools", table, NEW)
    rows_before, writes_before = dict(table.items), len(control.writes())
    assert setup._grant_new_tools(control, "gw-tools", table, NEW) is True
    assert len(control.writes()) == writes_before
    assert {k: v.get("allowedTools") for k, v in table.items.items()} == \
        {k: v.get("allowedTools") for k, v in rows_before.items()}
