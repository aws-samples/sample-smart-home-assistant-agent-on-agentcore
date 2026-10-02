"""KB Query Lambda: the AgentCore Gateway target behind `query_knowledge_base`.

Who the caller is comes from ONE place: the `user_id` argument. The Gateway's Cedar
binding `UserIdBinding_query_knowledge_base` (scripts/tool_binding.py) refuses any
call whose `user_id` is not the verified caller's own `sub`, so by the time a call
reaches this Lambda the argument IS the caller. This Lambda used to prefer an email
read from the Gateway's Lambda context over that argument; nothing checks the
context against the token, so a value that outranks the Cedar-bound argument is the
one value here nobody verified.

The brand is NOT an argument. It is the caller's binding `(<sub>, "__brand__")` in
the skills table (shared/brands.py): the row the pre-token trigger writes into the
`brand` claim, read here directly so no caller can name another brand.

What a caller may retrieve is `kb_scopes.retrieval_filter`: platform documents, their
brand's documents, and their own. Every failure to establish an identity narrows
the result toward platform-only; none widens it.
"""

import json
import logging
import os

import boto3

import kb_scopes

logger = logging.getLogger()
logger.setLevel(logging.INFO)

TABLE_NAME = os.environ.get("SKILLS_TABLE_NAME", "smarthome-skills")
REGION = os.environ.get("AWS_KB_REGION", os.environ.get("AWS_REGION", "us-west-2"))

# shared/brands.py BINDING_SORT_KEY: the binding row is (<sub>, "__brand__").
# Not imported: this Lambda needs one GetItem, not the registry. tests/ hold the two
# values equal.
BINDING_SORT_KEY = "__brand__"

dynamodb = boto3.resource("dynamodb", region_name=REGION)
table = dynamodb.Table(TABLE_NAME)
bedrock_runtime = boto3.client("bedrock-agent-runtime", region_name=REGION)


def _get_kb_id():
    """Retrieve the Bedrock Knowledge Base ID from DynamoDB."""
    resp = table.get_item(Key={"userId": "__kb_config__", "skillName": "__default__"})
    item = resp.get("Item")
    if not item or not item.get("knowledgeBaseId"):
        return None
    return item["knowledgeBaseId"]


def caller_sub(event):
    """The Cedar-bound `user_id`, if it has the shape of a sub; else None.

    A value of any other shape (an email from an agent build that predates the sub
    binding, a `<brand>_<sub>` Memory actor) cannot have passed an ACTIVE binding,
    and is treated as no identity at all: platform documents only.
    """
    value = event.get("user_id")
    return value if kb_scopes.valid_owner(value) else None


def caller_brand(sub):
    """The brand `sub` is bound to, or None (unbound, malformed, or unreadable).

    A read failure is logged and treated as no brand: the caller still gets the
    platform documents and their own, and loses only their brand's, which is the
    least-privilege direction.
    """
    if not sub:
        return None
    try:
        item = table.get_item(
            Key={"userId": sub, "skillName": BINDING_SORT_KEY}).get("Item") or {}
    except Exception as exc:  # noqa: BLE001
        logger.error("brand binding read failed for %s...: %s", sub[:8], exc)
        return None
    brand = item.get("brand")
    if brand and not kb_scopes.valid_brand(brand):
        logger.warning("binding of %s... names a malformed brand %r; ignored", sub[:8], brand)
        return None
    return brand or None


def handler(event, context):
    """Handle one `query_knowledge_base` call from the AgentCore Gateway.

    Input (the tool's inputSchema):
      - query (str, required): the search query
      - user_id (str): the caller's sub, set by the agent from the verified token
        and re-checked by the Gateway's Cedar binding
    """
    logger.info("KB Query event: %s", json.dumps(event, default=str))

    query = event.get("query", "")
    if not query:
        return {"error": "query parameter is required"}

    kb_id = _get_kb_id()
    if not kb_id:
        return {"error": "Knowledge base not initialized. Ask an administrator to set it up."}

    sub = caller_sub(event)
    brand = caller_brand(sub)
    if sub:
        logger.info("caller sub=%s... brand=%s", sub[:8], brand or "-")
    else:
        logger.warning("no usable user_id; returning platform documents only")
    retrieval_filter = kb_scopes.retrieval_filter(sub, brand)

    try:
        resp = bedrock_runtime.retrieve(
            knowledgeBaseId=kb_id,
            retrievalQuery={"text": query},
            retrievalConfiguration={
                "vectorSearchConfiguration": {
                    "numberOfResults": 5,
                    "filter": retrieval_filter,
                }
            },
        )

        results = []
        for r in resp.get("retrievalResults", []):
            content = r.get("content", {})
            location = r.get("location", {})
            metadata = r.get("metadata", {})
            results.append({
                "text": content.get("text", ""),
                "score": float(r.get("score", 0)),
                "source": location.get("s3Location", {}).get("uri", ""),
                "scope": metadata.get("scope", "unknown"),
            })

        if not results:
            return {"message": "No relevant documents found.", "results": []}

        return {
            "message": f"Found {len(results)} relevant document(s).",
            "results": results,
        }

    except Exception as e:
        logger.error(f"KB query failed: {e}")
        return {"error": f"Knowledge base query failed: {str(e)}"}
