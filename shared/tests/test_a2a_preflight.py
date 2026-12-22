"""Offline pre-flight: an agent team's own check, against the published manifest.

Three properties matter more than the individual findings, and they are what most of
this file protects:

1. **It agrees with the approval gate.** A card+authorizer pair the pre-flight blesses
   must pass `a2a_conformance.check`, and one it blocks must not. Otherwise a team ships
   something we told them was fine and the gate refuses it — worse than having no
   pre-flight, because it burns the tool's credibility.
2. **It is standalone.** Stdlib only, rules read out of the MANIFEST. A checker that
   imported our enforcement modules would be a checker only we can run, which puts us
   back in the agent team's debugging loop.
3. **A rule the manifest does not publish is a BLOCK, not a default.** Silently falling
   back to a hardcoded pattern is how a published contract stops being the contract:
   the check keeps passing against a rule the platform no longer applies.
"""
import copy
import json
import os
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import a2a_conformance as conf  # noqa: E402
import a2a_manifest  # noqa: E402
import a2a_preflight as pf  # noqa: E402

SHARED = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
POOL = "us-west-2_HwYYt6qLz"
CLIENT = "7031k7ctqes8mfe5jrf7kljttf"
DISCOVERY = (f"https://cognito-idp.us-west-2.amazonaws.com/{POOL}"
             "/.well-known/openid-configuration")
GW = ("https://smarthome-a2a-gw-ab12.gateway.bedrock-agentcore."
      "us-west-2.amazonaws.com")
ARN = "arn:aws:bedrock-agentcore:us-west-2:123:runtime/sha2atp-zzz"
DIRECT = ("https://bedrock-agentcore.us-west-2.amazonaws.com/runtimes/"
          + ARN.replace(":", "%3A").replace("/", "%2F") + "/invocations")


# The door: what the A2A gateway mints for sub-agents and the client it mints through.
# CLIENT is an APP client, kept only to build doors that wrongly name it.
EXCHANGE = {"audience": "smarthome-agents", "client": "gw-exchange-client"}


@pytest.fixture
def manifest():
    return a2a_manifest.build(
        region="us-west-2", registry_id="Zuy3YNKrPQ5uwE9t", user_pool_id=POOL,
        discovery_url=DISCOVERY, gateway_url=GW, exchange=EXCHANGE)


@pytest.fixture
def card():
    """A card an agent team following the manifest would produce.

    `securitySchemes` is built from the same generator the manifest publishes rather
    than typed here: this fixture is the "good card" every happy-path test asserts
    against, and a hand-written stub would make those tests pass while a real correct
    card reported a mismatch.
    """
    schemes, security = a2a_manifest.card_security(
        discovery_url=DISCOVERY, door_group="a2a-third-party-agent")
    return {
        "name": "third-party-agent",
        "description": "A third-party specialist.",
        "version": "1.0.0",
        "url": DIRECT,
        "skills": [{"id": "do_a_thing"}, {"id": "do_another"}],
        "capabilities": {"streaming": False},
        "defaultInputModes": ["text/plain"],
        "defaultOutputModes": ["text/plain"],
        "securitySchemes": schemes,
        "security": security,
    }


def _codes(findings):
    return {f["code"] for f in findings}


def _blocking_codes(findings):
    return {f["code"] for f in findings if f["severity"] in (pf.BLOCK, pf.RISK)}


# ---------------------------------------------------------------------------
# The happy path
# ---------------------------------------------------------------------------

def test_a_good_card_has_nothing_blocking(card, manifest):
    findings = pf.check(card, manifest)
    assert not pf.is_blocking(findings), findings
    # A `note` about registering the runtime URL directly is expected and fine.
    assert _codes(findings) <= {"url-direct-runtime"}


def test_the_manifests_own_authorizer_template_passes(card, manifest):
    """The strongest single statement: follow the published instructions exactly and the
    pre-flight is clean."""
    authorizer = pf.expected_authorizer(card, manifest)
    findings = pf.check(card, manifest, authorizer)
    assert not pf.is_blocking(findings), findings


