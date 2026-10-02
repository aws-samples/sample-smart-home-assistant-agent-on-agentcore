"""Runtime data-plane calls the admin API makes AS the signed-in admin.

The agent runtimes are CUSTOM_JWT, and a CUSTOM_JWT runtime refuses SigV4 on every
operation — `StopRuntimeSession` from this Lambda's IAM role included ("Authorization
method mismatch", measured 2026-10-02). So the admin API forwards the caller's own
idToken, which API Gateway's Cognito authorizer has already validated, as the bearer.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request


class RuntimeCallError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(f"{status}: {message}")
        self.status = status


def caller_bearer(event) -> str:
    """The raw `Authorization` the browser sent, as `Bearer <idToken>`, or ""."""
    headers = event.get("headers") or {}
    for k, v in headers.items():
        if str(k).lower() == "authorization" and v:
            v = str(v).strip()
            return v if v.lower().startswith("bearer ") else f"Bearer {v}"
    return ""


def stop_runtime_session(runtime_arn: str, session_id: str, bearer: str,
                         region: str | None = None, timeout: float = 10.0) -> bool:
    """Stop one runtime session. True if stopped, False if it was already gone.

    Raises RuntimeCallError for anything else (including a refused token).
    """
    region = region or os.environ.get("AWS_REGION", "us-west-2")
    url = (f"https://bedrock-agentcore.{region}.amazonaws.com/runtimes/"
           f"{urllib.parse.quote(runtime_arn, safe='')}/stopruntimesession")
    req = urllib.request.Request(url, data=b"{}", method="POST", headers={
        "Authorization": bearer,
        "Content-Type": "application/json",
        "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id": session_id,
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout):
            return True
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")[:300]
        if e.code == 404:
            return False
        raise RuntimeCallError(e.code, body) from e
