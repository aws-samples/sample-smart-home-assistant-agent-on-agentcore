"""Bootstrap the platform administrator from a generated secret.

The admin's password used to be a literal in the CDK stack and a CloudFormation
output, so every copy of the template, every `cdk-outputs.json` and every log of
a deploy carried a working admin credential for every deployment of this
reference solution. Now Secrets Manager generates it (encrypted with a dedicated
KMS key), and this custom resource is the only thing that reads it at deploy time:

  Create / Update: ensure the user exists (no invitation e-mail), set the
                   secret's password as PERMANENT, ensure `admin` membership.
  Delete:          nothing. Deleting the stack deletes the pool anyway, and
                   removing this resource alone must not lock the admin out.

Update re-applies the password, which is how an existing deployment moves off the
old literal: the next `cdk deploy` rotates it to the generated value. The value is
never logged or returned.
"""

from __future__ import annotations

import json
import logging
import os

import boto3

logger = logging.getLogger()
logger.setLevel(logging.INFO)


def _clients():
    region = os.environ.get("AWS_REGION")
    return (boto3.client("cognito-idp", region_name=region),
            boto3.client("secretsmanager", region_name=region))


def ensure_admin(idp, secrets, pool_id: str, secret_arn: str, group: str) -> str:
    """Make the admin match the secret. Returns the username (never the password)."""
    value = json.loads(secrets.get_secret_value(SecretId=secret_arn)["SecretString"])
    username, password = value["username"], value["password"]
    try:
        idp.admin_get_user(UserPoolId=pool_id, Username=username)
    except idp.exceptions.UserNotFoundException:
        idp.admin_create_user(
            UserPoolId=pool_id, Username=username, MessageAction="SUPPRESS",
            UserAttributes=[{"Name": "email", "Value": username},
                            {"Name": "email_verified", "Value": "true"}])
        logger.info("created %s", username)
    idp.admin_set_user_password(UserPoolId=pool_id, Username=username,
                                Password=password, Permanent=True)
    idp.admin_add_user_to_group(UserPoolId=pool_id, Username=username, GroupName=group)
    logger.info("%s: password set from the secret, in group %s", username, group)
    return username


def handler(event, context):
    request = event.get("RequestType")
    props = event.get("ResourceProperties") or {}
    physical_id = event.get("PhysicalResourceId") or "platform-admin"
    if request in ("Create", "Update"):
        idp, secrets = _clients()
        username = ensure_admin(idp, secrets, props["UserPoolId"],
                                props["SecretArn"], props.get("GroupName", "admin"))
        return {"PhysicalResourceId": physical_id, "Data": {"Username": username}}
    return {"PhysicalResourceId": physical_id}
