#!/bin/bash
set -e

# ==============================================================================
# Step 1/7: Install CDK dependencies and bundle latest boto3 into Lambda code
# ------------------------------------------------------------------------------
# What this step does:
#   - Runs `npm install` in cdk/ to fetch CDK TypeScript + construct libraries.
#   - Installs the latest boto3 into the admin-api, user-init, and kb-query
#     Lambda directories (Lambda's built-in boto3 is too old for the AgentCore
#     control-plane APIs used by admin-api).
#
# What this step DOES NOT do:
#   - Does not build the React frontends (that's step 2).
#   - Does not deploy anything to AWS.
# ==============================================================================

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

command -v node >/dev/null 2>&1 || { echo "Node.js is required. Install from https://nodejs.org/"; exit 1; }
command -v npm  >/dev/null 2>&1 || { echo "npm is required."; exit 1; }
command -v pip  >/dev/null 2>&1 || { echo "pip is required."; exit 1; }

# Activate venv if present (for pip to install into the right interpreter)
if [ -f "$SCRIPT_DIR/venv/bin/activate" ]; then
    # shellcheck disable=SC1091
    source "$SCRIPT_DIR/venv/bin/activate"
fi

echo "==> Installing CDK npm dependencies..."
cd "$SCRIPT_DIR/cdk"
npm install

# scripts/setup-agentcore.py calls CreateRegistry / CreateRegistryRecord against
# AWS Agent Registry, which lives in the `agent-registry-control` namespace since
# it went GA on 2026-08-06.
#
# The floor is 1.43.67 — the first release carrying that service (verified by
# inspecting boto3's own service model). This is now a HARD requirement, not
# forward planning: the Registry code paths build an `agent-registry-control`
# client, and an older boto3 raises UnknownServiceError. The old
# `bedrock-agentcore` namespace stopped being used here when the migration
# landed, and it stops serving Registry entirely on 2026-09-17.
#
# These installs used to end in `2>/dev/null || true`, which discarded both the
# error text and the exit code — hiding the one failure this step exists to
# prevent. They now fail loudly, and the version floor is asserted afterwards so
# a pip that "succeeds" without actually upgrading is caught too.
BOTO3_MIN="1.43.67"

echo "==> Upgrading boto3 in the active venv..."
pip install --upgrade boto3 -q

python - "$BOTO3_MIN" <<'PY'
import sys
import boto3

minimum = sys.argv[1]


def parts(v):
    return tuple(int(x) for x in v.split(".")[:3])


if parts(boto3.__version__) < parts(minimum):
    sys.exit(
        f"boto3 {boto3.__version__} is below the required {minimum}. "
        "AWS Agent Registry needs the agent-registry-control service, "
        "which that release does not carry. "
        "Upgrade the venv (or recreate it) and re-run."
    )
print(f"    -> boto3 {boto3.__version__} (>= {minimum})")
PY

echo "==> Bundling latest boto3 into Lambda code directories..."
# pre-token is on this list because it reads the Agent Registry to decide which
# global grants may go into a token's `cognito:groups`. Lambda's built-in botocore
# has no `agent-registry-control` service model, and the failure is a plain
# `UnknownServiceError` at client construction — which, on the authentication path,
# presents as every user's A2A grants quietly missing from their token while sign-in
# itself works perfectly. Measured 2026-08-15.
for lambda_dir in admin-api user-init kb-query skill-erp-api pre-token; do
    pip install boto3 -t "$SCRIPT_DIR/cdk/lambda/$lambda_dir" -q --upgrade
done

# ------------------------------------------------------------------------------
# Copy the shared device catalog into the Lambdas that validate against it.
# CDK packages each Lambda with Code.fromAsset(<dir>), so a file outside the
# directory is not deployed — and the catalog has to stay a SINGLE source of
# truth, because the drift between per-copy device tables is exactly what it
# replaces. Source of truth is shared/; these are build outputs (gitignored).
# ------------------------------------------------------------------------------
# admin-api is in this list because it imports scenarios.py, which imports
# device_catalog — so it validates a scene's actions against the catalog too. Its
# copy was placed by hand once and never refreshed by this script, which meant it
# drifted: a capability added here was enforced by the runner and the control path
# but not by the console's own validation.
echo "==> Copying shared device catalog into IoT Lambda directories..."
for lambda_dir in iot-control iot-discovery iot-query scenario-runner admin-api; do
    target="$SCRIPT_DIR/cdk/lambda/$lambda_dir"
    [ -d "$target" ] || continue
    cp "$SCRIPT_DIR/shared/device-catalog.json" "$target/device-catalog.json"
    cp "$SCRIPT_DIR/shared/device_catalog.py"   "$target/device_catalog.py"
    echo "    -> $lambda_dir"
