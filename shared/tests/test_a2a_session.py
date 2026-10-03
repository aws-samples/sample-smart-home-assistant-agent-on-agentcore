"""Tests for the A2A session-id propagation convention.

Two failure modes are asserted rather than assumed, because neither raises:

  - Sending an id AgentCore rejects (<33 chars) turns a healthy delegation into a
    400. A warmup invocation's session id is the literal "default", so this is a
    real input, not a hypothetical one.
  - Reading an id the client never sent — the sub-agent's own session id — would
    address an empty memory namespace on every delegated turn and cost a call for
    it.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import a2a_session  # noqa: E402


ORCHESTRATOR_ID = "user-session-88c1a3e0-b041-4c2a-9f31-1755000000000"


def test_the_orchestrators_own_shape_is_usable():
    # `user-session-{sub}-{epoch_ms}`, which is what the chatbot generates.
    assert a2a_session.usable_session_id(ORCHESTRATOR_ID) == ORCHESTRATOR_ID


def test_a_bare_uuid_pair_is_usable():
    # scripts/measure-baseline.py concatenates two hex UUIDs to clear the minimum.
    sid = "0123456789abcdef0123456789abcdef0123456789abcdef"
    assert a2a_session.usable_session_id(sid) == sid


def test_the_warmup_session_id_is_refused():
    """AgentCore: "Member must have length greater than or equal to 33"."""
    assert a2a_session.usable_session_id("default") == ""


def test_something_of_legal_length_but_unsafe_shape_is_refused():
    # Long enough, but it would reshape the memory namespace it is interpolated
    # into. The actor segment comes from the verified token, so this cannot reach
    # another user — it is refused because a namespace nobody intended is still
    # nobody's namespace.
    assert a2a_session.usable_session_id("../../summaries/someone-else/aaaaaaaaaa") == ""
    assert a2a_session.usable_session_id("has spaces " + "a" * 40) == ""


def test_too_long_is_refused():
    assert a2a_session.usable_session_id("a" * 129) == ""


def test_non_strings_and_absent_values_are_refused():
    for value in (None, 12345, [ORCHESTRATOR_ID], {}, ""):
        assert a2a_session.usable_session_id(value) == ""


def test_whitespace_is_stripped_rather_than_rejected():
    assert a2a_session.usable_session_id(f"  {ORCHESTRATOR_ID}\n") == ORCHESTRATOR_ID


# ---------------------------------------------------------------------------
# Inbound: which channel wins
# ---------------------------------------------------------------------------

HEADER = a2a_session.RUNTIME_SESSION_ID_HEADER.lower()
META = a2a_session.SESSION_ID_METADATA_KEY


def test_the_header_wins_when_both_arrive():
    """Prefer the channel the platform itself adopted.

    It does not arrive on the direct runtime path, so this is about a future hop
    that surfaces it under a name the allowlist admits: that value is by definition
    the one the spans were stamped with, and the log line should agree with the
    spans rather than with the body.
    """
    other = "user-session-ffffffff-0000-0000-0000-000000000000"
    assert a2a_session.session_id_from(
        {HEADER: ORCHESTRATOR_ID}, {META: other}) == ORCHESTRATOR_ID


def test_metadata_is_used_when_no_header_arrives():
    # The normal case, not an edge case: AgentCore's header allowlist cannot admit
    # an `x-amzn-` header, so a container never receives the session header.
    assert a2a_session.session_id_from({}, {META: ORCHESTRATOR_ID}) == ORCHESTRATOR_ID


def test_an_unusable_header_falls_through_to_metadata():
    assert a2a_session.session_id_from(
        {HEADER: "default"}, {META: ORCHESTRATOR_ID}) == ORCHESTRATOR_ID


def test_neither_channel_means_no_session():
    assert a2a_session.session_id_from({}, {}) == ""
    assert a2a_session.session_id_from(None, None) == ""


def test_a_malformed_source_is_treated_as_absent():
    """No propagation must degrade, never raise: every sub-agent worked without it."""
    assert a2a_session.session_id_from("not-a-mapping", None) == ""
    assert a2a_session.session_id_from(None, [("tuples", "not a dict")]) == ""


# ---------------------------------------------------------------------------
# The user's own words (`userUtterance`)
# ---------------------------------------------------------------------------

def test_the_utterance_key_is_named_like_its_neighbour():
    """Two keys in one metadata object, one naming convention. A consumer that
    learned one can guess the other; a snake_case outlier would be read as absent."""
    assert a2a_session.USER_UTTERANCE_METADATA_KEY == "userUtterance"
    assert a2a_session.SESSION_ID_METADATA_KEY == "orchestratorSessionId"


def test_an_utterance_is_cut_to_2000_characters_on_both_sides():
    """Characters, not bytes: 2000 CJK characters survive whole."""
    long_zh = "风" * 2500
    assert a2a_session.usable_user_utterance(long_zh) == "风" * 2000
    assert len(a2a_session.user_utterance_from(
        {a2a_session.USER_UTTERANCE_METADATA_KEY: "x" * 5000})) == 2000


def test_an_utterance_is_trimmed_but_otherwise_untouched():
    said = "  我的风扇又坏了！！\n还没人回电话  "
    assert a2a_session.usable_user_utterance(said) == "我的风扇又坏了！！\n还没人回电话"


def test_a_non_string_utterance_is_absent_rather_than_stringified():
    for value in (None, 42, ["转人工"], {"text": "hi"}):
        assert a2a_session.usable_user_utterance(value) == ""
    assert a2a_session.user_utterance_from({"userUtterance": ["转人工"]}) == ""
    assert a2a_session.user_utterance_from(None) == ""
    assert a2a_session.user_utterance_from("not a mapping") == ""


def test_outbound_metadata_carries_both_keys_when_both_are_usable():
    meta = a2a_session.outbound_metadata(ORCHESTRATOR_ID, "转人工")
    assert meta == {"orchestratorSessionId": ORCHESTRATOR_ID, "userUtterance": "转人工"}


def test_outbound_metadata_drops_what_is_unusable_and_is_none_when_empty():
    """None, not {}, so a hop with nothing to say is byte-for-byte what it was."""
    assert a2a_session.outbound_metadata("default", "") is None
    assert a2a_session.outbound_metadata("", "hello") == {"userUtterance": "hello"}
    assert a2a_session.outbound_metadata(ORCHESTRATOR_ID, "   ") == {
        "orchestratorSessionId": ORCHESTRATOR_ID}


def test_what_the_client_sends_is_what_the_server_reads():
    """One bounding function for both directions, so they cannot disagree."""
    sent = a2a_session.outbound_metadata(ORCHESTRATOR_ID, "  " + "好" * 3000)
    assert a2a_session.user_utterance_from(sent) == sent["userUtterance"]
    assert a2a_session.session_id_from({}, sent) == ORCHESTRATOR_ID


# ---------------------------------------------------------------------------
# The opt-in: only an agent whose card declares the extension gets the words
# ---------------------------------------------------------------------------

def test_a_card_that_declares_the_extension_asks_for_the_users_words():
    card = {"capabilities": {"streaming": False, "extensions": [
        {"uri": "urn:other:ext"},
        {"uri": a2a_session.USER_UTTERANCE_EXTENSION_URI, "required": False}]}}
    assert a2a_session.card_requests_user_utterance(card)


def test_a_card_that_declares_nothing_or_something_else_does_not():
    for card in (None, {}, {"capabilities": None},
                 {"capabilities": {"streaming": False}},
                 {"capabilities": {"extensions": [{"uri": "urn:other:ext"}]}},
                 # the URI in the wrong place is not a declaration
                 {"extensions": [{"uri": a2a_session.USER_UTTERANCE_EXTENSION_URI}]}):
        assert not a2a_session.card_requests_user_utterance(card), card


def test_a_malformed_card_asks_for_nothing():
    for card in ({"capabilities": {"extensions": "urn"}},
                 {"capabilities": {"extensions": [a2a_session.USER_UTTERANCE_EXTENSION_URI]}},
                 {"capabilities": "yes"}):
        assert not a2a_session.card_requests_user_utterance(card), card
