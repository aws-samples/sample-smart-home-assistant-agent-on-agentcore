import json
import os
import sys
from unittest.mock import MagicMock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import index  # noqa: E402


class _NotFound(Exception):
    pass


def _idp(exists: bool):
    idp = MagicMock()
    idp.exceptions.UserNotFoundException = _NotFound
    if not exists:
        idp.admin_get_user.side_effect = _NotFound()
    return idp


def _secrets():
    s = MagicMock()
    s.get_secret_value.return_value = {"SecretString": json.dumps(
        {"username": "admin@smarthome.local", "password": "Gen3rated-Value"})}
    return s


def test_creates_missing_admin_and_sets_permanent_password():
    idp = _idp(exists=False)
    user = index.ensure_admin(idp, _secrets(), "pool", "arn:s", "admin")
    assert user == "admin@smarthome.local"
    idp.admin_create_user.assert_called_once()
    assert idp.admin_create_user.call_args.kwargs["MessageAction"] == "SUPPRESS"
    kw = idp.admin_set_user_password.call_args.kwargs
    assert kw["Permanent"] is True and kw["Password"] == "Gen3rated-Value"
    idp.admin_add_user_to_group.assert_called_once()


def test_existing_admin_is_rotated_onto_the_secret_not_recreated():
    idp = _idp(exists=True)
    index.ensure_admin(idp, _secrets(), "pool", "arn:s", "admin")
    idp.admin_create_user.assert_not_called()
    idp.admin_set_user_password.assert_called_once()


def test_the_password_is_never_returned(monkeypatch):
    monkeypatch.setattr(index, "_clients", lambda: (_idp(True), _secrets()))
    out = index.handler({"RequestType": "Update", "ResourceProperties": {
        "UserPoolId": "p", "SecretArn": "s"}}, None)
    assert "Gen3rated-Value" not in json.dumps(out)


def test_delete_does_nothing(monkeypatch):
    monkeypatch.setattr(index, "_clients", lambda: (_ for _ in ()).throw(AssertionError))
    assert index.handler({"RequestType": "Delete", "PhysicalResourceId": "x"}, None) == {
        "PhysicalResourceId": "x"}
