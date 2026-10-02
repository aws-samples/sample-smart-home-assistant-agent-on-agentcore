"""iot-discovery lists the caller's BRAND's devices, decided server side.

The brand comes from the binding of the Cedar-bound `user_id` (the caller's sub),
never from the request. These pin the four outcomes: a brand with a subset, a brand
without one (whole catalog), an unbound caller (staff: whole catalog), and a scope
that cannot be decided, which refuses rather than guessing.
"""

from unittest.mock import MagicMock

import pytest

AWS_B_IDS = ["living-strip-1", "bedroom-light-1", "living-fan-1", "living-plug-1",
             "living-sensor-1", "living-led-1", "bedroom-humidifier-1",
             "living-purifier-1"]
REGISTRY = {"aws-a": {"displayName": "AWS-A"},
            "aws-b": {"displayName": "AWS-B", "deviceIds": AWS_B_IDS}}
BINDINGS = {"sub-a": "aws-a", "sub-b": "aws-b", "sub-gone": "aws-retired"}


@pytest.fixture
def mod(lambda_module):
    return lambda_module("iot_discovery_brand_index")


def _ctx():
    ctx = MagicMock()
    ctx.client_context = None
    return ctx


def test_a_brand_with_a_subset_sees_only_its_devices(mod, brand_table):
    brand_table(mod, bindings=BINDINGS, registry=REGISTRY)
    out = mod.handler({"user_id": "sub-b"}, _ctx())
    assert [d["deviceId"] for d in out["devices"]] == AWS_B_IDS
    assert out["count"] == len(AWS_B_IDS)
    assert set(out["rooms"]) == {"living", "bedroom"}, "no kitchen for a brand with none"


def test_the_voice_power_loop_still_finds_power_payloads_for_a_subset(mod, brand_table):
    """turn_on_all_devices replays deviceType + powerOn off each entry."""
    brand_table(mod, bindings=BINDINGS, registry=REGISTRY)
    out = mod.handler({"user_id": "sub-b"}, _ctx())
    for d in out["devices"]:
        if not d["readOnly"]:
            assert d.get("deviceType") and d.get("powerOn")


def test_a_brand_without_device_ids_sees_the_whole_catalog(mod, brand_table):
    brand_table(mod, bindings=BINDINGS, registry=REGISTRY)
    out = mod.handler({"user_id": "sub-a"}, _ctx())
    assert out["count"] == 12
    assert "kitchen" in out["rooms"]


def test_an_unbound_caller_sees_the_whole_catalog_without_reading_the_registry(mod, brand_table):
    """Platform staff carry no brand."""
    fake = brand_table(mod, bindings=BINDINGS, registry=REGISTRY)
    out = mod.handler({"user_id": "sub-staff"}, _ctx())
    assert out["count"] == 12
    assert [r[0] for r in fake.reads] == ["get_item"]


def test_the_binding_read_uses_the_cedar_bound_sub(mod, brand_table):
    fake = brand_table(mod, bindings=BINDINGS, registry=REGISTRY)
    mod.handler({"user_id": "sub-b"}, _ctx())
    assert fake.reads[0] == ("get_item", {"userId": "sub-b", "skillName": "__brand__"})


def test_an_unreadable_skills_table_refuses_rather_than_serving_everything(mod, brand_table):
    brand_table(mod, fail=True)
    out = mod.handler({"user_id": "sub-b"}, _ctx())
    assert "error" in out and "devices" not in out


def test_a_brand_with_no_active_row_refuses(mod, brand_table):
    brand_table(mod, bindings=BINDINGS, registry=REGISTRY)
    out = mod.handler({"user_id": "sub-gone"}, _ctx())
    assert "error" in out and "devices" not in out


def test_no_skills_table_configured_refuses(mod, brand_table):
    brand_table(mod, bindings=BINDINGS, registry=REGISTRY)
    mod.SKILLS_TABLE_NAME = ""
    out = mod.handler({"user_id": "sub-staff"}, _ctx())
    assert "error" in out and "devices" not in out
