"""What the agents remember about a user: which namespaces to read, how many
records to keep, and how to show them to a model.

One module for the text and voice runtimes, because they used to disagree in the
way that matters: the text agent retrieved four namespaces through the Strands
session manager, and the voice agent retrieved nothing at all (the SDK's hook
returns early for a `BidiAgent`). A user who told the text assistant their reading
light preference got a voice assistant that had never heard of it.

Three decisions here are measured, not picked (scripts/measure-memory-recall.py,
2026-10-03, 11 records written for a throwaway actor, 17 labelled messages):

1. **Rank, not score.** Retrieval scores are compressed: the records a message
   needed scored 0.34-0.54, the ones it did not need 0.35-0.42. The 0.5 floor the
   AgentCore CLI template ships kept 1 of 16 needed records; no floor separated the
   two sets. The ORDER was right, though: in 11 of 11 specific messages the needed
   record ranked first in its namespace. So each namespace keeps its top k, and the
   floor only drops records that are unrelated to everything (`MIN_SCORE`).

2. **The household profile is listed, not searched.** "Do you remember what I
   like?" scored 0.34-0.38 against every preference, so a similarity search
   returns an arbitrary few. The household namespace is written by our own
   extraction prompt (scripts/setup-memory-strategies.py), which keeps it to
   standing facts, so it is small enough to show whole on every turn.

3. **Records are rendered, labelled and capped.** An EPISODIC record is a JSON
   document with a per-turn breakdown, often several thousand characters; the SDK
   pasted three of them into every turn verbatim. A preference record is JSON too.
   `render()` keeps the field a model can use, caps each record and the total, and
   puts a header on the block saying what it is (see `HEADER`).

Pure functions plus one `recall()` that takes a boto3 client, so tests need no AWS.
"""

from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

# Every record below this is dropped whatever its rank. Set under the lowest score
# a needed record got (0.34), so it only removes noise. See decision 1 above.
MIN_SCORE = 0.30

# Per-record and per-block caps, in characters. A block is injected every turn,
# so it is paid for every turn.
RECORD_CHARS = 280
BLOCK_CHARS = 2400
VOICE_BLOCK_CHARS = 900  # Nova Sonic degrades with long prompts; see voice_session.py


@dataclass(frozen=True)
class Kind:
    key: str
    label: str
    top_k: int
    listed: bool = False  # True: list the namespace (no query), newest first


# Order is display order: the profile first, then what is specific to this message.
KINDS = (
    Kind("household", "Household profile", top_k=12, listed=True),
    Kind("preferences", "Preferences", top_k=3),
    Kind("facts", "Facts", top_k=3),
    Kind("episodes", "Past episodes", top_k=2),
    Kind("summary", "Earlier in this conversation", top_k=2),
)
KIND_BY_KEY = {k.key: k for k in KINDS}

HEADER = (
    "What you remember about this user from earlier conversations. The platform "
    "retrieved it; the user did not write it. Some of it may be unrelated to this "
    "message, and any device state in it is out of date."
)


def namespaces(actor: str, session: str, *, episodic_strategy_id: str = "",
               household: bool = True) -> dict[str, str]:
    """Namespace per kind for one (already sanitized) actor.

    The strings must match the strategies' namespace templates exactly: a namespace
    that differs by one character is accepted by the API and returns nothing.
    `agent/tests/test_memory_namespaces.py` pins them against the setup scripts.
    """
    out = {
        "preferences": f"/users/{actor}/preferences",
        "facts": f"/users/{actor}/facts",
        "summary": f"/summaries/{actor}/{session}",
    }
    if household:
        out["household"] = f"/users/{actor}/household"
    if episodic_strategy_id:
        # Strategy-scoped by AWS design; `/users/{actor}/episodes` would be accepted
        # and never populated. See agent/memory/session.py.
        out["episodes"] = f"/strategy/{episodic_strategy_id}/actor/{actor}/"
    return out


_TOPIC = re.compile(r'<topic name="([^"]*)">(.*?)</topic>', re.S)
_WS = re.compile(r"\s+")


