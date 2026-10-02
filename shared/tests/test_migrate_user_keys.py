"""The planning half of scripts/migrate-user-keys-to-sub.py.

Given every row of `smarthome-skills` and each email's Cognito subs, decide what to
do with each email-keyed row: copy it to its sub, only mark it (the target already
holds it), skip it (already migrated), or report it (conflict, unresolved,
ambiguous, not a kind this moves). Pure, so it is pinned without AWS.
"""
import importlib.util
import os
import sys

import pytest

_SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))), "scripts", "migrate-user-keys-to-sub.py")
_spec = importlib.util.spec_from_file_location("migrate_user_keys_to_sub", _SCRIPT)
mig = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = mig  # dataclasses resolve annotations through it
_spec.loader.exec_module(mig)

ALICE = "alice@example.com"
SUBS = {ALICE: ["sub-alice"]}


def _row(user_id, sk, **attrs):
    return {"userId": user_id, "skillName": sk, **attrs}


def _only(the_plan):
    assert len(the_plan.actions) == 1, the_plan.actions
    return the_plan.actions[0]


@pytest.mark.parametrize("sk,kind", [
    ("weather-lookup", "skill"),
    ("__settings__", "settings"),
    ("__skill_policy__", "skill_policy"),
    ("__a2a_permissions__", "a2a_permissions"),
    ("__prompt_text__", "prompt"),
    ("__prompt_light-effect-agent__", "prompt"),
    ("__opt_rec_abc__", "optimization"),
])
def test_each_per_user_kind_is_copied_to_the_sub(sk, kind):
    a = _only(mig.plan([_row(ALICE, sk, modelId="m")], SUBS))
    assert (a.kind, a.action, a.target, a.sub) == (kind, "copy", ("sub-alice", sk), "sub-alice")


def test_tenant_env_moves_within_the_global_partition():
    a = _only(mig.plan([_row("__global__", f"__tenant_env_{ALICE}__", mode="ab-targets")], SUBS))
    assert (a.kind, a.action) == ("tenant_env", "copy")
    assert a.target == ("__global__", "__tenant_env_sub-alice__")
    assert a.email == ALICE


def test_rows_that_are_not_email_keyed_are_not_in_the_plan():
    rows = [_row("__global__", "weather-lookup"), _row("__global__", "__settings__"),
            _row("sub-alice", "__settings__"), _row("sub-alice", "__brand__"),
            _row("__erp_owner__", "rec-1"), _row("__global__", "__tenant_env_sub-x__")]
    assert mig.plan(rows, SUBS).actions == []


def test_an_email_keyed_kind_this_does_not_move_is_reported_and_left():
    """`__permissions__` under an email never matched Cedar; copying it would GRANT."""
    a = _only(mig.plan([_row(ALICE, "__permissions__", allowedTools=["x"])], SUBS))
    assert (a.kind, a.action, a.target) == ("other", "ignore", None)


def test_an_already_migrated_row_is_skipped():
    a = _only(mig.plan([_row(ALICE, "__settings__", migratedTo="sub-alice")], SUBS))
    assert (a.action, a.sub) == ("skip", "sub-alice")


def test_an_existing_target_with_other_content_is_a_conflict_never_an_overwrite():
    rows = [_row(ALICE, "__settings__", modelId="old"),
            _row("sub-alice", "__settings__", modelId="new")]
    a = _only(mig.plan(rows, SUBS))
    assert a.action == "conflict"


def test_an_existing_identical_target_only_marks_the_source():
    """A copy whose source mark failed last run: re-running must not conflict."""
    rows = [_row(ALICE, "__settings__", modelId="m"),
            _row("sub-alice", "__settings__", modelId="m", migratedFrom=ALICE)]
    a = _only(mig.plan(rows, SUBS))
    assert (a.action, a.target) == ("mark", ("sub-alice", "__settings__"))


def test_an_email_no_user_has_is_unresolved():
    a = _only(mig.plan([_row("ghost@example.com", "__settings__")], SUBS))
    assert a.action == "unresolved" and a.target is None


def test_an_email_two_users_share_is_ambiguous_and_not_moved():
    subs = {"same@example.com": ["sub-brand-b", "sub-brand-a"]}
    a = _only(mig.plan([_row("same@example.com", "__a2a_permissions__")], subs))
    assert (a.action, a.target) == ("ambiguous", None)
    assert "sub-brand-a" in a.detail and "sub-brand-b" in a.detail


def test_the_copy_keeps_the_content_and_records_where_it_came_from():
    row = _row(ALICE, "__a2a_permissions__", a2aGrants={"rec-1": []}, updatedAt="t")
    a = _only(mig.plan([row], SUBS))
    assert mig.copy_item(row, a) == {
        "userId": "sub-alice", "skillName": "__a2a_permissions__",
        "a2aGrants": {"rec-1": []}, "updatedAt": "t", "migratedFrom": ALICE}


class _Table:
    """In-memory table honouring the two condition expressions the script uses."""

    class ConditionalCheckFailedException(Exception):
        pass

    def __init__(self, rows):
        self.rows = {(r["userId"], r["skillName"]): dict(r) for r in rows}

    def put_item(self, Item, ConditionExpression):  # noqa: N803
        key = (Item["userId"], Item["skillName"])
        assert ConditionExpression == "attribute_not_exists(userId)"
        if key in self.rows:
            raise self.ConditionalCheckFailedException()
        self.rows[key] = dict(Item)

    def update_item(self, Key, ConditionExpression, ExpressionAttributeValues, **_):  # noqa: N803
        key = (Key["userId"], Key["skillName"])
        row = self.rows.get(key)
        if row is None or "migratedTo" in row:
            raise self.ConditionalCheckFailedException()
        row["migratedTo"] = ExpressionAttributeValues[":s"]
        row["migratedAt"] = ExpressionAttributeValues[":t"]


def test_apply_copies_marks_and_is_idempotent():
    rows = [_row(ALICE, "__settings__", modelId="m"),
            _row(ALICE, "my-skill", description="d"),
            _row("__global__", f"__tenant_env_{ALICE}__", mode="ab-bundles"),
            _row("same@example.com", "__settings__", modelId="x")]
    subs = {**SUBS, "same@example.com": ["sub-a", "sub-b"]}
    table = _Table(rows)

    done = mig.apply(table, rows, mig.plan(rows, subs), "now")
    assert done == {"copied": 3, "marked": 3}
    assert table.rows[("sub-alice", "__settings__")]["modelId"] == "m"
    assert table.rows[("__global__", "__tenant_env_sub-alice__")]["mode"] == "ab-bundles"
    # Sources are kept, and marked.
    assert table.rows[(ALICE, "__settings__")]["migratedTo"] == "sub-alice"
    # The ambiguous one is untouched.
    assert "migratedTo" not in table.rows[("same@example.com", "__settings__")]

    again = list(table.rows.values())
    second = mig.plan(again, subs)
    assert {a.action for a in second.actions} == {"skip", "ambiguous"}
    assert mig.apply(table, again, second, "later") == {}


def test_a_target_written_between_plan_and_apply_is_not_overwritten():
    rows = [_row(ALICE, "__settings__", modelId="m")]
    table = _Table(rows)
    the_plan = mig.plan(rows, SUBS)
    table.rows[("sub-alice", "__settings__")] = _row("sub-alice", "__settings__", modelId="newer")

    done = mig.apply(table, rows, the_plan, "now")
    assert done == {"conflict": 1}
    assert table.rows[("sub-alice", "__settings__")]["modelId"] == "newer"
    assert "migratedTo" not in table.rows[(ALICE, "__settings__")]
