"""Tests for the simulated user's request to the runtime, without the network.

The runtimes are CUSTOM_JWT: the edge refuses SigV4, so the only credential a
turn may carry is the user's idToken as a bearer, and the runtime takes the
user from that token alone. A request that still sends `userId` or the old
custom auth header would "work" against a stale AWS_IAM runtime and hide that
the harness never moved, so both are asserted absent.
"""
import base64
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, SCRIPTS)

from sim import agent_client as AC  # noqa: E402

SUB = "0123abcd-4567-89ef-0123-456789abcdef"  # a real Cognito sub is a UUID
ARN = "arn:aws:bedrock-agentcore:us-west-2:123456789012:runtime/smarthome-abc"
CFG = {"region": "us-west-2", "userPoolId": "us-west-2_x",
       "userPoolClientId": "client", "agentRuntimeArn": ARN}


def _jwt(claims: dict) -> str:
    def b64(d: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")
    return f"{b64({'alg': 'none'})}.{b64(claims)}.sig"


def _signed_in_user() -> AC.AgentUser:
    user = AC.AgentUser("simuser+a@example.com", "pw", CFG)
    user._id_token = _jwt({"sub": SUB, "exp": int(time.time()) + 3600})
    user._token_expiry = time.time() + 3000
    user.sub = SUB
    user.start_session()
    return user


class _Resp:
    def __init__(self, status: int, body: dict, headers: dict | None = None):
        self.status_code = status
        self._body = body
        self.headers = headers or {}
        self.text = json.dumps(body)

    def json(self) -> dict:
        return self._body


def test_request_carries_the_bearer_and_no_user_id():
    user = _signed_in_user()
    url, headers, body = user.build_request("hello")

    assert url == ("https://bedrock-agentcore.us-west-2.amazonaws.com/runtimes/"
                   "arn%3Aaws%3Abedrock-agentcore%3Aus-west-2%3A123456789012%3A"
                   "runtime%2Fsmarthome-abc/invocations")
    assert headers["Authorization"] == f"Bearer {user._id_token}"
    assert headers[AC.SESSION_ID_HEADER] == user.session_id
    assert headers["Content-Type"] == "application/json"
    assert not any(h.lower() == "x-amzn-bedrock-agentcore-runtime-custom-authtoken"
                   for h in headers)
    assert json.loads(body) == {"prompt": "hello"}


def test_session_creation_conflict_is_retried(monkeypatch):
    user = _signed_in_user()
    conflict = _Resp(409, {"message": "Session operation in progress, please retry"},
                     {"x-amzn-errortype": "RetryableConflictException:http://internal/"})
    replies = [conflict, conflict, _Resp(200, {"response": "done"})]
    calls, sleeps = [], []

    def fake_post(url, data, headers, timeout):
        calls.append(headers)
        return replies.pop(0)

    monkeypatch.setattr(AC.requests, "post", fake_post)
    monkeypatch.setattr(AC.time, "sleep", sleeps.append)

    turn = user.say("hello")

    assert (turn.status, turn.response, turn.error) == (200, "done", "")
    assert len(calls) == 3
    assert sleeps == [0.5, 1]
    assert all(h["Authorization"].startswith("Bearer ") for h in calls)


def test_other_409_is_not_retried(monkeypatch):
    user = _signed_in_user()
    calls = []

    def fake_post(url, data, headers, timeout):
        calls.append(1)
        return _Resp(409, {"message": "conflict"}, {"x-amzn-errortype": "ConflictException"})

    monkeypatch.setattr(AC.requests, "post", fake_post)
    monkeypatch.setattr(AC.time, "sleep", lambda s: None)

    assert user.say("hello").status == 409
    assert len(calls) == 1
