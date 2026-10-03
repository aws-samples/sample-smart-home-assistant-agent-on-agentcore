"""Where a user's long-lived files live, and the rule that keeps each user in theirs.

The files are objects in the user-files bucket and, through an Amazon S3 Files
access point rooted at `users/`, files under the `user-files` agent's mount
(cdk/lib/user-files-stack.ts). Two readers, one layout:

    bucket key   users/<brand>/<sub>/<name>
    agent path   <mount>/<brand>/<sub>/<name>          (mount = USER_FILES_ROOT)

Nothing below the platform separates users. A runtime's file system mount is shared
by every session, and the admin API's S3 grant covers every user's prefix, so both
sides confine a request to its own directory HERE, from the brand and sub of the
verified token, and never from anything a model or a browser sends. A model or a
browser supplies only a relative name, and a name is refused rather than repaired
when it could leave that directory: `..`, an absolute path, a backslash, a control
character, a hidden segment. On the file system a symlink could still point out,
so `resolve` also checks the real path.

Pure functions, so the agent and the admin API share them (copied into the admin
API by scripts/01-install-deps.sh; the agent gets all of shared/ from deploy.py).
"""

from __future__ import annotations

import os
import re
import unicodedata

MOUNT_ENV = "USER_FILES_ROOT"
DEFAULT_MOUNT = "/mnt/userfiles"
KEY_ROOT = "users/"

MAX_NAME_CHARS = 200
MAX_DEPTH = 4  # folders a name may nest, counting the file itself
MAX_SAVE_BYTES = 256 * 1024
MAX_READ_BYTES = 64 * 1024
MAX_UPLOAD_BYTES = 10 * 1024 * 1024

_BRAND = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
_SUB = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,63}$")
# Letters and digits of any script, plus a few separators people use in names.
_SEGMENT_OK = re.compile(r"^[\w\- .()（）·，、]+$", re.UNICODE)


class UserFilesError(ValueError):
    """A name or an owner that cannot be placed in a user's space."""


def owner(brand: str, sub: str) -> tuple[str, str]:
    """The (brand, sub) pair, validated. No brand means no file space at all,
    for the same reason it means no memory: a shared default would pool users."""
    brand = (brand or "").strip()
    sub = (sub or "").strip()
    if not _BRAND.match(brand):
        raise UserFilesError("no brand: this user has no file space")
    if not _SUB.match(sub):
        raise UserFilesError("no verified user")
    return brand, sub


def user_prefix(brand: str, sub: str) -> str:
    brand, sub = owner(brand, sub)
    return f"{KEY_ROOT}{brand}/{sub}/"


def normalize_name(name: str) -> str:
    """A relative POSIX path inside a user's space, or UserFilesError.

    NFC-normalized, so a name typed on two keyboards is one file. Refused, not
    repaired: repairing `../x` into `x` would hide the attempt from the caller.
    """
    if not isinstance(name, str):
        raise UserFilesError("a file name is text")
    raw = unicodedata.normalize("NFC", name).strip()
    if not raw:
        raise UserFilesError("empty file name")
    if len(raw) > MAX_NAME_CHARS:
        raise UserFilesError(f"file name longer than {MAX_NAME_CHARS} characters")
    if raw.startswith("/") or "\\" in raw or any(ord(c) < 32 or ord(c) == 127 for c in raw):
        raise UserFilesError("a file name is relative and plain: no leading /, backslash or control character")
    parts = raw.split("/")
    if len(parts) > MAX_DEPTH:
        raise UserFilesError(f"at most {MAX_DEPTH - 1} folders deep")
    for part in parts:
        if part in ("", ".", ".."):
            raise UserFilesError("a file name may not contain empty, '.' or '..' segments")
        if part.startswith("."):
            raise UserFilesError("hidden names are not allowed")
        if not _SEGMENT_OK.match(part):
            raise UserFilesError(f"unsupported characters in {part!r}")
    return "/".join(p.strip() for p in parts)


def object_key(brand: str, sub: str, name: str) -> str:
    return user_prefix(brand, sub) + normalize_name(name)


def name_of_key(brand: str, sub: str, key: str) -> str:
    """The user-facing name of one of THIS user's keys, or UserFilesError.

    The browser hands keys back for download; this is the check that a key it
    sends is its own, made by recomputing rather than by prefix match alone, so
    `users/aws-b/<sub>/../<other>/x` is refused even though it starts right.
    """
    prefix = user_prefix(brand, sub)
    if not isinstance(key, str) or not key.startswith(prefix):
        raise UserFilesError("not this user's file")
    name = key[len(prefix):]
    if normalize_name(name) != name:
        raise UserFilesError("not this user's file")
    return name


def mount_root() -> str:
    return os.environ.get(MOUNT_ENV) or DEFAULT_MOUNT


def user_dir(mount: str, brand: str, sub: str) -> str:
    brand, sub = owner(brand, sub)
    return os.path.join(mount, brand, sub)


def resolve(mount: str, brand: str, sub: str, name: str) -> str:
    """The absolute path of `name` in this user's directory, or UserFilesError.

    After the name check, the REAL path must still be inside the user's real
    directory: a symlink placed in the space (by an upload that S3 Files turned
    into one, or by anything else with the mount) must not lead out of it.
    """
    base = user_dir(mount, brand, sub)
    path = os.path.join(base, *normalize_name(name).split("/"))
    real_base = os.path.realpath(base)
    real = os.path.realpath(path)
    if real != real_base and not real.startswith(real_base + os.sep):
        raise UserFilesError("that path leads outside this user's files")
    return path