done

# ------------------------------------------------------------------------------
# The scenario model and its two companions, for the Lambdas that schedule and
# execute a scene. Same reason as the catalog: these decide whether a trigger has
# fired, which actions to apply, what time sunrise is, and what a schedule is
# called. A second copy of any of them would let the stored scene and the executed
# one disagree — unobservable, because nobody is watching at 07:30.
#
# Both Lambdas get all three, and that matters for the two that are new:
#   - solar.py, because the admin API computes a solar cron when a scene is saved
#     and the runner recomputes it nightly.
#   - scenario_schedules_shared.py, because those two writes must be identical. If
#     they differed, each pass would "correct" the other and the scene would fire
#     correctly on alternate days only.
#
# The task-management A2A agent gets its copy of shared/ from deploy.py.
# ------------------------------------------------------------------------------
echo "==> Copying the scenario model into the scenario Lambdas..."
for lambda_dir in scenario-runner admin-api; do
    target="$SCRIPT_DIR/cdk/lambda/$lambda_dir"
    [ -d "$target" ] || continue
    for module in scenarios.py solar.py scenario_schedules_shared.py user_settings.py; do
        cp "$SCRIPT_DIR/shared/$module" "$target/$module"
    done
    echo "    -> $lambda_dir"
done

# ------------------------------------------------------------------------------
# The Memory actor-id rule, for the admin API. It reads a user's short-term
# transcript back so the chatbot can show it on login, which means it has to name
# the actor the EXACT same way the agent named it when writing — an actor id is a
# namespace path component, so a second sanitizer that differs by one character
# returns an empty transcript rather than an error. Same reasoning as the copy into
# agent/ below; see shared/memory_actor.py.
# ------------------------------------------------------------------------------
echo "==> Copying the Memory actor rule into the admin API..."
cp "$SCRIPT_DIR/shared/memory_actor.py" "$SCRIPT_DIR/cdk/lambda/admin-api/memory_actor.py"
echo "    -> admin-api"

# ------------------------------------------------------------------------------
# The Memory actor-id rule, for the orchestrator. Its container is built from
# agent/ alone, while the A2A sub-agents get all of shared/ from deploy.py — and
# both read the same Memory namespaces. Two containers that sanitize the same user
# differently each get a working, private, half-empty memory: no error, just an
# agent that never remembers what the other one was told. See
# shared/memory_actor.py.
# ------------------------------------------------------------------------------
echo "==> Copying the Memory actor rule into the agent..."
cp "$SCRIPT_DIR/shared/memory_actor.py" "$SCRIPT_DIR/agent/memory_actor.py"
echo "    -> agent"

# ------------------------------------------------------------------------------
# What the orchestrator and the voice runtime recall from Memory, and how it is
# shown to a model. One module for both, because they used to disagree: the text
# agent recalled four namespaces and voice recalled none. See shared/memory_recall.py.
# ------------------------------------------------------------------------------
echo "==> Copying the memory recall rules into the agent..."
cp "$SCRIPT_DIR/shared/memory_recall.py" "$SCRIPT_DIR/agent/memory_recall.py"
echo "    -> agent"

# ------------------------------------------------------------------------------
# The device brief, for the orchestrator. It names the relevant devices in each
# delegated request so the specialist skips its opening `discover_devices` cycle
# — measured at ~1.2s of an LLM turn whose only output was that one call.
#
# Needs the catalog itself alongside it, since the brief is generated from the
# same `shared/device-catalog.json` the validating Lambda reads. That shared
# source is the point: a brief built from a second copy could name a capability
# the control Lambda would then reject, and the user would see a specialist
# confidently issue a command that fails.
# ------------------------------------------------------------------------------
echo "==> Copying the prompt-example library into the chatbot..."
# The chatbot renders this as its example drawer; scripts/sim/personas.py reads
# the SAME file to generate demo traffic. One list, because the two used to be
# maintained separately (TypeScript chips vs Python scripts) and that drift does
# not fail loudly — the symptom is finding out mid-demo that nothing exercises
# the security agent. shared/tests/test_prompt_examples.py asserts every deployed
# A2A skill is covered.
mkdir -p "$SCRIPT_DIR/chatbot/src/generated"
cp "$SCRIPT_DIR/shared/prompt-examples.json" \
   "$SCRIPT_DIR/chatbot/src/generated/prompt-examples.json"
