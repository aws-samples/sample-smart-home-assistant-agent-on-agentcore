"""User-files tools, built per request from the verified caller.

This agent's runtime is the only one in a VPC: it mounts the user-files S3 Files
access point at USER_FILES_ROOT (cdk/lib/user-files-stack.ts, deploy.py). The
mount is shared by EVERY session of the runtime, so it isolates nothing on its
own; the isolation is here:

  - The user's directory is `<mount>/<brand>/<sub>/`, closed over from the
    verified token (`caller.brand`, `caller.sub`). No tool takes a user or a path
    root, so neither the model nor a prompt injection can name another user.
  - Every name the model passes goes through shared/file_space.py: relative only,
    no `..`, no hidden or control characters, and the real path (symlinks
    resolved) must still be inside the user's directory.

Files are text. Writes go through a temporary file and a rename in the same
directory, so a reader (this agent or S3, which the file system syncs to) never
sees half a file. The bucket is versioned, so an overwrite keeps the previous
version for 30 days.
"""

from __future__ import annotations

import json
import logging
import os
import time

logger = logging.getLogger(__name__)

LIST_LIMIT = 200
SEARCH_HITS = 30
SEARCH_FILE_BYTES = 512 * 1024
TEXT_SUFFIXES = (".md", ".txt", ".csv", ".json", ".log", ".yaml", ".yml", ".html", ".xml", ".tsv")


def _ok(payload: dict) -> str:
    return json.dumps({"ok": True, **payload}, ensure_ascii=False)


def _err(message: str) -> str:
    return json.dumps({"ok": False, "error": message}, ensure_ascii=False)


def _stamp(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def build_tools(caller) -> list:
    """Return this request's tools, scoped to `caller`."""
    import sys
    from pathlib import Path

    # shared/ is copied next to the agent code by deploy.py's render step.
    shared = Path(__file__).resolve().parent.parent / "shared"
    if shared.is_dir() and str(shared) not in sys.path:
        sys.path.insert(0, str(shared))
    try:
        import file_space as uf
    except ImportError as exc:  # pragma: no cover - packaging failure
        logger.error("file_space rules unavailable: %s", exc)
        return []

    try:
        brand, sub = uf.owner(getattr(caller, "brand", ""), getattr(caller, "sub", ""))
    except uf.UserFilesError as exc:
        # No brand or no verified user: there is no space to act in, and a shared
        # default directory would mix users' files.
        logger.error("refusing to build file tools: %s", exc)
        return []

    mount = uf.mount_root()
    home = uf.user_dir(mount, brand, sub)

    def _path(name: str) -> str:
        return uf.resolve(mount, brand, sub, name)

    def _walk():
        """(relative name, absolute path) of every regular file, sorted by name."""
        out = []
        if not os.path.isdir(home):
            return out
        for root, dirs, files in os.walk(home):
            dirs[:] = sorted(d for d in dirs if not d.startswith("."))
            for f in sorted(files):
                if f.startswith("."):
                    continue
                full = os.path.join(root, f)
                if os.path.islink(full) or not os.path.isfile(full):
                    continue
                out.append((os.path.relpath(full, home).replace(os.sep, "/"), full))
        return out

    from strands import tool as strands_tool

    @strands_tool
    def save_file(name: str, content: str) -> str:
        """Save text to the user's file space under `name`, replacing a file of that name.

        `name` is relative, for example "energy-tips.md" or "notes/fan.md"; folders
        are created as needed. `content` is the full text, up to 256 KB.
        """
        try:
            path = _path(name)
        except uf.UserFilesError as exc:
            return _err(str(exc))
        data = (content or "").encode("utf-8")
        if len(data) > uf.MAX_SAVE_BYTES:
            return _err(f"content is {len(data)} bytes; the limit is {uf.MAX_SAVE_BYTES}")
        replaced = os.path.exists(path)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = os.path.join(os.path.dirname(path), f".{os.path.basename(path)}.{os.getpid()}.tmp")
        with open(tmp, "wb") as fh:
            fh.write(data)
        os.replace(tmp, path)
        return _ok({"saved": uf.normalize_name(name), "bytes": len(data), "replaced": replaced,
                    "where": "My files (我的文件) in the app"})

    @strands_tool
    def list_files() -> str:
        """List the user's files: name, size in bytes, last change (UTC)."""
        files = _walk()
        rows = []
        for rel, full in files[:LIST_LIMIT]:
            st = os.stat(full)
            rows.append({"name": rel, "bytes": st.st_size, "modified": _stamp(st.st_mtime)})
        return _ok({"files": rows, "count": len(files), "truncated": len(files) > LIST_LIMIT})

    @strands_tool
    def read_file(name: str) -> str:
        """Read one of the user's text files (up to 64 KB is returned)."""
        try:
            path = _path(name)
        except uf.UserFilesError as exc:
            return _err(str(exc))
        if not os.path.isfile(path):
            return _err(f"no file named {name!r}; call list_files to see what there is")
        with open(path, "rb") as fh:
            raw = fh.read(uf.MAX_READ_BYTES + 1)
        try:
            text = raw[: uf.MAX_READ_BYTES].decode("utf-8")
        except UnicodeDecodeError:
            return _err("this is not a text file; only text files can be read")
        return _ok({"name": uf.normalize_name(name), "content": text,
                    "truncated": len(raw) > uf.MAX_READ_BYTES})

    @strands_tool
    def search_files(query: str) -> str:
        """Find lines containing every word of `query` in the user's text files."""
        words = [w.lower() for w in (query or "").split() if w.strip()]
        if not words:
            return _err("give at least one word to search for")
        hits = []
        for rel, full in _walk():
            if not rel.lower().endswith(TEXT_SUFFIXES):
                continue
            with open(full, "rb") as fh:
                raw = fh.read(SEARCH_FILE_BYTES)
            try:
                lines = raw.decode("utf-8").splitlines()
            except UnicodeDecodeError:
                continue
            for i, line in enumerate(lines, 1):
                low = line.lower()
                if all(w in low for w in words):
                    hits.append({"file": rel, "line": i, "text": line.strip()[:300]})
                    if len(hits) >= SEARCH_HITS:
                        return _ok({"hits": hits, "truncated": True})
        return _ok({"hits": hits, "truncated": False})

    @strands_tool
    def delete_file(name: str) -> str:
        """Delete one of the user's files. Only when the user asked to delete that file."""
        try:
            path = _path(name)
        except uf.UserFilesError as exc:
            return _err(str(exc))
        if not os.path.isfile(path):
            return _err(f"no file named {name!r}")
        os.remove(path)
        return _ok({"deleted": uf.normalize_name(name)})

    return [save_file, list_files, read_file, search_files, delete_file]
