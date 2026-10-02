"""The admin API's knowledge-base routes: three validated scopes, owned by sub.

An upload's key and sidecar come from kb_scopes, the module kb-query builds its
retrieval filter from, so a document lands where the filter looks for it. The scope
is required and validated: `platform`, a registered `brand:<id>`, or `user:<sub or
email>` resolved to one sub. Listing and status describe every document's scope as
`{scope, brand?, owner?, ownerEmail?}`, legacy ones included so they can be found.
"""
import json
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

import index
import kb_scopes
import user_keys

SUB_A = "1b2c3d4e-0000-4000-8000-00000000000a"
SUB_B = "1b2c3d4e-0000-4000-8000-00000000000b"
EMAILS = {SUB_A: "alice@example.com", SUB_B: "same@example.com"}
T = datetime(2026, 10, 2, tzinfo=timezone.utc)


def _resolve(ident):
    if ident == "same@example.com":
        raise user_keys.AmbiguousEmail("2 users share the email same@example.com")
    if ident == "nobody@example.com":
        raise user_keys.UnknownUser("no user has the email nobody@example.com")
    by_email = {v: k for k, v in EMAILS.items()}
    if ident in by_email:
        return user_keys.ResolvedUser(key=by_email[ident], email=ident)
    return user_keys.ResolvedUser(key=ident, username=ident)


@pytest.fixture
def s3():
    client = MagicMock()
    client.generate_presigned_url.return_value = "https://put.example/presigned"
    with patch.object(index, "s3_client", client), \
         patch.object(index, "KB_DOCS_BUCKET", "kb-bucket"), \
         patch.object(index, "_resolve_user", side_effect=_resolve), \
         patch.object(index.user_keys, "known_brand",
                      side_effect=lambda table, b: b in ("aws-a", "aws-b")), \
         patch.object(index.user_keys, "email_for_sub",
                      side_effect=lambda c, p, sub: EMAILS.get(sub, "")):
        yield client


def _upload(scope, filename="guide.pdf", **extra):
    body = {"action": "upload-url", "filename": filename, **extra}
    if scope is not None:
        body["scope"] = scope
    resp = index.get_kb_upload_url({"body": json.dumps(body)})
    return resp["statusCode"], json.loads(resp["body"])


def _sidecar(s3):
    call = s3.put_object.call_args.kwargs
    return call["Key"], json.loads(call["Body"])


@pytest.mark.parametrize("scope,key,attrs", [
    ("platform", "platform/guide.pdf", {"scope": "platform"}),
    ("brand:aws-b", "brands/aws-b/guide.pdf", {"scope": "brand", "brand": "aws-b"}),
    (f"user:{SUB_A}", f"users/{SUB_A}/guide.pdf", {"scope": "user", "owner": SUB_A}),
    ("user:alice@example.com", f"users/{SUB_A}/guide.pdf", {"scope": "user", "owner": SUB_A}),
])
def test_an_upload_is_stored_and_tagged_where_the_filter_looks(s3, scope, key, attrs):
    status, body = _upload(scope)
    assert status == 200, body
    assert body["key"] == key
    assert _sidecar(s3) == (key + ".metadata.json", {"metadataAttributes": attrs})
    assert s3.generate_presigned_url.call_args.kwargs["Params"]["Key"] == key
    # The sidecar is the one kb_scopes describes, i.e. the one the filter matches.
    assert kb_scopes.of_key(key)[0].sidecar() == {"metadataAttributes": attrs}


def test_a_user_upload_is_owned_by_the_sub_and_labelled_with_the_email(s3):
    status, body = _upload("user:alice@example.com")
    assert (body["owner"], body["ownerEmail"]) == (SUB_A, "alice@example.com")
    assert "alice@example.com" not in body["key"]


