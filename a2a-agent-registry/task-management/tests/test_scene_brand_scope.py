"""Scenes are bounded by the caller's brand catalog, like iot-control's commands."""
import os
import sys
from unittest.mock import MagicMock

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(os.path.dirname(HERE)))
sys.path[:0] = [os.path.dirname(HERE), os.path.join(REPO, "shared")]

import device_catalog  # noqa: E402
import tools  # noqa: E402


def _with_rows(monkeypatch, rows):
    table = MagicMock()
    table.get_item.side_effect = lambda Key: {"Item": rows.get(Key["skillName"])} \
        if rows.get(Key["skillName"]) else {}
    resource = MagicMock()
    resource.Table.return_value = table
    monkeypatch.setattr(tools, "_resource", resource)
    monkeypatch.setenv("SKILLS_TABLE_NAME", "smarthome-skills-test")


def test_no_brand_is_the_whole_catalog(monkeypatch):
    _with_rows(monkeypatch, {})
    assert tools._brand_row("") is None


def test_a_brand_row_scopes_the_catalog(monkeypatch):
    row = {"status": "active", "deviceIds": ["living-fan-1"]}
    _with_rows(monkeypatch, {"aws-b": row})
    assert tools._brand_row("aws-b") == row


def test_a_brand_without_an_active_row_is_refused(monkeypatch):
    _with_rows(monkeypatch, {"aws-b": {"status": "retired"}})
    with pytest.raises(device_catalog.BrandScopeError):
        tools._brand_row("aws-b")
    _with_rows(monkeypatch, {})
    with pytest.raises(device_catalog.BrandScopeError):
        tools._brand_row("aws-c")
