"""The chatbot's "My files": a user's own objects in the user-files bucket.

Self-service routes, served before the admin gate like the transcript and the
hand-off: the people using them are ordinary users. The prefix is built from the
VERIFIED claims (`brand`, `sub`) by shared/file_space.py, the same rule the
user-files agent applies to its mount; a user id, a brand or a prefix in the
request is never read. The Lambda's S3 grant covers every user's prefix, so this
module is the boundary on the browser side.

The browser never touches NFS and never sees credentials: it gets a listing, and
presigned URLs that expire in five minutes, each for one key of its own.

    GET  /sessions?action=my-files                       -> {files: [...]}
    GET  /sessions?action=my-file-url&key=<key>          -> {url}
    POST /sessions?action=my-file-upload {name, size}    -> {url, fields, key}

Uploads land under `uploads/`, where the agent is told to look, and are capped at
file_space.MAX_UPLOAD_BYTES by a POST policy condition that S3 enforces, not by
trusting the size the browser declares.
"""

from __future__ import annotations

import os

import file_space as uf

URL_SECONDS = 300
LIST_CAP = 500
UPLOAD_FOLDER = "uploads/"


def bucket_name(account: str, region: str) -> str:
    # cdk/lib/user-files-stack.ts userFilesBucketName()
    return f"smarthome-user-files-{account}-{region}"


def _owner(claims: dict):
    claims = claims or {}
    return uf.owner(claims.get("brand", ""), claims.get("sub", ""))


def list_own_files(s3, bucket: str, claims: dict) -> tuple[int, dict]:
    try:
        brand, sub = _owner(claims)
    except uf.UserFilesError as exc:
        return 403, {"error": "NoFileSpace", "message": str(exc)}
    prefix = uf.user_prefix(brand, sub)
    files, token = [], None
    while len(files) < LIST_CAP:
        kwargs = {"Bucket": bucket, "Prefix": prefix, "MaxKeys": 1000}
        if token:
            kwargs["ContinuationToken"] = token
        resp = s3.list_objects_v2(**kwargs)
        for obj in resp.get("Contents", []):
            try:
                name = uf.name_of_key(brand, sub, obj["Key"])
            except uf.UserFilesError:
                continue  # a temporary or hidden object the file system wrote
            modified = obj.get("LastModified")
            files.append({"name": name, "key": obj["Key"], "bytes": int(obj.get("Size", 0)),
                          "modified": modified.isoformat() if hasattr(modified, "isoformat") else str(modified or "")})
        token = resp.get("NextContinuationToken")
        if not token:
            break
    files.sort(key=lambda f: f["modified"], reverse=True)
    return 200, {"files": files[:LIST_CAP], "truncated": len(files) > LIST_CAP}


def download_url(s3, bucket: str, claims: dict, key: str) -> tuple[int, dict]:
    try:
        brand, sub = _owner(claims)
        name = uf.name_of_key(brand, sub, key or "")
    except uf.UserFilesError as exc:
        return 403, {"error": "NotYourFile", "message": str(exc)}
    filename = os.path.basename(name)
    url = s3.generate_presigned_url(
        "get_object",
        Params={"Bucket": bucket, "Key": key,
                "ResponseContentDisposition": f"attachment; filename*=UTF-8''{_rfc5987(filename)}"},
        ExpiresIn=URL_SECONDS)
    return 200, {"url": url, "name": name, "expiresIn": URL_SECONDS}


def upload_policy(s3, bucket: str, claims: dict, body: dict) -> tuple[int, dict]:
    try:
        brand, sub = _owner(claims)
        name = uf.normalize_name(UPLOAD_FOLDER + os.path.basename(str((body or {}).get("name", ""))))
    except uf.UserFilesError as exc:
        return 400, {"error": "BadFileName", "message": str(exc)}
    size = (body or {}).get("size")
    if not isinstance(size, int) or size < 1 or size > uf.MAX_UPLOAD_BYTES:
        return 400, {"error": "BadSize",
                     "message": f"size must be 1..{uf.MAX_UPLOAD_BYTES} bytes"}
    key = uf.object_key(brand, sub, name)
    post = s3.generate_presigned_post(
        Bucket=bucket, Key=key,
        Conditions=[["content-length-range", 1, uf.MAX_UPLOAD_BYTES]],
        ExpiresIn=URL_SECONDS)
    return 200, {"url": post["url"], "fields": post["fields"], "key": key, "name": name,
                 "expiresIn": URL_SECONDS}


def _rfc5987(value: str) -> str:
    from urllib.parse import quote
    return quote(value, safe="")
