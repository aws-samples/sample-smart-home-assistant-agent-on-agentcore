"""The CLI project helpers: which format a project is in, and what may be created
over a deployed stack. A CLI 1.x project with 1.x names pointed at a stack that
CLI 0.x made would replace the runtime, so the classification is the safety."""
import json
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.dirname(HERE)
sys.path.insert(0, SCRIPTS)

import agentcore_project as ap  # noqa: E402
import runtime_inbound  # noqa: E402


def _project(tmp_path, cfg):
    d = tmp_path / "p" / "agentcore"
    d.mkdir(parents=True)
    (d / "agentcore.json").write_text(json.dumps(cfg))
    return tmp_path / "p"


def _runtime(logical, physical):
    return {"ResourceType": "AWS::BedrockAgentCore::Runtime",
            "LogicalResourceId": logical, "PhysicalResourceId": physical}


def test_version_is_read_from_whatever_the_cli_prints():
    assert ap.parse_version("1.7.0\n") == (1, 7, 0)
    assert ap.parse_version("agentcore 0.26.0") == (0, 26, 0)
    assert ap.parse_version("1.0.0-5f0a23") == (1, 0, 0)
    assert ap.parse_version("not a version") is None


def test_project_format(tmp_path):
    assert ap.project_format(_project(tmp_path / "a", {"version": 1})) == ap.V0
    assert ap.project_format(_project(tmp_path / "b", {"version": 2})) == ap.V1
    assert ap.project_format(tmp_path / "missing") is None


def test_a_stack_cli_0x_made_is_recognized_by_its_logical_ids():
    resources = [_runtime("ApplicationAgentSha2aqaRuntime676AA2A0", "sha2aqa_sha2aqa-uKaynfEcbu")]
    assert ap.classify_stack(resources, "sha2aqa") == ap.STACK_V0


def test_a_migrated_stack_keeps_the_0x_names():
    resources = [_runtime("ApplicationRuntimeSha2aqaRuntimeABB8F298", "sha2aqa_sha2aqa-uKaynfEcbu")]
    assert ap.classify_stack(resources, "sha2aqa") == ap.STACK_V1_LEGACY_NAMES


def test_a_stack_cli_1x_made_has_the_target_in_the_name():
    resources = [_runtime("ApplicationRuntimeSha2aqaRuntimeABB8F298", "sha2aqa_default_sha2aqa-abcdefghij")]
    assert ap.classify_stack(resources, "sha2aqa") == ap.STACK_V1


def test_a_stack_without_a_runtime_counts_as_absent():
    assert ap.classify_stack([{"ResourceType": "AWS::CDK::Metadata"}], "x") == ap.STACK_ABSENT


def test_keeping_legacy_names_writes_what_migrate_writes(tmp_path):
    project = _project(tmp_path, {"name": "sha2aqa", "version": 2, "managedBy": "CDK",
                                  "runtimes": [{"name": "sha2aqa"}]})
    ap.keep_legacy_names(project, "sha2aqa")
    cfg = json.loads((project / "agentcore" / "agentcore.json").read_text())
    assert cfg["migratedFrom"] == "v1"
    assert cfg["tags"] == {"agentcore:created-by": "agentcore-cli",
                           "agentcore:project-name": "sha2aqa"}
    assert list(cfg)[:4] == ["name", "version", "migratedFrom", "tags"]
    ap.keep_legacy_names(project, "sha2aqa")  # idempotent
    assert json.loads((project / "agentcore" / "agentcore.json").read_text()) == cfg


def test_a_0x_project_is_refused_before_anything_is_created(tmp_path, monkeypatch):
    project = _project(tmp_path, {"version": 1})
    monkeypatch.setattr(ap, "require_cli", lambda: (1, 7, 0))
    monkeypatch.setattr(ap, "create_runtime_project",
                        lambda *a, **k: pytest.fail("must not create"))
    with pytest.raises(SystemExit) as exc:
        ap.ensure_runtime_project(project.parent, "p", protocol="A2A", region="us-west-2")
    assert "migrate-agentcore-projects.py" in str(exc.value)


