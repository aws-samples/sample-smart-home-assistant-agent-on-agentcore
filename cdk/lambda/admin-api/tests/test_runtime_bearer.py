"""Stopping a session on a CUSTOM_JWT runtime goes out as the admin's bearer."""
import io
import os
import sys
import urllib.error
from unittest.mock import patch

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import runtime_bearer as rb  # noqa: E402


def test_caller_bearer_reads_any_case_and_adds_the_scheme():
    assert rb.caller_bearer({"headers": {"Authorization": "tok"}}) == "Bearer tok"
    assert rb.caller_bearer({"headers": {"authorization": "Bearer t2"}}) == "Bearer t2"
    assert rb.caller_bearer({"headers": None}) == ""


class _Resp:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_stop_posts_bearer_and_session_header():
    seen = {}

    def _open(req, timeout):
        seen["url"], seen["headers"], seen["data"] = req.full_url, dict(req.header_items()), req.data
        return _Resp()

    with patch.object(rb.urllib.request, "urlopen", _open):
        assert rb.stop_runtime_session("arn:aws:x:rt/1", "sid-1", "Bearer tok", "us-west-2") is True
    assert seen["url"].endswith("/runtimes/arn%3Aaws%3Ax%3Art%2F1/stopruntimesession")
    assert seen["headers"]["Authorization"] == "Bearer tok"
    assert seen["headers"]["X-amzn-bedrock-agentcore-runtime-session-id"] == "sid-1"
    assert seen["data"] == b"{}"


def _http_error(code):
    return urllib.error.HTTPError("u", code, "m", {}, io.BytesIO(b"denied"))


def test_already_gone_is_not_an_error():
    with patch.object(rb.urllib.request, "urlopen", side_effect=_http_error(404)):
        assert rb.stop_runtime_session("a", "s", "Bearer t") is False


def test_a_refused_token_raises():
    with patch.object(rb.urllib.request, "urlopen", side_effect=_http_error(403)):
        try:
            rb.stop_runtime_session("a", "s", "Bearer t")
        except rb.RuntimeCallError as e:
            assert e.status == 403
        else:
            raise AssertionError("expected RuntimeCallError")
