"""
The KnitWell storefront backend (ddtrace, App & API Protection) continues the
RUM browser's trace, so a failed express-pay checkout in Session Replay opens
the backend trace and the failing payment-orchestrator span.

Hermetic: ddtrace's FastAPI integration is patched only while the storefront
app is built, and a TraceFilter captures every finished trace and then drops
it, so nothing ever reaches an Agent.
"""

import importlib.util
import json
import types
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ddtrace = pytest.importorskip("ddtrace")
from ddtrace.trace import TraceFilter, tracer  # noqa: E402

STOREFRONT = Path(__file__).parent.parent / "docker" / "knitwell_storefront" / "storefront.py"
STATIC = STOREFRONT.parent / "static"

TRACE_ID = "4bf92f3577b34da6a3ce929d0e0e4736"
PARENT_SPAN_ID = "00f067aa0ba902b7"
TRACEPARENT = f"00-{TRACE_ID}-{PARENT_SPAN_ID}-01"


class CaptureAndDrop(TraceFilter):
    """Records finished spans, then drops the trace before the writer."""

    def __init__(self):
        self.spans = []

    def process_trace(self, trace):
        self.spans.extend(trace)
        # Under `pytest --ddtrace` (CI Test Optimization) the test's own span
        # may share the trace: let those through, drop everything else.
        return trace if any(s.span_type == "test" for s in trace) else None


