"""The planning half of scripts/migrate-kb-docs-to-scopes.py.

Given the whole documents bucket, its sidecars and each legacy email's Cognito subs,
decide per object: move it to its scope (`__shared__/` -> platform, `<email>/` ->
users/<sub>/), finish a move an earlier run copied, fix a new-layout sidecar, or
report it (unresolved / ambiguous email, conflict, unrecognised, orphan sidecar);
and per legacy folder marker, whether it can go. Pure, so it is pinned without AWS.
"""
import importlib.util
import os
import sys

import pytest

_SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))), "scripts", "migrate-kb-docs-to-scopes.py")
_spec = importlib.util.spec_from_file_location("migrate_kb_docs_to_scopes", _SCRIPT)
mig = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = mig  # dataclasses resolve annotations through it
_spec.loader.exec_module(mig)

SUB = "1b2c3d4e-0000-4000-8000-00000000a11c"
ALICE = "alice@example.com"
SUBS = {ALICE: [SUB]}


def _obj(key, etag="e1", size=10):
    return {"Key": key, "Size": size, "ETag": etag}


def _plan(keys, sidecars=None, subs=SUBS):
    objects = [k if isinstance(k, dict) else _obj(k) for k in keys]
    return mig.plan(objects, sidecars or {}, subs)


def _by_source(the_plan):
    return {a.source: a for a in the_plan.actions}


def test_shared_documents_move_to_platform_with_a_platform_sidecar():
    p = _plan(["__shared__/guide.txt", "__shared__/guide.txt.metadata.json"],
              {"__shared__/guide.txt.metadata.json":
               {"metadataAttributes": {"scope": "__shared__"}}})
    a = _by_source(p)["__shared__/guide.txt"]
    assert (a.action, a.target) == ("move", "platform/guide.txt")
    assert a.metadata == {"metadataAttributes": {"scope": "platform"}}


def test_an_email_folder_moves_to_the_one_sub_that_email_names():
    p = _plan([f"{ALICE}/paper.pdf", f"{ALICE}/paper.pdf.metadata.json"],
              {f"{ALICE}/paper.pdf.metadata.json": {"metadataAttributes": {"scope": ALICE}}})
    a = _by_source(p)[f"{ALICE}/paper.pdf"]
    assert (a.action, a.target, a.email, a.sub) == ("move", f"users/{SUB}/paper.pdf", ALICE, SUB)
    assert a.metadata == {"metadataAttributes": {"scope": "user", "owner": SUB}}


def test_nested_paths_keep_their_shape():
    a = _by_source(_plan([f"{ALICE}/manuals/fan.pdf"]))[f"{ALICE}/manuals/fan.pdf"]
    assert a.target == f"users/{SUB}/manuals/fan.pdf"


def test_attributes_other_than_the_scope_keys_survive_the_move():
    p = _plan(["__shared__/a.txt", "__shared__/a.txt.metadata.json"],
              {"__shared__/a.txt.metadata.json": {"metadataAttributes": {
                  "scope": "__shared__", "year": 2025, "owner": "stale"}}})
    assert p.actions[0].metadata == {"metadataAttributes": {"year": 2025, "scope": "platform"}}


def test_an_ambiguous_or_unknown_email_is_reported_and_left():
    p = _plan(["same@example.com/x.pdf", "ghost@example.com/y.pdf"],
              subs={"same@example.com": ["sub-1", "sub-2"], "ghost@example.com": []})
    got = _by_source(p)
    assert got["same@example.com/x.pdf"].action == "ambiguous"
    assert "sub-1, sub-2" in got["same@example.com/x.pdf"].detail
    assert got["ghost@example.com/y.pdf"].action == "unresolved"
    assert not p.by("move")


def test_a_target_holding_the_same_object_only_finishes_the_move():
    """An earlier run copied it and stopped before the delete."""
    p = _plan([_obj("__shared__/a.txt", "e1"), _obj("platform/a.txt", "e1")])
    assert _by_source(p)["__shared__/a.txt"].action == "finish"


def test_a_target_holding_another_document_is_a_conflict_and_nothing_moves():
    p = _plan([_obj("__shared__/a.txt", "e1"), _obj("platform/a.txt", "e2"),
               "platform/a.txt.metadata.json"],
              {"platform/a.txt.metadata.json": {"metadataAttributes": {"scope": "platform"}}})
    assert _by_source(p)["__shared__/a.txt"].action == "conflict"
    assert not p.by("move") and not p.by("finish")


def test_documents_already_in_the_layout_are_ok_or_get_their_sidecar_fixed():
    sidecars = {
        "platform/ok.txt.metadata.json": {"metadataAttributes": {"scope": "platform"}},
        "brands/aws-b/b.txt.metadata.json": {"metadataAttributes": {"scope": "platform"}},
    }
    p = _plan(["platform/ok.txt", "platform/ok.txt.metadata.json",
               "brands/aws-b/b.txt", "brands/aws-b/b.txt.metadata.json",
               f"users/{SUB}/nosidecar.txt"], sidecars)
    got = _by_source(p)
    assert got["platform/ok.txt"].action == "ok"
    fixed = got["brands/aws-b/b.txt"]
    assert fixed.action == "fix-sidecar"
    assert fixed.metadata == {"metadataAttributes": {"scope": "brand", "brand": "aws-b"}}
    assert got[f"users/{SUB}/nosidecar.txt"].metadata == {
        "metadataAttributes": {"scope": "user", "owner": SUB}}


def test_anything_outside_both_layouts_is_reported_not_guessed():
    p = _plan(["loose.txt", "misc/notes.txt", "brands/Bad Id/x.txt"])
    assert {a.action for a in p.actions} == {"unrecognised"}


def test_an_orphan_sidecar_is_reported():
    p = _plan(["__shared__/gone.txt.metadata.json"])
    assert [a.action for a in p.actions] == ["orphan-sidecar"]


def test_a_legacy_marker_goes_only_when_nothing_stays_under_it():
    p = _plan(["__shared__/", "__shared__/a.txt",
               "admin@smarthome.local/",
               "same@example.com/", "same@example.com/x.pdf",
               "platform/"],
              subs={"same@example.com": ["s1", "s2"]})
    got = _by_source(p)
    assert got["__shared__/"].action == "delete-marker"
    assert got["admin@smarthome.local/"].action == "delete-marker"
    assert got["same@example.com/"].action == "keep-marker"
    assert "platform/" not in got   # a marker in the new layout is left alone


def test_a_second_run_over_the_migrated_bucket_changes_nothing():
    first = _plan(["__shared__/", "__shared__/a.txt", "__shared__/a.txt.metadata.json",
                   f"{ALICE}/p.pdf", f"{ALICE}/p.pdf.metadata.json"],
                  {"__shared__/a.txt.metadata.json": {"metadataAttributes": {"scope": "__shared__"}},
                   f"{ALICE}/p.pdf.metadata.json": {"metadataAttributes": {"scope": ALICE}}})
    after = []
    sidecars = {}
    for a in first.by("move"):
        after += [a.target, a.target + ".metadata.json"]
        sidecars[a.target + ".metadata.json"] = a.metadata
    second = _plan(after, sidecars)
    assert second.changes() == 0
    assert {a.action for a in second.actions} == {"ok"}


@pytest.mark.parametrize("key,email", [
    (f"{ALICE}/x.pdf", ALICE), (f"{ALICE}/", ""), ("__shared__/x", ""), ("x.pdf", ""),
])
def test_legacy_email_prefix(key, email):
    assert mig.legacy_email(key) == email
