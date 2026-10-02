"""The knowledge-base tool carries the caller's SUB as `user_id`, on every path.

The live regression this pins: the text path's KB wrapper passed `actor_id`, which
since brand-scoped Memory actors is `{brand}_{sub}`. The Gateway's Cedar binding
`UserIdBinding_query_knowledge_base` refuses any `user_id` that is not the verified
caller's, so every text-path KB call was refused. The KB now binds to `principal.id`
like the device tools, and its documents are owned by sub (shared/kb_scopes.py):
the text path, the voice path and the knowledge-QA sub-agent all send the sub, and
none sends the brand (the Lambda reads it from the caller's binding).
"""
import base64
import importlib.util
import json
import os
import re
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

_AGENT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_REPO = os.path.dirname(_AGENT_DIR)

SUB = "sub-kb-caller"
EMAIL = "same@example.com"
KB_TOOL = "SmartHomeKnowledgeBase___query_knowledge_base"


def _token(claims):
    def seg(obj):
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")
    return f"{seg({'alg': 'none'})}.{seg(claims)}.sig"


class _FakeMCP:
    """Stands in for strands' MCPClient: a context manager that records tool calls."""

    instances: list = []

    def __init__(self, url=None, headers=None, **_kw):
        self.url, self.headers = url, headers
        self.call_tool_sync = MagicMock(return_value={
            "status": "success", "toolUseId": "x", "content": [{"text": "found"}]})
        _FakeMCP.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture
def agent_mod(monkeypatch):
    spec = importlib.util.spec_from_file_location("agent_script_kb_identity",
                                                  os.path.join(_AGENT_DIR, "agent.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    _FakeMCP.instances = []
    monkeypatch.setattr(mod, "MCPClient", _FakeMCP)
    monkeypatch.setattr(mod, "GATEWAY_URL", "https://gateway.example/mcp")
    monkeypatch.setattr(mod, "WEBSEARCH_GATEWAY_URL", "")
    monkeypatch.setattr(mod, "SKILLS_TABLE_NAME", "")
    monkeypatch.setattr(mod, "get_mcp_tools",
                        lambda client: [SimpleNamespace(tool_name=KB_TOOL)])
    monkeypatch.setattr(mod, "get_memory_session_manager", lambda *a: None)
    monkeypatch.delenv("REGISTRY_ID", raising=False)
    monkeypatch.delenv("ENABLE_BUNDLE_HOOK", raising=False)
    return mod


def _kb_tool(agent_mod, **invoke_kwargs):
    built = {}
    agent_mod.create_agent = lambda **kw: built.update(kw) or (lambda prompt: "ok")
    agent_mod.invoke_agent("what does the manual say", **invoke_kwargs)
    tools = {getattr(t, "tool_name", ""): t for t in built["tools"]}
    assert KB_TOOL not in tools, "the raw MCP tool must not reach the model"
    return tools["query_knowledge_base"]


def test_the_text_path_sends_the_token_sub_not_the_memory_actor(agent_mod):
    auth = "Bearer " + _token({"sub": SUB, "email": EMAIL, "brand": "aws-b"})
    kb = _kb_tool(agent_mod, actor_id=f"aws-b_{SUB}", auth_header=auth, user_key=SUB,
                  brand="aws-b")
    assert kb(query="clean the fan") == "found"
    args = _FakeMCP.instances[0].call_tool_sync.call_args.kwargs
    assert args["name"] == KB_TOOL
    assert args["arguments"] == {"query": "clean the fan", "user_id": SUB}


def test_the_text_path_never_sends_the_email_or_the_brand(agent_mod):
    auth = "Bearer " + _token({"sub": SUB, "email": EMAIL, "brand": "aws-b"})
    kb = _kb_tool(agent_mod, actor_id=EMAIL, auth_header=auth)
    kb(query="q")
    sent = _FakeMCP.instances[0].call_tool_sync.call_args.kwargs["arguments"]
    assert EMAIL not in sent.values() and "aws-b" not in json.dumps(sent)


def test_without_a_token_the_kb_call_carries_no_identity(agent_mod):
    """Better that Cedar refuses the call than that an unrelated id is sent."""
    kb = _kb_tool(agent_mod, actor_id=f"aws-a_{SUB}", auth_header=None)
    kb(query="q")
    assert "user_id" not in _FakeMCP.instances[0].call_tool_sync.call_args.kwargs["arguments"]


def test_the_model_facing_kb_signature_has_no_user_id(agent_mod):
    auth = "Bearer " + _token({"sub": SUB})
    kb = _kb_tool(agent_mod, auth_header=auth)
    props = kb.tool_spec["inputSchema"]["json"]["properties"]
    assert set(props) == {"query"}


def test_the_voice_path_wraps_the_kb_with_the_sub_like_every_scoped_tool():
    """voice_session needs the bidi SDK to import, so its call site is read instead:
    exactly one identity is handed to `_wrap_scoped_voice_tool`, and it is the sub."""
    src = open(os.path.join(_AGENT_DIR, "voice_session.py"), encoding="utf-8").read()
    calls = re.findall(r"_wrap_scoped_voice_tool\(mcp_client, t, ([^)]+)\)", src)
    assert calls == ["user_sub_from_jwt"]
    assert "who.email if name.endswith" not in src


def test_the_knowledge_qa_sub_agent_sends_the_sub_with_no_email_fallback():
    import ast
    path = os.path.join(_REPO, "a2a-agent-registry", "knowledge-qa", "tools.py")
    tree = ast.parse(open(path, encoding="utf-8").read())
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
             and isinstance(n.func, ast.Attribute) and n.func.attr == "call"]
    assert calls, "knowledge-qa no longer calls the gateway session"
    for call in calls:
        user_id = next((k.value for k in call.keywords if k.arg == "user_id"), None)
        # No keyword means GatewaySession.call's default, the caller's sub.
        assert user_id is None or ast.unparse(user_id) == "caller.sub", ast.unparse(call)
    emails = [n for n in ast.walk(tree) if isinstance(n, ast.Attribute)
              and n.attr == "email" and getattr(n.value, "id", "") == "caller"]
    assert not emails, "knowledge-qa reads the caller's email again"
