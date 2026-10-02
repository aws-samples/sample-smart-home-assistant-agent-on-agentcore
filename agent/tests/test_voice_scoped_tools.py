"""Tests for the voice path's per-user tool scoping.

The text path has always wrapped every gateway tool that reaches a per-user
backend so that `user_id` is injected from the runtime-validated idToken and
never appears in the schema the model sees (agent.py's scoped_suffixes). The
voice path handed the gateway's tool list to Nova Sonic verbatim, so once a tool
declared `user_id` the model could fill it in — a cross-user read on the query
tools and a cross-user write on control_device.

These tests pin the wrapper half of the fix: the sub is forced onto the call
regardless of what the model sends, and a schema that still carries `user_id`
gets it stripped before Nova Sonic sees it. (The other half is that the schemas
registered by scripts/setup-agentcore.py no longer declare the field at all.)
"""
import importlib.util
import os
import sys
from unittest.mock import MagicMock

import pytest

_AGENT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(
        name, os.path.join(_AGENT_DIR, filename))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


# voice_session does `from agent import ...`, which resolves to the agent PACKAGE
# rather than agent.py. Point the name at the script just long enough to import
# voice_session, then put the package back: test_load_system_prompt_modes.py does
# `import agent.agent`, which needs `agent` to be the package with a __path__.
# Leaving the override in place breaks every test file collected after this one.
_agent_mod = sys.modules.get("agent_script") or _load("agent_script", "agent.py")
_saved_agent_pkg = sys.modules.get("agent")
sys.modules["agent"] = _agent_mod

# voice_session eager-imports Strands' Nova Sonic bidi stack, which depends on
# the smithy-generated Bedrock bidirectional SDK. Those packages are installed
# only in the voice runtime container, not in this venv, and they are not what is
# under test here. Stub any module in those namespaces, and have each stub return
# a MagicMock for any attribute, so this stays working as that SDK's imports move
# around.
import types


class _AnyAttrModule(types.ModuleType):
    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        value = MagicMock(name=f"{self.__name__}.{name}")
        setattr(self, name, value)
        return value


class _StubBidiSdkFinder:
    """Import hook: fabricate the bidi SDK namespaces if they aren't installed."""

    PREFIXES = ("aws_sdk_bedrock_runtime", "smithy_aws_core", "smithy_core",
                "smithy_http", "smithy_json")

    def find_module(self, fullname, path=None):  # legacy API, kept harmless
        return self if self._owns(fullname) else None

    def _owns(self, fullname):
        root = fullname.split(".", 1)[0]
        return root in self.PREFIXES

    def find_spec(self, fullname, path=None, target=None):
        if not self._owns(fullname):
            return None
        return importlib.util.spec_from_loader(fullname, self)

    def create_module(self, spec):
        return _AnyAttrModule(spec.name)

    def exec_module(self, module):
        module.__path__ = []  # make it a package so submodules resolve


if not any(isinstance(f, _StubBidiSdkFinder) for f in sys.meta_path):
    sys.meta_path.append(_StubBidiSdkFinder())

vs = _load("voice_session_under_test", "voice_session.py")

# Restore the real `agent` package (or remove the alias) now that the import is
# done, so later test modules resolve `agent.agent` normally.
if _saved_agent_pkg is not None:
    sys.modules["agent"] = _saved_agent_pkg
else:
    sys.modules.pop("agent", None)


def _gateway_tool(name, props, required=None):
    """A stand-in for a Strands MCPAgentTool, with the real spec shape:
    {"inputSchema": {"json": {...}}}."""
    t = MagicMock()
    t.tool_name = name
    schema = {"type": "object", "properties": dict(props)}
    if required:
        schema["required"] = list(required)
    t.tool_spec = {
        "name": name,
        "description": f"desc for {name}",
        "inputSchema": {"json": schema},
    }
    return t


def _props(tool):
    return tool.tool_spec["inputSchema"]["json"]["properties"]


def test_user_id_is_removed_from_the_model_facing_schema():
    tool = _gateway_tool(
        "SmartHomeDeviceQuery___query_device_state",
        {"device_id": {"type": "string"}, "user_id": {"type": "string"}},
    )
    assert vs._strip_user_id_from_spec(tool) is True
    assert "user_id" not in _props(tool)
    assert "device_id" in _props(tool)


def test_user_id_is_dropped_from_required_too():
    tool = _gateway_tool(
        "SmartHomeKnowledgeBase___query_knowledge_base",
        {"query": {"type": "string"}, "user_id": {"type": "string"}},
        required=["query", "user_id"],
    )
    vs._strip_user_id_from_spec(tool)
    assert tool.tool_spec["inputSchema"]["json"]["required"] == ["query"]


