"""What a knowledge-base caller may retrieve, and where the Lambda learns who they are.

The identity is the Cedar-bound `user_id` (the caller's sub) and nothing else; the
brand is the caller's server-side binding, never an argument. Every way of not
knowing either narrows the filter toward platform-only.
"""
import ast
import os
from types import SimpleNamespace

import pytest

SUB = "1b2c3d4e-0000-4000-8000-00000000a11c"
PLATFORM = {"equals": {"key": "scope", "value": "platform"}}


def _brand_clause(brand):
    return {"andAll": [{"equals": {"key": "scope", "value": "brand"}},
                       {"equals": {"key": "brand", "value": brand}}]}


def _user_clause(sub):
    return {"andAll": [{"equals": {"key": "scope", "value": "user"}},
                       {"equals": {"key": "owner", "value": sub}}]}


def _rows(kb, bindings=None, fail=False):
    """The skills table: the KB config row plus brand bindings by sub."""
    bindings = bindings or {}

    def get_item(Key):
        if Key == {"userId": "__kb_config__", "skillName": "__default__"}:
            return {"Item": {"knowledgeBaseId": "KB1"}}
        if Key.get("skillName") == "__brand__":
            if fail:
                raise RuntimeError("ProvisionedThroughputExceededException")
            brand = bindings.get(Key["userId"])
            return {"Item": {"userId": Key["userId"], "skillName": "__brand__",
                             "brand": brand}} if brand else {}
        return {}

    kb.table.get_item.side_effect = get_item


def _filter(kb, event, context=None):
    kb.handler(event, context)
    cfg = kb.bedrock_runtime.retrieve.call_args.kwargs["retrievalConfiguration"]
    return cfg["vectorSearchConfiguration"]["filter"]


def test_a_bound_caller_gets_platform_their_brand_and_their_own_documents(kb):
    _rows(kb, {SUB: "aws-b"})
    assert _filter(kb, {"query": "q", "user_id": SUB}) == {
        "orAll": [PLATFORM, _brand_clause("aws-b"), _user_clause(SUB)]}


def test_the_brand_is_read_from_the_binding_of_the_cedar_bound_sub(kb):
    _rows(kb, {SUB: "aws-a"})
    _filter(kb, {"query": "q", "user_id": SUB})
    keys = [c.kwargs["Key"] for c in kb.table.get_item.call_args_list]
    assert {"userId": SUB, "skillName": "__brand__"} in keys


def test_a_brand_in_the_arguments_is_ignored(kb):
    _rows(kb, {SUB: "aws-a"})
    got = _filter(kb, {"query": "q", "user_id": SUB, "brand": "aws-b"})
    assert _brand_clause("aws-a") in got["orAll"]
    assert _brand_clause("aws-b") not in got["orAll"]


def test_the_gateway_context_does_not_outrank_the_bound_argument(kb):
    """The regression this replaced: an email from the Lambda context used to win."""
    _rows(kb, {SUB: "aws-a"})
    context = SimpleNamespace(client_context=SimpleNamespace(custom={
        "email": "someone-else@example.com", "bedrockAgentCorePrincipalId": "other-sub"}))
    got = _filter(kb, {"query": "q", "user_id": SUB}, context)
    assert got == {"orAll": [PLATFORM, _brand_clause("aws-a"), _user_clause(SUB)]}
    assert "someone-else@example.com" not in str(got)


def test_an_unbound_caller_gets_platform_and_their_own_documents(kb):
    _rows(kb, {})
    assert _filter(kb, {"query": "q", "user_id": SUB}) == {
        "orAll": [PLATFORM, _user_clause(SUB)]}


def test_an_unreadable_binding_degrades_to_no_brand_not_to_an_error(kb):
    _rows(kb, fail=True)
    assert _filter(kb, {"query": "q", "user_id": SUB}) == {
        "orAll": [PLATFORM, _user_clause(SUB)]}


def test_a_malformed_bound_brand_is_no_brand(kb):
    _rows(kb, {SUB: "AWS B"})
    assert _filter(kb, {"query": "q", "user_id": SUB}) == {
        "orAll": [PLATFORM, _user_clause(SUB)]}


@pytest.mark.parametrize("user_id", [
    None, "", "alice@example.com",        # pre-sub agent builds sent the email
    f"aws-a_{SUB}",                       # the Memory actor the text path sent by mistake
    123, ["x"], " " + SUB,
])
def test_no_usable_sub_means_platform_documents_only(kb, user_id):
    _rows(kb, {SUB: "aws-a", "alice@example.com": "aws-a"})
    event = {"query": "q"}
    if user_id is not None:
        event["user_id"] = user_id
    assert _filter(kb, event) == PLATFORM
    keys = [c.kwargs["Key"] for c in kb.table.get_item.call_args_list]
    assert all(k.get("skillName") != "__brand__" for k in keys)


def test_results_report_each_passages_scope(kb):
    _rows(kb, {})
    kb.bedrock_runtime.retrieve.return_value = {"retrievalResults": [{
        "content": {"text": "clean the filter"}, "score": 0.7,
        "location": {"s3Location": {"uri": "s3://b/platform/guide.txt"}},
        "metadata": {"scope": "platform"}}]}
    out = kb.handler({"query": "q", "user_id": SUB}, None)
    assert out["results"] == [{"text": "clean the filter", "score": 0.7,
                               "source": "s3://b/platform/guide.txt", "scope": "platform"}]


def test_an_empty_query_and_an_uninitialised_kb_are_refused_before_retrieval(kb):
    _rows(kb, {})
    assert "error" in kb.handler({"query": "", "user_id": SUB}, None)
    kb.table.get_item.side_effect = lambda Key: {}
    assert "not initialized" in kb.handler({"query": "q", "user_id": SUB}, None)["error"]
    kb.bedrock_runtime.retrieve.assert_not_called()


def test_the_binding_key_is_the_one_shared_brands_writes():
    """A copy of one constant, held equal to the canonical module's."""
    repo = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", ".."))

    def constant(path, name):
        tree = ast.parse(open(path, encoding="utf-8").read())
        for node in tree.body:
            if isinstance(node, ast.Assign) and any(
                    getattr(t, "id", None) == name for t in node.targets):
                return ast.literal_eval(node.value)
        raise AssertionError(f"{name} not in {path}")

    here = os.path.join(repo, "cdk", "lambda", "kb-query", "index.py")
    assert constant(here, "BINDING_SORT_KEY") == constant(
        os.path.join(repo, "shared", "brands.py"), "BINDING_SORT_KEY")
