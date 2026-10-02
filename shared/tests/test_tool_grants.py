"""Tool grants in three layers and the Cedar they compile to (shared/tool_grants.py).

The statement text is pinned exactly: the admin API, the deploy back-fill and the
migration all write through this module, and a statement that drifts in any one of
them is a grant that silently stops matching.
"""
import itertools
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import tool_grants as tg  # noqa: E402

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from tool_grants_fakes import ApiError, FakeControl, FakeTable  # noqa: E402

ACTION = "SmartHomeDeviceControl___control_device"
GW = "arn:aws:bedrock-agentcore:us-west-2:1:gateway/gw-tools"
SUB_A = "11111111-aaaa-4000-8000-000000000001"
SUB_B = "22222222-bbbb-4000-8000-000000000002"

HEAD_PERMIT = (
    'permit(\n'
    '  principal,\n'
    f'  action == AgentCore::Action::"{ACTION}",\n'
    f'  resource == AgentCore::Gateway::"{GW}"\n'
    ') when {\n'
)
HEAD_FORBID = (
    'forbid(\n'
    '  principal is AgentCore::OAuthUser,\n'
    f'  action == AgentCore::Action::"{ACTION}",\n'
    f'  resource == AgentCore::Gateway::"{GW}"\n'
    ') when {\n'
)


def _row(key, allowed=None, denied=None):
    row = {"userId": key, "skillName": "__permissions__"}
    if allowed is not None:
        row["allowedTools"] = allowed
    if denied is not None:
        row["deniedTools"] = denied
    return row


def _permit(rows, tool="control_device"):
    return tg.permit_statement(tg.layers_for(tool, rows), ACTION, GW)


def _forbid(rows, tool="control_device"):
    return tg.forbid_statement(tg.layers_for(tool, rows), ACTION, GW)


# --- statements --------------------------------------------------------------

def test_a_platform_grant_permits_every_signed_in_user():
    assert _permit([_row("__global__", ["control_device"])]) == (
        HEAD_PERMIT + "  (principal is AgentCore::OAuthUser)\n};")


def test_a_brand_grant_reads_the_brand_tag_behind_hasTag():
    stmt = _permit([_row("__brand_aws-b__", ["control_device"]),
                    _row("__brand_aws-a__", ["control_device"])])
    assert stmt == HEAD_PERMIT + (
        '  ((principal is AgentCore::OAuthUser) && principal.hasTag("brand") && '
        '(principal.getTag("brand") == "aws-a" || principal.getTag("brand") == "aws-b"))\n'
        '};')


def test_a_user_grant_keeps_the_entity_type_guard_and_the_iam_alternative():
    """Without the `principal is` guard the policy fails to attach
    (UnauthenticatedUser has no `id`) while CreatePolicy still returns 200."""
    stmt = _permit([_row(SUB_B, ["control_device"]), _row(SUB_A, ["control_device"])])
    assert stmt == HEAD_PERMIT + (
        '  (((principal is AgentCore::OAuthUser) || (principal is AgentCore::IamEntity)) &&\n'
        f'   ((principal.id) == "{SUB_A}" || (principal.id) == "{SUB_B}"))\n'
        '};')


def test_every_layer_that_allows_is_one_alternative_of_one_permit():
    stmt = _permit([
        _row("__global__", ["control_device"]),
        _row("__brand_aws-a__", ["control_device"]),
        _row(SUB_A, ["control_device"]),
    ])
    assert stmt == HEAD_PERMIT + (
        '  (principal is AgentCore::OAuthUser) ||\n'
        '  ((principal is AgentCore::OAuthUser) && principal.hasTag("brand") && '
        '(principal.getTag("brand") == "aws-a")) ||\n'
        '  (((principal is AgentCore::OAuthUser) || (principal is AgentCore::IamEntity)) &&\n'
        f'   ((principal.id) == "{SUB_A}"))\n'
        '};')


def test_denials_by_brand_and_by_user_are_one_forbid():
    stmt = _forbid([
        _row("__brand_aws-b__", ["navigate_to_page"], ["control_device"]),
        _row(SUB_A, [], ["control_device"]),
    ])
    assert stmt == HEAD_FORBID + (
        '  (principal.hasTag("brand") && (principal.getTag("brand") == "aws-b")) ||\n'
        f'  ((principal.id) == "{SUB_A}")\n'
        '};')


