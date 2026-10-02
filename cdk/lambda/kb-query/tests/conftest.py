"""pytest config for kb-query.

Every Lambda's entry module is named `index`, and so is every tests/conftest.py.
Importing either by name lets whichever pytest loaded first win for the rest of
the session, so these tests would silently exercise the OTHER Lambda's module.
The fixture below loads index.py by absolute path under a unique module name,
and is exposed as a fixture rather than an importable helper so pytest resolves
it per-directory instead of by module name.

kb_scopes is put in sys.modules from THIS directory's copy for the same reason:
the admin API carries a copy of the same name.
"""
import importlib.util
import os
import sys
from unittest.mock import MagicMock

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
LAMBDA_DIR = os.path.dirname(HERE)
REPO_ROOT = os.path.abspath(os.path.join(LAMBDA_DIR, "..", "..", ".."))

os.environ.setdefault("AWS_REGION", "us-west-2")


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, os.path.join(LAMBDA_DIR, filename))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def kb():
    """This directory's index.py, with its table and Bedrock client replaced."""
    saved = sys.modules.get("kb_scopes")
    sys.modules["kb_scopes"] = _load("kb_scopes_kb_query", "kb_scopes.py")
    try:
        module = _load("kb_query_index_under_test", "index.py")
    finally:
        if saved is not None:
            sys.modules["kb_scopes"] = saved
        else:
            sys.modules.pop("kb_scopes", None)
    module.table = MagicMock()
    module.bedrock_runtime = MagicMock()
    module.bedrock_runtime.retrieve.return_value = {"retrievalResults": []}
    return module
