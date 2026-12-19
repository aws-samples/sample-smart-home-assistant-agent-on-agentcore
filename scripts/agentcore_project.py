"""The AgentCore CLI project on disk: which format it is in, and how to make one.

The repo's deploy scripts drive the `agentcore` CLI (npm `@aws/agentcore`). CLI 1.x
("v1") replaced the project format and the command set of 0.x ("v0"), and it names
resources differently:

  - a v0 project gave a runtime the name `<project>_<runtime>`;
  - a v1 project gives it `<project>_<target>_<runtime>`, unless agentcore.json
    says `"migratedFrom": "v1"`, which keeps the v0 names (the string is the v0
    SCHEMA version, not the CLI's).

A runtime's name cannot change in place, so pointing a v1-named project at a stack
that a v0 project created makes CloudFormation REPLACE the runtime: a new runtime
id, and every gateway target, registry record and grant that names the old one is
stale. Measured with a throwaway project: same stack name, same logical IDs,
`AgentRuntimeName` differs. `ensure_runtime_project` exists so that nothing here
can do that by accident.

The v0 stack also used different logical IDs (`ApplicationAgent<Name>...` where v1
has `ApplicationRuntime<Name>...`). `agentcore migrate` renames them with a stack
refactor; until it has run, a v1 deploy would delete and recreate everything.
scripts/migrate-agentcore-projects.py runs it for every project of this repo.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

# The oldest CLI these scripts are written for. `create --template`, `add runtime`
# and `migrate` do not exist before 1.0, and 1.7.0 is what they were verified with.
MIN_CLI = (1, 7, 0)
INSTALL_HINT = "npm install -g @aws/agentcore@latest"

# What a v0 project put on every resource. A migrated project keeps them; a
# project recreated for a migrated stack has to carry them too, or the first
# deploy is a tag-only update of every resource.
LEGACY_TAG_CREATED_BY = "agentcore:created-by"
LEGACY_TAG_PROJECT = "agentcore:project-name"

V0, V1 = "v0", "v1"
# What a deployed stack tells about the project that has to drive it.
STACK_ABSENT = "absent"            # nothing deployed: a v1 project with v1 names
STACK_V0 = "v0"                    # v0 logical IDs: `agentcore migrate` first
STACK_V1_LEGACY_NAMES = "v1-legacy-names"   # migrated: v1 project, v0 names
STACK_V1 = "v1"                    # created by a v1 project


def parse_version(text: str) -> tuple[int, int, int] | None:
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", text or "")
    return (int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None


def cli_version() -> tuple[int, int, int] | None:
    """The installed CLI's version, or None when there is no `agentcore` on PATH."""
    try:
        r = subprocess.run(["agentcore", "--version"], capture_output=True, text=True)
    except FileNotFoundError:
        return None
    return parse_version(r.stdout + r.stderr)


def require_cli() -> tuple[int, int, int]:
    found = cli_version()
    want = ".".join(map(str, MIN_CLI))
    if found is None:
        sys.exit(f"ERROR: the agentcore CLI is not on PATH. Install it: {INSTALL_HINT}")
    if found < MIN_CLI:
        sys.exit(
            f"ERROR: agentcore CLI {'.'.join(map(str, found))} found, {want} or newer is "
            f"required. Upgrade: {INSTALL_HINT}\n"
            f"       A deployment made with CLI 0.x also needs its projects migrated "
            f"once: scripts/migrate-agentcore-projects.py")
    return found


def project_format(project_dir: str | Path) -> str | None:
    """`v0`, `v1`, or None when the directory holds no CLI project."""
    cfg = Path(project_dir) / "agentcore" / "agentcore.json"
    try:
        version = json.loads(cfg.read_text()).get("version")
    except (OSError, ValueError):
        return None
    return V0 if version == 1 else V1


def stack_name(project: str, target: str = "default") -> str:
    return f"AgentCore-{project}-{target}"