def load_storefront(monkeypatch):
    spec = importlib.util.spec_from_file_location("knitwell_storefront_under_test", STOREFRONT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    # No real waiting: the handlers' latency simulation is irrelevant here.
    async def no_wait(_seconds):
        return None

    monkeypatch.setattr(module, "asyncio", types.SimpleNamespace(sleep=no_wait))
    monkeypatch.setattr(module, "time", types.SimpleNamespace(sleep=lambda _s: None))
    return module


@pytest.fixture()
def storefront(monkeypatch):
    return load_storefront(monkeypatch)


@pytest.fixture()
def traced(monkeypatch, tmp_path):
    """(module, client, captured spans) with ddtrace's FastAPI integration on
    for this test only."""
    from ddtrace.contrib.internal.fastapi.patch import unpatch as unpatch_fastapi
    from ddtrace.contrib.internal.starlette.patch import unpatch as unpatch_starlette

    ddtrace.patch(fastapi=True)
    module = load_storefront(monkeypatch)
    # LOFT express pay fails every time, as at the peak of the incident.
    (tmp_path / "retail-checkout.json").write_text(
        json.dumps({"phase": "revenue_impact", "brand": "loft", "express_pay_fail_rate": 1.0})
    )
    monkeypatch.setattr(module, "STATE_DIR", tmp_path)
    events = []
    monkeypatch.setattr(module, "_track_payment", lambda ok, **md: events.append((ok, md)))
    capture = CaptureAndDrop()
    assert module.setup_tracing(tracer, [capture]) is True
    module.events = events
    try:
        yield module, TestClient(module.app), capture
    finally:
        tracer.configure(trace_processors=[])
        unpatch_fastapi()  # other tests' FastAPI apps stay untraced
        unpatch_starlette()


def _by_name(capture):
    return {s.name: s for s in capture.spans}


def test_tracing_is_off_under_pytest_without_a_tracer(storefront):
    assert storefront.setup_tracing() is False
    assert storefront._tracer is None and storefront._llmobs is None


def test_failed_express_checkout_continues_the_rum_trace(traced):
    module, client, capture = traced
    r = client.post(
        "/api/checkout",
        json={"brand": "loft", "method": "express"},
        headers={"traceparent": TRACEPARENT},
    )
    assert r.status_code == 502

    spans = _by_name(capture)
    server = spans["fastapi.request"]
    payment = spans["payment-orchestrator.authorize"]

    assert server.resource == "POST /api/checkout"
    assert server.get_tag("span.kind") == "server"
    assert format(server.trace_id, "032x") == TRACE_ID
    assert format(server.parent_id, "016x") == PARENT_SPAN_ID
    assert server.error == 1
    assert server.get_tag("http.status_code") == "502"

    assert payment.get_tag("span.kind") == "client"
    assert payment.parent_id == server.span_id
    # Each brand's site is its own service: LOFT's spans ship as loft-storefront-api.
    assert payment.service == "loft-storefront-api"
    assert payment.get_tag("peer.service") == "payment-orchestrator"
    assert payment.get_tag("checkout.method") == "express"
    assert payment.error == 1
    assert payment.get_tag("error.type").endswith("ExpressPayAuthorizationError")
    # Express timeouts are orchestrator failures, not card declines: no AAP event.
    assert module.events == []


def test_sync_recs_handler_span_is_parented_to_the_request(traced):
    # /api/recs is a sync handler, so it runs in the threadpool: the span
    # context must survive the hop.
    _module, client, capture = traced
    r = client.get("/api/recs?brand=talbots&sku=TB-1", headers={"traceparent": TRACEPARENT})
    assert r.status_code == 200
    spans = _by_name(capture)
    server, recs = spans["fastapi.request"], spans["product-recommender.generate"]
    assert format(recs.trace_id, "032x") == TRACE_ID
    assert recs.parent_id == server.span_id
    assert recs.get_tag("peer.service") == "product-recommendation-service"
    assert recs.get_tag("product.sku") == "TB-1"


def test_card_testing_declines_raise_payment_failure_events(traced, monkeypatch):
    module, client, capture = traced
    monkeypatch.setattr(module.random, "random", lambda: 0.0)  # issuer declines
    r = client.post("/api/checkout", json={
        "brand": "chicos", "method": "guest_card", "total": 1.0,
        "card": {"bin": module.TESTED_BINS[0], "last4": "0019", "exp": "08/27"},
    })
    assert r.status_code == 402 and r.json()["error"] == "PaymentDeclined"
    payment = _by_name(capture)["payment-orchestrator.authorize"]
    assert payment.get_tag("payment.outcome") == "declined"
    assert payment.get_tag("card.bin") == module.TESTED_BINS[0]
    ((ok, metadata),) = module.events
    assert ok is False and metadata["card_bin"] == module.TESTED_BINS[0] and metadata["brand"] == "chicos"


def test_health_and_demo_controls_are_dropped(traced):
    _module, client, capture = traced
    assert client.get("/healthz").status_code == 200
    assert client.get("/api/demo/status").status_code == 200
    assert capture.spans == []


def test_rum_propagates_only_to_the_traced_paths(storefront):
    """index.html's allowedTracingUrls must name exactly TRACED_PATHS."""
    html = (STATIC / "index.html").read_text()
    assert "propagatorTypes: ['tracecontext']" in html
    assert r"/^\/api\/(checkout|recs|assistant|product|product\/feedback)$/" in html
    assert set(storefront.TRACED_PATHS) == {"/api/checkout", "/api/recs", "/api/assistant", "/api/product",
                                            "/api/product/feedback"}


def test_rum_service_stays_separate_from_the_api_service(storefront, monkeypatch):
    monkeypatch.setenv("DD_SERVICE", "knitwell-storefront-api")
    js = TestClient(storefront.app).get("/config.js").text
    assert '"service": "knitwell-storefront"' in js


# --- brand separation: every span carries the `brand` span tag --------------


def test_every_span_of_a_request_carries_its_brand(traced):
    _module, client, capture = traced
    client.post("/api/checkout", json={"brand": "loft", "method": "express"}, headers={"traceparent": TRACEPARENT})
    client.get("/api/recs?brand=talbots&sku=TB-1", headers={"traceparent": TRACEPARENT})
    brands = {(s.name, s.resource): s.get_tag("brand") for s in capture.spans}
    assert capture.spans and all(s.get_tag("brand") for s in capture.spans), brands
    checkout = [s for s in capture.spans if s.resource in ("POST /api/checkout", "payment-orchestrator.authorize")]
    recs = [s for s in capture.spans if s.resource in ("GET /api/recs", "product-recommender.generate")]
    assert {s.get_tag("brand") for s in checkout} == {"loft"}, brands
    assert {s.get_tag("brand") for s in recs} == {"talbots"}, brands


def test_brand_comes_from_the_storefront_page_when_the_body_has_none(traced):
    _module, client, capture = traced
    client.get("/chicos/p/chicos-tops-1")  # page load: brand from the path
    client.post("/api/checkout", json={"method": "standard"},
                headers={"referer": "http://storefront:8080/whbm/checkout"})
    roots = {s.resource: s.get_tag("brand") for s in capture.spans if s.name == "fastapi.request"}
    assert roots == {"GET /{path:path}": "chicos", "POST /api/checkout": "whbm"}


def test_junk_brand_values_are_never_tagged(traced):
    _module, client, capture = traced
    client.post("/api/checkout", json={"brand": "' OR '1'='1", "method": "standard"})
    assert {s.get_tag("brand") for s in capture.spans} == {None}


def test_health_checks_are_dropped_even_inside_a_rum_trace(traced):
    _module, client, capture = traced
    client.get("/healthz", headers={"traceparent": TRACEPARENT})
    assert capture.spans == []


def test_aap_blocked_request_keeps_its_brand_from_the_referer(storefront):
    """A request AAP blocks never reaches the handler; AAP records its Referer."""
    from ddtrace.trace import Span

    root = Span("fastapi.request", service="knitwell-storefront-api", resource="POST /api/checkout")
    root.set_tag("http.route", "/api/checkout")
    root.set_tag("appsec.event", "true")
    root.set_tag("http.request.headers.referer", "http://storefront:8080/chicos/checkout")
    child = Span("fastapi.serialize_response", parent_id=root.span_id, trace_id=root.trace_id)
    kept = storefront._drop_noise_filter().process_trace([root, child])
    assert [s.get_tag("brand") for s in kept] == ["chicos", "chicos"]
    assert root.service == "chicos-storefront-api"


def test_rum_continued_traces_still_report_the_storefront_host(storefront, monkeypatch):
    """ddtrace only sets _dd.hostname on brand-new roots; a traceparent-continued
    entry span would otherwise show the Agent's host instead of storefront-web-01."""
    from ddtrace.trace import Span

    monkeypatch.setattr(storefront, "REPORT_HOST", "storefront-web-01")
    root = Span("fastapi.request", parent_id=int(PARENT_SPAN_ID, 16), trace_id=int(TRACE_ID, 16))
    root.set_tag("http.route", "/api/assistant")
    root.set_tag("brand", "soma")
    child = Span("shopping-assistant", parent_id=root.span_id, trace_id=root.trace_id)
    kept = storefront._drop_noise_filter().process_trace([child, root])
    assert root.get_tag("_dd.hostname") == "storefront-web-01"
    assert child.get_tag("_dd.hostname") is None and child.get_tag("brand") == "soma"
    assert kept == [child, root]


def test_checkout_entry_span_carries_the_order_id(traced, monkeypatch):
    """Regression (2026-12-08): the storefront's checkout span is where a web
    order starts; it now carries the same `order.id` as Fabric and the store
    pickup, so `@order.id:KW-...` in APM shows the order from tap to pickup."""
    module, client, capture = traced

    async def fake_order(*_a, **_k):
        return "KW-52DC188F"

    monkeypatch.setattr(module, "_fabric_order", fake_order)
    monkeypatch.setattr(module, "BASELINE_FAIL_RATE", 0.0)
    r = client.post("/api/checkout", json={"brand": "chicos", "method": "standard", "fulfillment": "pickup"},
                    headers={"traceparent": TRACEPARENT})
    assert r.status_code == 200 and r.json()["order_id"] == "KW-52DC188F"
    server = _by_name(capture)["fastapi.request"]
    assert server.get_tag("order.id") == "KW-52DC188F"
    assert server.get_tag("order.fulfillment") == "pickup"


def test_vercel_drain_function_record_links_the_request_trace(traced):
    # The HTTP middleware can't see ddtrace's request span; the handler hands
    # its ids back, so the drain's REPORT line opens the same trace in APM.
    module, client, capture = traced
    module._drain.drain()
    r = client.get("/api/recs?brand=talbots&sku=TB-1", headers={"traceparent": TRACEPARENT,
                                                                 "referer": "http://shop/talbots"})
    assert r.status_code == 200
    server = _by_name(capture)["fastapi.request"]
    assert server.get_tag("vercel.project") == "talbots-storefront"
    assert server.get_tag("vercel.region") in {"iad1", "cle1", "sfo1"}
    lam = [x for x in module._drain.drain() if x["source"] == "lambda"]
    assert lam and lam[-1]["message"].startswith("REPORT")
    assert lam[-1]["traceId"] == TRACE_ID
    assert lam[-1]["spanId"] == format(server.span_id, "016x")


def test_vercel_drain_records_checkouts_whose_brand_is_only_in_the_body(traced):
    # Plain API clients POST /api/checkout with the brand in JSON and no Referer:
    # the middleware can't see it, the handler fills it in for the drain record.
    module, client, capture = traced
    module._drain.drain()
    r = client.post("/api/checkout", json={"brand": "chicos", "method": "standard"},
                    headers={"traceparent": TRACEPARENT})
    assert r.status_code in (200, 402)
    lam = [x for x in module._drain.drain() if x["source"] == "lambda"]
    assert lam and lam[-1]["service"] == "chicos-storefront" and lam[-1]["path"] == "/api/checkout"
    assert lam[-1]["traceId"] == TRACE_ID
    assert _by_name(capture)["fastapi.request"].get_tag("vercel.project") == "chicos-storefront"
