"""The generated copies under cdk/lambda/*/ must match shared/.

These copies are gitignored and written by scripts/01-install-deps.sh. CDK packages
the COPY, not the original, so a stale one ships silently: the Lambda runs code the
repo no longer contains, and the symptom appears somewhere else entirely. That has
already happened once — an `UpdateRegistryRecord` fix sat in shared/agent_registry.py
while the admin API kept shipping the old payload shape.

Absent copies SKIP rather than fail: a fresh checkout has none until the install
script runs, and this test's job is to catch drift, not to police setup order.
A present-but-different copy is always a failure.
"""
import os

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# (shared module, the Lambda dirs 01-install-deps.sh copies it into)
GENERATED = [
    ("agent_registry.py", ["admin-api", "skill-erp-api", "pre-token"]),
    ("subagent_policy.py", ["admin-api", "pre-token"]),
    ("memory_actor.py", ["admin-api"]),
    ("a2a_conformance.py", ["admin-api"]),
    # The published contract, and the session module it reads the metadata key from.
    # A stale manifest is the worst kind of drift here: we would keep publishing a rule
    # we no longer enforce, and a third party would configure exactly what we told them
    # to and still be refused.
    ("a2a_manifest.py", ["admin-api"]),
    ("a2a_session.py", ["admin-api"]),
    # Settings are keyed by sub; a stale copy still resolving sub -> email would
    # read a same-email user of another brand's coordinates.
    ("user_settings.py", ["admin-api", "scenario-runner"]),
    # The catalog and its brand filter. A stale copy in a device Lambda would serve
    # a brand devices it does not sell (or refuse ones it does), and nothing errors.
    ("device_catalog.py", ["iot-control", "iot-discovery", "iot-query",
                           "scenario-runner", "admin-api"]),
    ("device-catalog.json", ["iot-control", "iot-discovery", "iot-query",
                             "scenario-runner", "admin-api"]),
    ("scenarios.py", ["scenario-runner", "admin-api"]),
    # The user-files path rule. A stale copy would list or presign a key the
    # user-files agent's own rule no longer recognizes as the caller's.
    ("file_space.py", ["admin-api"]),
]

# The same, for the orchestrator, whose container is built from agent/ alone.
AGENT_GENERATED = ["device_brief.py", "device_catalog.py", "device-catalog.json", "memory_recall.py"]

CASES = [(module, d) for module, dirs in GENERATED for d in dirs]


@pytest.mark.parametrize("module,lambda_dir", CASES,
                         ids=[f"{d}/{m}" for m, d in CASES])
def test_copy_matches_shared(module, lambda_dir):
    copy_path = os.path.join(REPO, "cdk", "lambda", lambda_dir, module)
    if not os.path.exists(os.path.dirname(copy_path)):
        pytest.skip(f"cdk/lambda/{lambda_dir} does not exist in this checkout")
    if not os.path.exists(copy_path):
        pytest.skip(f"{lambda_dir}/{module} not generated yet — "
                    "run scripts/01-install-deps.sh")

    with open(os.path.join(REPO, "shared", module), encoding="utf-8") as fh:
        canonical = fh.read()
    with open(copy_path, encoding="utf-8") as fh:
        copy = fh.read()
    assert copy == canonical, (
        f"cdk/lambda/{lambda_dir}/{module} is stale. CDK packages this copy, so a "
        f"deploy would ship code that differs from shared/{module}. "
        "Run scripts/01-install-deps.sh.")


@pytest.mark.parametrize("module", AGENT_GENERATED, ids=[f"agent/{m}" for m in AGENT_GENERATED])
def test_agent_copy_matches_shared(module):
    copy_path = os.path.join(REPO, "agent", module)
    if not os.path.exists(copy_path):
        pytest.skip(f"agent/{module} not generated yet — run scripts/01-install-deps.sh")
    with open(os.path.join(REPO, "shared", module), encoding="utf-8") as fh:
        canonical = fh.read()
    with open(copy_path, encoding="utf-8") as fh:
        copy = fh.read()
    assert copy == canonical, (
        f"agent/{module} is stale. The orchestrator's CodeZip is built from agent/, "
        f"so a deploy would ship code that differs from shared/{module}. "
        "Run scripts/01-install-deps.sh.")
