"""
The KnitWell storefront backend continues the RUM browser's trace, so a failed
express-pay checkout in Session Replay opens the backend trace and the failing
payment-orchestrator span. Hermetic: spans go to an in-memory exporter.
"""

import importlib.util
import json
import types
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, StatusCode

STOREFRONT = Path(__file__).parent.parent / "docker" / "knitwell_storefront" / "storefront.py"
STATIC = STOREFRONT.parent / "static"

TRACE_ID = "4bf92f3577b34da6a3ce929d0e0e4736"
PARENT_SPAN_ID = "00f067aa0ba902b7"
TRACEPARENT = f"00-{TRACE_ID}-{PARENT_SPAN_ID}-01"


@pytest.fixture()
def storefront(monkeypatch):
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
def traced(storefront, tmp_path, monkeypatch):
    # LOFT express pay fails every time, as at the peak of the incident.
    (tmp_path / "retail-checkout.json").write_text(
        json.dumps({"phase": "revenue_impact", "brand": "loft", "express_pay_fail_rate": 1.0})
    )
    monkeypatch.setattr(storefront, "STATE_DIR", tmp_path)
    exporter = InMemorySpanExporter()
    assert storefront.setup_tracing(exporter) is True
    return TestClient(storefront.app), exporter


def _by_name(exporter):
    return {s.name: s for s in exporter.get_finished_spans()}


def test_tracing_is_off_under_pytest_without_an_exporter(storefront, monkeypatch):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "otel-collector:4317")
    assert storefront.setup_tracing() is False


def test_failed_express_checkout_continues_the_rum_trace(traced):
    client, exporter = traced
    r = client.post(
        "/api/checkout",
        json={"brand": "loft", "method": "express"},
        headers={"traceparent": TRACEPARENT},
    )
    assert r.status_code == 502

    spans = _by_name(exporter)
    server = spans["POST /api/checkout"]
    payment = spans["payment-orchestrator.authorize"]

    assert server.kind == SpanKind.SERVER
    assert format(server.context.trace_id, "032x") == TRACE_ID
    assert format(server.parent.span_id, "016x") == PARENT_SPAN_ID
    assert server.status.status_code == StatusCode.ERROR
    assert server.attributes["http.response.status_code"] == 502

    assert payment.kind == SpanKind.CLIENT
    assert payment.parent.span_id == server.context.span_id
    assert payment.attributes["peer.service"] == "payment-orchestrator"
    assert payment.status.status_code == StatusCode.ERROR
    (event,) = [e for e in payment.events if e.name == "exception"]
    assert event.attributes["exception.type"].endswith("ExpressPayAuthorizationError")
    assert server.resource.attributes["service.name"] == "knitwell-storefront-api"


def test_sync_recs_handler_span_is_parented_to_the_request(traced):
    # /api/recs is a sync handler, so it runs in the threadpool: the span
    # context must survive the hop.
    client, exporter = traced
    r = client.get("/api/recs?brand=talbots&sku=TB-1", headers={"traceparent": TRACEPARENT})
    assert r.status_code == 200
    spans = _by_name(exporter)
    server, recs = spans["GET /api/recs"], spans["product-recommender.generate"]
    assert format(recs.context.trace_id, "032x") == TRACE_ID
    assert recs.parent.span_id == server.context.span_id
    assert recs.attributes["peer.service"] == "product-recommendation-service"


def test_pages_and_demo_controls_are_not_traced(traced):
    client, exporter = traced
    assert client.get("/healthz").status_code == 200
    assert client.get("/api/demo/status").status_code == 200
    assert exporter.get_finished_spans() == ()


def test_rum_propagates_only_to_the_traced_paths(storefront):
    """index.html's allowedTracingUrls must name exactly TRACED_PATHS."""
    html = (STATIC / "index.html").read_text()
    assert "propagatorTypes: ['tracecontext']" in html
    assert r"/^\/api\/(checkout|recs)$/" in html
    assert set(storefront.TRACED_PATHS) == {"/api/checkout", "/api/recs"}
