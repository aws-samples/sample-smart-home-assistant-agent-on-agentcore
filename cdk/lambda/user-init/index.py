"""Cognito Post-Confirmation trigger: bind a self-registered user to their brand,
and create their knowledge-base folder.

It grants no tools and writes no Cedar policy. Tool grants are layered (platform,
brand, user; shared/tool_grants.py), and a new user is covered by their brand's
permit the moment the binding below exists: the pre-token trigger writes the
binding into the `brand` claim and the permit matches the claim. This trigger
used to write every gateway tool into the user's own `__permissions__` row and
rebuild one policy per tool with its own single-region copy of the builder. That
copy did not know about brand permits or forbids, so every sign-up would have
rewritten each tool's policy from user rows alone, dropping every brand's grant
and every block.
"""

import json
import os
import logging

import boto3

# Binds a self-registered user to the brand whose app client they signed up through.
import brands

logger = logging.getLogger()
logger.setLevel(logging.INFO)

TABLE_NAME = os.environ.get("SKILLS_TABLE_NAME", "smarthome-skills")
KB_DOCS_BUCKET = os.environ.get("KB_DOCS_BUCKET", "")
REGION = os.environ.get("AWS_REGION", "us-west-2")

dynamodb = boto3.resource("dynamodb")
table = dynamodb.Table(TABLE_NAME)
s3_client = boto3.client("s3", region_name=REGION)


def _bind_brand(event, user_sub: str) -> None:
    """Bind a self-registered user to the brand of the app client they used.

    The one moment the client legitimately decides the brand: sign-up through
    brand X's app makes a brand X user. Afterwards the binding, not the client,
    decides (brands.py; pre-auth refuses the same account on another brand's app).
    A client that belongs to no brand binds nothing. Never fails the sign-up.
    """
    client_id = (event.get("callerContext") or {}).get("clientId", "")
    try:
        brand = brands.brand_for_client(brands.registry(table), client_id)
        if brand:
            bound = brands.bind(table, user_sub, brand, f"signup:{client_id}")
            logger.info("bound new user %s... to brand %s", user_sub[:8], bound)
    except Exception as e:  # noqa: BLE001
        logger.error("brand binding failed for %s...: %s", user_sub[:8], e)


def _create_kb_folder(event, username: str) -> None:
    """The user's folder in the knowledge-base documents bucket. Never fails the sign-up."""
    if not KB_DOCS_BUCKET:
        return
    user_email = event.get("request", {}).get("userAttributes", {}).get("email", "")
    if not user_email:
        logger.warning(f"No email for user '{username}', skipping KB folder creation")
        return
    try:
        s3_client.put_object(
            Bucket=KB_DOCS_BUCKET,
            Key=f"{user_email}/",
            Body=b"",
            ContentType="application/x-directory",
        )
        logger.info(f"Created KB folder for user '{user_email}' in s3://{KB_DOCS_BUCKET}/{user_email}/")
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Failed to create KB folder for '{user_email}': {e}")


def handler(event, context):
    """Cognito Post-Confirmation trigger handler."""
    logger.info("Event: %s", json.dumps(event, default=str))

    trigger_source = event.get("triggerSource", "")
    if trigger_source != "PostConfirmation_ConfirmSignUp":
        logger.info(f"Ignoring trigger source: {trigger_source}")
        return event

    user_sub = event.get("request", {}).get("userAttributes", {}).get("sub", "")
    username = event.get("userName", "")

    if not user_sub:
        logger.warning(f"No sub in trigger event for user '{username}', skipping")
        return event

    _bind_brand(event, user_sub)
    _create_kb_folder(event, username)
    return event
