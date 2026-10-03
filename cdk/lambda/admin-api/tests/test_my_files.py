"""The chatbot's "My files" routes: a user reaches their own prefix and nothing else.

The Lambda's S3 grant covers every user's prefix, so these routes ARE the boundary
on the browser side. Pinned: the prefix comes from the verified claims only, a key
that is not the caller's is refused even when it starts with their prefix, uploads
land in the caller's `uploads/` with a size condition S3 enforces, and a token with
no brand gets no space at all.
"""
import json
from datetime import datetime, timezone
from unittest.mock import patch

import index
import my_files
import file_space as uf

SUB = "48b1e3c0-a001-7072-1f2e-aa1122334455"
CLAIMS = {"sub": SUB, "brand": "aws-b", "email": "u@x"}
BUCKET = "smarthome-user-files-123456789012-us-west-2"


class FakeS3:
    def __init__(self, keys=()):
        self.keys = list(keys)
        self.listed = []
        self.presigned = []
        self.posted = []

    def list_objects_v2(self, Bucket, Prefix, MaxKeys, ContinuationToken=None):
        self.listed.append(Prefix)
        when = datetime(2026, 10, 3, tzinfo=timezone.utc)
        return {"Contents": [{"Key": k, "Size": 5, "LastModified": when}
                             for k in self.keys if k.startswith(Prefix)]}

    def generate_presigned_url(self, op, Params, ExpiresIn):
        self.presigned.append((op, Params, ExpiresIn))
        return f"https://{Params['Bucket']}.s3.amazonaws.com/{Params['Key']}?sig"

    def generate_presigned_post(self, Bucket, Key, Conditions, ExpiresIn):
        self.posted.append((Key, Conditions, ExpiresIn))
        return {"url": f"https://{Bucket}.s3.amazonaws.com/", "fields": {"key": Key}}


def event(action, method="GET", claims=CLAIMS, query=None, body=None):
    return {"resource": "/sessions", "httpMethod": method,
            "queryStringParameters": {"action": action, **(query or {})},
            "requestContext": {"accountId": "123456789012", "authorizer": {"claims": claims}},
            "body": json.dumps(body) if body is not None else None}


def call(ev, s3):
    with patch.object(index, "_user_files_s3", return_value=s3):
        resp = index.handler(ev, None)
    return resp["statusCode"], json.loads(resp["body"])


def test_the_list_is_the_callers_prefix_and_ignores_any_user_in_the_request():
    own = f"users/aws-b/{SUB}/notes/fan.md"
    s3 = FakeS3([own, f"users/aws-b/{SUB}/.fan.md.123.tmp", "users/aws-b/other/x.md"])
    status, body = call(event("my-files", query={"userId": "other", "prefix": "users/"}), s3)
    assert status == 200
    assert s3.listed == [f"users/aws-b/{SUB}/"]
    assert [f["name"] for f in body["files"]] == ["notes/fan.md"]  # hidden temp skipped


def test_a_download_is_presigned_only_for_the_callers_own_key():
    s3 = FakeS3()
    own = f"users/aws-b/{SUB}/notes/风扇.md"
    status, body = call(event("my-file-url", query={"key": own}), s3)
    assert status == 200 and body["url"].startswith(f"https://{BUCKET}.")
    [(op, params, ttl)] = s3.presigned
    assert op == "get_object" and params["Key"] == own and ttl == my_files.URL_SECONDS
    for key in ("users/aws-b/other/x.md", f"users/aws-a/{SUB}/x.md", f"users/aws-b/{SUB}/../other/x.md"):
        status, _ = call(event("my-file-url", query={"key": key}), FakeS3())
        assert status == 403, key


def test_an_upload_lands_in_the_callers_uploads_with_an_enforced_size_cap():
    s3 = FakeS3()
    status, body = call(event("my-file-upload", "POST", body={"name": "../../bills.csv", "size": 1200}), s3)
    assert status == 200
    assert body["key"] == f"users/aws-b/{SUB}/uploads/bills.csv"  # basename only
    [(key, conditions, ttl)] = s3.posted
    assert ["content-length-range", 1, uf.MAX_UPLOAD_BYTES] in conditions
    for bad in ({"name": "x.csv", "size": 0}, {"name": "x.csv", "size": uf.MAX_UPLOAD_BYTES + 1},
                {"name": ".env", "size": 10}, {"name": "x.csv"}):
        status, _ = call(event("my-file-upload", "POST", body=bad), FakeS3())
        assert status == 400, bad


def test_a_token_without_a_brand_has_no_file_space():
    status, body = call(event("my-files", claims={"sub": SUB}), FakeS3())
    assert status == 403 and body["error"] == "NoFileSpace"


def test_the_routes_are_served_before_the_admin_gate():
    """Ordinary users call them: a non-admin must not get the 403 admin answer."""
    status, _ = call(event("my-files"), FakeS3())
    assert status == 200


def test_the_bucket_name_matches_the_stack():
    assert my_files.bucket_name("123456789012", "us-west-2") == BUCKET
    src = open(index.__file__.replace("index.py", "../../lib/user-files-stack.ts")).read()
    assert "smarthome-user-files-${account}-${region}" in src
