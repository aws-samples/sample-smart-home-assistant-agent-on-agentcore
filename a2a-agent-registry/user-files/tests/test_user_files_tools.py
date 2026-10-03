"""The user-files tools, against a temporary directory standing in for the S3 Files mount.

What these protect: a user reaches only `<mount>/<brand>/<sub>/`, closed over from
the verified caller; no tool takes a user or a root; names that could leave the
space are refused; and the tools refuse to exist at all without a brand and a sub.

Loaded under a unique module name, like the customer-service tests, because
several agents' `tools` modules may share one pytest process.
"""
import importlib.util
import json
import os
import sys
import inspect
from types import SimpleNamespace

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
AGENT_DIR = os.path.dirname(HERE)
REPO = os.path.dirname(os.path.dirname(AGENT_DIR))
sys.path.insert(0, os.path.join(REPO, "shared"))

import file_space as uf  # noqa: E402

_spec = importlib.util.spec_from_file_location("user_files_tools", os.path.join(AGENT_DIR, "tools.py"))
ft = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ft)

ALICE = SimpleNamespace(sub="sub-alice", brand="aws-b")
BOB = SimpleNamespace(sub="sub-bob", brand="aws-b")


@pytest.fixture
def mount(tmp_path, monkeypatch):
    monkeypatch.setenv(uf.MOUNT_ENV, str(tmp_path))
    return tmp_path


def tools_for(caller):
    return {t.tool_name: t for t in ft.build_tools(caller)}


def call(tool, **kw):
    return json.loads(tool(**kw))


def test_no_tool_takes_a_user_or_a_root():
    for t in ft.build_tools(ALICE) or []:
        params = set(inspect.signature(t._tool_func).parameters)
        assert not params & {"user", "user_id", "sub", "brand", "root", "path_root"}, t.tool_name


@pytest.mark.parametrize("caller", [SimpleNamespace(sub="sub-x", brand=""),
                                    SimpleNamespace(sub="", brand="aws-b")])
def test_no_brand_or_no_user_means_no_tools(mount, caller):
    assert ft.build_tools(caller) == []


def test_save_list_read_search_delete_round_trip(mount):
    t = tools_for(ALICE)
    saved = call(t["save_file"], name="notes/fan.md", content="# 风扇\n滤网每 3 个月清洗一次\n")
    assert saved["ok"] and saved["saved"] == "notes/fan.md" and not saved["replaced"]
    assert (mount / "aws-b" / "sub-alice" / "notes" / "fan.md").read_text(encoding="utf-8").startswith("# 风扇")
    listed = call(t["list_files"])
    assert [f["name"] for f in listed["files"]] == ["notes/fan.md"]
    assert call(t["read_file"], name="notes/fan.md")["content"].endswith("清洗一次\n")
    hits = call(t["search_files"], query="滤网")["hits"]
    assert hits == [{"file": "notes/fan.md", "line": 2, "text": "滤网每 3 个月清洗一次"}]
    assert call(t["save_file"], name="notes/fan.md", content="v2")["replaced"] is True
    assert call(t["delete_file"], name="notes/fan.md")["ok"]
    assert call(t["list_files"])["files"] == []


def test_one_user_never_sees_another(mount):
    call(tools_for(ALICE)["save_file"], name="diary.md", content="alice only")
    bob = tools_for(BOB)
    assert call(bob["list_files"])["files"] == []
    assert not call(bob["read_file"], name="diary.md")["ok"]
    assert call(bob["search_files"], query="alice")["hits"] == []


@pytest.mark.parametrize("name", ["../sub-bob/diary.md", "/etc/passwd", "../../aws-a/x/y.md"])
def test_traversal_is_refused_by_every_tool(mount, name):
    call(tools_for(BOB)["save_file"], name="diary.md", content="bob only")
    t = tools_for(ALICE)
    for tool, kw in (("read_file", {}), ("delete_file", {}), ("save_file", {"content": "x"})):
        out = call(t[tool], name=name, **kw)
        assert not out["ok"], (tool, name)
    assert (mount / "aws-b" / "sub-bob" / "diary.md").read_text() == "bob only"


def test_a_symlink_planted_in_the_space_does_not_lead_out(mount):
    call(tools_for(BOB)["save_file"], name="diary.md", content="bob only")
    home = mount / "aws-b" / "sub-alice"
    home.mkdir(parents=True, exist_ok=True)
    os.symlink(mount / "aws-b" / "sub-bob", home / "door")
    t = tools_for(ALICE)
    assert not call(t["read_file"], name="door/diary.md")["ok"]
    assert call(t["list_files"])["files"] == []  # links are not followed when listing


def test_limits(mount):
    t = tools_for(ALICE)
    assert not call(t["save_file"], name="big.txt", content="x" * (uf.MAX_SAVE_BYTES + 1))["ok"]
    (mount / "aws-b" / "sub-alice").mkdir(parents=True, exist_ok=True)
    (mount / "aws-b" / "sub-alice" / "long.txt").write_text("y" * (uf.MAX_READ_BYTES + 10))
    out = call(t["read_file"], name="long.txt")
    assert out["truncated"] and len(out["content"]) == uf.MAX_READ_BYTES
    (mount / "aws-b" / "sub-alice" / "photo.bin").write_bytes(b"\xff\xd8\xff\xe0" * 10)
    assert not call(t["read_file"], name="photo.bin")["ok"]


def test_a_saved_file_never_appears_half_written(mount, monkeypatch):
    """The write goes to a hidden temporary and is renamed into place."""
    seen = []
    real_replace = os.replace

    def spy(src, dst):
        seen.append((os.path.basename(src), os.path.basename(dst)))
        return real_replace(src, dst)

    monkeypatch.setattr(ft.os, "replace", spy)
    call(tools_for(ALICE)["save_file"], name="r.md", content="done")
    [(src, dst)] = seen
    assert src.startswith(".r.md.") and dst == "r.md"