def _created(tmp_path):
    return lambda parent, project, protocol: _project(tmp_path, {"name": project, "version": 2})


def _names_kept(project_dir):
    return json.loads((project_dir / "agentcore" / "agentcore.json").read_text()).get("migratedFrom")


def test_a_missing_project_over_a_0x_stack_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(ap, "require_cli", lambda: (1, 7, 0))
    monkeypatch.setattr(ap, "stack_generation", lambda region, project: ap.STACK_V0)
    monkeypatch.setattr(ap, "create_runtime_project",
                        lambda *a, **k: pytest.fail("must not create"))
    with pytest.raises(SystemExit):
        ap.ensure_runtime_project(tmp_path, "p", protocol="A2A", region="us-west-2")


@pytest.mark.parametrize("generation", [ap.STACK_V1_LEGACY_NAMES, ap.STACK_ABSENT])
def test_a_new_project_gets_the_0x_names_the_repo_is_written_against(tmp_path, monkeypatch, generation):
    monkeypatch.setattr(ap, "require_cli", lambda: (1, 7, 0))
    monkeypatch.setattr(ap, "stack_generation", lambda region, project: generation)
    monkeypatch.setattr(ap, "create_runtime_project", _created(tmp_path))
    out = ap.ensure_runtime_project(tmp_path, "p", protocol="A2A", region="us-west-2")
    assert _names_kept(out) == "v1"


def test_a_new_project_over_a_stack_with_1x_names_keeps_those(tmp_path, monkeypatch):
    """Renaming would replace the runtime, in either direction."""
    monkeypatch.setattr(ap, "require_cli", lambda: (1, 7, 0))
    monkeypatch.setattr(ap, "stack_generation", lambda region, project: ap.STACK_V1)
    monkeypatch.setattr(ap, "create_runtime_project", _created(tmp_path))
    out = ap.ensure_runtime_project(tmp_path, "p", protocol="A2A", region="us-west-2")
    assert _names_kept(out) is None


def test_an_existing_1x_project_is_used_as_it_is(tmp_path, monkeypatch):
    project = _project(tmp_path, {"version": 2, "migratedFrom": "v1"})
    monkeypatch.setattr(ap, "require_cli", lambda: (1, 7, 0))
    monkeypatch.setattr(ap, "stack_generation", lambda *a: pytest.fail("no lookup needed"))
    assert ap.ensure_runtime_project(project.parent, "p", protocol="A2A",
                                     region="us-west-2") == project


# --- what a CLI 1.x deploy leaves in the runtime (runtime_inbound) ---------------

P = "arn:aws:bedrock-agentcore:us-west-2:111122223333:runtime/"


def _trust(patterns=None):
    stmt = {"Effect": "Allow", "Action": "sts:AssumeRole",
            "Principal": {"Service": "bedrock-agentcore.amazonaws.com"}}
    if patterns is not None:
        stmt["Condition"] = {"StringEquals": {"aws:SourceAccount": "111122223333"},
                             "ArnLike": {"aws:SourceArn": patterns}}
    return {"Version": "2012-10-17", "Statement": [stmt]}


def test_the_gateway_url_gets_its_mcp_path_once():
    assert runtime_inbound.mcp_endpoint("https://g.example") == "https://g.example/mcp"
    assert runtime_inbound.mcp_endpoint("https://g.example/") == "https://g.example/mcp"
    assert runtime_inbound.mcp_endpoint("https://g.example/mcp") == "https://g.example/mcp"
    assert runtime_inbound.mcp_endpoint("") == ""


