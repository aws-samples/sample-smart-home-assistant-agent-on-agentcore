"""Invoke the AgentCore Runtime as a real end user.

Mirrors exactly what the chatbot does (see chatbot/src/api/runtimeAuth.ts and
chatbot/src/components/ChatInterface.tsx):

  1. Cognito USER_PASSWORD_AUTH  -> idToken
  2. Bearer POST                 -> /runtimes/{arn}/invocations

Both headers matter:
  * Runtime-Session-Id           groups turns into one conversation
  * Authorization: Bearer        the idToken. The runtime is CUSTOM_JWT: the edge
                                 validates it (SigV4 is refused), the agent takes
                                 the user's identity from it alone (the body
                                 carries no userId), and forwards it to the
                                 Gateway so per-user Cedar policies decide
                                 which tools that user can see

Using the same path as the browser means the telemetry we generate is
indistinguishable from real traffic — same spans, same session shape, same
per-user tool scoping.
"""
from __future__ import annotations

import base64
import json
import time
import uuid
import urllib.parse
from dataclasses import dataclass, field

import boto3
import requests

SERVICE = "bedrock-agentcore"
SESSION_ID_HEADER = "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id"

# AgentCore rejects runtimeSessionId shorter than this with a 400:
#   "Member must have length greater than or equal to 33"
# The chatbot's `user-session-{uuid4}` shape is 49 chars, comfortably
# over. Don't "simplify" the session id — it will start failing.
MIN_SESSION_ID_LEN = 33

# Cold starts dominate the first call; measured 3.7-17.1s warm, longer cold.
DEFAULT_TIMEOUT = 180

# A fresh session's first call can lose the race to create it and come back
# `409 RetryableConflictException: Session operation in progress`. It is refused
# before the container is entered, so it is safe to repeat. Same budget as
# chatbot/src/api/sessionConflict.ts: the SDK default is spent long before a
# session create (measured up to ~12.6s) finishes.
SESSION_CONFLICT_RETRY_DELAYS = (0.5, 1, 2, 4, 8)
SESSION_CONFLICT = "RetryableConflictException"


def _decode_jwt_claims(token: str) -> dict:
    payload = token.split(".")[1]
    payload += "=" * (-len(payload) % 4)  # restore base64 padding
    return json.loads(base64.urlsafe_b64decode(payload).decode())


def _is_session_conflict(resp: requests.Response) -> bool:
    """True for the one 409 that means "this session is still being created"."""
    return (resp.status_code == 409
            and (resp.headers.get("x-amzn-errortype") or "").startswith(SESSION_CONFLICT))


def _post(url: str, headers: dict, body: str, timeout: int) -> requests.Response:
    """POST, repeating it while it hits the session-creation conflict."""
    for delay in SESSION_CONFLICT_RETRY_DELAYS:
        resp = requests.post(url, data=body, headers=headers, timeout=timeout)
        if not _is_session_conflict(resp):
            return resp
        time.sleep(delay)
    return requests.post(url, data=body, headers=headers, timeout=timeout)


@dataclass
class Turn:
    """One request/response exchange, shaped for JSONL logging."""

    prompt: str
    status: int
    elapsed_s: float
    response: str
    scenario: str = ""
    error: str = ""
    session_id: str = ""
    # Heuristic: did the reply indicate the agent actually did something vs
    # falling back to a refusal? Used only for the run summary, never to
    # decide pass/fail — a refusal is legitimate data for some scenarios.
    looks_refused: bool = field(default=False)

    def to_json(self) -> dict:
        return {
            "scenario": self.scenario,
            "prompt": self.prompt,
            "status": self.status,
            "elapsed_s": round(self.elapsed_s, 2),
            "response": self.response,
            "looks_refused": self.looks_refused,
            "session_id": self.session_id,
            "error": self.error,
        }


REFUSAL_MARKERS = (
    "超出我的知识范围",
    "超出我当前的工具",
    "beyond my knowledge",
    "outside my current tool",
    "tool appears to be unavailable",
)


