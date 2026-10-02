"""Device catalog loading and command validation, shared by the IoT Lambdas.

`device-catalog.json` is the single source of truth for the simulated fleet
(see the `$comment` block inside it). This module is the Python half of that
contract: iot-control validates against it, iot-discovery serves it, and both
get the file copied in next to them at build time by
scripts/01-install-deps.sh.

Three behaviours here are deliberate departures from the hardcoded table this
replaces (cdk/lambda/iot-control/index.py's DEVICE_COMMANDS):

1. Out-of-range integers are CLAMPED, not rejected. The old code returned an
   error for "set the fan to 20", which left the agent with nothing useful to
   say. Clamping plus a warning is what lets it answer "that fan goes up to 8,
   so I set it to 8" — the behaviour the requirements actually describe.
2. Declared types are ENFORCED. The old table carried a "types" key that
   validate_command never read, so {"action": "setPower", "power": "yes"}
   passed validation and reached the device as a string.
3. Read-only devices reject writes with a hint rather than a bare error, so
   "turn on the thermometer" can be answered by querying instead.

Each brand sells a SUBSET of this one catalog (see "Per-brand catalogs" below):
every lookup takes the caller's brand registry row as `brand_row`, and a device
outside it is refused exactly like one that does not exist.
"""

import json
import os

_CATALOG = None

# Colors are the one string-shaped capability, and the frontend parses them with
# slice()/parseInt, so anything but #RRGGBB silently renders as garbage.
_HEX_LEN = 7


def _catalog_path():
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "device-catalog.json")


def load_catalog():
    """Parse and cache the catalog. Raises if it is missing or malformed —
    a Lambda with no catalog cannot validate anything, and failing at import
    is far easier to diagnose than silently accepting every command."""
    global _CATALOG
    if _CATALOG is None:
        with open(_catalog_path(), encoding="utf-8") as fh:
            _CATALOG = json.load(fh)
    return _CATALOG


# ---------------------------------------------------------------------------
# Per-brand catalogs
# ---------------------------------------------------------------------------
#
# Several brands share this platform and each sells a subset of the one catalog
# (AWS-B has no kitchen appliances). A brand's registry row (shared/brands.py)
# names its subset as `deviceIds`; a row without the field has the whole catalog,
# which is what every brand had before brands had catalogs of their own.
#
# Every lookup below takes that row as `brand_row`. None means the whole catalog:
# the answer for a caller with no brand (platform staff), and the unchanged
# behaviour of every caller written before brands existed. The IoT Lambdas are the
# places that MUST pass it, because they are where a command is accepted.
#
# A device outside the brand's subset is indistinguishable from one that does not
# exist: "Unknown device", listing only the brand's own devices. That is the truth
# from the user's side (it is not in their home), it gives the model the list it
# can actually use, and it does not tell one brand's users what another sells.

# The reply when a caller's brand catalog cannot be determined (the binding or the
# registry cannot be read, or names a brand with no row). Shared so the three IoT
# Lambdas refuse in the same words.
#
# They fail CLOSED, deliberately. Serving the whole catalog instead would expose no
# other user's data (topics and state rows are per sub), but the agent would then
# list, and "successfully" command, appliances this brand does not sell, publishing
# to topics no simulator of that brand subscribes to: a confident wrong answer,
# which is worse than an honest refusal the user can retry.
BRAND_SCOPE_UNAVAILABLE = (
    "Could not determine which devices this account has, so nothing was read or "
    "changed. This is usually temporary; try again shortly."
)


class BrandScopeError(ValueError):
    """The caller's brand catalog cannot be determined, so no device is served."""