def test_a_tool_without_user_id_is_left_alone():
    tool = _gateway_tool("SmartHomeNavigation___navigate_to_page",
                         {"page": {"type": "string"}})
    assert vs._strip_user_id_from_spec(tool) is False
    assert _props(tool) == {"page": {"type": "string"}}


def _call(wrapped, **tool_input):
    """Invoke a wrapped tool the way the agent loop does: with a ToolUse."""
    return wrapped._tool_func({"toolUseId": "tu-1", "name": wrapped.tool_name,
                               "input": tool_input})


def test_wrapper_is_called_with_the_model_input_not_kwargs():
    """strands 1.56 turned a `**kwargs` @tool into one required `kwargs` field."""
    client = MagicMock()
    client.call_tool_sync.return_value = {"status": "success", "toolUseId": "x",
                                          "content": [{"text": "ok"}]}
    tool = _gateway_tool("SmartHomeDeviceDiscovery___discover_devices", {})
    wrapped = vs._wrap_scoped_voice_tool(client, tool, "sub-alice")
    out = _call(wrapped)
    assert out["toolUseId"] == "tu-1"
    assert client.call_tool_sync.call_args.kwargs["arguments"] == {"user_id": "sub-alice"}
    assert client.call_tool_sync.call_args.kwargs["tool_use_id"] == "tu-1"


def test_wrapper_injects_the_sub():
    client = MagicMock()
    tool = _gateway_tool("SmartHomeDeviceQuery___query_device_state",
                         {"device_id": {"type": "string"}})
    wrapped = vs._wrap_scoped_voice_tool(client, tool, "sub-alice")

    _call(wrapped, device_id="living-sensor-1")

    args = client.call_tool_sync.call_args.kwargs
    assert args["name"] == "SmartHomeDeviceQuery___query_device_state"
    assert args["arguments"] == {"device_id": "living-sensor-1",
                                 "user_id": "sub-alice"}


def test_wrapper_overrides_a_model_supplied_user_id():
    """The whole point: a forged identity must not survive."""
    client = MagicMock()
    tool = _gateway_tool("SmartHomeDeviceQuery___query_device_state",
                         {"device_id": {"type": "string"}})
    wrapped = vs._wrap_scoped_voice_tool(client, tool, "sub-alice")

    _call(wrapped, device_id="living-sensor-1", user_id="sub-bob")

    assert client.call_tool_sync.call_args.kwargs["arguments"]["user_id"] == "sub-alice"


def test_wrapper_sends_no_identity_when_there_is_no_sub():
    """Better that the Lambda rejects the call than that it runs unscoped."""
    client = MagicMock()
    tool = _gateway_tool("SmartHomeDeviceControl___control_device",
                         {"device_type": {"type": "string"}})
    wrapped = vs._wrap_scoped_voice_tool(client, tool, None)

    _call(wrapped, device_type="fan", user_id="sub-bob")

    assert "user_id" not in client.call_tool_sync.call_args.kwargs["arguments"]


def test_wrapper_keeps_the_gateway_name_so_nova_sonic_can_emit_it():
    client = MagicMock()
    name = "SmartHomeDeviceControl___control_device"
    tool = _gateway_tool(name, {"device_type": {"type": "string"}})
    wrapped = vs._wrap_scoped_voice_tool(client, tool, "sub-alice")
    assert wrapped.tool_name == name


def test_a_scoped_tool_is_wrapped_even_when_its_schema_is_already_clean():
    """The registered schemas no longer declare `user_id`, but the Lambda still
    needs one — so wrapping must not be conditional on finding the field."""
    client = MagicMock()
    tool = _gateway_tool("SmartHomeDeviceQuery___query_device_state",
                         {"device_id": {"type": "string"}})
    assert vs._strip_user_id_from_spec(tool) is False  # nothing to strip
    wrapped = vs._wrap_scoped_voice_tool(client, tool, "sub-alice")
    _call(wrapped, device_id="living-sensor-1")
    assert client.call_tool_sync.call_args.kwargs["arguments"]["user_id"] == "sub-alice"


def test_every_scoped_suffix_matches_the_text_path():
    """A tool scoped in one path and not the other is the actual bug class."""
    text_scoped = set(("query_knowledge_base", "control_device",
                       "discover_devices", "query_device_state",
                       "query_sensor_history"))
    # The knowledge base is scoped too (by email): since the Gateway binds
    # `user_id` in Cedar, an unwrapped KB call carries no user_id and is refused.
    assert set(vs._VOICE_SCOPED_SUFFIXES) == text_scoped
    # navigate_to_page must be in neither: its result is user-independent.
    assert "navigate_to_page" not in vs._VOICE_SCOPED_SUFFIXES
    src = open(os.path.join(_AGENT_DIR, "agent.py")).read()
    scoped_block = src.split("scoped_suffixes = (", 1)[1].split(")", 1)[0]
    for suffix in vs._VOICE_SCOPED_SUFFIXES:
        assert f'"{suffix}"' in scoped_block, suffix
    assert "navigate_to_page" not in scoped_block


