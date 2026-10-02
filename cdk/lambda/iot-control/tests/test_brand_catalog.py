"""iot-control accepts commands only for the caller's BRAND's devices.

A device outside the brand's `deviceIds` is refused exactly like an unknown device,
and NOTHING is published: the topic is the user's own, so a stray publish leaks
nothing, but it would be reported to the agent as a success for a device the user
does not have. The brand comes from the binding of the Cedar-bound `user_id`.
"""

import json
from unittest.mock import MagicMock, patch

import pytest

AWS_B_IDS = ["living-strip-1", "bedroom-light-1", "living-fan-1", "living-plug-1",
             "living-sensor-1", "living-led-1", "bedroom-humidifier-1",
             "living-purifier-1"]
REGISTRY = {"aws-a": {"displayName": "AWS-A"},
            "aws-b": {"displayName": "AWS-B", "deviceIds": AWS_B_IDS}}
BINDINGS = {"sub-a": "aws-a", "sub-b": "aws-b"}
POWER_ON = {"action": "setPower", "power": True}


@pytest.fixture
def mod(lambda_module):
    with patch("boto3.client") as mock_client:
        mock_client.return_value = MagicMock()
        module = lambda_module("iot_control_brand_index")
    module.iot_client = MagicMock()
    return module


def _ctx():
    ctx = MagicMock()
    ctx.client_context = None
    return ctx


def test_a_device_outside_the_brand_is_refused_like_an_unknown_one(mod, brand_table):
    brand_table(mod, bindings=BINDINGS, registry=REGISTRY)
    out = mod.handler({"user_id": "sub-b", "device_id": "kitchen-oven-1",
                       "command": {"action": "setMode", "mode": "preheat"}}, _ctx())
    assert out["error"].startswith("Unknown device 'kitchen-oven-1'.")
    listed = out["error"].split("Known devices:")[1]
    assert "kitchen" not in listed, "the refusal lists only the brand's own devices"
    assert not mod.iot_client.publish.called


def test_the_type_fallback_cannot_reach_a_device_outside_the_brand(mod, brand_table):
    brand_table(mod, bindings=BINDINGS, registry=REGISTRY)
    out = mod.handler({"user_id": "sub-b", "device_type": "tv_light",
                       "command": POWER_ON}, _ctx())
    assert "error" in out and not mod.iot_client.publish.called


def test_a_device_inside_the_brand_is_commanded_on_the_callers_topic(mod, brand_table):
    brand_table(mod, bindings=BINDINGS, registry=REGISTRY)
    out = mod.handler({"user_id": "sub-b", "device_id": "living-fan-1",
                       "command": POWER_ON}, _ctx())
    kwargs = mod.iot_client.publish.call_args.kwargs
    assert kwargs["topic"] == "smarthome/sub-b/living-fan-1/command"
    assert json.loads(kwargs["payload"].decode()) == POWER_ON
    assert out["deviceId"] == "living-fan-1"


def test_a_brand_without_device_ids_commands_the_whole_catalog(mod, brand_table):
    brand_table(mod, bindings=BINDINGS, registry=REGISTRY)
    mod.handler({"user_id": "sub-a", "device_id": "kitchen-oven-1",
                 "command": {"action": "setMode", "mode": "preheat"}}, _ctx())
    assert mod.iot_client.publish.call_args.kwargs["topic"] == \
        "smarthome/sub-a/kitchen-oven-1/command"


def test_an_unbound_caller_commands_the_whole_catalog(mod, brand_table):
    brand_table(mod, bindings=BINDINGS, registry=REGISTRY)
    mod.handler({"user_id": "sub-staff", "device_id": "living-tvlight-1",
                 "command": POWER_ON}, _ctx())
    assert mod.iot_client.publish.called


def test_an_unreadable_skills_table_refuses_without_publishing(mod, brand_table):
    brand_table(mod, fail=True)
    out = mod.handler({"user_id": "sub-b", "device_id": "living-fan-1",
                       "command": POWER_ON}, _ctx())
    assert "error" in out and not mod.iot_client.publish.called


def test_a_registry_read_failure_refuses_without_publishing(mod, brand_table):
    fake = brand_table(mod, bindings=BINDINGS, registry=REGISTRY)

    def _throttled(**kwargs):
        raise RuntimeError("ProvisionedThroughputExceededException")

    fake.query = _throttled
    out = mod.handler({"user_id": "sub-b", "device_id": "living-fan-1",
                       "command": POWER_ON}, _ctx())
    assert "error" in out and not mod.iot_client.publish.called


def test_a_brand_with_no_active_row_refuses_without_publishing(mod, brand_table):
    brand_table(mod, bindings={"sub-x": "aws-retired"}, registry=REGISTRY)
    out = mod.handler({"user_id": "sub-x", "device_id": "living-fan-1",
                       "command": POWER_ON}, _ctx())
    assert "error" in out and not mod.iot_client.publish.called