def classify_stack(resources: list[dict], project: str) -> str:
    """Which kind of project the resources of a deployed stack belong to.

    `resources` is DescribeStackResources' list. Only runtimes are read: every
    project of this repo has one, and its name and logical ID carry both answers.
    """
    runtimes = [r for r in resources
                if r.get("ResourceType") == "AWS::BedrockAgentCore::Runtime"]
    if not runtimes:
        return STACK_ABSENT
    if any(r.get("LogicalResourceId", "").startswith("ApplicationAgent") for r in runtimes):
        return STACK_V0
    # Every runtime of this repo is named after its project, so the v0 name is
    # `<project>_<project>-<suffix>`; a v1 name has the target in the middle.
    legacy = f"{project}_{project}-"
    if any((r.get("PhysicalResourceId") or "").startswith(legacy) for r in runtimes):
        return STACK_V1_LEGACY_NAMES
    return STACK_V1


def stack_generation(region: str, project: str, target: str = "default") -> str:
    import boto3
    from botocore.exceptions import ClientError
    cf = boto3.client("cloudformation", region_name=region)
    try:
        resources = cf.describe_stack_resources(
            StackName=stack_name(project, target))["StackResources"]
    except ClientError as exc:
        if "does not exist" in str(exc):
            return STACK_ABSENT
        raise
    return classify_stack(resources, project)


def keep_legacy_names(project_dir: str | Path, project: str) -> None:
    """Make a v1 project name its resources the way the v0 CLI did.

    What `agentcore migrate` writes into agentcore.json, for a project directory
    that had to be recreated after its stack was migrated. Synthesizing the result
    gave the migrated stack's template, the code asset aside.
    """
    cfg_file = Path(project_dir) / "agentcore" / "agentcore.json"
    cfg = json.loads(cfg_file.read_text())
    out: dict = {}
    for key, value in cfg.items():
        if key in ("migratedFrom", "tags"):
            continue
        out[key] = value
        if key == "version":
            out["migratedFrom"] = "v1"
            out["tags"] = {**(cfg.get("tags") or {}),
                           LEGACY_TAG_CREATED_BY: "agentcore-cli",
                           LEGACY_TAG_PROJECT: project}
    cfg_file.write_text(json.dumps(out, indent=2) + "\n")


# The Python runtime a CodeZip build declares (what CLI 0.x wrote and what the
# deployed runtimes run).
CODEZIP_RUNTIME_VERSION = "PYTHON_3_14"
# Never copied into a CLI project's code root (pass to shutil.ignore_patterns).
NOT_SHIPPED = ("Dockerfile",)


def codezip_problems(project_dir: str | Path, runtime: str) -> list[str]:
    """What would make CLI 1.x deploy `runtime` as a container image.

    CLI 1.x switches a runtime to a Container build the moment it finds a
    `Dockerfile` in its code location: `agentcore deploy` rewrites agentcore.json
    (`build: Container`, `dockerfile`, no `runtimeVersion`) and then refuses,
    because the service does not allow changing a deployed runtime's artifact
    type. CLI 0.x ignored the file. Measured with 1.7.0 on the orchestrator,
    whose agent/ directory carries a Dockerfile for local container testing.
    """
    project_dir = Path(project_dir)
    cfg = json.loads((project_dir / "agentcore" / "agentcore.json").read_text())
    entry = next((r for r in cfg.get("runtimes") or [] if r.get("name") == runtime), None)
    if entry is None:
        return []
    problems = []
    code_root = project_dir / (entry.get("codeLocation") or f"app/{runtime}")
    if (code_root / "Dockerfile").exists():
        problems.append(f"{code_root.relative_to(project_dir)}/Dockerfile exists")
    if entry.get("build") != "CodeZip":
        problems.append(f"agentcore.json declares build {entry.get('build')!r}")
    if "dockerfile" in entry:
        problems.append("agentcore.json declares a dockerfile")
    if not entry.get("runtimeVersion"):
        problems.append("agentcore.json declares no runtimeVersion")
    return problems


def keep_codezip(project_dir: str | Path, runtime: str) -> list[str]:
    """Remove what `codezip_problems` found: delete the Dockerfile from the code
    root and put the CodeZip declaration back. Returns what was wrong."""
    project_dir = Path(project_dir)
    problems = codezip_problems(project_dir, runtime)
    if not problems:
        return []
    cfg_file = project_dir / "agentcore" / "agentcore.json"
    cfg = json.loads(cfg_file.read_text())
    for entry in cfg.get("runtimes") or []:
        if entry.get("name") != runtime:
            continue
        dockerfile = project_dir / (entry.get("codeLocation") or f"app/{runtime}") / "Dockerfile"
        if dockerfile.exists():
            dockerfile.unlink()
        entry["build"] = "CodeZip"
        entry.pop("dockerfile", None)
        entry.setdefault("runtimeVersion", CODEZIP_RUNTIME_VERSION)
    cfg_file.write_text(json.dumps(cfg, indent=2) + "\n")
    return problems


