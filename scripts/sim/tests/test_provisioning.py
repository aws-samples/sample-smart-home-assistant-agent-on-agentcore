"""The admin's sign-in is resolved on first use, through admin_credentials.py.

`AdminPassword` is no longer a stack output, so the Provisioner must not expect
one in its config, and must not keep the password once it has the token.
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, SCRIPTS)

from sim import provisioning as PV  # noqa: E402

CFG = {"region": "us-west-2", "userPoolId": "us-west-2_x", "userPoolClientId": "client",
       "adminApiUrl": "https://api.example.com/prod/", "skillsTableName": "t",
       "agentRuntimeArn": "arn", "adminOutputs": {"AdminUsername": "admin@x"}}


class _Idp:
    def __init__(self):
        self.auth = []

    def initiate_auth(self, **kw):
        self.auth.append(kw["AuthParameters"])
        return {"AuthenticationResult": {"IdToken": "tok"}}


def test_admin_password_is_resolved_lazily_and_not_kept(monkeypatch):
    looked_up = []

    def fake_admin_login(outputs, region=None):
        looked_up.append((outputs, region))
        return outputs["AdminUsername"], "secret-pw"

    monkeypatch.setattr(PV, "admin_login", fake_admin_login)
    prov = PV.Provisioner(CFG, "sim-pw")
    prov._idp = _Idp()
    assert looked_up == []  # constructing it (e.g. for `status`) needs no secret

    assert prov._admin_headers()["Authorization"] == "Bearer tok"
    prov._admin_headers()  # cached token: no second lookup or sign-in
    assert looked_up == [({"AdminUsername": "admin@x"}, "us-west-2")]
    assert prov._idp.auth == [{"USERNAME": "admin@x", "PASSWORD": "secret-pw"}]
    assert "secret-pw" not in repr(vars(prov))
