#!/usr/bin/env python3
"""Move this deployment's AgentCore CLI projects from CLI 0.x to CLI 1.x.

Run ONCE per deployment that was made with CLI 0.x, after upgrading the CLI
(`npm install -g @aws/agentcore@latest`) and before the next deploy. A fresh
install on CLI 1.x never needs it.

    ./venv/bin/python scripts/migrate-agentcore-projects.py            # plan only
    ./venv/bin/python scripts/migrate-agentcore-projects.py --apply    # migrate
    ./venv/bin/python scripts/migrate-agentcore-projects.py --project sha2aqa --apply

What it does, per project, is run `agentcore migrate`:

  - the project files are rewritten in the v1 format (agentcore.json `version: 2`
    with `migratedFrom: "v1"`, which keeps the v0 resource names; a new CDK app);
  - the CloudFormation stack is REFACTORED: its resources move to the logical IDs
    the v1 CDK app uses. Nothing is created, replaced or deleted and no physical
    ID changes.

The refactor is not free, though the CLI's plan does not say so. For a runtime
CloudFormation calls UpdateAgentRuntime with the runtime's whole current
configuration and then TagResource (read in CloudTrail), which makes a new
runtime VERSION with the same configuration (measured: artifact, authorizer,
header allowlist, environment and platform version all kept). On platform V2
the runtime is UPDATING for about four minutes and a sub-agent refuses
delegations until it is READY, and an endpoint pinned to a version stays on the
old one. So this migrates one project at a time, and each one should be treated
like a deploy of that agent.

Two things it guards, both met on the reference deployment (2026-12-18):

  - A refactor can fail on CloudFormation's side ("Internal Failure", after
    every call it made had succeeded) and roll back. The rollback is clean and
    the CLI puts the v0 files back, but the stack is left in
    UPDATE_ROLLBACK_COMPLETE, which `agentcore migrate` refuses, and a v0 project
    cannot be deployed with CLI 1.x to clear it. With --apply this script clears
    that state itself, by an update that adds one Output and touches no resource,
    and only when the last update of the stack was a refactor. Then run it again.
  - A gateway's Cedar policy engine is attached through the API, not declared in
    the project. When a deploy changes a Gateway property, CloudFormation's
    UpdateGateway carries the template's properties only and detaches the engine
    without an error. The refactor's own UpdateGateway was measured to keep it
    (on the refactor and on its rollback), but nothing promises that, so the
    engine each gateway of the stack had before the migration is put back after
    it if it is gone.

Nothing is deployed. The first deploy afterwards is an ordinary one; do it through
the usual scripts (a2a-agent-registry/deploy.py, or the orchestrator's sequence in
docs/agentcore-deploy-runbook.md), because they put back what a deploy strips.
For the orchestrator that now includes two things CLI 1.x changes
(scripts/runtime_inbound.py, "What a CLI 1.x deploy leaves behind").

Why a script around one command
-------------------------------
`agentcore migrate` refuses a project that is not committed to git, and these
project directories are gitignored local state inside this repo. So each gets a
git repository OF ITS OWN (`<project>/.git`), holding the v0 files in one commit
and the migrated files in the next. Keep it: it is the only copy of the v0
project, and `git -C <project> diff HEAD~1` shows what the migration changed.
The plan-only run creates that repository too, since there is no plan without it.

What it leaves alone
--------------------
A project whose `agentcore/.cli/deployed-state.json` names no target was never
deployed from that directory, so there is no stack to keep in step with it. On
the reference deployment that was the voice project (an older CLI had rewritten
it into a `harnesses` project). Its stack was migrated all the same, from a v0
project rebuilt out of the deployed stack and put in its place
(docs/agentcore-deploy-runbook.md, "AgentCore CLI 1.x"). The voice runtime is
still updated through the API only (scripts/restore-text-runtime-config.py
--voice): a deploy from the voice project would change its artifact, lifecycle
and protocol configuration.

It refuses to apply a plan that replaces or removes a resource.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import agentcore_project  # noqa: E402
import runtime_inbound  # noqa: E402

GIT_ID = ["-c", "user.name=agentcore-migrate", "-c", "user.email=agentcore-migrate@localhost"]


def project_dirs() -> list[Path]:
    """Every CLI project directory the repo's scripts create."""
    found = [ROOT / ".agentcore-project" / "smarthome",
             ROOT / ".agentcore-project" / "voice-workdir" / "smarthomevoice"]
    subs = ROOT / "a2a-agent-registry" / ".agentcore-project"
    if subs.is_dir():
        found += sorted(p for p in subs.iterdir() if p.is_dir())
    return [p for p in found if agentcore_project.project_format(p)]