def test_the_env_keeps_what_is_read_and_drops_the_arn_variables_the_cli_adds():
    env = runtime_inbound.canonical_cli_env({
        "AGENTCORE_GATEWAY_SMARTHOMEGATEWAY_URL": "https://g.example",
        "AGENTCORE_GATEWAY_SMARTHOMEGATEWAY_ARN": "arn:gw",
        "AGENTCORE_GATEWAY_SMARTHOMEGATEWAY_AUTH_TYPE": "CUSTOM_JWT",
        "AGENTCORE_GATEWAY_ARN": "arn:gw",
        "MEMORY_SMARTHOMEMEMORY_ARN": "arn:mem",
        "MEMORY_SMARTHOMEMEMORY_ID": "mem-1",
        "MEMORY_STRATEGY_EPISODIC_ID": "ep-1",
        "WEBSEARCH_GATEWAY_URL": "https://w.example/mcp",
    })
    assert env == {
        "AGENTCORE_GATEWAY_SMARTHOMEGATEWAY_URL": "https://g.example/mcp",
        "AGENTCORE_GATEWAY_SMARTHOMEGATEWAY_AUTH_TYPE": "CUSTOM_JWT",
        "AGENTCORE_GATEWAY_ARN": "arn:gw",
        "MEMORY_SMARTHOMEMEMORY_ID": "mem-1",
        "MEMORY_STRATEGY_EPISODIC_ID": "ep-1",
        "WEBSEARCH_GATEWAY_URL": "https://w.example/mcp",
    }


def test_a_trust_narrowed_to_one_runtime_is_widened_to_the_runtime_sharing_the_role():
    wanted = [P + "smarthome_smarthome*", P + "smarthome_bundles*"]
    out = runtime_inbound.trust_admitting(_trust(P + "smarthome_smarthome*"), wanted)
    assert out["Statement"][0]["Condition"]["ArnLike"]["aws:SourceArn"] == wanted
    assert out["Statement"][0]["Condition"]["StringEquals"] == {"aws:SourceAccount": "111122223333"}
    assert runtime_inbound.trust_admitting(out, wanted) is None  # and only once


def test_a_trust_with_no_condition_is_left_alone():
    assert runtime_inbound.trust_admitting(_trust(), [P + "smarthome_bundles*"]) is None


def test_a_pattern_that_already_covers_the_runtime_is_not_repeated():
    assert runtime_inbound.trust_admitting(_trust(P + "smarthome*"),
                                           [P + "smarthome_bundles*"]) is None


# --- runtime_inbound.ensure_policy_engine -------------------------------------

class _Shape:
    members = {"gatewayIdentifier": 1, "name": 1, "roleArn": 1, "authorizerType": 1,
               "authorizerConfiguration": 1, "description": 1,
               "policyEngineConfiguration": 1, "protocolType": 1}


class _FakeGatewayClient:
    """Just enough of bedrock-agentcore-control for ensure_policy_engine."""

    def __init__(self, gateway, engines, sticks=True):
        self.gateway, self.engines, self.sticks = gateway, engines, sticks
        self.updates = []
        outer = self

        class _Model:
            def operation_model(self, name):
                assert name == "UpdateGateway"
                return type("Op", (), {"input_shape": _Shape})

        self.meta = type("Meta", (), {"service_model": _Model()})

        class _Pager:
            def paginate(self):
                return [{"policyEngines": outer.engines}]

        self._pager = _Pager()

    def get_gateway(self, gatewayIdentifier):
        return dict(self.gateway, ResponseMetadata={})

    def get_paginator(self, name):
        assert name == "list_policy_engines"
        return self._pager

    def update_gateway(self, **kwargs):
        self.updates.append(kwargs)
        if self.sticks:
            self.gateway = dict(self.gateway,
                                policyEngineConfiguration=kwargs["policyEngineConfiguration"])


_GATEWAY = {"gatewayId": "gw-1", "name": "smarthome-SmartHomeGateway", "status": "READY",
            "roleArn": "arn:aws:iam::1:role/r", "authorizerType": "CUSTOM_JWT",
            "authorizerConfiguration": {"customJWTAuthorizer": {"allowedAudience": ["t"]}},
            "description": "Gateway for SmartHomeGateway", "gatewayUrl": "https://x"}
_ENGINE = {"name": "SmartHomeUserPermissions", "policyEngineId": "SmartHomeUserPermissions-abc",
           "policyEngineArn": "arn:aws:bedrock-agentcore:r:1:policy-engine/SmartHomeUserPermissions-abc"}