def brand_device_ids(brand_row):
    """The deviceIds a brand row limits its users to, or None for the whole catalog.

    None when there is no row or the row has no `deviceIds`. Otherwise a frozenset,
    possibly empty: `[]` is a brand that sells nothing yet, NOT "everything", because
    reading an emptied list as unlimited would hand every device to the brand whose
    admin just removed them all. Ids the catalog does not know match nothing.

    Raises BrandScopeError on a value that is not a collection of strings, rather
    than guessing: a bare string would otherwise be read as a set of characters.
    DynamoDB returns the attribute as a list (L) or, if written as a string set
    (SS), a set; both are accepted.
    """
    if not brand_row:
        return None
    raw = brand_row.get("deviceIds")
    if raw is None:
        return None
    if not isinstance(raw, (list, tuple, set, frozenset)) or not all(
            isinstance(i, str) for i in raw):
        raise BrandScopeError(
            f"brand {brand_row.get('skillName', '?')!r} has a malformed deviceIds "
            f"({type(raw).__name__}); expected a list of device ids")
    return frozenset(raw)


def brand_row_for(bound_brand, registry_rows):
    """The registry row that scopes a caller's catalog; None for the whole catalog.

    `bound_brand` is the caller's binding (brands.binding: the brand id, or None
    when unbound); `registry_rows` is brands.registry (ACTIVE brands only).

    An UNBOUND caller gets the whole catalog: platform staff carry no brand, and so
    does a user from before brands who was never migrated. A caller bound to a brand
    with no active row is refused with BrandScopeError instead: the binding says
    which brand they belong to, so serving the whole catalog would hand them
    another brand's appliances on the strength of a missing row.
    """
    if not bound_brand:
        return None
    row = (registry_rows or {}).get(bound_brand)
    if row is None:
        raise BrandScopeError(f"brand {bound_brand!r} has no active registry row")
    # Checked here, at the one place a caller's scope is decided, so a malformed
    # row is refused up front instead of surfacing from whichever lookup runs first.
    brand_device_ids(row)
    return row


def normalise_device_ids(raw):
    """A brand's `deviceIds` as it should be STORED: catalog order, no duplicates.

    For whoever writes the field (scripts/setup-brands.py, the admin API). Raises
    ValueError naming every id the catalog does not know, so a typo is refused at
    write time instead of saved as a device that silently never appears.
    """
    if isinstance(raw, (str, bytes)) or not isinstance(raw, (list, tuple, set, frozenset)):
        raise ValueError("deviceIds must be a list of device ids")
    wanted = set()
    for item in raw:
        if not isinstance(item, str) or not item:
            raise ValueError(f"deviceIds holds a non-id value: {item!r}")
        wanted.add(item)
    unknown = sorted(wanted - set(device_ids()))
    if unknown:
        raise ValueError(f"unknown device ids: {', '.join(unknown)}. "
                         f"Known devices: {', '.join(device_ids())}")
    return [did for did in device_ids() if did in wanted]


def devices(brand_row=None):
    """Catalog devices in catalog order; only the brand's when `brand_row` is given."""
    allowed = brand_device_ids(brand_row)
    if allowed is None:
        return load_catalog()["devices"]
    return [d for d in load_catalog()["devices"] if d["deviceId"] in allowed]


def device_by_id(device_id, brand_row=None):
    for d in devices(brand_row):
        if d["deviceId"] == device_id:
            return d
    return None


def device_ids(brand_row=None):
    return [d["deviceId"] for d in devices(brand_row)]


def rooms(brand_row=None):
    """Room key -> localised names, for the rooms that hold any of the brand's devices.

    The whole map without a brand row. With one, a room the brand has nothing in is
    left out, so "what is in my kitchen" is not answered with an empty kitchen.
    """
    all_rooms = load_catalog().get("rooms", {})
    if brand_device_ids(brand_row) is None:
        return all_rooms
    used = {d.get("room") for d in devices(brand_row)}
    return {key: names for key, names in all_rooms.items() if key in used}


