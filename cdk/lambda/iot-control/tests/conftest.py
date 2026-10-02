"""pytest config for iot-control.

Every Lambda's entry module is named `index`, and so is every tests/conftest.py.
Importing either by name lets whichever pytest loaded first win for the rest of
the session, so these tests would silently exercise the OTHER Lambda's module.
The fixture below loads index.py by absolute path under a unique module name,
and is exposed as a fixture rather than an importable helper so pytest resolves
it per-directory instead of by module name.
"""
import importlib.util
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
LAMBDA_DIR = os.path.dirname(HERE)
REPO_ROOT = os.path.abspath(os.path.join(LAMBDA_DIR, "..", "..", ".."))

# device_catalog is copied in beside index.py by scripts/01-install-deps.sh;
# fall back to the source of truth so a fresh clone can run the tests.
for path in (LAMBDA_DIR, os.path.join(REPO_ROOT, "shared")):
    if path not in sys.path:
        sys.path.append(path)

os.environ.setdefault("AWS_REGION", "us-west-2")
# The brand lookup refuses without a skills table; tests install a fake one.
os.environ.setdefault("SKILLS_TABLE_NAME", "test-skills")
os.environ.setdefault("IOT_ENDPOINT", "example-ats.iot.us-west-2.amazonaws.com")


@pytest.fixture
def lambda_module():
    """Load THIS directory's index.py under a collision-proof module name."""
    def _load(name):
        spec = importlib.util.spec_from_file_location(
            name, os.path.join(LAMBDA_DIR, "index.py"))
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
        return module
    return _load


class _FakeSkills:
    """The two reads the brand lookup makes on `smarthome-skills`.

    `bindings` is {sub: brandId}, the rows (<sub>, "__brand__"); `registry` is
    {brandId: row}, the rows ("__brand__", <brandId>). `fail` makes every read raise,
    which is what a throttled or unreachable table looks like to the Lambda.
    """

    def __init__(self, bindings=None, registry=None, fail=False):
        self.bindings = dict(bindings or {})
        self.registry = dict(registry or {})
        self.fail = fail
        self.reads = []

    def get_item(self, Key):
        self.reads.append(("get_item", dict(Key)))
        if self.fail:
            raise RuntimeError("skills table unavailable")
        brand = self.bindings.get(Key.get("userId")) if Key.get("skillName") == "__brand__" else None
        if not brand:
            return {}
        return {"Item": {"userId": Key["userId"], "skillName": "__brand__", "brand": brand}}

    def query(self, **kwargs):
        self.reads.append(("query", kwargs))
        if self.fail:
            raise RuntimeError("skills table unavailable")
        return {"Items": [{"userId": "__brand__", "skillName": brand_id, **row}
                          for brand_id, row in self.registry.items()]}


@pytest.fixture
def brand_table():
    """Point a loaded module's brand lookup at a fake skills table.

    Also clears brands.registry's one-minute cache, which would otherwise carry one
    test's registry into the next.
    """
    def _install(module, bindings=None, registry=None, fail=False):
        import brands

        brands._reset_cache_for_tests()
        fake = _FakeSkills(bindings=bindings, registry=registry, fail=fail)
        module._skills_table = lambda: fake
        return fake
    return _install