# --- strands 1.56 transcript normalisation (see voice_session._TranscriptNormalizer) ---

def test_deltas_accumulate_and_the_complete_event_is_final():
    n = vs._TranscriptNormalizer()
    # Nova sends word chunks without the separating space; strands' own
    # append_transcript re-inserts it between non-space boundaries, and so do we.
    a, _ = n.normalize({"type": "bidi_transcript_stream", "delta": "Turning", "role": "assistant"})
    b, _ = n.normalize({"type": "bidi_transcript_stream", "delta": "on", "role": "assistant"})
    assert b["text"] == "Turning on" and b["is_final"] is False
    assert a["completionId"] == b["completionId"]
    c, final = n.normalize({"type": "bidi_transcript_complete",
                            "transcript": "Turning on the fan.", "role": "assistant"})
    assert c["is_final"] is True and c["text"] == "Turning on the fan."
    assert c["completionId"] == a["completionId"]          # final replaces speculative
    assert final == ("assistant", "Turning on the fan.")
    d, _ = n.normalize({"type": "bidi_transcript_stream", "delta": "Next", "role": "assistant"})
    assert d["completionId"] != a["completionId"] and d["text"] == "Next"   # a new bubble


def test_chinese_deltas_join_without_spaces():
    n = vs._TranscriptNormalizer()
    n.normalize({"type": "bidi_transcript_stream", "delta": "打开", "role": "user"})
    e, _ = n.normalize({"type": "bidi_transcript_stream", "delta": "风扇", "role": "user"})
    assert e["text"] == "打开风扇"


def test_roles_are_tracked_separately():
    n = vs._TranscriptNormalizer()
    n.normalize({"type": "bidi_transcript_stream", "delta": "hi", "role": "user"})
    a, _ = n.normalize({"type": "bidi_transcript_stream", "delta": "hello", "role": "assistant"})
    assert a["text"] == "hello" and a["completionId"].startswith("assistant")


def test_old_shape_and_other_events_pass_through():
    n = vs._TranscriptNormalizer()
    old = {"type": "bidi_transcript_stream", "text": "done", "is_final": True, "role": "user"}
    assert n.normalize(old) == (old, ("user", "done"))
    audio = {"type": "bidi_audio_stream", "audio": "AAAA"}
    assert n.normalize(audio) == (audio, None)


def test_nova_model_kwargs_match_the_installed_strands_signature():
    """1.56 takes audio=/voice=; older takes provider_config=. Wrong form is dropped."""
    import inspect
    kw = vs._nova_model_kwargs({"model_id": "m", "input_sample_rate": 16000,
                                "output_sample_rate": 24000, "voice": "tiffany"}, "us-west-2")
    params = inspect.signature(vs.BidiNovaSonicModel.__init__).parameters
    if "audio" in params:
        assert kw["audio"]["output"]["sample_rate"] == 24000 and kw["voice"] == "tiffany"
    else:
        assert kw["provider_config"]["audio"]["voice"] == "tiffany"


def test_object_params_are_flattened_for_nova_and_parsed_back():
    """Nova 2 Sonic went silent on control_device's nested `command` object."""
    client = MagicMock()
    client.call_tool_sync.return_value = {"status": "success", "toolUseId": "x",
                                          "content": [{"text": "ok"}]}
    tool = _gateway_tool("SmartHomeDeviceControl___control_device", {
        "device_id": {"type": "string"},
        "command": {"type": "object", "properties": {"action": {"type": "string"}},
                    "required": ["action"], "description": "Command object."},
    })
    wrapped = vs._wrap_scoped_voice_tool(client, tool, "sub-alice")
    shown = wrapped.tool_spec["inputSchema"]["json"]["properties"]["command"]
    assert shown["type"] == "string" and "JSON" in shown["description"]
    _call(wrapped, device_id="living-fan-1", command='{"action": "setPower", "power": false}')
    sent = client.call_tool_sync.call_args.kwargs["arguments"]
    assert sent["command"] == {"action": "setPower", "power": False}
    assert sent["user_id"] == "sub-alice"
    # The gateway's own tool object is not mutated.
    assert tool.tool_spec["inputSchema"]["json"]["properties"]["command"]["type"] == "object"
