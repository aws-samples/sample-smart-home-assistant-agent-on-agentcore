"""setup-brands writes each brand's device subset and publishes what the Lambdas serve.

Two rules. The registry write is an UPDATE that seeds `deviceIds` only when the row
has none: the row also carries what the admin console owns (an edited device list,
quota, tokenBudgetMonthly), and the put it replaces reset all of it on every run.
And the published `deviceIds` is the list the device Lambdas will serve for the row
as it now stands, so the simulator renders exactly what the agent can command.
"""
import importlib.util
import os
import sys

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
spec = importlib.util.spec_from_file_location("setup_brands_devices",
                                              os.path.join(REPO, "scripts", "setup-brands.py"))
sb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sb)
sys.path.insert(0, os.path.join(REPO, "shared"))
import device_catalog as dc  # noqa: E402

OUT = {"UserPoolClientId": "client-a", "BrandAppClientIdAwsB": "client-b"}
CONTRACT_AWS_B = ["living-strip-1", "bedroom-light-1", "living-fan-1", "living-plug-1",
                  "living-sensor-1", "living-led-1", "bedroom-humidifier-1",
                  "living-purifier-1"]


class _Table:
    def __init__(self, live=None):
        self.live = {k: dict(v) for k, v in (live or {}).items()}
        self.updates = []

    def get_item(self, Key):
        row = self.live.get(Key["skillName"])
        return {"Item": dict(row)} if row else {}

    def update_item(self, Key, ReturnValues, UpdateExpression,
                    ExpressionAttributeNames, ExpressionAttributeValues):
        self.updates.append(UpdateExpression)
        planned = {ExpressionAttributeNames[n]: ExpressionAttributeValues[":v" + n[2:]]
                   for n in ExpressionAttributeNames}
        row = {**Key, **sb.effective_row(planned, self.live.get(Key["skillName"]))}
        self.live[Key["skillName"]] = row
        return {"Attributes": dict(row)}

    def put_item(self, **kwargs):
        raise AssertionError("a put would reset the fields the console owns")


def test_the_demo_seeds_aws_b_with_the_contract_subset_and_aws_a_with_none():
    rows = sb.brand_rows(OUT)
    assert set(rows["aws-b"]["deviceIds"]) == set(CONTRACT_AWS_B)
    assert rows["aws-b"]["deviceIds"] == dc.normalise_device_ids(CONTRACT_AWS_B)
    assert "deviceIds" not in rows["aws-a"], "AWS-A has the whole catalog"


def test_the_write_sets_owned_fields_and_only_seeds_device_ids():
    args = sb.registry_update(sb.brand_rows(OUT)["aws-b"])
    expr = args["UpdateExpression"]
    names = {v: k for k, v in args["ExpressionAttributeNames"].items()}
    assert expr.startswith("SET ") and "REMOVE" not in expr
    assert f"{names['deviceIds']} = if_not_exists({names['deviceIds']}," in expr
    assert f"{names['displayName']} = :" in expr
    assert "quota" not in names and "tokenBudgetMonthly" not in names


def test_a_rerun_keeps_what_the_console_set(monkeypatch):
    monkeypatch.setattr(sb, "APPLY", True)
    table = _Table(live={"aws-b": {
        "userId": "__brand__", "skillName": "aws-b", "displayName": "old name",
        "deviceIds": ["living-fan-1"], "quota": {"requestsPerMinute": 60},
        "tokenBudgetMonthly": 1000000}})
    rows = sb.step_registry(table, OUT)
    b = table.live["aws-b"]
    assert b["displayName"] == "AWS-B", "owned fields are rewritten"
    assert b["deviceIds"] == ["living-fan-1"], "an edited device list survives"
    assert b["quota"] == {"requestsPerMinute": 60} and b["tokenBudgetMonthly"] == 1000000
    assert rows["aws-b"]["deviceIds"] == ["living-fan-1"]