def deployed_targets(project_dir: Path) -> list[str]:
    try:
        state = json.loads(
            (project_dir / "agentcore" / ".cli" / "deployed-state.json").read_text())
    except (OSError, ValueError):
        return []
    return sorted(state.get("targets") or {})


def _git(project_dir: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *GIT_ID, *args], cwd=str(project_dir),
                          capture_output=True, text=True, check=check)


def commit_all(project_dir: Path, message: str) -> bool:
    """Commit everything in the project's own repository. True if a commit was made."""
    if not (project_dir / ".git").exists():
        _git(project_dir, "init", "-q", ".")
    _git(project_dir, "add", "-A")
    if _git(project_dir, "diff", "--cached", "--quiet", check=False).returncode == 0:
        return False
    _git(project_dir, "commit", "-q", "-m", message)
    return True


def plan(project_dir: Path) -> dict:
    r = subprocess.run(["agentcore", "migrate", "--json"], cwd=str(project_dir),
                       stdin=subprocess.DEVNULL, capture_output=True, text=True)
    try:
        return json.loads(r.stdout)
    except ValueError:
        sys.exit(f"ERROR: `agentcore migrate --json` in {project_dir} gave no plan "
                 f"(exit {r.returncode}):\n{(r.stdout + r.stderr)[-2000:]}")


def losses(plan_: dict) -> list[str]:
    """Resources the first v1 deploy would replace or remove, as printable lines."""
    out = []
    for stack in plan_.get("stacks") or []:
        kept = {r.get("logicalId") for r in stack.get("retained") or []}
        for kind in ("replaced", "removed"):
            for change in stack.get(kind) or []:
                if change.get("logicalId") in kept:
                    continue
                out.append(f"{kind}: {change.get('type')} {change.get('logicalId')} "
                           f"({change.get('reason', '')})")
    return out


def describe(plan_: dict) -> list[str]:
    lines = []
    for check in plan_.get("checks") or []:
        if not check.get("ok"):
            lines.append(f"FAIL {check.get('name')}: {check.get('message')}")
    for problem in (plan_.get("problems") or []) + (plan_.get("deployedChanges") or []):
        lines.append(f"FIX  {problem.get('file')} {problem.get('path')}: "
                     f"{problem.get('message')}")
    for pin in plan_.get("pins") or []:
        lines.append(f"keeps {pin['resourceType']} {pin['name']} as {pin['value']}")
    for stack in plan_.get("stacks") or []:
        lines.append(f"stack {stack['stackName']}: {len(stack.get('moves') or [])} "
                     f"resources move to new logical IDs")
        for change in stack.get("updated") or []:
            lines.append(f"  first deploy updates {change.get('type')}: "
                         f"{change.get('reason')}")
        for blocker in stack.get("blockers") or []:
            lines.append(f"  BLOCKER {blocker}")
    for warning in plan_.get("warnings") or []:
        lines.append(f"warning: {warning}")
    return lines


