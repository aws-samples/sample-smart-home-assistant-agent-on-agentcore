"""The delegation brief names only the caller's brand's devices.

A brief that lists a device the brand does not sell sends the specialist to command
it, and iot-control then refuses it as unknown: a hint that is wrong in a way the
specialist has no reason to doubt. Scoped, the request either matches the brand's
own devices or produces no brief, and the specialist discovers for itself through
the (brand-scoped) `discover_devices`.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import device_brief as db  # noqa: E402

AWS_B = {"skillName": "aws-b", "deviceIds": [
    "living-strip-1", "bedroom-light-1", "living-fan-1", "living-plug-1",
    "living-sensor-1", "living-led-1", "bedroom-humidifier-1", "living-purifier-1"]}


def _ids(devices):
    return [d["deviceId"] for d in devices]


def test_a_device_the_brand_does_not_sell_is_never_briefed():
    assert "living-tvlight-1" in _ids(db.relevant_devices("dim the living room lights"))
    scoped = _ids(db.relevant_devices("dim the living room lights", brand_row=AWS_B))
    assert "living-tvlight-1" not in scoped
    assert scoped == ["living-strip-1", "living-led-1"]


def test_a_request_only_about_devices_outside_the_brand_gets_no_brief():
    """No brief is the module's own "discover for yourself" path."""
    assert db.device_brief("preheat the oven")
    assert db.device_brief("preheat the oven", brand_row=AWS_B) == ""
    assert db.delegation_context("preheat the oven", brand_row=AWS_B) == ""


def test_the_brands_own_devices_are_briefed_exactly_as_before():
    request = "set the bedroom humidifier to 60%"
    assert db.device_brief(request, brand_row=AWS_B) == db.device_brief(request)
    assert "bedroom-humidifier-1" in db.delegation_context(request, brand_row=AWS_B)


def test_no_brand_row_and_a_row_without_device_ids_brief_the_whole_catalog():
    request = "preheat the oven"
    assert db.device_brief(request, brand_row={"skillName": "aws-a"}) == db.device_brief(request)
    assert db.device_brief(request, brand_row=None) == db.device_brief(request)


def test_the_size_cap_counts_only_the_brands_devices():
    """"All the lights" is 4 lights in the whole catalog and 3 for this brand. A cap
    counted on the unscoped list would drop a brief the brand should get."""
    request = "turn on all the lights"
    assert len(db.relevant_devices(request)) == 4
    assert len(db.relevant_devices(request, brand_row=AWS_B)) == 3
    assert db.device_brief(request, max_devices=3) == ""
    assert db.device_brief(request, max_devices=3, brand_row=AWS_B)
