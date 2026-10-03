"""The A2A agent roster — single source of truth.

These three tables used to be copy-pasted into deploy.py, teardown.py,
demo_reset.py and smoke_test.py. Four copies were survivable at three agents;
the spec adds five more, and a roster edit that misses one copy fails at a
different stage each time (deploy renders it, teardown leaves it running,
demo_reset can't find it, smoke_test skips it silently).

Adding an agent means adding one entry to AGENTS below. The derived maps and the
name/slug constraints follow from it.

Slug constraints, measured rather than assumed:
  - `agentcore create --name` accepts `[A-Za-z][A-Za-z0-9]{0,22}` — starts with a
    letter, alphanumeric only, at most 23 characters. Hence no hyphens.
  - The CLI names the runtime `{project}_{runtime}-{10 random}` and the service
    caps `agentRuntimeName` at 48, so `len(slug) * 2 + 11 <= 48`, i.e.
    `len(slug) <= 18`. `sha2amaintenance` (16) is the longest in use.
`validate_roster()` enforces both and is called at import.
"""

from __future__ import annotations

# dir name -> (registry/card name, agentcore project slug)
#
# The directory name is what a2a-agent-registry/<dir>/ is called and what
# `--agent` takes on the command line. The long name is the AgentCard `name` and
# the Registry record name. The slug names the agentcore project, the CFN stack
# and the runtime.
AGENTS: dict[str, tuple[str, str]] = {
    # These three were prompt-only until 2026-08-12, which was the weakest part of
    # the story: an agent that reads nothing produces the same answer for every
    # user, and a skill document could have produced it more cheaply and been
    # reviewable. They now ship a tools.py like the rest, and each runs a chain no
    # single tool call collapses — energy prices the real fleet against a rated-draw
    # table, security correlates live state against cited advisories, maintenance
    # derives a service date from a measured slope and checks it against the manual.
    "energy-optimization": ("energy-optimization-agent", "sha2aenergy"),
    # The only agent that reaches the web-search gateway (a second gateway, in
    # us-east-1). deploy.py grants it the URL because its tools.py names
    # WEB_SEARCH — no agent name is hardcoded, so the wiring follows the code.
    "home-security": ("home-security-agent", "sha2asecurity"),
    "appliance-maintenance": ("appliance-maintenance-agent", "sha2amaintenance"),
    # Agents with tools ship a tools.py, so deploy.py generates a main.py that
    # passes the factory and the server requires a verified user identity on every
    # request. Their Gateway plumbing is shared — see common/gateway_tools.py.
    "device-control": ("device-control-agent", "sha2adevice"),
    "light-effect": ("light-effect-agent", "sha2alight"),
    "knowledge-qa": ("knowledge-qa-agent", "sha2aqa"),
    # Writes scene definitions to its own DynamoDB table and returns the device
    # actions for the ORCHESTRATOR to execute — it never controls a device itself.
    # See shared/scenarios.py: that split is what keeps every scene-driven command
    # inside Cedar's reach.
    #
    # Named for what it does — triggers, actions and storage, i.e. task management
    # — and not "scene-orchestration", which it was called until the feast agent
    # (scene-sync) arrived and made the two indistinguishable by name. The rename
    # went all the way through the slug, so the runtime was rebuilt: an
    # `a2a_*` tool name is derived from the AgentCard name (agent/tools/a2a.py),
    # so a half-rename leaves the routing table pointing at tools that no longer
    # exist.
    "task-management": ("task-management-agent", "sha2atask"),
    # The live counterpart to task-management, and deliberately a separate runtime.
    # It drives devices in real time (sync_mode, then the rest of the room), so it
    # holds Gateway device tools and NO table; task-management holds a table and no
    # device tools. Merging them would have given the agent that writes scenes a
    # device path of its own, which is the one thing shared/scenarios.py exists to
    # prevent.
    "scene-sync": ("scene-sync-agent", "sha2async"),
    # After-sales: tickets, warranty, sentiment, and queuing a ticket for a human
    # agent. Like task-management it owns a table (smarthome-support) and holds no
    # Gateway device tools; it also calls Comprehend, and it never calls Amazon
    # Connect — the user starts the human chat from the app, so a participant token
    # never passes through a model. See customer-service/tools.py.
    "customer-service": ("customer-service-agent", "sha2asupport"),
    # The user's long-lived file space. The ONLY runtime in a VPC: it mounts the
    # user-files S3 Files access point (cdk/lib/user-files-stack.ts), and a
    # runtime that mounts one must be in VPC mode. The mount is shared by every
    # session, so the per-user boundary is in its tools (shared/file_space.py).
    "user-files": ("user-files-agent", "sha2afiles"),
}

# The agents that own a DynamoDB table of their own. deploy.py gives only each of
# them its table name and IAM grant, so a new sub-agent does not silently inherit
# write access to someone else's data.
SCENARIO_AGENT = "task-management"
# The other one, for the same reason: only this agent learns the support table's
# name and gets read/write on it (plus Comprehend), and no other agent inherits
# either by being added to the roster.
SUPPORT_AGENT = "customer-service"
# The one agent deploy.py puts in the user-files VPC with the S3 Files mount, and
# the only one granted that file system.
FILES_AGENT = "user-files"

AGENT_NAMES: tuple[str, ...] = tuple(AGENTS)
AGENT_LONG_NAMES: dict[str, str] = {k: v[0] for k, v in AGENTS.items()}
AGENT_SHORT_SLUG: dict[str, str] = {k: v[1] for k, v in AGENTS.items()}
LONG_NAME_TO_AGENT: dict[str, str] = {v: k for k, v in AGENT_LONG_NAMES.items()}

MAX_SLUG_LEN = 18

# AWS Agent Registry GA namespace. Registry left the `bedrock-agentcore` namespace
# at GA (2026-08-06) and the old one stops serving it on 2026-09-17. Runtime,
# Gateway, Identity and workload identities did NOT move — a teardown that deletes
# a workload identity still needs the old client for that call while using this one
# for the record. Mirrors shared/agent_registry.REGISTRY_CLIENT; the deploy scripts
# run from this directory and do not import shared/.
REGISTRY_CLIENT = "agent-registry-control"


def validate_roster() -> None:
    """Fail at import if a roster entry would break at deploy time.

    Cheaper to catch here than after `agentcore create` has already run.
    """
    seen_slugs: dict[str, str] = {}
    seen_long: dict[str, str] = {}
    for agent, (long_name, slug) in AGENTS.items():
        if not slug or not slug[0].isalpha() or not slug.isalnum():
            raise ValueError(
                f"{agent}: slug {slug!r} must start with a letter and be "
                f"alphanumeric only (agentcore create rejects hyphens)"
            )
        if len(slug) > MAX_SLUG_LEN:
            raise ValueError(
                f"{agent}: slug {slug!r} is {len(slug)} chars; the runtime name "
                f"is <slug>_<slug>-<10 random> and the service caps that at 48, "
                f"so the limit is {MAX_SLUG_LEN}"
            )
        if slug in seen_slugs:
            raise ValueError(f"duplicate slug {slug!r}: {seen_slugs[slug]} and {agent}")
        if long_name in seen_long:
            raise ValueError(
                f"duplicate long name {long_name!r}: {seen_long[long_name]} and {agent}")
        seen_slugs[slug] = agent
        seen_long[long_name] = agent


validate_roster()
