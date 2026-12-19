"""A sunrise or sunset scene is saved like any other trigger.

It used to be refused unless the user had coordinates on their settings row: a
scheduler computed the firing time from them. That scheduler is gone and a scene is
a stored definition, run only when the user asks for it, so there is nothing a
location could be used for. What is pinned here is that the requirement did not
survive as a leftover: no settings row is read, and the scene is stored whether or
not one exists.
"""
import json
import os
import sys
import types
from unittest.mock import MagicMock

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(os.path.dirname(HERE)))
sys.path[:0] = [os.path.dirname(HERE), os.path.join(REPO, "shared")]

import tools  # noqa: E402

ACTIONS = [{"deviceId": "living-fan-1",
            "command": {"action": "setPower", "power": True}}]


def _scene_tools(monkeypatch):
    """-> ({tool name: plain function}, scenes table, every table name opened)."""
    scenes = MagicMock()
    scenes.get_item.return_value = {}
    opened = []

    def _open(name):
        opened.append(name)
        return scenes

    resource = MagicMock()
    resource.Table.side_effect = _open
    monkeypatch.setattr(tools, "_resource", resource)
    monkeypatch.setenv("SCENARIOS_TABLE_NAME", "scenes-test")
    monkeypatch.setenv("SKILLS_TABLE_NAME", "skills-test")
    # The tools are plain closures; the decorator is only how Strands lists them.
    fake = types.ModuleType("strands")
    fake.tool = lambda fn: fn
    monkeypatch.setitem(sys.modules, "strands", fake)
    caller = types.SimpleNamespace(sub="sub-1", brand="")
    return {t.__name__: t for t in tools.build_tools(caller)}, scenes, opened


def test_a_sunset_scene_is_saved_without_a_location(monkeypatch):
    built, scenes, opened = _scene_tools(monkeypatch)
    out = json.loads(built["create_scenario"](
        name="Porch at dusk", sceneType="solar", subject="sunset",
        conditionValue="0", deviceActions=ACTIONS))
    assert "error" not in out, out
    assert out["saved"]["name"] == "Porch at dusk"
    stored = scenes.put_item.call_args.kwargs["Item"]
    assert stored["trigger"]["sceneType"] == "solar"
    assert stored["trigger"]["subject"] == "sunset"
    # The note that stops the model promising a run at sunset.
    assert "automatically" in out["note"]
    # Nothing looked for the user's settings row: only the scenes table was opened.
    assert opened == ["scenes-test"]
    assert all(c.kwargs["Key"].get("skillName") != "__settings__"
               for c in scenes.get_item.call_args_list)


def test_retiming_a_scene_to_sunrise_needs_no_location(monkeypatch):
    built, scenes, opened = _scene_tools(monkeypatch)
    scenes.get_item.return_value = {"Item": {
        "userId": "sub-1", "scenarioKey": "strategy#wake", "scenarioId": "wake",
        "name": "Wake", "isActive": True, "deviceActions": ACTIONS,
        "trigger": {"sceneType": "time", "conditionValue": "07:00",
                    "calculationType": "equal", "executionType": "recurring"}}}
    out = json.loads(built["update_scenario"](
        scenarioId="wake", sceneType="solar", subject="sunrise",
        conditionValue="-30"))
    assert "error" not in out, out
    stored = scenes.put_item.call_args.kwargs["Item"]
    assert stored["trigger"]["sceneType"] == "solar"
    assert stored["trigger"]["subject"] == "sunrise"
    assert opened == ["scenes-test"]


def test_the_module_reads_no_coordinates():
    source = open(tools.__file__, encoding="utf-8").read()
    for leftover in ("_has_location", "latitude", "longitude", "__settings__"):
        assert leftover not in source, leftover
