"""Per-brand device catalogs: the pure filter every device path applies.

Each brand sells a subset of the one catalog, named by `deviceIds` on its registry
row. The rules pinned here are the ones a wrong change would break silently:
absent means the whole catalog while an EMPTY list means none, a device outside the
subset is refused exactly like one that does not exist, and a caller bound to a
brand with no row is refused rather than handed the whole catalog.
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import device_catalog as dc  # noqa: E402

AWS_B_IDS = ["living-strip-1", "bedroom-light-1", "living-fan-1", "living-plug-1",
             "living-sensor-1", "living-led-1", "bedroom-humidifier-1",
             "living-purifier-1"]
AWS_B = {"skillName": "aws-b", "deviceIds": AWS_B_IDS}
AWS_A = {"skillName": "aws-a"}  # no deviceIds: the whole catalog


# ---------------------------------------------------------------------------
# Reading the field
# ---------------------------------------------------------------------------

def test_no_row_and_a_row_without_device_ids_both_mean_the_whole_catalog():
    assert dc.brand_device_ids(None) is None
    assert dc.brand_device_ids({}) is None
    assert dc.brand_device_ids(AWS_A) is None
    assert dc.devices(AWS_A) == dc.devices() == dc.devices(None)


def test_an_empty_list_is_a_brand_with_no_devices_not_an_unlimited_one():
    """Reading [] as "everything" would hand every device to the brand whose admin
    just removed them all."""
    empty = {"skillName": "x", "deviceIds": []}
    assert dc.brand_device_ids(empty) == frozenset()
    assert dc.devices(empty) == []
    assert dc.discovery_payload(empty) == []


def test_a_string_set_from_dynamodb_is_accepted_like_a_list():
    as_set = {"skillName": "aws-b", "deviceIds": set(AWS_B_IDS)}
    assert dc.device_ids(as_set) == dc.device_ids(AWS_B)


@pytest.mark.parametrize("bad", ["living-fan-1", 7, {"living-fan-1": True}, [1, 2]])
def test_a_malformed_device_ids_is_refused_rather_than_guessed(bad):
    """A bare string would otherwise be iterated as a set of characters."""
    with pytest.raises(dc.BrandScopeError):
        dc.brand_device_ids({"skillName": "x", "deviceIds": bad})


# ---------------------------------------------------------------------------
# Filtering
# ---------------------------------------------------------------------------

def test_the_brand_subset_keeps_catalog_order_and_only_its_devices():
    got = dc.device_ids(AWS_B)
    assert set(got) == set(AWS_B_IDS)
    full_order = dc.device_ids()
    assert got == [d for d in full_order if d in AWS_B_IDS]


def test_ids_the_catalog_does_not_know_match_nothing():
    row = {"skillName": "x", "deviceIds": ["living-fan-1", "retired-device-9"]}
    assert dc.device_ids(row) == ["living-fan-1"]


def test_rooms_without_any_of_the_brands_devices_are_left_out():
    assert set(dc.rooms(AWS_B)) == {"living", "bedroom"}
    assert set(dc.rooms()) == {"living", "bedroom", "kitchen"}
    assert dc.rooms(AWS_A) == dc.rooms()


def test_discovery_lists_only_the_brands_devices():
    payload = dc.discovery_payload(AWS_B)
    assert [e["deviceId"] for e in payload] == dc.device_ids(AWS_B)
    assert not any(e["room"] == "kitchen" for e in payload)
    assert len(dc.discovery_payload()) == len(dc.device_ids())


# ---------------------------------------------------------------------------
# Resolution: outside the brand is the same as nonexistent
# ---------------------------------------------------------------------------

def test_a_device_outside_the_brand_is_refused_like_an_unknown_one():
    device, err = dc.resolve_device("kitchen-oven-1", brand_row=AWS_B)
    _, unknown_err = dc.resolve_device("no-such-device", brand_row=AWS_B)
    assert device is None
    assert err.startswith("Unknown device 'kitchen-oven-1'.")
    # Same shape as a genuinely unknown id, and the list it offers is the brand's.
    assert err.split(". ", 1)[1] == unknown_err.split(". ", 1)[1]
    assert "kitchen-oven-1" not in err.split(". ", 1)[1]
    assert "living-fan-1" in err


def test_the_type_fallback_only_finds_the_brands_devices():
    assert dc.resolve_device(device_type="oven", brand_row=AWS_B)[0] is None
    _, err = dc.resolve_device(device_type="oven", brand_row=AWS_B)
    assert "oven" not in err.split("Known types:")[1]
    device, err = dc.resolve_device(device_type="fan", brand_row=AWS_B)
    assert err is None and device["deviceId"] == "living-fan-1"


def test_a_device_inside_the_brand_resolves_as_before():
    device, err = dc.resolve_device("bedroom-light-1", brand_row=AWS_B)
    assert err is None and device is dc.device_by_id("bedroom-light-1")


def test_a_brand_with_no_devices_says_so_rather_than_listing_nothing():
    _, err = dc.resolve_device("living-fan-1", brand_row={"skillName": "x", "deviceIds": []})
    assert err.endswith("Known devices: none")


# ---------------------------------------------------------------------------
# Deciding a caller's scope from the binding and the registry
# ---------------------------------------------------------------------------

def test_an_unbound_caller_gets_the_whole_catalog():
    """Platform staff carry no brand."""
    assert dc.brand_row_for(None, {"aws-b": AWS_B}) is None
    assert dc.brand_row_for("", {}) is None


def test_a_bound_caller_gets_their_brands_row():
    assert dc.brand_row_for("aws-b", {"aws-a": AWS_A, "aws-b": AWS_B}) is AWS_B


def test_a_caller_bound_to_a_brand_with_no_active_row_is_refused():
    """Not the whole catalog: the binding says which brand they are, and a missing
    row must not widen that into every other brand's appliances."""
    with pytest.raises(dc.BrandScopeError):
        dc.brand_row_for("aws-retired", {"aws-a": AWS_A})


def test_a_malformed_row_is_refused_where_the_scope_is_decided():
    with pytest.raises(dc.BrandScopeError):
        dc.brand_row_for("x", {"x": {"skillName": "x", "deviceIds": "living-fan-1"}})


# ---------------------------------------------------------------------------
# Normalising what gets stored
# ---------------------------------------------------------------------------

def test_stored_device_ids_are_catalog_ordered_and_deduplicated():
    raw = ["living-purifier-1", "bedroom-light-1", "living-purifier-1"]
    assert dc.normalise_device_ids(raw) == ["bedroom-light-1", "living-purifier-1"]
    assert dc.normalise_device_ids([]) == []


def test_an_unknown_id_is_refused_at_write_time_and_named():
    with pytest.raises(ValueError, match="kitchen-toaster-1"):
        dc.normalise_device_ids(["living-fan-1", "kitchen-toaster-1"])


@pytest.mark.parametrize("bad", ["living-fan-1", None, [""], [3]])
def test_a_non_list_or_a_non_id_is_refused_at_write_time(bad):
    with pytest.raises(ValueError):
        dc.normalise_device_ids(bad)
