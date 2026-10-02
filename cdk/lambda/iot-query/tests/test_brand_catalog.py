"""iot-query reads only the caller's BRAND's devices.

A device outside the brand is "Unknown device", and "all my devices" is all of the
brand's: reading another brand's device would only ever add a "not reported yet"
entry for an appliance the user does not have. The brand comes from the binding of
the Cedar-bound `user_id`, and a scope that cannot be decided refuses.
"""

from unittest.mock import MagicMock, patch

import pytest

AWS_B_IDS = ["living-strip-1", "bedroom-light-1", "living-fan-1", "living-plug-1",
             "living-sensor-1", "living-led-1", "bedroom-humidifier-1",
             "living-purifier-1"]
REGISTRY = {"aws-a": {"displayName": "AWS-A"},
            "aws-b": {"displayName": "AWS-B", "deviceIds": AWS_B_IDS}}
BINDINGS = {"sub-a": "aws-a", "sub-b": "aws-b"}


@pytest.fixture
def mod(lambda_module):
    with patch("boto3.resource") as res:
        res.return_value = MagicMock()
        module = lambda_module("iot_query_brand_index")
    return module


def _ctx(tool=""):
    ctx = MagicMock()
    ctx.client_context = MagicMock()
    ctx.client_context.custom = {"bedrockAgentCoreToolName": f"Target___{tool}"} if tool else {}
    return ctx


def _state_table(mod):
    state = MagicMock()
    state.get_item.return_value = {"Item": {"state": {"power": True}, "online": True}}
    history = MagicMock()
    history.query.return_value = {"Items": []}
    mod._table = lambda name: history if "history" in name else state
    return state, history


def test_all_devices_means_all_of_the_brands(mod, brand_table):
    brand_table(mod, bindings=BINDINGS, registry=REGISTRY)
    state, _ = _state_table(mod)
    out = mod.handler({"user_id": "sub-b"}, _ctx())
    assert [d["deviceId"] for d in out["devices"]] == AWS_B_IDS
    read = [c.kwargs["Key"]["deviceId"] for c in state.get_item.call_args_list]
    assert read == AWS_B_IDS, "no state row is read for a device outside the brand"


def test_a_device_outside_the_brand_is_unknown(mod, brand_table):
    brand_table(mod, bindings=BINDINGS, registry=REGISTRY)
    state, _ = _state_table(mod)
    out = mod.handler({"user_id": "sub-b", "device_id": "kitchen-icemaker-1"}, _ctx())
    assert out["error"].startswith("Unknown device 'kitchen-icemaker-1'.")
    assert not state.get_item.called


def test_history_resolves_the_sensor_within_the_brand(mod, brand_table):
    brand_table(mod, bindings=BINDINGS, registry=REGISTRY)
    _, history = _state_table(mod)
    out = mod.handler({"user_id": "sub-b", "metric": "temperature", "hours": 2},
                      _ctx("query_sensor_history"))
    assert out["deviceId"] == "living-sensor-1"
    assert history.query.called


def test_history_on_a_device_outside_the_brand_is_unknown(mod, brand_table):
    brand_table(mod, bindings=BINDINGS, registry=REGISTRY)
    _, history = _state_table(mod)
    out = mod.handler({"user_id": "sub-b", "device_id": "kitchen-oven-1", "hours": 2},
                      _ctx("query_sensor_history"))
    assert "error" in out and not history.query.called


def test_a_brand_without_device_ids_and_an_unbound_caller_read_the_whole_catalog(mod, brand_table):
    brand_table(mod, bindings=BINDINGS, registry=REGISTRY)
    _state_table(mod)
    for sub in ("sub-a", "sub-staff"):
        assert mod.handler({"user_id": sub}, _ctx())["count"] == 12


def test_an_unreadable_skills_table_refuses_without_reading_state(mod, brand_table):
    brand_table(mod, fail=True)
    state, _ = _state_table(mod)
    out = mod.handler({"user_id": "sub-b"}, _ctx())
    assert "error" in out and "devices" not in out
    assert not state.get_item.called