def test_a_denial_does_not_leak_into_the_permit_and_a_grant_not_into_the_forbid():
    rows = [_row("__brand_aws-a__", ["control_device"]),
            _row(SUB_A, None, ["control_device"])]
    assert SUB_A not in _permit(rows)
    assert "aws-a" not in _forbid(rows)


def test_nothing_allowed_is_no_permit_and_nothing_denied_is_no_forbid():
    """No permit at all is default-deny; no forbid is the forbid deleted."""
    rows = [_row("__global__", ["discover_devices"]), _row(SUB_A, ["discover_devices"])]
    assert _permit(rows) == ""
    assert _forbid(rows) == ""
    assert _permit([]) == "" and _forbid([]) == ""


def test_the_platform_layer_cannot_deny():
    """Nothing sits beneath the platform; its deniedTools would forbid everyone."""
    assert _forbid([_row("__global__", [], ["control_device"])]) == ""


# --- reading the layers -------------------------------------------------------

@pytest.mark.parametrize("key", [
    "__system__", "default", "", "__brand_AWS_A__", "__brand___", "__erp_owner__",
    "alice@example.com", 'sub"injected', "sub\\x",
])
def test_rows_that_are_no_layer_are_skipped(key):
    """A scan of the whole sort key is passed in as it comes; `__system__` or an
    email in `principal.id` would be a grant that matches nobody (or worse)."""
    layers = tg.layers_for("control_device", [_row(key, ["control_device"], ["control_device"])])
    assert layers == tg.ToolLayers()


def test_rows_of_another_sort_key_are_skipped():
    row = {"userId": SUB_A, "skillName": "__a2a_permissions__", "allowedTools": ["control_device"]}
    assert tg.layers_for("control_device", [row]) == tg.ToolLayers()


def test_a_dynamodb_set_reads_like_a_list():
    layers = tg.layers_for("control_device", [_row(SUB_A, {"control_device", "x"})])
    assert layers.users == (SUB_A,)


def test_layers_name_brands_by_id_and_users_by_sub():
    layers = tg.layers_for("t", [
        _row("__global__", ["t"]), _row("__brand_aws-a__", ["t"], []),
        _row("__brand_aws-b__", [], ["t"]), _row(SUB_A, ["t"]), _row(SUB_B, None, ["t"]),
    ])
    assert layers == tg.ToolLayers(True, ("aws-a",), (SUB_A,), ("aws-b",), (SUB_B,))


def test_effective_is_allowed_by_any_layer_minus_brand_or_user_denials():
    platform = _row("__global__", ["kb"])
    brand = _row("__brand_aws-a__", ["control_device", "discover_devices"], ["kb"])
    user = _row(SUB_A, ["WebSearch"], ["discover_devices"])
    assert tg.effective(platform, brand, user) == ["WebSearch", "control_device"]
    assert tg.effective(platform, brand) == ["control_device", "discover_devices"]
    assert tg.effective(platform) == ["kb"]
    assert tg.effective() == []


def test_a_denial_beats_the_users_own_grant():
    brand = _row("__brand_aws-a__", [], ["control_device"])
    user = _row(SUB_A, ["control_device"])
    assert tg.effective(None, brand, user) == []


def test_a_platform_denial_takes_nothing_away():
    assert tg.effective(_row("__global__", ["kb"], ["kb"])) == ["kb"]


def test_only_tools_whose_membership_moved_change_and_only_their_kind():
    old = _row(SUB_A, ["a", "b"], ["c"])
    new = _row(SUB_A, ["b", "d"], ["c", "e"])
    assert tg.changes(old, new) == {"a": {"permit"}, "d": {"permit"}, "e": {"block"}}
    assert tg.changes(old, old) == {}
    assert tg.changes(None, _row(SUB_A, ["a"], ["a"])) == {"a": {"permit", "block"}}


def test_tools_named_lists_every_tool_any_layer_mentions():
    rows = [_row("__brand_aws-a__", ["a"], ["b"]), _row(SUB_A, ["c"]),
            _row("__system__", ["zzz"])]
    assert tg.tools_named(rows) == ["a", "b", "c"]


@pytest.mark.parametrize("wanted,existing,action", [
    ("permit(...)", "", "create"), ("permit(...)", "p-1", "update"),
    ("", "p-1", "delete"), ("", "", "none"),
])
def test_plan(wanted, existing, action):
    assert tg.plan(wanted, existing) == action