def test_a_first_run_seeds_the_device_list(monkeypatch):
    monkeypatch.setattr(sb, "APPLY", True)
    table = _Table()
    rows = sb.step_registry(table, OUT)
    assert table.live["aws-b"]["deviceIds"] == sb.AWS_B_DEVICE_IDS
    assert "deviceIds" not in table.live["aws-a"]
    assert rows["aws-a"]["login"] == "password"


def test_report_mode_writes_nothing_and_reports_the_row_it_would_leave(monkeypatch):
    monkeypatch.setattr(sb, "APPLY", False)
    table = _Table(live={"aws-a": {"userId": "__brand__", "skillName": "aws-a",
                                   "displayName": "AWS-A"}})
    rows = sb.step_registry(table, OUT)
    assert table.updates == []
    assert rows["aws-b"]["deviceIds"] == sb.AWS_B_DEVICE_IDS
    assert "deviceIds" not in rows["aws-a"]


def test_the_published_list_is_what_the_lambdas_serve():
    rows = sb.brand_rows(OUT)
    b = sb.published_brand("aws-b", rows["aws-b"])
    assert b["deviceIds"] == dc.device_ids(rows["aws-b"])
    assert b["clientId"] == "client-b" and b["login"] == "oidc" and b["idpName"] == "AWS-B"
    assert "deviceIds" not in sb.published_brand("aws-a", rows["aws-a"])


def test_an_id_the_catalog_no_longer_has_is_not_published():
    """The Lambdas match it to nothing, so the simulator must not render it."""
    row = {**sb.brand_rows(OUT)["aws-b"], "deviceIds": ["living-fan-1", "retired-9"]}
    assert sb.published_brand("aws-b", row)["deviceIds"] == ["living-fan-1"]


def test_an_emptied_device_list_is_published_as_empty_not_omitted():
    """Omitted would render the whole catalog while the Lambdas serve none."""
    row = {**sb.brand_rows(OUT)["aws-b"], "deviceIds": []}
    assert sb.published_brand("aws-b", row)["deviceIds"] == []


def test_a_malformed_live_list_fails_loudly_rather_than_publishing_a_guess():
    row = {**sb.brand_rows(OUT)["aws-b"], "deviceIds": "living-fan-1"}
    with pytest.raises(dc.BrandScopeError):
        sb.published_brand("aws-b", row)


# ---------------------------------------------------------------------------
# warrantyMonths: seeded once, then the console's
# ---------------------------------------------------------------------------

def test_the_demo_brands_carry_different_warranty_terms():
    """24 and 36 months. Different on purpose: the same answer for both brands
    would not show that check_warranty read the brand at all."""
    rows = sb.brand_rows(OUT)
    assert rows["aws-a"]["warrantyMonths"] == 24
    assert rows["aws-b"]["warrantyMonths"] == 36


def test_warranty_months_is_seeded_only_if_absent():
    for brand in ("aws-a", "aws-b"):
        args = sb.registry_update(sb.brand_rows(OUT)[brand])
        names = {v: k for k, v in args["ExpressionAttributeNames"].items()}
        alias = names["warrantyMonths"]
        assert f"{alias} = if_not_exists({alias}," in args["UpdateExpression"]


def test_a_rerun_keeps_a_warranty_term_the_console_edited(monkeypatch):
    monkeypatch.setattr(sb, "APPLY", True)
    table = _Table(live={"aws-b": {"userId": "__brand__", "skillName": "aws-b",
                                   "warrantyMonths": 48}})
    rows = sb.step_registry(table, OUT)
    assert table.live["aws-b"]["warrantyMonths"] == 48
    assert rows["aws-b"]["warrantyMonths"] == 48
    assert table.live["aws-a"]["warrantyMonths"] == 24, "a new row is seeded"


def test_the_seeded_terms_are_what_the_support_model_reads():
    """The field name and type are the contract with shared/support_model.py."""
    import support_model as sm

    rows = sb.brand_rows(OUT)
    assert sm.warranty_months_of(rows["aws-a"]) == 24
    assert sm.warranty_months_of(rows["aws-b"]) == 36
