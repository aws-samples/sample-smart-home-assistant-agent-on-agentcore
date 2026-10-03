"""Holds every copy of the support ticket rules byte-identical to shared/support_model.py.

The admin API marks a ticket `with_agent` with `start_handoff` and reads the same
statuses, key prefix and index names the sub-agent writes. A copy that drifted would
let the hand-off route and the sub-agent disagree about what a ticket is — a ticket
the chatbot offers to connect that the route then refuses, or one it never offers.

Whole-file equality: the canonical module carries no body anchor, so the copy is the
file, verbatim. scripts/01-install-deps.sh refreshes it before every deploy.
"""
import os

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
CANONICAL = os.path.join(REPO, "shared", "support_model.py")
COPIES = [os.path.join(REPO, "cdk", "lambda", d, "support_model.py") for d in ("admin-api",)]


@pytest.mark.parametrize("copy_path", COPIES, ids=lambda p: os.path.relpath(p, REPO))
def test_copy_matches_canonical(copy_path):
    if not os.path.exists(copy_path):
        # Gitignored and generated, like the other copies (test_generated_copies_are_current).
        pytest.skip(f"{os.path.relpath(copy_path, REPO)} not generated yet — "
                    "run scripts/01-install-deps.sh")
    with open(copy_path, encoding="utf-8") as copy, open(CANONICAL, encoding="utf-8") as canon:
        assert copy.read() == canon.read(), (
            f"{os.path.relpath(copy_path, REPO)} differs from shared/support_model.py; "
            "copy it again (scripts/01-install-deps.sh does)")
