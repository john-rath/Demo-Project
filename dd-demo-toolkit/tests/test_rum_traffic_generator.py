"""
Sensing Hospital RUM traffic generator (docker/traffic_generator): end-of-session
flush. Hermetic: playwright is stubbed and the page is a fake.

Regression (2026-12-07): like the KnitWell shopper, the generator faked a
visibilitychange/pagehide to flush the RUM SDK. The SDK ignores
script-dispatched events, so each session's buffered tail (web vitals, the last
actions) was dropped when the context closed. A real navigation away fires
trusted exit events and the SDK beacons the batch.
"""

import importlib.util
import sys
import types
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / "docker" / "traffic_generator" / "traffic_generator.py"


@pytest.fixture()
def generator(monkeypatch):
    stub = types.ModuleType("playwright.sync_api")
    stub.sync_playwright = lambda: None
    monkeypatch.setitem(sys.modules, "playwright", types.ModuleType("playwright"))
    monkeypatch.setitem(sys.modules, "playwright.sync_api", stub)
    spec = importlib.util.spec_from_file_location("rum_traffic_generator_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Page:
    def __init__(self, calls):
        self.calls = calls

    def goto(self, url, **kw):
        self.calls.append(("goto", url))

    def wait_for_timeout(self, ms):
        self.calls.append(("wait", ms))

    def wait_for_load_state(self, *a, **kw):
        pass

    def hover(self, *a, **kw):
        pass

    def click(self, *a, **kw):
        pass

    def evaluate(self, script, *a):
        self.calls.append(("evaluate", script))

    def close(self):
        self.calls.append(("close",))


def test_flush_leaves_the_page_so_rum_sends_its_buffer(generator):
    calls = []
    generator._flush(_Page(calls))
    assert calls[0] == ("goto", "about:blank")
    assert any(c[0] == "wait" and c[1] >= 1000 for c in calls), "give the beacon time to go out"
    assert not any(c[0] == "evaluate" for c in calls), "synthetic events are ignored by the SDK"


def test_session_leaves_the_portal_before_closing(generator, monkeypatch):
    monkeypatch.setattr(generator, "SESSION_LINGER_SEC", 0)
    calls = []

    class _Ctx:
        def new_page(self):
            return _Page(calls)

        def close(self):
            calls.append(("ctx_close",))

    class _Browser:
        def new_context(self, **kw):
            return _Ctx()

    generator.run_session(_Browser())
    gotos = [c[1] for c in calls if c[0] == "goto"]
    assert gotos == [generator.PORTAL_URL, "about:blank"]
    assert calls.index(("goto", "about:blank")) < calls.index(("ctx_close",))
    assert not any(c[0] == "evaluate" for c in calls)