def test_the_nesting_of_the_authorizer_argument_does_not_matter(card, manifest):
    """`{"customJWTAuthorizer": {...}}` or the inner object. Getting that wrong is a
    copy-paste slip, not a defect worth a finding."""
    outer = pf.expected_authorizer(card, manifest)
    inner = outer["customJWTAuthorizer"]
    assert pf.check_authorizer(card, outer, manifest) == \
        pf.check_authorizer(card, inner, manifest) == []


# ---------------------------------------------------------------------------
# Property 1: it agrees with the approval gate
# ---------------------------------------------------------------------------

def _conf_shaped(authorizer):
    """The same authorizer as GetAgentRuntime would return it."""
    return (authorizer if "customJWTAuthorizer" in authorizer
            else {"customJWTAuthorizer": authorizer})


@pytest.mark.parametrize("mutate,label", [
    (lambda a: a, "the published template"),
    (lambda a: _drop(a, "customClaims"), "no customClaims"),
    (lambda a: _set(a, "discoveryUrl", "https://example.invalid/oidc"), "wrong pool"),
    (lambda a: _set(a, "allowedAudience", ["someone-else"]), "wrong audience"),
    (lambda a: _match(a, ["a2a-third-party-agent.do_a_thing"]), "skill groups only"),
    (lambda a: _match(a, ["a2a-home-security-agent"]), "a foreign agent's group"),
    (lambda a: _match(a, []), "an empty match list"),
])
def test_preflight_and_the_approval_gate_reach_the_same_verdict(
        card, manifest, mutate, label):
    """Pinned both ways. A disagreement means we bless a config the gate refuses, or
    scare a team off one it would accept."""
    authorizer = mutate(copy.deepcopy(pf.expected_authorizer(card, manifest)))

    pre_blocking = pf.is_blocking(pf.check_authorizer(card, authorizer, manifest))
    gate_findings = conf.check(card, _conf_shaped(authorizer), DISCOVERY, CLIENT, EXCHANGE)
    gate_blocking = conf.worst_severity(gate_findings) in (conf.OPEN, conf.CLOSED)

    assert pre_blocking == gate_blocking, (
        f"{label}: pre-flight blocking={pre_blocking} but the gate "
        f"blocking={gate_blocking} ({[f['code'] for f in gate_findings]})")


def _inner(a):
    return a["customJWTAuthorizer"] if "customJWTAuthorizer" in a else a


def _drop(a, key):
    _inner(a).pop(key, None)
    return a


def _set(a, key, value):
    _inner(a)[key] = value
    return a


def _match(a, groups):
    (_inner(a)["customClaims"][0]["authorizingClaimMatchValue"]
     ["claimMatchValue"]["matchValueStringList"]) = groups
    return a


# ---------------------------------------------------------------------------
# Property 2: standalone
# ---------------------------------------------------------------------------

def test_it_imports_with_nothing_but_its_own_directory_and_the_stdlib():
    """An agent team copies this file into their own CI. If it needed `a2a_groups` or
    `a2a_conformance`, it would be a checker only we could run."""
    probe = (
        "import sys, json, pathlib\n"
        "sys.path = [p for p in sys.path if 'smarthome' not in p]\n"
        f"sys.path.insert(0, {os.path.join(SHARED)!r})\n"
        "for banned in ('a2a_groups', 'a2a_conformance', 'a2a_manifest', 'boto3'):\n"
        "    sys.modules[banned] = None\n"
        "import a2a_preflight\n"
        "print('ok')\n"
    )
    result = subprocess.run([sys.executable, "-c", probe],
                            capture_output=True, text=True)
    assert result.returncode == 0, (
        "a2a_preflight pulled in a module an agent team will not have:\n"
        + (result.stderr or result.stdout))


