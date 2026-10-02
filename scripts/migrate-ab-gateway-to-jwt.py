#!/usr/bin/env python3
"""Move the A/B (optimization) gateway to CUSTOM_JWT, for a deployment already live.

`setup-agentcore.py` provisions the A/B gateway as CUSTOM_JWT with JWT_PASSTHROUGH
targets from now on. A deployment provisioned before that has the AWS_IAM gateway
`smarthome-optimization-gateway`, whose targets call the runtime with the
gateway's IAM role — which a CUSTOM_JWT runtime refuses ("Authorization method
mismatch"). A gateway's authorizer type cannot be changed in place, so this:

  1. creates `smarthome-optimization-gw-jwt` (CUSTOM_JWT, the runtimes' audience)
     with `smarthome-control` / `smarthome-treatment` JWT_PASSTHROUGH targets;
  2. repins the `control` and `treatment` endpoints to the runtime's current
     version, because a version captures the inbound auth it was created under and
     the old pins are AWS_IAM-era versions that a bearer cannot reach;
  3. points the admin Lambda's OPTIMIZATION_GATEWAY_ID / _ARN at it (merged into
     the existing env, nothing else touched);
  4. points the chatbot's config.js `optimizationGatewayUrl` at it;
  5. removes the Cognito role's AWS_IAM-era gateway invoke grant.

Idempotent. The old gateway is left in place: stopped A/B test records name it.
Run AFTER the text runtime is on CUSTOM_JWT (restore-text-runtime-config.py).

    ./venv/bin/python scripts/migrate-ab-gateway-to-jwt.py            # report
    ./venv/bin/python scripts/migrate-ab-gateway-to-jwt.py --apply
"""

from __future__ import annotations

import importlib.util
import json
import re
import sys
import time
from pathlib import Path

import boto3

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import runtime_inbound  # noqa: E402

REGION = "us-west-2"
ADMIN_FN = "smarthome-admin-api"


def _setup_module():
    spec = importlib.util.spec_from_file_location(
        "setup_agentcore", ROOT / "scripts" / "setup-agentcore.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def main() -> int:
    apply = "--apply" in sys.argv
    cdk = json.loads((ROOT / "cdk-outputs.json").read_text())
    outputs = cdk[next(iter(cdk))]
    state = json.loads((ROOT / "agentcore-state.json").read_text())
    runtime_id, runtime_arn = state["runtimeId"], state["runtimeArn"]
    account = boto3.client("sts").get_caller_identity()["Account"]
    setup = _setup_module()

    ac = boto3.client("bedrock-agentcore-control", region_name=REGION)
    authorizer = runtime_inbound.jwt_authorizer(
        REGION, outputs["UserPoolId"], runtime_inbound.client_ids_from_outputs(outputs))

    rt = runtime_inbound.wait_ready(ac, runtime_id)
    problems = runtime_inbound.inbound_problems(rt, authorizer)
    if problems:
        sys.exit(f"the text runtime is not CUSTOM_JWT yet ({'; '.join(problems)}); "
                 f"run restore-text-runtime-config.py first")
    version = rt["agentRuntimeVersion"]
    print(f"text runtime {runtime_id} is CUSTOM_JWT at version {version}")

    eps = {e["name"]: e for e in ac.list_agent_runtime_endpoints(
        agentRuntimeId=runtime_id).get("runtimeEndpoints", [])}
    for name in ("control", "treatment"):
        live = eps.get(name, {}).get("liveVersion")
        print(f"  endpoint {name}: v{live} -> v{version}")
    if not apply:
        print("report only; re-run with --apply")
        return 0

    iam = boto3.client("iam", region_name=REGION)
    role_arn = iam.get_role(RoleName="smarthome-optimization-gateway-role")["Role"]["Arn"]
    gw_id, gw_arn = setup._ensure_gateway(
        ac, name=setup.OPTIMIZATION_GATEWAY_NAME, role_arn=role_arn,
        authorizer_type="CUSTOM_JWT", authorizer=authorizer)
    print(f"gateway {gw_id} (CUSTOM_JWT)")
    for target, qualifier in (("smarthome-control", "control"),
                              ("smarthome-treatment", "treatment")):
        setup._ensure_gateway_target(ac, gw_id, target, runtime_arn=runtime_arn,
                                     qualifier=qualifier)

    for name in ("control", "treatment"):
        if eps.get(name, {}).get("liveVersion") != version:
            ac.update_agent_runtime_endpoint(agentRuntimeId=runtime_id,
                                             endpointName=name,
                                             agentRuntimeVersion=str(version))
    for name in ("control", "treatment"):
        for _ in range(60):
            ep = ac.get_agent_runtime_endpoint(agentRuntimeId=runtime_id, endpointName=name)
            if ep.get("status") == "READY" and ep.get("liveVersion") == version:
                break
            time.sleep(5)
        print(f"  endpoint {name}: {ep.get('status')} v{ep.get('liveVersion')}")

    lam = boto3.client("lambda", region_name=REGION)
    env = lam.get_function_configuration(FunctionName=ADMIN_FN)["Environment"]["Variables"]
    env["OPTIMIZATION_GATEWAY_ID"] = gw_id
    env["OPTIMIZATION_GATEWAY_ARN"] = gw_arn
    lam.update_function_configuration(FunctionName=ADMIN_FN, Environment={"Variables": env})
    print(f"admin Lambda: OPTIMIZATION_GATEWAY_ID/ARN -> {gw_id}")

    s3 = boto3.client("s3", region_name=REGION)
    bucket = outputs["ChatbotBucketName"]
    body = s3.get_object(Bucket=bucket, Key="config.js")["Body"].read().decode()
    url = f"https://{gw_id}.gateway.bedrock-agentcore.{REGION}.amazonaws.com"
    new_body, n = re.subn(r'optimizationGatewayUrl:\s*"[^"]*"',
                          f'optimizationGatewayUrl: "{url}"', body)
    if n != 1:
        sys.exit("config.js has no single optimizationGatewayUrl line; not touching it")
    if new_body != body:
        s3.put_object(Bucket=bucket, Key="config.js", Body=new_body.encode(),
                      ContentType="application/javascript",
                      # Re-read on every load: a cached copy kept a browser on
                      # the previous brand list after this changed (2026-10-02).
                      CacheControl="no-cache, max-age=0")
        dist = outputs.get("ChatbotDistributionId", "")
        if dist:
            boto3.client("cloudfront").create_invalidation(
                DistributionId=dist, InvalidationBatch={
                    "Paths": {"Quantity": 1, "Items": ["/config.js"]},
                    "CallerReference": f"ab-gw-jwt-{int(time.time())}"})
    print(f"chatbot config.js: optimizationGatewayUrl -> {url}")

    auth_role = outputs.get("CognitoAuthRoleArn", "").split("/")[-1]
    if auth_role:
        try:
            iam.delete_role_policy(RoleName=auth_role,
                                   PolicyName="AgentCoreOptimizationGatewayInvoke")
            print("removed the AWS_IAM-era gateway invoke grant from the Cognito role")
        except iam.exceptions.NoSuchEntityException:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
