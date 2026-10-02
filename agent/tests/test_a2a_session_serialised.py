"""Parallel delegations to ONE specialist session run one at a time.

The specialist's runtime session is the orchestrator's turn session, and AgentCore
answers a second concurrent invocation of one session with 409 Conflict. Measured
2026-10-02: four parallel calls to the knowledge specialist, one answer, three 409s.
"""
import threading
import time

from tools import a2a


def _run_parallel(monkeypatch, calls):
    active, peak = {}, {}
    guard = threading.Lock()

    def fake_run_on_loop(coro, timeout=None):
        coro.close()
        key = threading.current_thread().name.rsplit(":", 1)[0]
        with guard:
            active[key] = active.get(key, 0) + 1
            peak[key] = max(peak.get(key, 0), active[key])
        time.sleep(0.05)
        with guard:
            active[key] -= 1
        return "ok"

    monkeypatch.setattr(a2a, "_run_on_loop", fake_run_on_loop)
    monkeypatch.setattr(a2a, "_breaker_open", lambda url: False)
    threads = [threading.Thread(name=f"{ep}:{i}", target=a2a._send_a2a_message,
                                kwargs={"endpoint_url": ep, "message": "q",
                                        "session_id": "s" * 40})
               for i, ep in enumerate(calls)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return peak


def test_calls_to_one_specialist_session_never_overlap(monkeypatch):
    peak = _run_parallel(monkeypatch, ["https://gw/knowledge-qa"] * 4)
    assert peak["https://gw/knowledge-qa"] == 1


def test_different_specialists_still_run_in_parallel(monkeypatch):
    peak = _run_parallel(monkeypatch, ["https://gw/a", "https://gw/b"] * 2)
    assert sum(peak.values()) >= 2
