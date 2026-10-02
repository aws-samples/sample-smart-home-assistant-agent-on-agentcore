"""In-memory stand-ins for the skills table and a policy engine, for the tests of
shared/tool_grants.py and the two scripts that write tool policies through it.

Only the calls those modules make are implemented, with the behaviour that matters
to them: a policy write settles after a poll, its outcome sticks until the next
write (as a failed attach does), a deleted policy reads back as not found, and a
conditional update refuses when its condition does not hold.
"""
import itertools
import re


class ApiError(Exception):
    def __init__(self, code, msg=""):
        super().__init__(msg or code)
        self.response = {"Error": {"Code": code, "Message": msg or code}}


class FakeTable:
    def __init__(self, items=()):
        self.items = {(i["userId"], i["skillName"]): dict(i) for i in items}
        self.writes = []

    def get_item(self, Key, **_):
        item = self.items.get((Key["userId"], Key["skillName"]))
        return {"Item": dict(item)} if item else {}

    def put_item(self, Item, **_):
        self.writes.append(("put", Item["userId"], Item["skillName"]))
        self.items[(Item["userId"], Item["skillName"])] = dict(Item)

    def delete_item(self, Key, **_):
        self.writes.append(("delete", Key["userId"], Key["skillName"]))
        self.items.pop((Key["userId"], Key["skillName"]), None)

    def scan(self, ExpressionAttributeValues=None, **_):
        sk = (ExpressionAttributeValues or {}).get(":sk")
        return {"Items": [dict(i) for i in self.items.values()
                          if sk is None or i["skillName"] == sk]}

    def query(self, **_):
        return {"Items": [dict(i) for (u, s), i in self.items.items()
                          if u == "__system__" and s.startswith("__tool_")]}

    def _holds(self, item, condition, values):
        for clause in condition.split(" OR "):
            clause = clause.strip()
            m = re.fullmatch(r"attribute_not_exists\((\w+)\)", clause)
            if m and m.group(1) not in item:
                return True
            m = re.fullmatch(r"size\((\w+)\) = (:\w+)", clause)
            if m and len(item.get(m.group(1), ())) == values[m.group(2)]:
                return True
        return False

    def update_item(self, Key, UpdateExpression, ExpressionAttributeValues,
                    ConditionExpression=None, **_):
        key = (Key["userId"], Key["skillName"])
        item = dict(self.items.get(key) or {"userId": key[0], "skillName": key[1]})
        if ConditionExpression and not self._holds(item, ConditionExpression,
                                                   ExpressionAttributeValues):
            raise ApiError("ConditionalCheckFailedException")
        assert UpdateExpression.startswith("SET ")
        for assignment in UpdateExpression[4:].split(","):
            attr, value = (s.strip() for s in assignment.split("="))
            item[attr] = ExpressionAttributeValues[value]
        self.writes.append(("update", key[0], key[1]))
        self.items[key] = item
        return {}

    def system(self, tool, kind):
        sk = f"__tool_policy_{tool}__" if kind == "permit" else f"__tool_block_{tool}__"
        return self.items.get(("__system__", sk))

    def row(self, key):
        return self.items.get((key, "__permissions__"))


class FakeControl:
    """A policy engine. A write stays CREATING/UPDATING/DELETING for `settle_polls`
    reads, then ends ACTIVE unless `outcome[name]` says otherwise."""

    def __init__(self):
        self.policies = {}
        self.calls = []
        self.outcome = {}
        self.settle_polls = 1
        self._ids = itertools.count(1)

    def _settling(self, pid, status):
        p = self.policies[pid]
        final, reasons = self.outcome.get(p["name"], ("ACTIVE", []))
        p["queue"] = [status] * self.settle_polls
        p["final"], p["statusReasons"] = final, reasons

    def create_policy(self, policyEngineId, name, definition, description, validationMode):
        self.calls.append(("create", name))
        pid = f"pol-{next(self._ids)}"
        self.policies[pid] = {"name": name, "statement": definition["cedar"]["statement"],
                              "description": description}
        self._settling(pid, "CREATING")
        return {"policyId": pid, "status": "CREATING"}

    def update_policy(self, policyEngineId, policyId, definition, validationMode):
        self.calls.append(("update", self.policies[policyId]["name"]))
        if self.policies[policyId]["queue"]:
            raise ApiError("ConflictException", "Policy cannot be updated while UPDATING")
        self.policies[policyId]["statement"] = definition["cedar"]["statement"]
        self._settling(policyId, "UPDATING")
        return {}

    def delete_policy(self, policyEngineId, policyId):
        self.calls.append(("delete", self.policies[policyId]["name"]))
        self._settling(policyId, "DELETING")
        self.policies[policyId]["final"] = "GONE"
        return {}

    def get_policy(self, policyEngineId, policyId):
        self.calls.append(("get", policyId))
        p = self.policies.get(policyId)
        if p is None:
            raise ApiError("ResourceNotFoundException")
        if p["queue"]:
            status = p["queue"].pop(0)
        elif p["final"] == "GONE":
            del self.policies[policyId]
            raise ApiError("ResourceNotFoundException")
        else:
            status = p["final"]
        return {"policyId": policyId, "name": p["name"], "status": status,
                "statusReasons": p.get("statusReasons", []) if status.endswith("FAILED") else [],
                "enforcementMode": "ACTIVE",
                "definition": {"cedar": {"statement": p["statement"]}}}

    def list_policies(self, policyEngineId, **_):
        return {"policies": [{"policyId": k, "name": v["name"]}
                             for k, v in self.policies.items()]}

    def get_gateway(self, gatewayIdentifier):
        return {"gatewayArn": f"arn:aws:bedrock-agentcore:us-west-2:1:gateway/{gatewayIdentifier}",
                "policyEngineConfiguration": {
                    "arn": "arn:aws:bedrock-agentcore:us-west-2:1:policy-engine/eng-1"}}

    def writes(self):
        return [c for c in self.calls if c[0] != "get"]

    def by_name(self, name):
        return next((p for p in self.policies.values() if p["name"] == name), None)