@pytest.mark.parametrize("scope", [
    None, "", "__shared__", "alice@example.com", "global", "brand:", "brand:AWS B",
    "tenant:aws-a", "user:", "user:__global__", "user:__brand_aws-a__", "user:../x",
    "user:aws-a_" + SUB_A, 7,
])
def test_an_unknown_or_missing_scope_is_a_400_and_writes_nothing(s3, scope):
    status, body = _upload(scope)
    assert status == 400, body
    s3.put_object.assert_not_called()
    s3.generate_presigned_url.assert_not_called()


def test_an_unregistered_brand_cannot_be_uploaded_to(s3):
    status, body = _upload("brand:aws-z")
    assert status == 400 and "registry" in body["error"]
    s3.put_object.assert_not_called()


def test_an_email_several_users_share_is_a_409_not_a_guess(s3):
    status, body = _upload("user:same@example.com")
    assert status == 409 and body["reason"] == "AmbiguousEmail"
    s3.put_object.assert_not_called()


def test_an_email_nobody_has_is_a_404(s3):
    status, _ = _upload("user:nobody@example.com")
    assert status == 404
    s3.put_object.assert_not_called()


@pytest.mark.parametrize("filename", ["", "a/b.pdf", "..", "x.pdf.metadata.json", " x.pdf"])
def test_a_bad_filename_is_refused(s3, filename):
    status, _ = _upload("platform", filename=filename)
    assert status == 400
    s3.put_object.assert_not_called()


def _bucket(s3, keys):
    contents = [{"Key": k, "Size": 10, "LastModified": T} for k in keys]
    s3.list_objects_v2.side_effect = lambda **kw: {
        "Contents": [c for c in contents if c["Key"].startswith(kw.get("Prefix", ""))],
        "IsTruncated": False}


BUCKET = [
    "platform/", "platform/guide.pdf", "platform/guide.pdf.metadata.json",
    "brands/aws-b/b.pdf", "brands/aws-b/b.pdf.metadata.json",
    f"users/{SUB_A}/mine.pdf", f"users/{SUB_A}/mine.pdf.metadata.json",
    "__shared__/", "__shared__/old.txt", "__shared__/old.txt.metadata.json",
    "zihang@example.com/paper.pdf", "zihang@example.com/paper.pdf.metadata.json",
    "e2e@example.com/",
]


def _list(scope=None):
    params = {"action": "documents"}
    if scope is not None:
        params["scope"] = scope
    resp = index.list_kb_documents({"queryStringParameters": params})
    return resp["statusCode"], json.loads(resp["body"])


def test_the_list_view_shows_every_documents_scope(s3):
    _bucket(s3, BUCKET)
    status, body = _list()
    assert status == 200 and body["scope"] == "all"
    got = {d["key"]: {k: v for k, v in d.items()
                      if k in ("scope", "brand", "owner", "ownerEmail", "prefix")}
           for d in body["documents"]}
    assert got == {
        "platform/guide.pdf": {"scope": "platform"},
        "brands/aws-b/b.pdf": {"scope": "brand", "brand": "aws-b"},
        f"users/{SUB_A}/mine.pdf": {"scope": "user", "owner": SUB_A,
                                    "ownerEmail": "alice@example.com"},
        "__shared__/old.txt": {"scope": "legacy", "prefix": "__shared__"},
        "zihang@example.com/paper.pdf": {"scope": "legacy", "prefix": "zihang@example.com"},
    }
    names = [d["name"] for d in body["documents"]]
    assert names[:3] == ["guide.pdf", "b.pdf", "mine.pdf"]


def test_one_scope_lists_only_its_prefix(s3):
    _bucket(s3, BUCKET)
    status, body = _list("user:alice@example.com")
    assert status == 200 and body["scope"] == f"user:{SUB_A}"
    assert s3.list_objects_v2.call_args.kwargs["Prefix"] == f"users/{SUB_A}/"
    assert [d["key"] for d in body["documents"]] == [f"users/{SUB_A}/mine.pdf"]