def target_regions(project_dir: Path, targets: list[str]) -> dict[str, str]:
    """{target name: region} for the deployed targets, from aws-targets.json."""
    try:
        declared = json.loads(
            (project_dir / "agentcore" / "aws-targets.json").read_text())
    except (OSError, ValueError):
        return {}
    return {t["name"]: t["region"] for t in declared
            if t.get("name") in targets and t.get("region")}


def clear_refactor_rollback(cf, stack: str) -> bool:
    """Return a stack to UPDATE_COMPLETE after a stack refactor that rolled back.

    True if it did. Only when the stack is in UPDATE_ROLLBACK_COMPLETE AND its
    last update was a refactor; a failed deploy is not this script's to paper
    over. The update adds one Output and changes no resource (the next deploy
    replaces the template, and the Output with it; on a stack that is never
    deployed again, it stays).
    """
    try:
        info = cf.describe_stacks(StackName=stack)["Stacks"][0]
    except cf.exceptions.ClientError:
        return False
    if info["StackStatus"] != "UPDATE_ROLLBACK_COMPLETE":
        return False
    # Newest first, a page at a time: a stack with a dozen resources logs more
    # than one page of events between the start of a refactor and its rollback.
    started = None
    for page in cf.get_paginator("describe_stack_events").paginate(StackName=stack):
        started = next(
            (e for e in page["StackEvents"] if e["LogicalResourceId"] == stack
             and e["ResourceStatus"] == "UPDATE_IN_PROGRESS"), None)
        if started:
            break
    if not started or "Stack Refactor" not in (started.get("ResourceStatusReason") or ""):
        return False
    template = cf.get_template(StackName=stack, TemplateStage="Original")["TemplateBody"]
    if not isinstance(template, dict):
        template = json.loads(template)
    template.setdefault("Outputs", {})["RefactorRetryMarker"] = {
        "Description": ("Added to return the stack to UPDATE_COMPLETE after a "
                        "rolled-back stack refactor. No resource is changed. The "
                        "next agentcore deploy removes it."),
        "Value": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    cf.update_stack(
        StackName=stack, TemplateBody=json.dumps(template),
        Parameters=[{"ParameterKey": p["ParameterKey"], "UsePreviousValue": True}
                    for p in info.get("Parameters", [])],
        Capabilities=info.get("Capabilities")
        or ["CAPABILITY_IAM", "CAPABILITY_NAMED_IAM"])
    cf.get_waiter("stack_update_complete").wait(
        StackName=stack, WaiterConfig={"Delay": 3, "MaxAttempts": 60})
    return True


def gateway_engines(cf, ac, stack: str) -> dict[str, dict]:
    """{gateway id: its policyEngineConfiguration} for the stack's gateways that
    have an engine attached."""
    try:
        resources = cf.describe_stack_resources(StackName=stack)["StackResources"]
    except cf.exceptions.ClientError:
        return {}
    engines = {}
    for r in resources:
        if r["ResourceType"] != "AWS::BedrockAgentCore::Gateway":
            continue
        gateway_id = r["PhysicalResourceId"].rsplit("/", 1)[-1]
        attached = ac.get_gateway(
            gatewayIdentifier=gateway_id).get("policyEngineConfiguration") or {}
        if attached.get("arn"):
            engines[gateway_id] = attached
    return engines


def restore_engines(ac, before: dict[str, dict]) -> list[str]:
    """Re-attach every engine in `before` that its gateway no longer has."""
    lines = []
    for gateway_id, engine in before.items():
        now = ac.get_gateway(
            gatewayIdentifier=gateway_id).get("policyEngineConfiguration") or {}
        if now.get("arn") == engine["arn"] and now.get("mode") == engine.get("mode"):
            continue
        runtime_inbound.attach_policy_engine(
            ac, gateway_id, engine["arn"], engine.get("mode", "ENFORCE"))
        lines.append(f"gateway {gateway_id}: policy engine "
                     f"{engine['arn'].rsplit('/', 1)[-1]} ({engine.get('mode')}) "
                     f"was detached by the stack update and is attached again")
    return lines


def migrate(project_dir: Path, apply: bool) -> str:
    """Plan (and with `apply`, run) one project's migration. Returns its outcome."""
    import boto3

    name = project_dir.name
    fmt = agentcore_project.project_format(project_dir)
    if fmt == agentcore_project.V1:
        return "already v1"
    targets = deployed_targets(project_dir)
    if not targets:
        return ("left alone: nothing was deployed from this directory "
                "(no target in agentcore/.cli/deployed-state.json)")
    if commit_all(project_dir, "v0 project before agentcore migrate"):
        print(f"  {name}: v0 files committed to {project_dir.relative_to(ROOT)}/.git")
    stacks = []  # (cloudformation, agentcore control, stack name, engines before)
    for target, region in sorted(target_regions(project_dir, targets).items()):
        cf = boto3.client("cloudformation", region_name=region)
        ac = boto3.client("bedrock-agentcore-control", region_name=region)
        stack = agentcore_project.stack_name(name, target)
        if apply and clear_refactor_rollback(cf, stack):
            print(f"  {name}: stack {stack} was left in UPDATE_ROLLBACK_COMPLETE by a "
                  f"stack refactor that rolled back; returned to UPDATE_COMPLETE "
                  f"(one Output added, no resource changed)")
        engines = gateway_engines(cf, ac, stack)
        for gateway_id, engine in engines.items():
            print(f"  {name}: gateway {gateway_id} has policy engine "
                  f"{engine['arn'].rsplit('/', 1)[-1]} ({engine.get('mode')}); "
                  f"it is put back if the migration detaches it")
        stacks.append((ac, engines))
    plan_ = plan(project_dir)
    for line in describe(plan_):
        print(f"  {name}: {line}")
    lost = losses(plan_)
    for line in lost:
        print(f"  {name}: WOULD LOSE {line}")
    if not plan_.get("ready"):
        return "NOT READY (see above)"
    if lost:
        return "REFUSED: the plan replaces or removes resources"
    if not apply:
        return "ready (plan only; --apply to migrate)"
    r = subprocess.run(["agentcore", "migrate", "--yes"], cwd=str(project_dir),
                       stdin=subprocess.DEVNULL)
    for ac, engines in stacks:  # whether it succeeded or rolled back
        for line in restore_engines(ac, engines):
            print(f"  {name}: {line}")
    if r.returncode != 0:
        return (f"FAILED: agentcore migrate --yes exited {r.returncode}. If the "
                f"refactor rolled back, run this again: it clears the stack's "
                f"UPDATE_ROLLBACK_COMPLETE first")
    commit_all(project_dir, "migrated to the v1 project format (agentcore migrate)")
    return "migrated"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--apply", action="store_true",
                    help="run the migration; without it only the plan is shown")
    ap.add_argument("--project", action="append", default=[],
                    help="project directory name (repeatable); default: all")
    args = ap.parse_args()
    agentcore_project.require_cli()

    dirs = project_dirs()
    if args.project:
        unknown = set(args.project) - {p.name for p in dirs}
        if unknown:
            sys.exit(f"ERROR: no CLI project named {sorted(unknown)}; "
                     f"found {[p.name for p in dirs]}")
        dirs = [p for p in dirs if p.name in args.project]
    if not dirs:
        print("No AgentCore CLI project found; nothing to migrate.")
        return 0

    failed = False
    for project_dir in dirs:  # one at a time: each plan runs npm install and a synth
        print(f"\n=== {project_dir.relative_to(ROOT)} ===", flush=True)
        outcome = migrate(project_dir, args.apply)
        print(f"  {project_dir.name}: {outcome}", flush=True)
        if outcome.split(":")[0].split(" ")[0] in ("NOT", "REFUSED", "FAILED"):
            failed = True
            if args.apply:
                print("\nStopped at the first project that could not be migrated.")
                break
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