def test_policy_engine_reattached_with_every_field_passed_back():
    ac = _FakeGatewayClient(_GATEWAY, [{"name": "Other", "policyEngineArn": "x"}, _ENGINE])
    line = runtime_inbound.ensure_policy_engine(ac, "gw-1")
    assert "WAS DETACHED" in line
    (sent,) = ac.updates
    assert sent["policyEngineConfiguration"] == {"arn": _ENGINE["policyEngineArn"],
                                                 "mode": "ENFORCE"}
    # A full PUT: what GetGateway returned goes back, read-only fields do not.
    assert sent["description"] == "Gateway for SmartHomeGateway"
    assert sent["authorizerConfiguration"] == _GATEWAY["authorizerConfiguration"]
    assert "gatewayUrl" not in sent and "status" not in sent


def test_policy_engine_left_alone_when_one_is_attached():
    attached = dict(_GATEWAY, policyEngineConfiguration={"arn": "arn:x/Mine-1", "mode": "LOG_ONLY"})
    ac = _FakeGatewayClient(attached, [_ENGINE])
    assert runtime_inbound.ensure_policy_engine(ac, "gw-1") == "attached (Mine-1, LOG_ONLY)"
    assert ac.updates == []


def test_policy_engine_nothing_to_attach_on_a_fresh_install():
    ac = _FakeGatewayClient(_GATEWAY, [])
    assert "no engine named SmartHomeUserPermissions" in runtime_inbound.ensure_policy_engine(ac, "gw-1")
    assert ac.updates == []


def test_policy_engine_that_does_not_stick_is_an_error():
    ac = _FakeGatewayClient(_GATEWAY, [_ENGINE], sticks=False)
    with pytest.raises(RuntimeError, match="did not attach"):
        runtime_inbound.ensure_policy_engine(ac, "gw-1")


# --- a Dockerfile in the code root turns a CLI 1.x runtime into a Container build ---

def _codezip_project(tmp_path, runtime_entry, dockerfile=False):
    (tmp_path / "agentcore").mkdir()
    code = tmp_path / "app" / "smarthome"
    code.mkdir(parents=True)
    (code / "agent.py").write_text("")
    if dockerfile:
        (code / "Dockerfile").write_text("FROM python:3.12-slim\n")
    (tmp_path / "agentcore" / "agentcore.json").write_text(json.dumps(
        {"name": "smarthome", "version": 2, "runtimes": [runtime_entry]}))
    return tmp_path


_CODEZIP_ENTRY = {"name": "smarthome", "build": "CodeZip", "entrypoint": "agent.py",
                  "codeLocation": "app/smarthome/", "runtimeVersion": "PYTHON_3_14"}
# What `agentcore deploy` 1.7.0 left in agentcore.json after finding the Dockerfile.
_AFTER_CLI = {"name": "smarthome", "build": "Container", "entrypoint": "agent.py",
              "codeLocation": "app/smarthome/", "dockerfile": "Dockerfile"}


def test_a_clean_codezip_project_has_no_problem(tmp_path):
    project = _codezip_project(tmp_path, dict(_CODEZIP_ENTRY))
    assert ap.codezip_problems(project, "smarthome") == []
    assert ap.keep_codezip(project, "smarthome") == []


def test_a_dockerfile_in_the_code_root_is_a_problem_before_the_cli_sees_it(tmp_path):
    project = _codezip_project(tmp_path, dict(_CODEZIP_ENTRY), dockerfile=True)
    assert ap.codezip_problems(project, "smarthome") == ["app/smarthome/Dockerfile exists"]


def test_keep_codezip_undoes_what_the_cli_wrote(tmp_path):
    project = _codezip_project(tmp_path, dict(_AFTER_CLI), dockerfile=True)
    assert len(ap.keep_codezip(project, "smarthome")) == 4
    assert not (project / "app" / "smarthome" / "Dockerfile").exists()
    entry = json.loads((project / "agentcore" / "agentcore.json").read_text())["runtimes"][0]
    assert entry == _CODEZIP_ENTRY
    assert ap.codezip_problems(project, "smarthome") == []


def test_the_dockerfile_is_never_copied():
    assert "Dockerfile" in ap.NOT_SHIPPED