def test_a_removed_brand_can_still_be_listed_but_not_uploaded_to(s3):
    _bucket(s3, ["brands/aws-z/x.pdf"])
    status, body = _list("brand:aws-z")
    assert status == 200 and [d["brand"] for d in body["documents"]] == ["aws-z"]


def test_legacy_lists_only_unmigrated_documents(s3):
    _bucket(s3, BUCKET)
    _, body = _list("legacy")
    assert {d["key"] for d in body["documents"]} == {
        "__shared__/old.txt", "zihang@example.com/paper.pdf"}


@pytest.mark.parametrize("scope", ["__shared__", "alice@example.com", "brand:Bad"])
def test_listing_an_unknown_scope_is_a_400(s3, scope):
    _bucket(s3, BUCKET)
    assert _list(scope)[0] == 400


def test_a_truncated_listing_is_followed_to_the_end(s3):
    pages = [
        {"Contents": [{"Key": "platform/a.pdf", "Size": 1, "LastModified": T}],
         "IsTruncated": True, "NextContinuationToken": "t1"},
        {"Contents": [{"Key": "platform/b.pdf", "Size": 1, "LastModified": T}],
         "IsTruncated": False},
    ]
    s3.list_objects_v2.side_effect = lambda **kw: pages[1 if kw.get("ContinuationToken") else 0]
    _, body = _list("platform")
    assert [d["name"] for d in body["documents"]] == ["a.pdf", "b.pdf"]


def test_status_groups_documents_by_scope(s3):
    _bucket(s3, BUCKET)
    with patch.object(index, "_get_kb_config", return_value=("KB1", "DS1")), \
         patch.object(index, "bedrock_agent_client") as bedrock:
        bedrock.get_knowledge_base.return_value = {"knowledgeBase": {"status": "ACTIVE"}}
        body = json.loads(index.get_kb_status({})["body"])
    assert body["status"] == "ACTIVE"
    assert body["scopes"] == [
        {"scope": "platform", "documentCount": 1},
        {"scope": "brand", "brand": "aws-b", "documentCount": 1},
        {"scope": "user", "owner": SUB_A, "ownerEmail": "alice@example.com",
         "documentCount": 1},
        {"scope": "legacy", "prefix": "__shared__", "documentCount": 1},
        {"scope": "legacy", "prefix": "zihang@example.com", "documentCount": 1},
    ]


def _delete(key):
    resp = index.delete_kb_document({"body": json.dumps({"action": "delete", "key": key})})
    return resp["statusCode"], json.loads(resp["body"])


@pytest.mark.parametrize("key", [
    f"users/{SUB_A}/mine.pdf", "brands/aws-b/b.pdf", "__shared__/old.txt",
])
def test_a_document_is_deleted_with_its_sidecar(s3, key):
    status, _ = _delete(key)
    assert status == 200
    assert s3.delete_objects.call_args.kwargs["Delete"]["Objects"] == [
        {"Key": key}, {"Key": key + ".metadata.json"}]


@pytest.mark.parametrize("key", [
    "", None, "platform/", "platform/a.pdf.metadata.json", "platform/../users/x/y.pdf",
    "/platform/a.pdf",
])
def test_delete_refuses_anything_that_is_not_a_document(s3, key):
    assert _delete(key)[0] == 400
    s3.delete_objects.assert_not_called()


def test_the_routes_dispatch_through_the_handler_for_an_admin(s3):
    _bucket(s3, BUCKET)
    event = {"httpMethod": "GET", "resource": "/knowledge-bases",
             "queryStringParameters": {"action": "documents", "scope": "platform"},
             "requestContext": {"authorizer": {"claims": {
                 "sub": "admin-sub", "email": "admin@example.com",
                 "cognito:groups": "admin"}}}}
    resp = index.handler(event, None)
    assert resp["statusCode"] == 200, resp["body"]
    assert [d["key"] for d in json.loads(resp["body"])["documents"]] == ["platform/guide.pdf"]
