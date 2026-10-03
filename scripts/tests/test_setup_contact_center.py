"""The planning half of scripts/setup-contact-center.py: no AWS, no files outside tmp."""
import importlib.util
import json
import os
import re
import stat

import pytest

_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     "setup-contact-center.py")
_spec = importlib.util.spec_from_file_location("setup_contact_center", _PATH)
scc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(scc)

ACCT, REGION = "111122223333", "us-west-2"
INST_ID = "aaaaaaaa-1111-2222-3333-444444444444"
INST_ARN = f"arn:aws:connect:{REGION}:{ACCT}:instance/{INST_ID}"
QA, QB = f"{INST_ARN}/queue/qa-1", f"{INST_ARN}/queue/qb-1"
RPA, RPB = f"{INST_ARN}/routing-profile/rpa-1", f"{INST_ARN}/routing-profile/rpb-1"


def _cc(**over):
    out = {
        "ConnectInstanceId": INST_ID, "ConnectInstanceArn": INST_ARN,
        "ConnectInstanceAlias": f"smarthome-{ACCT}-{REGION}", "ConnectRegion": REGION,
        "ChatFlowId": "flow-1", "ChatFlowArn": f"{INST_ARN}/contact-flow/flow-1",
        "BrandSupport": json.dumps({"aws-a": {"queueArn": QA, "routingProfileArn": RPA},
                                    "aws-b": {"queueArn": QB, "routingProfileArn": RPB}}),
    }
    out.update(over)
    return out


# --- outputs ------------------------------------------------------------------

def test_outputs_are_picked_by_stack_name_not_position():
    """cdk-outputs.json holds one key per stack, in deploy order."""
    main, cc = scc.stack_outputs({"SmartHomeContactCenterStack": {"x": 1},
                                  "SmartHomeAssistantStack": {"SkillsTableName": "t"}})
    assert main == {"SkillsTableName": "t"} and cc == {"x": 1}


def test_a_missing_contact_center_stack_says_how_to_deploy_it():
    with pytest.raises(ValueError, match="04-cdk-deploy.sh"):
        scc.stack_outputs({"SmartHomeAssistantStack": {}})


def test_config_parses_the_stack_outputs():
    cfg = scc.contact_center_config(_cc())
    assert cfg == {"instanceId": INST_ID, "instanceArn": INST_ARN, "chatFlowId": "flow-1",
                   "region": REGION,
                   "brands": {"aws-a": {"queueArn": QA, "routingProfileArn": RPA},
                              "aws-b": {"queueArn": QB, "routingProfileArn": RPB}}}


@pytest.mark.parametrize("over, match", [
    ({"ChatFlowId": ""}, "ChatFlowId"),
    ({"ConnectInstanceId": "other"}, "does not match"),
    ({"ConnectRegion": "eu-west-1"}, "ConnectRegion"),
    ({"BrandSupport": json.dumps({"aws-a": {"queueArn": "arn:aws:connect:us-west-2:1:instance/x/queue/q",
                                            "routingProfileArn": RPA}})}, "not in instance"),
])
def test_inconsistent_outputs_are_refused(over, match):
    with pytest.raises(ValueError, match=match):
        scc.contact_center_config(_cc(**over))


def test_arn_helpers():
    assert scc.region_from_arn(INST_ARN) == REGION
    assert scc.id_from_arn(RPA) == "rpa-1"
    with pytest.raises(ValueError):
        scc.region_from_arn("not-an-arn")
    with pytest.raises(ValueError):
        scc.id_from_arn("no-slash")


# --- config row ---------------------------------------------------------------

def test_the_config_row_is_exactly_the_five_fields():
    cfg = scc.contact_center_config(_cc())
    row = scc.connect_config_row(cfg, scc.ccp_url("https://smarthome-x.my.connect.aws"))
    assert row == {"instanceId": INST_ID, "instanceArn": INST_ARN, "chatFlowId": "flow-1",
                   "region": REGION, "ccpUrl": "https://smarthome-x.my.connect.aws/ccp-v2/"}
    assert scc.CONFIG_KEY == {"userId": "__support__", "skillName": "__connect__"}


def test_ccp_url_tolerates_a_trailing_slash_and_refuses_non_https():
    assert scc.ccp_url("https://a.my.connect.aws/") == "https://a.my.connect.aws/ccp-v2/"
    with pytest.raises(ValueError):
        scc.ccp_url("http://a.my.connect.aws")


def test_the_config_update_sets_only_the_planned_fields():
    upd = scc.set_fields_update({"instanceId": "i", "ccpUrl": "u"})
    assert upd["UpdateExpression"] == "SET #f0 = :v0, #f1 = :v1"
    assert upd["ExpressionAttributeNames"] == {"#f0": "instanceId", "#f1": "ccpUrl"}
    assert upd["ExpressionAttributeValues"] == {":v0": "i", ":v1": "u"}