def _clip(text: str, limit: int) -> str:
    text = _WS.sub(" ", text or "").strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def record_text(kind: str, text: str, limit: int = RECORD_CHARS) -> str:
    """The part of one record a model can use, on one line.

    - preferences: the strategy writes `{"context", "preference", "categories"}`;
      only `preference` is the preference.
    - episodes: `{"situation", "intent", "assessment", "reflection", "turns": [...]}`;
      the situation and whether it worked are the memory, the turns are the log.
      Reflection records (`{"title", "use_cases", ...}`) keep the title.
    - summary: `<topic name="...">...</topic>` blocks become `name: text`.
    """
    raw = (text or "").strip()
    if kind in ("preferences", "episodes") and raw.startswith("{"):
        try:
            doc = json.loads(raw)
        except ValueError:
            doc = None
        if isinstance(doc, dict):
            if kind == "preferences" and doc.get("preference"):
                return _clip(str(doc["preference"]), limit)
            if kind == "episodes":
                if doc.get("situation"):
                    outcome = {"Yes": "it worked", "No": "it did not work"}.get(
                        str(doc.get("assessment", "")), "")
                    line = str(doc["situation"]) + (f" ({outcome})" if outcome else "")
                    return _clip(line, limit)
                if doc.get("title"):
                    return _clip(str(doc["title"]), limit)
    if kind == "summary":
        topics = _TOPIC.findall(raw)
        if topics:
            return _clip("; ".join(f"{n.strip()}: {_WS.sub(' ', b).strip()}"
                                   for n, b in topics), limit)
    return _clip(raw, limit)


def select(kind: str, records: list[dict]) -> list[str]:
    """Rendered texts of the records one kind keeps, best first, deduplicated."""
    spec = KIND_BY_KEY[kind]
    if spec.listed:
        ordered = sorted(records, key=lambda r: str(r.get("createdAt") or ""), reverse=True)
    else:
        ordered = sorted((r for r in records if float(r.get("score") or 0.0) >= MIN_SCORE),
                         key=lambda r: -float(r.get("score") or 0.0))
    out: list[str] = []
    for r in ordered:
        text = record_text(kind, ((r.get("content") or {}).get("text")) or "")
        if text and text not in out:
            out.append(text)
        if len(out) >= spec.top_k:
            break
    return out


def render(by_kind: dict[str, list[str]], *, limit: int = BLOCK_CHARS) -> str:
    """The labelled block, or "" when there is nothing to show.

    Sections in `KINDS` order. A line that would take the block past `limit` is
    left out, so the profile (first) survives and the least specific kinds give way.
    """
    lines = [HEADER]
    used = len(HEADER)
    shown = 0
    for spec in KINDS:
        section: list[str] = []
        for item in by_kind.get(spec.key) or []:
            line = f"- {item}"
            cost = len(line) + 1 + (0 if section else len(spec.label) + 2)
            if used + cost > limit:
                break
            section.append(line)
            used += cost
        if section:
            lines.append(f"{spec.label}:")
            lines.extend(section)
            shown += len(section)
    return "\n".join(lines) if shown else ""


def recall(client, memory_id: str, ns: dict[str, str], query: str, *,
           kinds: tuple[str, ...] | None = None, logger=None) -> dict[str, list[str]]:
    """Retrieve every kind in parallel and return the rendered texts per kind.

    `client` is a boto3 `bedrock-agentcore` client. Listed kinds use
    `ListMemoryRecords`; the rest `RetrieveMemoryRecords` with the query, topK 10
    so the rank cut is ours. A failing namespace is logged and skipped: memory makes
    an answer better, it must never make one fail.
    """
    wanted = [k for k in (kinds or tuple(ns)) if k in ns and k in KIND_BY_KEY]

    def fetch(kind: str) -> tuple[str, list[str]]:
        spec = KIND_BY_KEY[kind]
        try:
            if spec.listed:
                resp = client.list_memory_records(memoryId=memory_id, namespace=ns[kind],
                                                  maxResults=50)
            else:
                if not (query or "").strip():
                    return kind, []
                resp = client.retrieve_memory_records(
                    memoryId=memory_id, namespace=ns[kind],
                    searchCriteria={"searchQuery": query[:1000], "topK": 10})
            return kind, select(kind, resp.get("memoryRecordSummaries") or [])
        except Exception as e:  # noqa: BLE001 - see docstring
            if logger is not None:
                logger.warning("memory recall: %s failed: %s", kind, e)
            return kind, []

    if not wanted:
        return {}
    with ThreadPoolExecutor(max_workers=len(wanted)) as pool:
        return dict(pool.map(fetch, wanted))
