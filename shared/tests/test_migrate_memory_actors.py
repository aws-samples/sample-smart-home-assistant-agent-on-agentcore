"""Planning for the Memory actor migration: who moves, and to where."""
import importlib.util
import os
import sys

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(REPO, "shared"))
spec = importlib.util.spec_from_file_location("mma", os.path.join(REPO, "scripts", "migrate-memory-actors.py"))
mma = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mma)


def test_only_pre_brand_users_take_their_email_memory():
    users = [{"sub": "s-a", "email": "x@example.com"},     # AWS-A, existed before brands
             {"sub": "s-b", "email": "x@example.com"},     # AWS-B, same email, federated
             {"sub": "s-c", "email": "c@example.com"}]     # no binding
    bindings = {"s-a": {"brand": "aws-a", "source": "migration"},
                "s-b": {"brand": "aws-b", "source": "federated:AWS-B"}}
    assert mma.plan_users(users, bindings) == [("x_example_com", "aws-a_s-a")]


def test_namespaces_cover_every_strategy_and_rename_the_summary_session():
    pairs = dict(mma.namespace_pairs("x_example_com", "aws-a_s-a", "Epi-1"))
    assert pairs["/users/x_example_com/facts"] == "/users/aws-a_s-a/facts"
    assert pairs["/users/x_example_com/preferences"] == "/users/aws-a_s-a/preferences"
    assert pairs["/summaries/x_example_com/mem-x_example_com"] == "/summaries/aws-a_s-a/mem-aws-a_s-a"
    assert pairs["/strategy/Epi-1/actor/x_example_com/"] == "/strategy/Epi-1/actor/aws-a_s-a/"
    assert len(mma.namespace_pairs("o", "n", "")) == 3
