"""Scenes are validated against the OWNER's brand catalog when one is given.

A scene is written now and executed later, unattended, through iot-control, which
refuses any device outside the caller's brand. Validating the write against the
whole catalog would let a scene be saved that then fails at 07:30 with nobody
watching, which is exactly the gap scenarios.py validates at write time to close.
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import scenarios as sc  # noqa: E402

NOW = "2026-10-02T04:00:00Z"
AWS_B = {"skillName": "aws-b", "deviceIds": [
    "living-strip-1", "bedroom-light-1", "living-fan-1", "living-plug-1",
    "living-sensor-1", "living-led-1", "bedroom-humidifier-1", "living-purifier-1"]}
NO_SENSOR = {"skillName": "x", "deviceIds": ["living-fan-1"]}
OVEN_ON = [{"deviceId": "kitchen-oven-1", "command": {"action": "setPower", "power": True}}]
FAN_ON = [{"deviceId": "living-fan-1", "command": {"action": "setPower", "power": True}}]
AT_SEVEN = {"sceneType": "time", "conditionValue": "07:00"}


def test_an_action_on_a_device_outside_the_brand_is_refused_at_write_time():
    with pytest.raises(sc.ScenarioError, match="Unknown device 'kitchen-oven-1'"):
        sc.build_scenario("u", "Breakfast", AT_SEVEN, OVEN_ON, now=NOW, brand_row=AWS_B)


def test_the_type_fallback_cannot_reach_outside_the_brand():
    actions = [{"deviceType": "oven", "command": {"action": "setPower", "power": True}}]
    with pytest.raises(sc.ScenarioError):
        sc.validate_actions(actions, brand_row=AWS_B)


def test_an_action_inside_the_brand_saves_as_before():
    built = sc.build_scenario("u", "Fan", AT_SEVEN, FAN_ON, now=NOW, brand_row=AWS_B)
    assert built["item"]["deviceActions"][0]["deviceId"] == "living-fan-1"


def test_a_device_state_trigger_may_only_watch_the_brands_devices():
    watch_tv = {"sceneType": "device_state", "subject": "living-tvlight-1",
                "conditionValue": "on"}
    with pytest.raises(sc.ScenarioError) as exc:
        sc.validate_trigger(watch_tv, brand_row=AWS_B)
    assert "living-tvlight-1" not in str(exc.value).split("Known ids:")[1]
    watch_fan = dict(watch_tv, subject="living-fan-1")
    assert sc.validate_trigger(watch_fan, brand_row=AWS_B)[0]["subject"] == "living-fan-1"


def test_a_brand_without_a_sensor_cannot_save_a_threshold_scene():
    hot = {"sceneType": "sensor", "subject": "temperature", "conditionValue": 26,
           "calculationType": "above"}
    assert sc.validate_trigger(hot, brand_row=AWS_B)[0]["subject"] == "temperature"
    with pytest.raises(sc.ScenarioError, match="sensor metric"):
        sc.validate_trigger(hot, brand_row=NO_SENSOR)


def test_without_a_brand_row_the_whole_catalog_still_validates():
    """The default every existing caller gets: unchanged behaviour."""
    built = sc.build_scenario("u", "Breakfast", AT_SEVEN, OVEN_ON, now=NOW)
    assert built["item"]["deviceActions"][0]["deviceId"] == "kitchen-oven-1"
    assert sc._sensor_metrics() == sc._sensor_metrics(None)
