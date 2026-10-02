"""scripts/migrate-tool-grants-to-layers.py: brand layers for tools, nobody's access changed.

The planner is pure and pinned here with the shapes the live table had on
2026-10-02: users holding all six gateway tools, users holding a narrowed set,
users holding a tool from another gateway (WebSearch), bound users with no row at
all (who hold nothing, e.g. the deliberately ungranted smoke-test account), and
unbound staff. The apply half runs against in-memory fakes to pin its ORDER:
forbids before brand rows, and a failed forbid stops the run.
"""
import importlib.util
import os
import sys

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_spec = importlib.util.spec_from_file_location(
    "migrate_tool_grants_to_layers",
    os.path.join(REPO, "scripts", "migrate-tool-grants-to-layers.py"))
mig = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = mig  # dataclasses resolve annotations through it
_spec.loader.exec_module(mig)

import tool_grants as tg  # noqa: E402  (shared/ is on sys.path via the script)

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from tool_grants_fakes import FakeControl, FakeTable  # noqa: E402

SIX = ["control_device", "discover_devices", "navigate_to_page",
       "query_device_state", "query_knowledge_base", "query_sensor_history"]
FULL, NARROW, SEARCHER, NOROW, OTHER_B, STAFF, ODD = (
    "sub-full", "sub-narrow", "sub-search", "sub-norow", "sub-b", "sub-staff", "sub-odd")
BINDINGS = {FULL: "aws-a", NARROW: "aws-a", SEARCHER: "aws-a", NOROW: "aws-a",
            OTHER_B: "aws-b", ODD: "retired"}


def _row(key, allowed=None, denied=None, **extra):
    row = {"userId": key, "skillName": "__permissions__", **extra}
    if allowed is not None:
        row["allowedTools"] = allowed
    if denied is not None:
        row["deniedTools"] = denied
    return row


def _live_rows():
    return [
        _row(FULL, SIX),
        _row(NARROW, ["control_device", "discover_devices"]),
        _row(SEARCHER, SIX + ["WebSearch"]),
        _row(STAFF, ["control_device"]),
        _row("__system__", ["zzz"]),
    ]


def _plan(rows=None, bindings=None, brands=("aws-a", "aws-b")):
    return mig.plan(_live_rows() if rows is None else rows,
                    BINDINGS if bindings is None else bindings, list(brands), SIX,
                    now="2026-10-02T12:00:00Z")


def _step(the_plan, sub):
    return next(u for u in the_plan.users if u.sub == sub)


# --- planning -------------------------------------------------------------------

def test_every_registry_brand_gets_the_main_gateway_tools():
    p = _plan()
    assert [(b.brand, b.action, b.tools) for b in p.brands] == [
        ("aws-a", "write", tuple(SIX)), ("aws-b", "write", tuple(SIX))]
    rows = {r["userId"]: r for r in p.rows_after}
    assert rows["__brand_aws-a__"]["allowedTools"] == SIX


def test_nobodys_effective_tools_change():
    p = _plan()
    assert p.changed_access == {}
    before = mig.access(_live_rows(), BINDINGS, [FULL, NARROW, SEARCHER, NOROW, OTHER_B, STAFF])
    after = mig.access(p.rows_after, BINDINGS, [FULL, NARROW, SEARCHER, NOROW, OTHER_B, STAFF])
    assert before == after
    assert after[NOROW] == [] and after[OTHER_B] == []
    assert after[SEARCHER] == sorted(SIX + ["WebSearch"])


def test_a_narrowed_user_is_denied_the_rest_of_the_brand_set_and_keeps_their_grants():
    s = _step(_plan(), NARROW)
    assert s.action == "deny"
    assert s.adds == ("navigate_to_page", "query_device_state", "query_knowledge_base",
                      "query_sensor_history")
    row = next(r for r in _plan().rows_after if r["userId"] == NARROW)
    assert row["allowedTools"] == ["control_device", "discover_devices"]  # untouched
    assert row["layersMigratedAt"] == "2026-10-02T12:00:00Z"


def test_a_bound_user_with_no_row_gets_a_row_denying_the_whole_set():
    """Today they hold nothing (the ungranted smoke-test account is one of them)."""
    s = _step(_plan(), NOROW)
    assert (s.action, s.new_row, s.denied) == ("deny", True, tuple(SIX))
    assert _step(_plan(), OTHER_B).denied == tuple(SIX)


def test_a_user_holding_the_whole_set_needs_no_block():
    assert _step(_plan(), FULL).action == "unchanged"
    assert _step(_plan(), SEARCHER).action == "unchanged"


def test_unbound_users_and_users_of_an_unknown_brand_are_left_alone():
    p = _plan()
    assert _step(p, STAFF).action == "unbound"
    assert _step(p, ODD).action == "unknown-brand"
    rows = {r["userId"]: r for r in p.rows_after}
    assert "deniedTools" not in rows[STAFF] and ODD not in rows