def test_names_and_rows():
    assert tg.policy_name("my-tool", "permit") == "ToolPolicy_my_tool"
    assert tg.policy_name("WebSearch", "block") == "ToolBlock_WebSearch"
    assert tg.system_sk("control_device", "permit") == "__tool_policy_control_device__"
    assert tg.system_sk("control_device", "block") == "__tool_block_control_device__"


# --- writing, against fakes -----------------------------------------------------

def _target(control, tool="control_device"):
    return tg.Target(tool=tool, action_name=f"SmartHomeDeviceControl___{tool}",
                     gateway_arn=GW, engine_id="eng-1", control=control, region="us-west-2")


def _rebuild(table, control, kinds=tg.KINDS, tool="control_device", timeout=20.0):
    clock = itertools.count().__next__  # one "second" per reading
    return tg.rebuild(table, [(_target(control, tool), set(kinds))], tg.scan_rows(table),
                      now="2026-10-02T00:00:00Z", timeout=timeout,
                      sleep=lambda s: None, clock=clock)


def test_rebuild_writes_the_permit_and_the_forbid_and_records_them_active():
    table = FakeTable([_row("__brand_aws-a__", ["control_device"]),
                       _row(SUB_A, None, ["control_device"])])
    control = FakeControl()
    assert _rebuild(table, control) == []
    assert control.writes() == [("create", "ToolPolicy_control_device"),
                                ("create", "ToolBlock_control_device")]
    permit, block = table.system("control_device", "permit"), table.system("control_device", "block")
    assert permit["status"] == block["status"] == "ACTIVE"
    assert control.policies[permit["policyId"]]["statement"] == _permit(tg.scan_rows(table))
    assert control.policies[block["policyId"]]["statement"] == _forbid(tg.scan_rows(table))
    assert "—" not in control.policies[block["policyId"]]["description"]


def test_a_policy_that_ends_failed_is_a_failure_with_its_reason():
    """The permissions API used to answer 200 while the Cedar attach had failed."""
    table = FakeTable([_row(SUB_A, ["control_device"])])
    control = FakeControl()
    control.outcome["ToolPolicy_control_device"] = (
        "CREATE_FAILED", ["Insufficient permissions to call gateway"])
    failures = _rebuild(table, control, kinds={"permit"})
    assert failures == [{"tool": "control_device", "policy": "ToolPolicy_control_device",
                         "status": "CREATE_FAILED",
                         "reason": "Insufficient permissions to call gateway"}]
    assert table.system("control_device", "permit")["status"] == "CREATE_FAILED"
    # ...and it is remembered, so re-sending the same save retries it.
    assert tg.unsettled(table) == {"control_device": {"permit"}}


def test_a_retry_after_a_failure_updates_the_policy_and_clears_the_mark():
    table = FakeTable([_row(SUB_A, ["control_device"])])
    control = FakeControl()
    control.outcome["ToolPolicy_control_device"] = ("CREATE_FAILED", ["boom"])
    _rebuild(table, control, kinds={"permit"})
    control.outcome.clear()
    assert _rebuild(table, control, kinds={"permit"}) == []
    assert control.writes()[-1] == ("update", "ToolPolicy_control_device")
    assert tg.unsettled(table) == {}


def test_a_settling_policy_is_waited_for_before_it_is_updated():
    table = FakeTable([_row(SUB_A, ["control_device"])])
    control = FakeControl()
    _rebuild(table, control, kinds={"permit"})
    pid = table.system("control_device", "permit")["policyId"]
    control.policies[pid]["queue"] = ["UPDATING", "UPDATING"]  # a previous edit landing
    table.put_item(Item=_row(SUB_B, ["control_device"]))
    assert _rebuild(table, control, kinds={"permit"}) == []
    assert SUB_B in control.policies[pid]["statement"]


def test_a_policy_that_already_says_what_the_rows_say_is_not_rewritten():
    table = FakeTable([_row(SUB_A, ["control_device"])])
    control = FakeControl()
    _rebuild(table, control)
    before = len(control.writes())
    assert _rebuild(table, control) == []
    assert len(control.writes()) == before


def test_the_forbid_is_deleted_when_nothing_denies_any_more():
    table = FakeTable([_row(SUB_A, ["control_device"], ["navigate_to_page"]),
                       _row(SUB_B, None, ["control_device"])])
    control = FakeControl()
    _rebuild(table, control, kinds={"block"})
    assert table.system("control_device", "block")
    table.put_item(Item=_row(SUB_B, ["control_device"]))
    assert _rebuild(table, control, kinds={"block"}) == []
    assert ("delete", "ToolBlock_control_device") in control.writes()
    assert table.system("control_device", "block") is None
    assert not any(p["name"] == "ToolBlock_control_device" for p in control.policies.values())


