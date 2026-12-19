#!/bin/bash
set -e

# ==============================================================================
# Step 6/7: Deploy AgentCore resources
# ------------------------------------------------------------------------------
# What this step creates in AWS (via scripts/setup-agentcore.py):
#   - AgentCore Gateway (MCP server) with CUSTOM_JWT auth (Cognito); it accepts
#     the tools exchange audience only, so a user's idToken does not open it
#   - Gateway Lambda Targets for iot-control, iot-discovery, kb-query
#   - AgentCore Runtime — hosts the Strands agent (Python 3.13 CodeZip)
#   - AgentCore Memory — semantic / summary / user-preference strategies
#   - AgentCore Policy Engine + per-tool Cedar permit policies
#   - Initializes the enterprise KB (AOSS vector index, Bedrock KB data source)
#   - Patches the runtimes to CUSTOM_JWT (AgentCore Identity validates each
#     user's idToken at the edge) and reads it back. `Authorization` is NOT on
#     their header allowlist: the container never receives the idToken. It gets
#     the token-exchange env (OBO_*) and its role may exchange instead
#   - Binds each per-user tool's user_id to the caller in Cedar
#
# Prerequisites:
#   - CDK stack already deployed (cdk-outputs.json must exist)
#   - agentcore CLI 1.7.0 or newer (`npm install -g @aws/agentcore@latest`)
#   - Bedrock model access to Kimi K2.5 granted in the AWS account
#
# What this step DOES NOT do:
#   - Does not seed DynamoDB skills (that's step 7).
# ==============================================================================

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

command -v python3   >/dev/null 2>&1 || { echo "Python 3 is required."; exit 1; }
command -v agentcore >/dev/null 2>&1 || { echo "agentcore CLI is required. Install: npm install -g @aws/agentcore@latest"; exit 1; }

if [ -f "$SCRIPT_DIR/venv/bin/activate" ]; then
    # shellcheck disable=SC1091
    source "$SCRIPT_DIR/venv/bin/activate"
fi

if [ ! -f "$SCRIPT_DIR/cdk-outputs.json" ]; then
    echo "Error: cdk-outputs.json not found. Run scripts/04-cdk-deploy.sh first."
    exit 1
fi

echo "==> Deploying AgentCore (Gateway, Targets, Runtime, Memory, KB init)..."
cd "$SCRIPT_DIR"
python3 "$SCRIPT_DIR/scripts/setup-agentcore.py"

# The CLI creates runtimes on platform V1 (CloudFormation cannot set the field),
# so they are moved to V2 last, after every V1-speed config update above has
# landed. Each V2 update takes several minutes while the snapshot is prepared.
# The voice runtime runs the TEXT runtime's CodeZip (entrypoint voice_agent.py),
# and the A/B bundles runtime mirrors the primary. A full provision creates both
# from their own projects first; these two make them match the primary.
echo "==> Pointing the voice and bundles runtimes at the text runtime's CodeZip..."
python3 "$SCRIPT_DIR/scripts/restore-text-runtime-config.py" --voice
python3 "$SCRIPT_DIR/scripts/restore-text-runtime-config.py" --bundles

echo "==> Moving runtimes to AgentCore Runtime platform V2..."
python3 "$SCRIPT_DIR/scripts/set-platform-version.py" --apply

echo "==> Step 6 complete."