def _looks_refused(text: str) -> bool:
    return any(m in text for m in REFUSAL_MARKERS)


class AgentUser:
    """A signed-in end user that can hold a multi-turn conversation.

    One instance == one logged-in user. Call `start_session()` to begin a fresh
    conversation; every `say()` after that shares the session id so the agent
    sees real conversational context (and AgentCore Memory accumulates).
    """

    def __init__(self, email: str, password: str, cfg: dict):
        self.email = email
        self.password = password
        self.region = cfg["region"]
        self.client_id = cfg["userPoolClientId"]
        self.runtime_arn = cfg["agentRuntimeArn"]
        self._idp = boto3.client("cognito-idp", region_name=self.region)
        self._id_token: str | None = None
        self._token_expiry: float = 0.0
        self.sub: str | None = None
        self.session_id: str | None = None

    # -- auth ---------------------------------------------------------------

    def login(self) -> None:
        r = self._idp.initiate_auth(
            ClientId=self.client_id,
            AuthFlow="USER_PASSWORD_AUTH",
            AuthParameters={"USERNAME": self.email, "PASSWORD": self.password},
        )
        self._id_token = r["AuthenticationResult"]["IdToken"]
        claims = _decode_jwt_claims(self._id_token)
        self.sub = claims["sub"]
        # Renew a minute early rather than racing the expiry.
        self._token_expiry = claims["exp"] - 60

    def _ensure_auth(self) -> None:
        if self._id_token is None:
            self.login()
        elif time.time() >= self._token_expiry:
            # A long --heavy run can outlive the idToken (1h), and the edge
            # refuses an expired bearer; sign in again.
            self.login()

    # -- conversation -------------------------------------------------------

    def start_session(self) -> str:
        """Begin a new conversation. Same id shape the chatbot uses."""
        self._ensure_auth()
        # Random, like the chatbot's (ChatInterface.tsx loginSessionIdFor): the
        # platform does not tie a session to a user, so the id must not be
        # guessable from a sub and a timestamp.
        self.session_id = f"user-session-{uuid.uuid4()}"
        assert len(self.session_id) >= MIN_SESSION_ID_LEN, "session id too short"
        return self.session_id

    def build_request(self, prompt: str) -> tuple[str, dict, str]:
        """(url, headers, body) of one turn in the current session.

        No `userId` in the body: the runtime ignores it and takes the user from
        the bearer token, which is the only credential sent.
        """
        url = (
            f"https://{SERVICE}.{self.region}.amazonaws.com/runtimes/"
            f"{urllib.parse.quote(self.runtime_arn, safe='')}/invocations"
        )
        body = json.dumps({"prompt": prompt})
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self._id_token}",
            SESSION_ID_HEADER: self.session_id,
        }
        return url, headers, body

    def say(self, prompt: str, scenario: str = "", timeout: int = DEFAULT_TIMEOUT) -> Turn:
        """Send one message in the current session and return the exchange."""
        self._ensure_auth()
        if self.session_id is None:
            self.start_session()

        url, headers, body = self.build_request(prompt)

        t0 = time.time()
        try:
            resp = _post(url, headers, body, timeout)
        except requests.RequestException as e:
            return Turn(prompt=prompt, status=0, elapsed_s=time.time() - t0,
                        response="", scenario=scenario, error=f"{type(e).__name__}: {e}",
                        session_id=self.session_id or "")
        elapsed = time.time() - t0

        text, err = "", ""
        if resp.status_code == 200:
            try:
                data = resp.json()
                text = data.get("response") or data.get("text") or data.get("content") or ""
            except ValueError:
                text, err = resp.text[:500], "non-JSON response"
        else:
            err = resp.text[:300]

        return Turn(prompt=prompt, status=resp.status_code, elapsed_s=elapsed,
                    response=text, scenario=scenario, error=err,
                    session_id=self.session_id or "",
                    looks_refused=_looks_refused(text))