def _run(args: list[str], cwd: Path) -> None:
    print(f"  $ {' '.join(args)}   (cwd={cwd})", flush=True)
    # No stdin: the CLI prompts when it has a terminal, and a prompt nobody
    # answers is a deploy that hangs.
    r = subprocess.run(args, cwd=str(cwd), stdin=subprocess.DEVNULL)
    if r.returncode != 0:
        raise RuntimeError(f"command failed: {' '.join(args)}")


def create_runtime_project(parent: str | Path, project: str, *, protocol: str) -> Path:
    """A new v1 project holding one bring-your-own-code Python runtime.

    `--template empty` plus `add runtime`, not an agent template: the templates
    bring their own sample code and, for A2A, a Memory nobody asked for. The
    runtime gets the project's name, as every script here expects, and its code
    goes in `app/<project>/`.
    """
    parent = Path(parent)
    parent.mkdir(parents=True, exist_ok=True)
    # --skip-git: the directory is gitignored local state inside this repo.
    _run(["agentcore", "create", "--name", project, "--template", "empty", "--skip-git"],
         parent)
    project_dir = parent / project
    _run(["agentcore", "add", "runtime", "--name", project, "--language", "python",
          "--protocol", protocol], project_dir)
    return project_dir


def refuse_unmigrated(region: str, project: str) -> str:
    """Exit if `project`'s stack was deployed by CLI v0 and not migrated; otherwise
    return what the stack is. Call it BEFORE deleting a project directory: the v0
    one is what `agentcore migrate` needs."""
    generation = stack_generation(region, project)
    if generation == STACK_V0:
        sys.exit(
            f"ERROR: stack {stack_name(project)} was deployed by AgentCore CLI v0 and "
            f"has not been migrated. A CLI 1.x deploy would delete and recreate its "
            f"resources.\n       {_MIGRATE_HINT}\n       If the v0 project directory "
            f"`agentcore migrate` needs is gone, recreate and deploy it with "
            f"`npx @aws/agentcore@0` first.")
    return generation


def new_runtime_project(parent: str | Path, project: str, *, protocol: str,
                        region: str) -> Path:
    """A freshly created project for `project`, replacing any directory there, named
    so that deploying it updates what is deployed instead of replacing it.

    The names are the v0 ones (`<project>_<runtime>`) unless a stack with v1 names
    is already deployed. With nothing deployed that is a choice, made because the
    rest of the repo is written against those names (the dashboard's service name,
    the memory's name, the Admin Console's runtime labels), and because it makes
    every deployment of this repo look the same whichever CLI created it.
    """
    require_cli()
    generation = refuse_unmigrated(region, project)
    project_dir = Path(parent) / project
    if project_dir.exists():
        shutil.rmtree(project_dir)
    create_runtime_project(parent, project, protocol=protocol)
    if generation != STACK_V1:
        keep_legacy_names(project_dir, project)
    return project_dir


_MIGRATE_HINT = ("Run scripts/migrate-agentcore-projects.py (it shows a plan first; "
                 "--apply runs `agentcore migrate`).")


def ensure_runtime_project(parent: str | Path, project: str, *, protocol: str,
                           region: str) -> Path:
    """The v1 project directory to deploy `project` from, made if it is missing.

    An existing v1 project is used as it is: it holds the record of what is
    deployed. A v0 one is refused, because deploying it with CLI 1.x would delete
    and recreate its resources.
    """
    require_cli()
    project_dir = Path(parent) / project
    fmt = project_format(project_dir)
    if fmt == V0:
        sys.exit(f"ERROR: {project_dir} is an AgentCore CLI v0 project. Deploying it "
                 f"with CLI 1.x would delete and recreate its resources.\n"
                 f"       {_MIGRATE_HINT}")
    if fmt == V1:
        return project_dir
    return new_runtime_project(parent, project, protocol=protocol, region=region)