def test_the_cli_runs_from_two_files_side_by_side(tmp_path, card, manifest):
    """How an agent team will actually deploy it: copy the script and the rule module
    into their own CI, side by side. Resolving the rule only at `../shared/` would make
    this the one arrangement that fails."""
    repo = os.path.dirname(SHARED)
    for name, src in (("a2a-preflight.py", os.path.join(repo, "scripts",
                                                        "a2a-preflight.py")),
                      ("a2a_preflight.py", os.path.join(SHARED, "a2a_preflight.py"))):
        (tmp_path / name).write_bytes(open(src, "rb").read())
    (tmp_path / "card.json").write_text(json.dumps(card))
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    (tmp_path / "authorizer.json").write_text(
        json.dumps(pf.expected_authorizer(card, manifest)))

    result = subprocess.run(
        [sys.executable, "a2a-preflight.py", "--card", "card.json",
         "--manifest", "manifest.json", "--authorizer", "authorizer.json"],
        cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "OK to deploy" in result.stdout


def test_the_cli_exits_nonzero_on_a_blocking_finding(tmp_path, card, manifest):
    """A pre-flight nobody's CI can gate on is a pre-flight nobody runs."""
    repo = os.path.dirname(SHARED)
    (tmp_path / "a2a-preflight.py").write_bytes(
        open(os.path.join(repo, "scripts", "a2a-preflight.py"), "rb").read())
    (tmp_path / "a2a_preflight.py").write_bytes(
        open(os.path.join(SHARED, "a2a_preflight.py"), "rb").read())
    card["name"] = "not a valid name"
    (tmp_path / "card.json").write_text(json.dumps(card))
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))

    result = subprocess.run(
        [sys.executable, "a2a-preflight.py", "--card", "card.json",
         "--manifest", "manifest.json"],
        cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode == 1
    assert "BLOCKED" in result.stdout


def test_the_module_declares_no_third_party_import():
    """Belt and braces on the subprocess check, and it reads at review time."""
    source = open(os.path.join(SHARED, "a2a_preflight.py"), encoding="utf-8").read()
    for banned in ("import boto3", "import a2a_groups", "import a2a_conformance",
                   "import a2a_manifest", "import requests"):
        assert banned not in source, f"a2a_preflight must not {banned}"


# ---------------------------------------------------------------------------
# Property 3: an unpublished rule blocks, it does not default
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("path", [
    "card.requiredFields", "card.namePattern", "card.skillIdPattern",
    "groups.doorGroup", "groups.skillGroup",
])
def test_a_missing_manifest_rule_is_reported_not_defaulted(card, manifest, path):
    section, key = path.split(".")
    manifest[section].pop(key)
    findings = pf.check(card, manifest)
    assert "manifest-incomplete" in _blocking_codes(findings)
    assert any(path in f["detail"] for f in findings)


def test_an_unknown_manifest_major_refuses_to_judge(card, manifest):
    """A major bump means a rule changed. Reporting a confident verdict against rules we
    no longer understand is worse than reporting none."""
    manifest["manifestVersion"] = f"{pf.UNDERSTOOD_MAJOR + 1}.0"
    findings = pf.check(card, manifest)
    assert _codes(findings) == {"manifest-version-unknown"}


def test_the_checker_understands_the_major_the_platform_publishes(card, manifest):
    """A manifest major bump without this one moving would make every agent team's
    pre-flight refuse to judge anything, the day the platform ships it."""
    assert int(a2a_manifest.MANIFEST_VERSION.split(".")[0]) == pf.UNDERSTOOD_MAJOR
    assert not [f for f in pf.check(card, manifest)
                if f["code"].startswith("manifest-")]


def test_a_manifest_with_no_version_is_refused(card, manifest):
    del manifest["manifestVersion"]
    assert _codes(pf.check(card, manifest)) == {"manifest-no-version"}


# ---------------------------------------------------------------------------
# Card findings — each one is a failure that otherwise surfaces misleadingly
# ---------------------------------------------------------------------------

def test_an_incomplete_card_names_the_missing_fields(card, manifest):
    """The service says "does not match any supported version", which sends people
    looking for a version problem."""
    del card["capabilities"], card["securitySchemes"]
    findings = pf.check(card, manifest)
    assert "card-incomplete" in _blocking_codes(findings)
    detail = next(f["detail"] for f in findings if f["code"] == "card-incomplete")
    assert "capabilities" in detail and "securitySchemes" in detail


def test_a_card_name_outside_the_pattern_blocks(card, manifest):
    card["name"] = "third party agent"
    assert "card-name-unencodable" in _blocking_codes(pf.check(card, manifest))


def test_a_dotted_card_name_blocks_because_the_dot_is_the_separator(card, manifest):
    card["name"] = "third.party.agent"
    assert "card-name-unencodable" in _blocking_codes(pf.check(card, manifest))


def test_a_skill_id_outside_the_pattern_blocks(card, manifest):
    card["skills"] = [{"id": "do a thing"}]
    assert "skill-id-unencodable" in _blocking_codes(pf.check(card, manifest))


def test_a_skill_with_no_id_blocks(card, manifest):
    card["skills"] = [{"name": "Nameless"}]
    assert "skill-no-id" in _blocking_codes(pf.check(card, manifest))


def test_a_duplicate_skill_id_blocks(card, manifest):
    card["skills"] = [{"id": "same"}, {"id": "same"}]
    assert "skill-duplicate-id" in _blocking_codes(pf.check(card, manifest))


def test_no_skills_blocks(card, manifest):
    card["skills"] = []
    assert "card-no-skills" in _blocking_codes(pf.check(card, manifest))


def test_a_skill_that_overflows_the_group_name_blocks(card, manifest):
    """The card is otherwise perfectly valid; the failure only ever surfaced when
    somebody tried to GRANT that skill."""
    card["name"] = "a" * 60
    card["skills"] = [{"id": "b" * 70}]
    findings = pf.check(card, manifest)
    assert "group-name-too-long" in _blocking_codes(findings)
    assert "cannot be granted" in next(
        f["detail"] for f in findings if f["code"] == "group-name-too-long")


# ---------------------------------------------------------------------------
# The url
# ---------------------------------------------------------------------------

def test_a_gateway_target_url_is_recognised(card, manifest):
    card["url"] = f"{GW}/third-party-agent"
    findings = pf.check(card, manifest)
    assert not pf.is_blocking(findings)
    assert "url-uses-gateway" in _codes(findings)


def test_a_bare_gateway_host_blocks(card, manifest):
    card["url"] = f"{GW}/"
    assert "url-gateway-no-target" in _blocking_codes(pf.check(card, manifest))


def test_a_deep_gateway_path_blocks(card, manifest):
    card["url"] = f"{GW}/team/agent"
    assert "url-gateway-deep-path" in _blocking_codes(pf.check(card, manifest))


def test_an_arbitrary_url_blocks(card, manifest):
    card["url"] = "https://example.com/my-agent"
    findings = pf.check(card, manifest)
    assert "url-unresolvable" in _blocking_codes(findings)
    # Says WHY it matters, not just that it is wrong.
    assert "read its authorizer" in next(
        f["detail"] for f in findings if f["code"] == "url-unresolvable")


# ---------------------------------------------------------------------------
# The authorizer's classic mistakes
# ---------------------------------------------------------------------------

def test_putting_the_audience_in_allowedClients_blocks_on_both_counts(card, manifest):
    """The two fields validate different claims (`aud` and `client_id`) and are easy
    to swap. A door with the audience filed under allowedClients admits nobody, and
    each half of the mistake gets its own sentence."""
    authorizer = pf.expected_authorizer(card, manifest)
    inner = authorizer["customJWTAuthorizer"]
    inner["allowedClients"] = inner.pop("allowedAudience")
    findings = pf.check_authorizer(card, authorizer, manifest)
    assert {"wrong-audience", "wrong-client"} <= _blocking_codes(findings)


def test_a_manifest_that_publishes_no_client_cannot_bless_a_door(card, manifest):
    """Without the gateway's client the manifest describes a door any exchanger walks
    through. That is a manifest defect to report, not a rule to skip."""
    authorizer = pf.expected_authorizer(card, manifest)
    manifest["authorizer"].pop("allowedClients")
    findings = pf.check_authorizer(card, authorizer, manifest)
    assert "manifest-incomplete" in _blocking_codes(findings)


def test_no_customClaims_is_a_RISK_because_the_symptom_is_that_it_works(
        card, manifest):
    authorizer = _drop(pf.expected_authorizer(card, manifest), "customClaims")
    findings = pf.check_authorizer(card, authorizer, manifest)
    assert _codes(findings) == {"no-claim-check"}
    assert pf.worst_severity(findings) == pf.RISK
    assert pf.is_blocking(findings), "a wide-open agent must stop a deploy"


def test_a_pre_migration_authorizer_blocks(card, manifest):
    """A caller granted every skill carries `a2a-<agent>.*` (manifest 2.0) and no
    per-skill group, so an authorizer that enumerates per-skill groups refuses them.
    It was a note while every grantee held per-skill groups."""
    authorizer = _match(pf.expected_authorizer(card, manifest),
                        ["a2a-third-party-agent.do_a_thing",
                         "a2a-third-party-agent.do_another"])
    findings = pf.check_authorizer(card, authorizer, manifest)
    assert _codes(findings) == {"claim-skill-groups-only"}
    assert pf.is_blocking(findings)


def test_a_foreign_agents_group_is_a_RISK(card, manifest):
    authorizer = _match(pf.expected_authorizer(card, manifest),
                        ["a2a-third-party-agent", "a2a-home-security-agent.arm"])
    findings = pf.check_authorizer(card, authorizer, manifest)
    assert "claim-extra-groups" in _blocking_codes(findings)


def test_this_cards_own_skill_groups_alongside_the_door_are_fine(card, manifest):
    """The state a cautious operator lands in mid-migration."""
    authorizer = _match(pf.expected_authorizer(card, manifest),
                        ["a2a-third-party-agent",
                         "a2a-third-party-agent.do_a_thing"])
    assert pf.check_authorizer(card, authorizer, manifest) == []


def test_naming_nothing_of_this_card_blocks(card, manifest):
    authorizer = _match(pf.expected_authorizer(card, manifest), ["a2a-someone-else"])
    findings = pf.check_authorizer(card, authorizer, manifest)
    assert "claim-missing-groups" in _blocking_codes(findings)


def test_expected_authorizer_raises_rather_than_guessing(card):
    """A caller asking for the right answer needs to know it is unavailable."""
    with pytest.raises(KeyError):
        pf.expected_authorizer(card, {"manifestVersion": "1.0"})


# ---------------------------------------------------------------------------
# Severity plumbing
# ---------------------------------------------------------------------------

def test_block_outranks_risk_outranks_note():
    findings = [pf._finding("a", pf.NOTE, ""), pf._finding("b", pf.RISK, ""),
                pf._finding("c", pf.BLOCK, "")]
    assert pf.worst_severity(findings) == pf.BLOCK
    assert pf.worst_severity(findings[:2]) == pf.RISK
    assert pf.worst_severity(findings[:1]) == pf.NOTE
    assert pf.worst_severity([]) == ""


def test_notes_alone_do_not_block():
    assert not pf.is_blocking([pf._finding("a", pf.NOTE, "")])


# ---------------------------------------------------------------------------
# What the card claims about authenticating to it
#
# NOTE-only, and the ceiling is the point. Nothing on the platform reads
# `securitySchemes` to decide anything — the Runtime authorizer does that — so a card
# declaring the wrong scheme works for every caller who ignores it, including this
# platform's own orchestrator. Blocking would refuse a functioning agent. Reporting it
# is still worth doing, because the failure it causes belongs entirely to someone else:
# a caller who BELIEVES the card fetches the wrong credential and is refused at a door
# the card told them they were allowed through.
# ---------------------------------------------------------------------------

def _with_declared_security(card, manifest, name="third-party-agent"):
    published = json.dumps(manifest["card"]["securitySchemes"]).replace(
        "{cardName}", name)
    card["securitySchemes"] = json.loads(published)
    card["security"] = manifest["card"]["security"]
    return card


def test_copying_the_published_template_is_clean(card, manifest):
    """The strongest statement about the template: follow it and there is nothing to
    report."""
    _with_declared_security(card, manifest)
    assert not [f for f in pf.check(card, manifest)
                if f["code"].startswith("card-security")
                or f["code"] == "card-declares-no-security"]


def test_the_retired_m2m_flow_is_named_for_what_it_is(card, manifest):
    """Every card here advertised this for weeks after the mechanism was retired, and
    `oauth2` reads as MORE secure rather than wrong, so the finding has to say what
    actually happens to a caller who follows it."""
    card["securitySchemes"] = {"oauth2": {"type": "oauth2", "flows": {
        "clientCredentials": {"tokenUrl": "https://example.invalid/oauth2/token",
                              "scopes": {"a2a-server/invoke": "Invoke A2A agents"}}}}}
    findings = pf.check(card, manifest)
    hit = next(f for f in findings if f["code"] == "card-security-mismatch")
    assert hit["severity"] == pf.NOTE
    assert not pf.is_blocking(findings), "a working agent must not be blocked"
    assert "retired" in hit["detail"] and "refused at the door" in hit["detail"]


def test_declaring_nothing_is_reported_separately(card, manifest):
    """Distinct from declaring the WRONG thing: this is what the A2AServer default
    produced, and the fix is to copy the template rather than to correct a value."""
    card.pop("securitySchemes", None)
    findings = pf.check(card, manifest)
    codes = _codes(findings)
    # `card-incomplete` also fires, because securitySchemes is a required field.
    assert "card-declares-no-security" in codes
    assert not any(f["code"] == "card-security-mismatch" for f in findings)


def test_a_different_scheme_name_is_reported(card, manifest):
    """`security` references the scheme by key, so a renamed key makes the card
    self-inconsistent as well as non-standard here."""
    _with_declared_security(card, manifest)
    card["securitySchemes"] = {"myOwnName": next(iter(
        card["securitySchemes"].values()))}
    findings = pf.check(card, manifest)
    assert "card-security-mismatch" in _codes(findings)
    assert not pf.is_blocking(findings)


def test_a_manifest_without_the_template_reports_nothing(card, manifest):
    """The check is additive. An older manifest that does not publish the template is
    not a manifest bug — unlike the rules `_require` guards, this one has no
    enforcement to fall out of sync with."""
    manifest["card"].pop("securitySchemes")
    findings = pf.check(card, manifest)
    assert not [f for f in findings if "security" in f["code"]]
    assert "manifest-incomplete" not in _codes(findings)


def test_the_retired_idtoken_scheme_is_named_for_what_it_is(card, manifest):
    """The second declaration to outlive its mechanism. A card copied from a 3.0
    manifest still says "send the user's id token", which every door now refuses."""
    card["securitySchemes"] = {"endUserIdToken": {
        "type": "openIdConnect", "openIdConnectUrl": DISCOVERY,
        "description": "Send the END USER's own OIDC id token"}}
    card["security"] = [{"endUserIdToken": []}]
    findings = pf.check(card, manifest)
    hit = next(f for f in findings if f["code"] == "card-security-mismatch")
    assert hit["severity"] == pf.NOTE and not pf.is_blocking(findings)
    assert "retired" in hit["detail"] and "refused at the door" in hit["detail"]
    assert a2a_manifest.SECURITY_SCHEME_NAME in hit["detail"]


# ---------------------------------------------------------------------------
# The door: the manifest publishes it for the gateway's token
# ---------------------------------------------------------------------------

@pytest.fixture
def exchange_manifest(manifest):
    return manifest


def test_under_exchange_the_published_template_is_clean(card, exchange_manifest):
    authorizer = pf.expected_authorizer(card, exchange_manifest)
    assert authorizer["customJWTAuthorizer"]["allowedClients"] == ["gw-exchange-client"]
    assert pf.check_authorizer(card, authorizer, exchange_manifest) == []


@pytest.mark.parametrize("mutate,label", [
    (lambda a: a, "the published template"),
    (lambda a: _set(a, "allowedAudience", [CLIENT]), "the old idToken door"),
    (lambda a: _set(a, "allowedClients", ["someone-else"]), "the wrong client"),
    (lambda a: _drop(a, "allowedClients"), "the audience without the client"),
    (lambda a: _set(_drop(a, "allowedClients"), "allowedAudience",
                    [CLIENT, "smarthome-agents"]), "both doors, mid-migration"),
    (lambda a: _drop(a, "customClaims"), "no customClaims"),
])
def test_under_exchange_preflight_and_the_gate_reach_the_same_verdict(
        card, exchange_manifest, mutate, label):
    authorizer = mutate(copy.deepcopy(pf.expected_authorizer(card, exchange_manifest)))
    pre_blocking = pf.is_blocking(pf.check_authorizer(card, authorizer, exchange_manifest))
    gate_findings = conf.check(card, _conf_shaped(authorizer), DISCOVERY, CLIENT, EXCHANGE)
    gate_blocking = conf.worst_severity(gate_findings) in (conf.OPEN, conf.CLOSED)
    assert pre_blocking == gate_blocking, (label, [f["code"] for f in gate_findings])


def test_under_exchange_an_open_front_door_blocks_and_names_the_fix(card, exchange_manifest):
    authorizer = _drop(pf.expected_authorizer(card, exchange_manifest), "allowedClients")
    findings = pf.check_authorizer(card, authorizer, exchange_manifest)
    assert [(f["code"], f["severity"]) for f in findings] == [("front-door-open", pf.BLOCK)]
    assert "gw-exchange-client" in findings[0]["detail"]


# ---------------------------------------------------------------------------
# The gateway pin: held to the manifest when the manifest publishes one
# ---------------------------------------------------------------------------

GATEWAY_ARN = "arn:aws:bedrock-agentcore:us-west-2:123:gateway/smarthome-a2a-gw-ab12"
PINNED_EXCHANGE = {**EXCHANGE, "gateway": GATEWAY_ARN}


@pytest.fixture
def pinned_manifest():
    return a2a_manifest.build(
        region="us-west-2", registry_id="Zuy3YNKrPQ5uwE9t", user_pool_id=POOL,
        discovery_url=DISCOVERY, gateway_url=GW, exchange=PINNED_EXCHANGE)


def test_the_published_template_carries_the_pin_and_is_clean(card, pinned_manifest):
    authorizer = pf.expected_authorizer(card, pinned_manifest)
    assert authorizer["customJWTAuthorizer"]["allowedWorkloadConfiguration"] == \
        conf.gateway_only(GATEWAY_ARN)
    assert pf.check_authorizer(card, authorizer, pinned_manifest) == []


def test_a_door_without_the_pin_is_a_note_not_a_block(card, pinned_manifest):
    authorizer = _drop(pf.expected_authorizer(card, pinned_manifest),
                       "allowedWorkloadConfiguration")
    findings = pf.check_authorizer(card, authorizer, pinned_manifest)
    assert [(f["code"], f["severity"]) for f in findings] == [("gateway-not-pinned", pf.NOTE)]
    assert GATEWAY_ARN in findings[0]["detail"]
    assert not pf.is_blocking(findings)


def test_a_door_pinned_to_another_gateway_blocks(card, pinned_manifest):
    authorizer = pf.expected_authorizer(card, pinned_manifest)
    _set(authorizer, "allowedWorkloadConfiguration", conf.gateway_only(GATEWAY_ARN + "-old"))
    findings = pf.check_authorizer(card, authorizer, pinned_manifest)
    assert [(f["code"], f["severity"]) for f in findings] == [("wrong-gateway", pf.BLOCK)]


def test_naming_the_gateways_workload_identity_is_pinned_too(card, pinned_manifest):
    authorizer = pf.expected_authorizer(card, pinned_manifest)
    _set(authorizer, "allowedWorkloadConfiguration",
         {"workloadIdentities": ["smarthome-a2a-gw-ab12"]})
    assert pf.check_authorizer(card, authorizer, pinned_manifest) == []


def test_a_manifest_that_names_no_gateway_judges_no_pin(card, manifest):
    authorizer = pf.expected_authorizer(card, manifest)
    _set(authorizer, "allowedWorkloadConfiguration", conf.gateway_only(GATEWAY_ARN))
    assert pf.check_authorizer(card, authorizer, manifest) == []


@pytest.mark.parametrize("awc,label", [
    ("keep", "the published template"),
    (None, "no pin"),
    ({"hostingEnvironments": [{"arn": GATEWAY_ARN + "-old"}]}, "another gateway"),
    ({"workloadIdentities": ["smarthome-a2a-gw-ab12"]}, "by workload identity"),
])
def test_on_the_pin_preflight_and_the_gate_reach_the_same_verdict(
        card, pinned_manifest, awc, label):
    authorizer = copy.deepcopy(pf.expected_authorizer(card, pinned_manifest))
    if awc is None:
        _drop(authorizer, "allowedWorkloadConfiguration")
    elif awc != "keep":
        _set(authorizer, "allowedWorkloadConfiguration", awc)
    pre_blocking = pf.is_blocking(pf.check_authorizer(card, authorizer, pinned_manifest))
    gate = conf.check(card, _conf_shaped(authorizer), DISCOVERY, CLIENT, PINNED_EXCHANGE)
    assert pre_blocking == (conf.worst_severity(gate) in (conf.OPEN, conf.CLOSED)), \
        (label, [f["code"] for f in gate])