def resolve_device(device_id=None, device_type=None, brand_row=None):
    """Find a device by id, falling back to the first of a given type.

    The type fallback exists for backward compatibility: skills and the voice
    agent's all-devices loop were written against `device_type` when that was
    also the topic segment. Ambiguous by construction once a type has more than
    one instance, so callers that care about a specific unit must pass deviceId.

    Only the brand's devices resolve when `brand_row` is given; anything else gets
    the same "Unknown" reply as a device that does not exist (see above).
    """
    scoped = devices(brand_row)
    if device_id:
        d = device_by_id(device_id, brand_row)
        if d:
            return d, None
        known = ", ".join(d["deviceId"] for d in scoped) or "none"
        return None, f"Unknown device '{device_id}'. Known devices: {known}"
    if device_type:
        matches = [d for d in scoped if d["deviceType"] == device_type]
        if not matches:
            known = ", ".join(sorted({d["deviceType"] for d in scoped})) or "none"
            return None, f"Unknown device type '{device_type}'. Known types: {known}"
        return matches[0], None
    return None, "Either device_id or device_type is required"


def is_readonly(device):
    """True for devices that only report (sensors) — they declare no actions."""
    return not device.get("actions")


def validate_command(device, command):
    """Validate and normalise one command against a device's capabilities.

    Returns (ok, normalised_command, warnings). `normalised_command` carries
    clamped values, so callers must forward THAT rather than the input. On
    failure `normalised_command` is None and warnings[0] is the reason.
    """
    warnings = []

    action = command.get("action")
    if not action:
        return False, None, ["Missing 'action' in command"]

    if is_readonly(device):
        metrics = ", ".join(device.get("capabilities", {}).keys())
        return False, None, [
            f"'{device['deviceId']}' is a read-only sensor and accepts no commands. "
            f"Query it instead for: {metrics}"
        ]

    actions = device.get("actions", {})
    if action not in actions:
        return False, None, [
            f"Invalid action '{action}' for {device['deviceId']}. "
            f"Valid: {', '.join(actions.keys())}"
        ]

    spec = actions[action]
    for param in spec.get("required", []):
        if param not in command:
            return False, None, [f"Missing required parameter '{param}' for action '{action}'"]

    caps = device.get("capabilities", {})
    allowed = set(spec.get("required", [])) | set(spec.get("optional", []))

    # Side effects the device performs itself: setting a fan speed runs the fan,
    # picking a light effect turns the light on. Seeded before the caller's own
    # parameters so an explicit value still wins, and applied here rather than in
    # each caller so the simulator and the control path agree on what a command
    # means.
    #
    # Only `action` and the action's OWN parameters are copied across. This used to
    # be `out.update(command)`, which forwarded every key the caller sent —
    # including ones no action declares, which therefore reached the device having
    # been validated by nothing. That is how a readonly capability stops being
    # readonly: `{"action": "setSyncMode", "bluetooth": "connected"}` was accepted
    # and published, so anything that can phrase a command (a model, or a prompt
    # injection reaching one) could assert a state the device alone is allowed to
    # report. Unknown keys are now dropped rather than refused — a caller adding a
    # harmless extra should not fail — but they go no further than here.
    implied = dict(spec.get("implies") or {})
    out = dict(implied)
    out["action"] = action
    # An IMPLIED key may be overridden: "set the fan to speed 3 but leave it off"
    # is a real request, and `implies` is a default rather than a constraint. Those
    # overrides are validated below like any other parameter, because the implied
    # key names a capability by construction.
    for param in set(allowed) | set(implied):
        if param in command:
            out[param] = command[param]
    # Wire parameter names usually match the capability they set, but not always
    # — setOscillation carries `enabled`, setEffect carries `colors` for the
    # `segments` capability. `params` states those mappings explicitly; guessing
    # from `writes` silently validated colors against the effect enum.
    param_caps = spec.get("params", {})

    for param in allowed:
        if param not in command:
            continue
        value = command[param]
        cap_name = param_caps.get(param, param)
        cap = caps.get(cap_name)
        if not cap:
            # Every accepted parameter must resolve to a capability, or it would
            # reach the device unvalidated.
            return False, None, [
                f"'{param}' on action '{action}' maps to unknown capability "
                f"'{cap_name}' for {device['deviceId']} (catalog bug)"
            ]
        ok, normalised, warning = _check_value(param, value, cap, device)
        if not ok:
            return False, None, [warning]
        if warning:
            warnings.append(warning)
        out[param] = normalised

    return True, out, warnings