echo "    -> chatbot/src/generated"

# ------------------------------------------------------------------------------
# The demo Skill templates, for the Skill ERP's generator. Same shape of problem as
# the example library above: the ERP publishes these ten skills and
# cdk/lambda/admin-api/tests/test_skill_scan.py asserts the verdict each one is
# supposed to scan to. One file, because a second copy would drift and the symptom
# is finding out on screen that the half of the demo meant to be red went green.
#
# Copied rather than imported across the tree: skill-erp's tsconfig sets
# rootDir=./src, so a relative import of ../../shared would not compile.
# ------------------------------------------------------------------------------
echo "==> Copying the demo Skill templates into the Skill ERP..."
mkdir -p "$SCRIPT_DIR/skill-erp/src/generated"
cp "$SCRIPT_DIR/shared/demo-skill-templates.json" \
   "$SCRIPT_DIR/skill-erp/src/generated/demo-skill-templates.json"
echo "    -> skill-erp/src/generated"

# ------------------------------------------------------------------------------
# The solution architecture diagram, for the admin console's Overview page.
#
# There used to be TWO copies of this PNG — screenshots/ and the console's own
# src/assets/ — and "replace architecture diagram" (7285293) updated only the first.
# The console then showed a diagram two months out of date, missing the orchestrator,
# the sub-agent gateway and Optimization, with nothing to indicate it was stale.
#
# screenshots/ is the canonical one because README.md embeds that path.
# ------------------------------------------------------------------------------
echo "==> Copying the architecture diagram into the admin console..."
mkdir -p "$SCRIPT_DIR/admin-console/src/assets"
cp "$SCRIPT_DIR/screenshots/architecture.drawio.png" \
   "$SCRIPT_DIR/admin-console/src/assets/architecture.drawio.png"
echo "    -> admin-console/src/assets"

echo "==> Copying the device brief + catalog into the agent..."
cp "$SCRIPT_DIR/shared/device_brief.py"    "$SCRIPT_DIR/agent/device_brief.py"
cp "$SCRIPT_DIR/shared/device_catalog.py"  "$SCRIPT_DIR/agent/device_catalog.py"
cp "$SCRIPT_DIR/shared/device-catalog.json" "$SCRIPT_DIR/agent/device-catalog.json"
echo "    -> agent"

# ------------------------------------------------------------------------------
# Copy the AWS Agent Registry helper into the Lambdas that talk to the Registry.
# Same reason as the catalog above: Code.fromAsset(<dir>) only packages the
# directory, and the GA record shapes must not be re-derived per caller — the
# preview-to-GA change renamed fields AND inverted the SKILL descriptor, so a
# second hand-written copy would be a second chance to get it wrong.
# ------------------------------------------------------------------------------
echo "==> Copying the Agent Registry helper into Registry Lambda directories..."
for lambda_dir in skill-erp-api admin-api pre-token; do
    target="$SCRIPT_DIR/cdk/lambda/$lambda_dir"
    [ -d "$target" ] || continue
    cp "$SCRIPT_DIR/shared/agent_registry.py" "$target/agent_registry.py"
    echo "    -> $lambda_dir"
done

# ------------------------------------------------------------------------------
# A2A grant intent -> Cognito groups, for the two Lambdas that both decide what a
# user may reach. The admin API materialises per-user grants as real memberships
# and sweeps revoked ones; the pre-token trigger injects the GLOBAL grants into
# `cognito:groups` at token issue, because materialising "everyone has this" as one
# membership per user is a constant written a million times (see the design doc's
# scaling section, and Cognito's non-adjustable 25 RPS UserUpdate quota).
#
# They MUST agree on the merge — per-user replaces global per sub-agent, and an
# empty skill list means "none" rather than "inherit". Two implementations of that
# rule would not fail loudly; they would leave one class of user with more access
# than the admin granted.
# ------------------------------------------------------------------------------
# `a2a_groups.py` is NOT copied here: its copies are hand-maintained so each can
# say which deployment unit it serves, and shared/tests/test_a2a_groups_parity.py
# holds them byte-identical below that header.
echo "==> Copying the A2A grant policy into the Lambdas that enforce it..."
for lambda_dir in admin-api pre-token; do
    target="$SCRIPT_DIR/cdk/lambda/$lambda_dir"
    [ -d "$target" ] || continue
    cp "$SCRIPT_DIR/shared/subagent_policy.py" "$target/subagent_policy.py"
    echo "    -> $lambda_dir"
