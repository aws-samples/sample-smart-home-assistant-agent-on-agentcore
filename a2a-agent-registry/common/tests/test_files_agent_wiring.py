"""How deploy.py wires the user-files agent, and only that agent.

It is the one runtime in a VPC and the one granted the S3 Files mount. Pinned here:
the network and mount it is given, a grant that mounts only the one access point
and never writes the bucket directly, and that no other agent gets either.
"""
import importlib.util
import json
import os

import pytest

from common import agents

REGISTRY_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

OUTPUTS = {
    "UserFilesSubnetIds": "subnet-a,subnet-b",
    "UserFilesRuntimeSecurityGroupId": "sg-run",
    "UserFilesAccessPointArn": "arn:aws:s3files:us-west-2:123456789012:file-system/fs-0123456789abcdef0/access-point/fsap-0123456789abcdef0",
    "UserFilesFileSystemArn": "arn:aws:s3files:us-west-2:123456789012:file-system/fs-0123456789abcdef0",
    "UserFilesBucketName": "smarthome-user-files-123456789012-us-west-2",
}


def _deploy():
    spec = importlib.util.spec_from_file_location(
        "a2a_deploy_files_under_test", os.path.join(REGISTRY_DIR, "deploy.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_files_agent_is_on_the_roster_and_distinct():
    assert agents.FILES_AGENT == "user-files"
    assert agents.AGENT_LONG_NAMES["user-files"] == "user-files-agent"
    assert agents.FILES_AGENT not in (agents.SUPPORT_AGENT, agents.SCENARIO_AGENT)


def test_it_runs_in_the_stack_vpc_with_the_access_point_mounted():
    cfg = _deploy().user_files_runtime_config(OUTPUTS)
    assert cfg["networkConfiguration"] == {
        "networkMode": "VPC",
        "networkModeConfig": {"subnets": ["subnet-a", "subnet-b"], "securityGroups": ["sg-run"]},
    }
    assert cfg["filesystemConfigurations"] == [{"s3FilesAccessPoint": {
        "accessPointArn": OUTPUTS["UserFilesAccessPointArn"], "mountPath": "/mnt/userfiles"}}]


def test_missing_stack_outputs_stop_the_deploy_rather_than_deploy_public():
    with pytest.raises(RuntimeError):
        _deploy().user_files_runtime_config({})


def test_the_grant_mounts_one_access_point_and_never_writes_the_bucket():
    doc = _deploy().user_files_access_policy(OUTPUTS)
    mount, validate, reads = doc["Statement"]
    assert mount["Resource"] == OUTPUTS["UserFilesFileSystemArn"]
    assert mount["Condition"] == {"ArnEquals": {"s3files:AccessPointArn": OUTPUTS["UserFilesAccessPointArn"]}}
    assert validate["Action"] == ["s3files:Get*", "s3files:List*"]  # metadata only
    assert OUTPUTS["UserFilesAccessPointArn"] in validate["Resource"]
    assert reads["Resource"] == f"arn:aws:s3:::{OUTPUTS['UserFilesBucketName']}/users/*"
    flat = json.dumps(doc)
    assert "s3:PutObject" not in flat and "s3:DeleteObject" not in flat


def test_only_the_files_agent_is_given_the_vpc_and_the_mount():
    src = open(os.path.join(REGISTRY_DIR, "deploy.py"), encoding="utf-8").read()
    assert "if agent == FILES_AGENT:" in src
    assert src.count("user_files_runtime_config(") == 2  # the definition and the one call


def test_no_shared_module_is_named_like_an_agent_package():
    """deploy.py packages each agent as a Python package named after its directory
    (`user-files` -> `user_files`), with shared/ copied beside it. A shared module of
    the same name is then shadowed by the agent's own package: `import user_files`
    found the package, and every tool build failed with "module 'user_files' has no
    attribute 'owner'" (2026-10-03, the first live call)."""
    deploy = _deploy()
    packages = {deploy._module_name(a) for a in agents.AGENT_NAMES}
    shared = os.path.join(os.path.dirname(REGISTRY_DIR), "shared")
    modules = {f[:-3] for f in os.listdir(shared) if f.endswith(".py")}
    assert not packages & modules, sorted(packages & modules)