def test_field_changes():
    planned = {"a": 1, "b": 2}
    assert scc.field_changes(planned, None) == {"a": (None, 1), "b": (None, 2)}
    assert scc.field_changes(planned, {"a": 1, "b": 3, "other": 9}) == {"b": (3, 2)}
    assert scc.field_changes(planned, {"a": 1, "b": 2}) == {}


# --- brand rows ---------------------------------------------------------------

def test_brand_plan_sets_skips_and_warns():
    support = {"aws-a": {"queueArn": QA}, "aws-b": {"queueArn": QB}, "aws-c": {"queueArn": "qc"}}
    rows = {"aws-a": {"displayName": "AWS-A", "supportQueueArn": QA},
            "aws-b": {"displayName": "AWS-B", "supportQueueArn": "old"},
            "aws-z": {"displayName": "AWS-Z"}}
    plan = {p["brand"]: p for p in scc.brand_queue_plan(support, rows)}
    assert plan["aws-a"]["action"] == "unchanged"
    assert plan["aws-b"] == {"brand": "aws-b", "action": "set", "from": "old", "to": QB}
    assert plan["aws-c"]["action"] == "no-registry-row"
    assert plan["aws-z"]["action"] == "no-queue"


def test_the_brand_update_touches_one_field_and_never_creates_a_row():
    upd = scc.brand_queue_update(QB)
    assert upd["UpdateExpression"] == "SET #q = :q"
    assert upd["ExpressionAttributeNames"] == {"#q": "supportQueueArn"}
    assert upd["ExpressionAttributeValues"] == {":q": QB}
    assert upd["ConditionExpression"] == "attribute_exists(userId)"


# --- test agents --------------------------------------------------------------

def test_agent_names_and_credential_keys():
    assert scc.agent_username("aws-b") == "agent-aws-b"
    assert scc.credential_key("agent-aws-b") == "connect:agent-aws-b"


def test_agent_plan():
    good = {"Id": "u1", "RoutingProfileId": "rpa-1", "SecurityProfileIds": ["sp-agent"]}
    assert scc.plan_test_agent(None, False, "rpa-1", "sp-agent") == ["create"]
    assert scc.plan_test_agent(None, True, "rpa-1", "sp-agent") == ["create"]
    assert scc.plan_test_agent(good, False, "rpa-1", "sp-agent") == ["recreate"]
    assert scc.plan_test_agent(good, True, "rpa-1", "sp-agent") == []
    assert scc.plan_test_agent({**good, "RoutingProfileId": "rpb-1"}, True,
                               "rpa-1", "sp-agent") == ["set-routing-profile"]
    assert scc.plan_test_agent({**good, "SecurityProfileIds": ["sp-agent", "sp-admin"]}, True,
                               "rpa-1", "sp-agent") == ["set-security-profiles"]


def test_generated_passwords_meet_the_connect_constraint():
    pws = {scc.generate_password() for _ in range(200)}
    assert len(pws) == 200
    assert all(re.fullmatch(scc.PASSWORD_PATTERN, pw) for pw in pws)


def test_credentials_merge_atomically_and_privately(tmp_path):
    path = tmp_path / "e2e" / "users.json"
    scc.write_credentials(path, {"connect:agent-aws-a": "p1"})
    # Another E2E script adds a key in between; it must survive the next write.
    data = json.loads(path.read_text())
    data["e2e-p1-a@example.com"] = "other"
    path.write_text(json.dumps(data))
    scc.write_credentials(path, {"connect:agent-aws-b": "p2"})
    assert json.loads(path.read_text()) == {"connect:agent-aws-a": "p1",
                                            "connect:agent-aws-b": "p2",
                                            "e2e-p1-a@example.com": "other"}
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert [p.name for p in path.parent.iterdir()] == ["users.json"]  # no temp left behind
    assert scc.read_credentials(tmp_path / "absent.json") == {}


def test_the_credentials_file_is_git_ignored_and_survives_a_reboot():
    """In the project, never committed, and not under /tmp (a reboot wipes it)."""
    import subprocess

    assert scc.CREDENTIALS_PATH == scc.ROOT / ".e2e" / "users.json"
    assert not str(scc.CREDENTIALS_PATH).startswith("/tmp")
    ignored = subprocess.run(["git", "check-ignore", "-q", str(scc.CREDENTIALS_PATH)],
                             cwd=scc.ROOT, capture_output=True)
    assert ignored.returncode == 0, ".e2e/users.json must be git-ignored"
