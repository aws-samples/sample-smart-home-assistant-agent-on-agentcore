"""The `__settings__` row holds model choices and nothing about where a user is.

It used to carry a timezone and coordinates. Both existed for the scene scheduler:
the timezone placed a time trigger, the coordinates a sunrise or sunset one. That
scheduler was removed, a scene is a stored definition the user runs by asking for
it, and the task-management agent no longer asks whether a location is on file. A
setting nothing reads is a control that looks like it does something, so the
fields, their validation and the console editor went with it.
"""

import json
from unittest.mock import MagicMock

import index


def _event(body=None):
    return {"pathParameters": {"userId": "sub-1"},
            "body": json.dumps(body) if body is not None else None}


def _table(monkeypatch, item=None):
    table = MagicMock()
    table.get_item.return_value = {"Item": item} if item else {}
    monkeypatch.setattr(index, "table", table)
    monkeypatch.setattr(index, "_resolve_ddb_user_key", lambda u: u)
    return table


def test_settings_are_read_without_a_location(monkeypatch):
    _table(monkeypatch, {"userId": "sub-1", "skillName": "__settings__",
                         "modelId": "m", "timezone": "Asia/Shanghai",
                         "latitude": 31, "longitude": 121})
    body = json.loads(index.get_settings(_event())["body"])
    assert body["modelId"] == "m"
    for gone in ("timezone", "latitude", "longitude"):
        assert gone not in body, gone


def test_an_empty_settings_row_has_no_location_either(monkeypatch):
    _table(monkeypatch)
    body = json.loads(index.get_settings(_event())["body"])
    for gone in ("timezone", "latitude", "longitude"):
        assert gone not in body, gone


def test_a_save_stores_no_location_and_drops_a_stale_one(monkeypatch):
    """An older console may still send the fields, and an older row may still
    hold them. Neither is an error; neither is kept."""
    table = _table(monkeypatch, {"userId": "sub-1", "skillName": "__settings__",
                                 "modelId": "m", "modelEndpoint": "runtime",
                                 "timezone": "Asia/Tokyo",
                                 "latitude": 35, "longitude": 139})
    out = index.update_settings(_event({
        "modelId": "m", "timezone": "not/a-zone", "latitude": 999}))
    assert out["statusCode"] == 200
    stored = table.put_item.call_args.kwargs["Item"]
    assert stored["modelId"] == "m" and stored["modelEndpoint"] == "runtime"
    for gone in ("timezone", "latitude", "longitude"):
        assert gone not in stored, gone
        assert gone not in json.loads(out["body"]), gone


def test_the_location_validators_are_gone():
    for name in ("_validate_location", "_coord_out"):
        assert not hasattr(index, name), name


def test_settings_handlers_unquote_the_path_userid():
    """An email in a URL path arrives percent-encoded.

    Writing `admin%40smarthome.local` as the partition key produces a row the
    AGENT can never find, and the agent is the reader of the model choices kept
    here. Asserted on the source because the handlers close over a module-level
    table and the decoding is one line of string handling.
    """
    import inspect

    for handler in (index.get_settings, index.update_settings):
        src = inspect.getsource(handler)
        assert "unquote(path_params.get(\"userId\"" in src, handler.__name__