done

# The authorizer-conformance rule, for the admin API's check route. Same file backs
# scripts/a2a-authorizer-contract.py, which prints the config an agent's author
# should deploy — so "what we check" and "what we tell people to do" cannot drift.
echo "==> Copying the A2A conformance rule into the admin API..."
cp "$SCRIPT_DIR/shared/a2a_conformance.py" \
   "$SCRIPT_DIR/cdk/lambda/admin-api/a2a_conformance.py"
echo "    -> admin-api"

# The published platform contract, served at ?action=a2a-manifest. It is GENERATED from
# a2a_conformance / a2a_groups / a2a_session rather than written out, so all three have
# to travel with it — a manifest that disagreed with the check would have a third party
# configure exactly what we published and still be refused.
echo "==> Copying the A2A platform manifest into the admin API..."
for f in a2a_manifest.py a2a_session.py; do
    cp "$SCRIPT_DIR/shared/$f" "$SCRIPT_DIR/cdk/lambda/admin-api/$f"
    echo "    -> admin-api/$f"
done

# The support ticket rules, for the admin API's hand-off route and ticket list: the
# same statuses, keys and `awaiting_agent -> with_agent` step the customer-service
# sub-agent writes with. shared/tests/test_support_model_parity.py holds them equal.
echo "==> Copying the support ticket model into the admin API..."
cp "$SCRIPT_DIR/shared/support_model.py" "$SCRIPT_DIR/cdk/lambda/admin-api/support_model.py"
echo "    -> admin-api/support_model.py"

# The user-files path rule: the admin API's "My files" routes and the user-files
# agent confine a user to the same `users/<brand>/<sub>/` with it. Two copies that
# disagree would let the browser see a file the agent cannot reach, or the reverse.
cp "$SCRIPT_DIR/shared/file_space.py" "$SCRIPT_DIR/cdk/lambda/admin-api/file_space.py"
echo "    -> admin-api/file_space.py"

# ------------------------------------------------------------------------------
# Fetch the Amazon DCV Web Client SDK into chatbot/public/dcvjs/.
# Required for the BrowserPanel live-view feature: the chatbot's DcvViewer
# component loads /dcvjs/dcv.js at runtime to render the AgentCore browser
# live-view stream. The SDK is not redistributed in this repo (EULA terms);
# we download a fresh copy on every deploy from the public AWS CloudFront.
# Skip if already present to keep re-deploys fast.
# ------------------------------------------------------------------------------
DCV_DIR="$SCRIPT_DIR/chatbot/public/dcvjs"
DCV_URL="https://d1uj6qtbmh3dt5.cloudfront.net/webclientsdk/nice-dcv-web-client-sdk-1.9.100-952.zip"
if [ -f "$DCV_DIR/dcv.js" ]; then
    echo "==> DCV Web SDK already present in chatbot/public/dcvjs/ — skipping download."
else
    echo "==> Downloading Amazon DCV Web Client SDK..."
    command -v curl   >/dev/null 2>&1 || { echo "curl is required for DCV SDK download."; exit 1; }
    command -v unzip  >/dev/null 2>&1 || { echo "unzip is required for DCV SDK download."; exit 1; }
    TMPDIR=$(mktemp -d)
    trap "rm -rf \"$TMPDIR\"" EXIT
    curl -sL -o "$TMPDIR/dcv-sdk.zip" "$DCV_URL"
    unzip -q "$TMPDIR/dcv-sdk.zip" -d "$TMPDIR"
    mkdir -p "$DCV_DIR"
    cp -r "$TMPDIR/nice-dcv-web-client-sdk/dcvjs-umd/"* "$DCV_DIR/"
    echo "    -> $DCV_DIR populated ($(du -sh "$DCV_DIR" | awk '{print $1}'))"
    echo "    NOTE: the SDK ships under Amazon DCV EULA — see chatbot/public/dcvjs/EULA.txt"
fi

echo "==> Step 1 complete."