def _check_value(param, value, cap, device):
    """Validate one parameter. Returns (ok, normalised_value, warning_or_None)."""
    kind = cap.get("type")

    if kind == "boolean":
        # Enforced, unlike the old table's unread "types" key. Note bool is a
        # subclass of int in Python, so this must precede any numeric check.
        if not isinstance(value, bool):
            return False, None, f"'{param}' must be true or false, got {value!r}"
        return True, value, None

    if kind == "integer":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return False, None, f"'{param}' must be a number, got {value!r}"
        low, high = cap.get("min"), cap.get("max")
        if low is not None and value < low:
            return True, low, (
                f"{label(device)} accepts {param} from {low} to {high}; "
                f"{value} is below the minimum, so it was set to {low}."
            )
        if high is not None and value > high:
            return True, high, (
                f"{label(device)} accepts {param} from {low} to {high}; "
                f"{value} is above the maximum, so it was set to {high}."
            )
        return True, value, None

    if kind == "enum":
        values = cap.get("values", [])
        if value not in values:
            return False, None, (
                f"Invalid value for '{param}': {value!r}. Valid: {', '.join(map(str, values))}"
            )
        return True, value, None

    if kind == "color":
        if not isinstance(value, str) or not value.startswith("#") or len(value) != _HEX_LEN:
            return False, None, f"'{param}' must be a #RRGGBB hex color, got {value!r}"
        try:
            int(value[1:], 16)
        except ValueError:
            return False, None, f"'{param}' is not valid hex: {value!r}"
        return True, value.lower(), None

    if kind == "segments":
        # A per-segment color list for addressable strips. Longer lists are
        # truncated rather than refused: an effect generator that does not know
        # the strip length should still produce something visible.
        if not isinstance(value, list):
            return False, None, f"'{param}' must be a list of #RRGGBB colors"
        count = cap.get("count", len(value))
        if len(value) > count:
            return True, value[:count], (
                f"{label(device)} has {count} segments; the extra "
                f"{len(value) - count} color(s) were dropped."
            )
        return True, value, None

    if kind == "readonly":
        return False, None, f"'{param}' is read-only and cannot be set"

    return True, value, None


def label(device):
    """Human-readable device name, for messages the agent relays to the user."""
    name = device.get("displayName") or {}
    if isinstance(name, dict):
        return name.get("en") or device["deviceId"]
    return name or device["deviceId"]


def discovery_payload(brand_row=None):
    """The device list as the agent sees it: the brand's devices with `brand_row`.

    `deviceType` and `powerOn`/`powerOff` are load-bearing and must stay:
    agent/voice_session.py's turn_on_all_devices reads exactly those fields to
    run its power-on loop, so dropping them would break all-devices voice
    control silently.
    """
    room_names = load_catalog().get("rooms", {})
    out = []
    for d in devices(brand_row):
        entry = {
            "deviceId": d["deviceId"],
            "deviceType": d["deviceType"],
            "displayName": label(d),
            "room": d.get("room"),
            "roomName": (room_names.get(d.get("room"), {}) or {}).get("en", d.get("room")),
            "connectivity": d.get("connectivity"),
            "capabilities": d.get("capabilities", {}),
            "actions": list(d.get("actions", {}).keys()),
            "readOnly": is_readonly(d),
        }
        if d.get("powerOn"):
            entry["powerOn"] = d["powerOn"]
        if d.get("powerOff"):
            entry["powerOff"] = d["powerOff"]
        out.append(entry)
    return out
