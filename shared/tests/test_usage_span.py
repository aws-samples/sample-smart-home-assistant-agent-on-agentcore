"""The request span carries the caller's brand and sub, and tagging never breaks a turn.

Uses a LOCAL TracerProvider and never installs a global one: the runtime owns the
global provider, and a test that replaced it would be testing a setup production
never has.
"""
import os
import sys
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import usage_span  # noqa: E402

sdk_trace = pytest.importorskip("opentelemetry.sdk.trace")
from opentelemetry.sdk.trace.export import SimpleSpanProcessor  # noqa: E402
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (  # noqa: E402
    InMemorySpanExporter,
)


@pytest.fixture
def tracer():
    exporter = InMemorySpanExporter()
    provider = sdk_trace.TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    yield provider.get_tracer("test"), exporter
    provider.shutdown()


def test_the_request_span_gets_the_brand_and_the_sub(tracer):
    t, exporter = tracer
    with t.start_as_current_span("POST /invocations"):
        assert usage_span.tag_current_span(sub="sub-1", brand="aws-b") is True
    attrs = exporter.get_finished_spans()[0].attributes
    assert attrs[usage_span.USER_ATTRIBUTE] == "sub-1"
    assert attrs[usage_span.BRAND_ATTRIBUTE] == "aws-b"


def test_the_attribute_names_are_the_published_ones():
    """The dashboard and any trace query group by these exact names."""
    assert usage_span.BRAND_ATTRIBUTE == "smarthome.brand"
    assert usage_span.USER_ATTRIBUTE == "smarthome.user"


def test_an_unbound_caller_gets_the_user_but_no_empty_brand(tracer):
    """"" would read as a brand named "" rather than as no brand at all."""
    t, exporter = tracer
    with t.start_as_current_span("req"):
        usage_span.tag_current_span(sub="sub-1", brand="")
    attrs = exporter.get_finished_spans()[0].attributes
    assert usage_span.BRAND_ATTRIBUTE not in attrs
    assert attrs[usage_span.USER_ATTRIBUTE] == "sub-1"


def test_without_an_active_span_nothing_happens():
    assert usage_span.tag_current_span(sub="sub-1", brand="aws-a") is False


def test_nothing_to_set_is_a_no_op(tracer):
    t, _ = tracer
    with t.start_as_current_span("req"):
        assert usage_span.tag_current_span(sub="", brand="") is False


def test_a_missing_opentelemetry_does_not_raise():
    with patch.dict(sys.modules, {"opentelemetry": None}):
        assert usage_span.tag_current_span(sub="sub-1", brand="aws-a") is False


def test_a_span_that_raises_does_not_break_the_turn(tracer):
    t, _ = tracer
    with t.start_as_current_span("req") as span:
        with patch.object(type(span), "set_attribute", side_effect=RuntimeError("boom")):
            assert usage_span.tag_current_span(sub="sub-1", brand="aws-a") is False
