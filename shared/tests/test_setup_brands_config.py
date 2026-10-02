"""config.js patching for the brand list: idempotent, and keeps every other key."""
import importlib.util
import json
import os

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
spec = importlib.util.spec_from_file_location("setup_brands", os.path.join(REPO, "scripts", "setup-brands.py"))
sb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sb)

BASE = '''window.__CONFIG__ = {
  cognitoUserPoolId: "us-west-2_X",
  cognitoClientId: "abc",
  agentRuntimeArn: "arn:x",
  optimizationDefaultTarget: "smarthome-control"
};
'''
BRANDS = [{"id": "aws-a", "clientId": "abc"}, {"id": "aws-b", "clientId": "def"}]


def _parse(text):
    inner = text[text.index("{"):text.rindex("}") + 1]
    js = []
    for ln in inner.splitlines():
        s = ln.strip()
        if ":" in s and not s.startswith(("{", "}")):
            k, v = s.split(":", 1)
            js.append(f'"{k.strip()}":{v.strip().rstrip(",")}')
    return json.loads("{" + ",".join(js) + "}")


def test_adds_keys_and_keeps_the_rest():
    out = sb.patch_config_text(BASE, {"brands": BRANDS, "cognitoDomain": "d.auth"})
    cfg = _parse(out)
    assert cfg["brands"] == BRANDS and cfg["cognitoDomain"] == "d.auth"
    assert cfg["agentRuntimeArn"] == "arn:x" and cfg["optimizationDefaultTarget"] == "smarthome-control"
    assert out.startswith("window.__CONFIG__ = {") and out.rstrip().endswith("};")


def test_idempotent_and_replaces_existing_values():
    once = sb.patch_config_text(BASE, {"brands": BRANDS, "cognitoDomain": "d.auth"})
    assert sb.patch_config_text(once, {"brands": BRANDS, "cognitoDomain": "d.auth"}) == once
    changed = sb.patch_config_text(once, {"brands": BRANDS[:1], "cognitoDomain": "d.auth"})
    assert _parse(changed)["brands"] == BRANDS[:1]