def test_a_brand_whose_row_already_grants_is_kept_and_so_are_its_users():
    """That layer is already the intended access; denying its users now would
    take away tools they get through it."""
    rows = _live_rows() + [_row("__brand_aws-a__", ["control_device"])]
    p = _plan(rows)
    assert [(b.brand, b.action) for b in p.brands] == [("aws-a", "keep"), ("aws-b", "write")]
    assert _step(p, NARROW).action == "kept-brand"
    assert _step(p, NOROW).action == "kept-brand"
    assert p.changed_access == {}


def test_existing_denials_are_kept_and_not_added_twice():
    rows = [_row(NARROW, ["control_device"], ["navigate_to_page"])]
    s = _step(_plan(rows, {NARROW: "aws-a"}), NARROW)
    assert "navigate_to_page" not in s.adds
    assert "navigate_to_page" in s.denied


def test_re_planning_the_migrated_rows_writes_nothing():
    p = _plan()
    again = mig.plan(p.rows_after, BINDINGS, ["aws-a", "aws-b"], SIX)
    assert again.brands_written() == [] and again.by("deny") == []


def test_tools_to_rebuild_are_the_brand_set_plus_anything_denied():
    rows = _live_rows() + [_row(STAFF, ["control_device"], ["WebSearch"])]
    assert _plan(rows).tools_to_rebuild() == sorted(SIX + ["WebSearch"])


def test_the_summary_names_who_each_permit_and_forbid_covers():
    p = _plan()
    (line,) = mig.tool_summary(p.rows_after, ["navigate_to_page"])
    assert "brands=aws-a,aws-b" in line
    assert "users=2" in line  # the two users whose own rows grant it
    assert line.rstrip().endswith("users=3")  # narrowed + two with no row


# --- applying, against fakes ----------------------------------------------------------

def _targets(control):
    return [tg.Target(tool=t, action_name=f"Target___{t}", gateway_arn="arn:gw",
                      engine_id="eng-1", control=control, region="us-west-2")
            for t in SIX]


def _apply(table, control, the_plan):
    import tool_grants
    tool_grants._POLL_SECONDS, saved = 0, tool_grants._POLL_SECONDS
    try:
        return mig.apply(table, the_plan, _targets(control), "2026-10-02T12:00:00Z")
    finally:
        tool_grants._POLL_SECONDS = saved


def test_apply_writes_blocks_before_any_brand_row_and_ends_verified():
    table = FakeTable(_live_rows())
    control = FakeControl()
    p = _plan()
    assert _apply(table, control, p) == 0

    first_brand_write = next(i for i, w in enumerate(table.writes)
                             if w[1].startswith("__brand_"))
    block_rows = [i for i, w in enumerate(table.writes) if w[2].startswith("__tool_block_")]
    assert block_rows and max(block_rows) < first_brand_write
    assert table.row("__brand_aws-a__")["allowedTools"] == SIX
    assert table.row(NOROW)["deniedTools"] == SIX

    permit = control.by_name("ToolPolicy_navigate_to_page")["statement"]
    block = control.by_name("ToolBlock_navigate_to_page")["statement"]
    assert 'principal.getTag("brand") == "aws-a"' in permit
    assert NARROW in block and NOROW in block and FULL not in block
    assert tg.verify(table, [(t, set(tg.KINDS)) for t in _targets(control)],
                     tg.scan_rows(table)) == []


def test_a_failed_block_stops_the_run_before_the_brand_rows_exist():
    table = FakeTable(_live_rows())
    control = FakeControl()
    control.outcome["ToolBlock_control_device"] = ("CREATE_FAILED", ["boom"])
    assert _apply(table, control, _plan()) == 1
    assert table.row("__brand_aws-a__") is None
    assert not any(c[1].startswith("ToolPolicy_") for c in control.writes())


def test_a_brand_row_filled_meanwhile_is_not_overwritten():
    table = FakeTable(_live_rows())
    control = FakeControl()
    p = _plan()
    table.put_item(Item=_row("__brand_aws-b__", ["control_device"]))
    assert _apply(table, control, p) == 1
    assert table.row("__brand_aws-b__")["allowedTools"] == ["control_device"]


def test_a_second_apply_rewrites_no_policy():
    table = FakeTable(_live_rows())
    control = FakeControl()
    _apply(table, control, _plan())
    writes = len(control.writes())
    rows = tg.scan_rows(table)
    again = mig.plan(rows, BINDINGS, ["aws-a", "aws-b"], SIX, now="later")
    assert _apply(table, control, again) == 0
    assert len(control.writes()) == writes


@pytest.mark.parametrize("flag", [[], ["--verbose"]])
def test_report_prints_without_aws(capsys, flag):
    mig.report(_plan(), verbose=bool(flag))
    out = capsys.readouterr().out
    assert "WRITE __brand_aws-a__" in out
    assert "every user's effective tools are unchanged" in out
    assert "keep exactly their current tools because of a block" in out
