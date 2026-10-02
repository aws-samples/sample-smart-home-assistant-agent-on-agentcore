"""Usage attribution on the request's OpenTelemetry span: which brand, which user.

The orchestrator and every sub-agent run under the AgentCore Runtime's own
auto-instrumentation (ADOT, `opentelemetry-instrument`), which already stamps
`session.id` and `service.name`. Neither says WHO the request was for, so a trace
cannot be grouped by brand or by user without a join through the sessions table.
These two attributes put the answer on the span itself:

    smarthome.brand   the verified token's `brand` claim
    smarthome.user    the verified token's `sub` (never the email: users of
                      different brands can share one)

Set on the CURRENT span with `set_attribute`, deliberately not as baggage and not
through a tracer of our own. Baggage propagates to every downstream call (including
third-party A2A agents), and installing a provider here overrides the runtime's and
breaks span export: see agent/agent.py's header. Without an OTel SDK the current
span is a non-recording no-op and nothing happens.

Never raises. Attribution is bookkeeping; a missing or broken OTel install must not
cost the user their turn.

Canonical copy. agent/usage_span.py and a2a-agent-registry/common/usage_span.py are
byte-identical copies (each deployment unit is packaged from its own directory),
held identical by shared/tests/test_usage_span_parity.py.
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

BRAND_ATTRIBUTE = "smarthome.brand"
USER_ATTRIBUTE = "smarthome.user"


def tag_current_span(*, sub: str = "", brand: str = "") -> bool:
    """Put `smarthome.user` / `smarthome.brand` on the active span.

    Returns True when a recording span took the attributes, False otherwise (no
    OTel, no active span, or nothing to set). An empty value is left off rather
    than written as "", so "no brand" stays distinguishable from a brand named "".
    """
    sub = str(sub or "").strip()
    brand = str(brand or "").strip()
    if not sub and not brand:
        return False
    try:
        from opentelemetry import trace
    except Exception:  # noqa: BLE001 - an absent or broken OTel is not our problem
        return False
    try:
        span = trace.get_current_span()
        if span is None or not span.is_recording():
            return False
        if sub:
            span.set_attribute(USER_ATTRIBUTE, sub)
        if brand:
            span.set_attribute(BRAND_ATTRIBUTE, brand)
        return True
    except Exception as exc:  # noqa: BLE001
        logger.debug("could not tag the request span: %s", exc)
        return False
