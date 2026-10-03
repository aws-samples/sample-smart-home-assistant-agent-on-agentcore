"""shared/file_space.py: the one rule that keeps each user in their own file space.

A runtime's S3 Files mount and the admin API's S3 grant both cover every user, so
these functions are the whole of the isolation. Each refusal here is a way out of
a user's directory that a model or a browser could otherwise take.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import file_space as uf  # noqa: E402

SUB = "48b1e3c0-a001-7072-1f2e-aa1122334455"


def test_the_key_and_the_path_share_one_layout(tmp_path):
    assert uf.user_prefix("aws-b", SUB) == f"users/aws-b/{SUB}/"
    assert uf.object_key("aws-b", SUB, "notes/fan.md") == f"users/aws-b/{SUB}/notes/fan.md"
    assert uf.resolve(str(tmp_path), "aws-b", SUB, "notes/fan.md") == \
        os.path.join(str(tmp_path), "aws-b", SUB, "notes", "fan.md")


@pytest.mark.parametrize("brand,sub", [("", SUB), ("aws-b", ""), ("AWS B", SUB),
                                       ("aws-b", "../x"), ("aws-b", "a/b")])
def test_no_brand_or_no_verified_sub_means_no_space(brand, sub):
    with pytest.raises(uf.UserFilesError):
        uf.user_prefix(brand, sub)


@pytest.mark.parametrize("name", [
    "../other/x.md", "notes/../../x", "/etc/passwd", "a\\b.txt", "", "   ",
    ".hidden", "notes/.git/config", "a//b", "./a", "x\x00y", "a/b/c/d/e.txt",
    "x" * 201, "bad|name", "semi;colon",
])
def test_names_that_could_leave_the_space_are_refused_not_repaired(name):
    with pytest.raises(uf.UserFilesError):
        uf.normalize_name(name)


@pytest.mark.parametrize("name", ["energy-tips.md", "uploads/电费账单 2026.csv",
                                  "notes/fan (old).txt", "报告/九月，能耗.md"])
def test_ordinary_names_in_any_script_are_accepted(name):
    assert uf.normalize_name(name) == name


def test_names_are_nfc_normalized():
    decomposed = "café.md"
    assert uf.normalize_name(decomposed) == "café.md"


def test_a_key_is_recognized_only_as_its_own_users():
    own = f"users/aws-b/{SUB}/notes/fan.md"
    assert uf.name_of_key("aws-b", SUB, own) == "notes/fan.md"
    for key in (f"users/aws-b/other-sub/notes/fan.md", f"users/aws-a/{SUB}/notes/fan.md",
                f"users/aws-b/{SUB}/../other/x", f"users/aws-b/{SUB}/.tmp-upload", "fan.md"):
        with pytest.raises(uf.UserFilesError):
            uf.name_of_key("aws-b", SUB, key)


def test_a_symlink_out_of_the_space_is_refused(tmp_path):
    mount = str(tmp_path)
    home = uf.user_dir(mount, "aws-b", SUB)
    os.makedirs(home)
    other = uf.user_dir(mount, "aws-b", "victim")
    os.makedirs(other)
    with open(os.path.join(other, "secret.txt"), "w") as fh:
        fh.write("not yours")
    os.symlink(other, os.path.join(home, "door"))
    with pytest.raises(uf.UserFilesError):
        uf.resolve(mount, "aws-b", SUB, "door/secret.txt")


def test_the_mount_comes_from_the_environment(monkeypatch):
    monkeypatch.setenv(uf.MOUNT_ENV, "/mnt/x")
    assert uf.mount_root() == "/mnt/x"
    monkeypatch.delenv(uf.MOUNT_ENV)
    assert uf.mount_root() == uf.DEFAULT_MOUNT