def test_a_wait_that_runs_out_is_reported_not_taken_for_success():
    table = FakeTable([_row(SUB_A, ["control_device"])])
    control = FakeControl()
    control.settle_polls = 100
    (failure,) = _rebuild(table, control, kinds={"permit"}, timeout=5)
    assert failure["status"] == "CREATING"
    assert "ran out" in failure["reason"]
    assert tg.unsettled(table) == {"control_device": {"permit"}}


def test_a_policy_whose_id_row_was_lost_is_adopted_by_name_not_duplicated():
    table = FakeTable([_row(SUB_A, ["control_device"])])
    control = FakeControl()
    _rebuild(table, control, kinds={"permit"})
    table.delete_item(Key={"userId": "__system__", "skillName": "__tool_policy_control_device__"})
    table.put_item(Item=_row(SUB_B, ["control_device"]))
    assert _rebuild(table, control, kinds={"permit"}) == []
    assert [c for c in control.writes() if c[0] == "create"] == [
        ("create", "ToolPolicy_control_device")]
    assert table.system("control_device", "permit")["policyId"] == "pol-1"


def test_an_api_error_is_a_failure_and_is_remembered():
    table = FakeTable([_row(SUB_A, ["control_device"])])
    control = FakeControl()

    def refuse(**_):
        raise ApiError("ValidationException", "bad statement")
    control.create_policy = refuse
    (failure,) = _rebuild(table, control, kinds={"permit"})
    assert failure["status"] == "ERROR" and "ValidationException" in failure["reason"]
    assert tg.unsettled(table) == {"control_device": {"permit"}}


def test_no_permit_wanted_and_none_existing_writes_nothing():
    table = FakeTable([_row(SUB_A, ["other_tool"])])
    control = FakeControl()
    assert _rebuild(table, control) == []
    assert control.writes() == []


def test_unsettled_ignores_rows_written_before_statuses_were_recorded():
    table = FakeTable([
        {"userId": "__system__", "skillName": "__tool_policy_a__", "policyId": "p"},
        {"userId": "__system__", "skillName": "__tool_block_b__", "policyId": "q",
         "status": "UPDATE_FAILED"},
        {"userId": "__system__", "skillName": "__tool_policy_c__", "policyId": "r",
         "status": "ACTIVE"},
        {"userId": "__system__", "skillName": "__policy_engine__", "status": "ERROR"},
    ])
    assert tg.unsettled(table) == {"b": {"block"}}


def test_verify_checks_existence_status_and_the_statement_itself():
    table = FakeTable([_row(SUB_A, ["control_device"], [])])
    control = FakeControl()
    _rebuild(table, control)
    target = _target(control)
    assert tg.verify(table, [(target, set(tg.KINDS))], tg.scan_rows(table)) == []
    # The rows move on without a rebuild: the live permit no longer says what they say.
    table.put_item(Item=_row(SUB_B, ["control_device"], ["control_device"]))
    problems = tg.verify(table, [(target, set(tg.KINDS))], tg.scan_rows(table))
    assert [(p["policy"], p["status"]) for p in problems] == [
        ("ToolPolicy_control_device", "ACTIVE"), ("ToolBlock_control_device", "MISSING")]


# --- the deploy back-fill rule ------------------------------------------------

def test_a_new_tool_goes_to_brand_and_user_rows_that_grant_and_do_not_deny_it():
    new = ["navigate_to_page", "query_device_state"]
    assert tg.backfill(_row("__brand_aws-a__", ["control_device"]), new) == new
    assert tg.backfill(_row(SUB_A, ["control_device"], ["navigate_to_page"]), new) == [
        "query_device_state"]
    assert tg.backfill(_row(SUB_A, ["control_device", "query_device_state"]), new) == [
        "navigate_to_page"]


def test_a_new_tool_never_goes_to_the_platform_or_to_a_row_that_only_denies():
    """A platform grant reaches every signed-in user, including the ones kept
    ungranted on purpose; a deny-only row is a user who holds nothing of their own."""
    new = ["navigate_to_page"]
    assert tg.backfill(_row("__global__", ["control_device"]), new) == []
    assert tg.backfill(_row(SUB_A, [], ["control_device"]), new) == []
    assert tg.backfill(_row(SUB_A, None, ["control_device"]), new) == []
    assert tg.backfill(_row("__system__", ["control_device"]), new) == []
