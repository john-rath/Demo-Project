"""Regression: simulator service spans must be shaped so Datadog APM computes
trace stats for them.

Bug (2026-12-03, KnitWell retail demo): every APM service page read "No data
for this scope" even though spans were arriving. The engine opened every span
with the OTel default kind (INTERNAL) and no timestamps, so:

- Datadog computed no ``trace.*`` hits/errors/latency stats (those come from
  SERVER / top-level spans), and the service page is built from those stats;
- spans ended in microseconds, so latency would have read ~0ms anyway;
- resources collapsed to ``POST`` / ``GET`` (no ``http.route``).

The engine is shared, so this hit every vertical, not just retail. These tests
drive the real engine with in-memory tracer providers (no network).
"""

import random

import pytest
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)
from opentelemetry.trace import SpanKind

from dd_demo_toolkit.config import ConfigLoader
from dd_demo_toolkit.simulator.engine import SimulatorEngine

# manufacturing has cross-service dependencies on several languages.
VERTICAL = "manufacturing"


@pytest.fixture(scope="module")
def engine():
    return SimulatorEngine(ConfigLoader("verticals").load_vertical(VERTICAL))


@pytest.fixture
def spans(engine, monkeypatch):
    """Swap every service tracer for an in-memory one, run one trace per
    service, and return the finished spans."""
    random.seed(7)
    # The service loggers export over OTLP gRPC; emitting through them starts
    # gRPC threads that make every later forked subprocess print a fork
    # warning (breaks test_ui_supervisor's stdout counts). Stay offline.
    monkeypatch.setattr(engine, "service_loggers", {})
    exporter = InMemorySpanExporter()
    for name in engine.services:
        tp = TracerProvider(resource=Resource.create({"service.name": name}))
        tp.add_span_processor(SimpleSpanProcessor(exporter))
        engine.tracers[name] = tp.get_tracer(name)
    for name in engine.services:
        engine._generate_service_trace(name)
    return exporter.get_finished_spans()


def _svc(span):
    return span.resource.attributes["service.name"]


def test_every_service_emits_a_server_span(engine, spans):
    servers = {_svc(s) for s in spans if s.kind == SpanKind.SERVER}
    assert servers == set(engine.services)


def test_no_internal_spans(spans):
    assert spans
    assert [s.name for s in spans if s.kind == SpanKind.INTERNAL] == []


def test_root_span_duration_matches_simulated_latency(engine, spans):
    roots = [s for s in spans if s.parent is None]
    assert len(roots) == len(engine.services)
    for root in roots:
        op = next(o for o in engine.services[_svc(root)].operations if o.name == root.name)
        duration_ms = (root.end_time - root.start_time) / 1e6
        # Base latency is a floor; the 1% tail jumps to p99.
        assert op.latency_base_ms <= duration_ms <= op.latency_p99_ms + 1


def test_http_spans_carry_route_for_resource_name(spans):
    for s in spans:
        if " " in s.name:
            method, route = s.name.split(" ", 1)
            assert s.attributes["http.request.method"] == method
            assert s.attributes["http.route"] == route


def test_children_nest_inside_parent(spans):
    by_id = {s.context.span_id: s for s in spans}
    for s in spans:
        if s.parent is None:
            continue
        parent = by_id[s.parent.span_id]
        assert parent.start_time <= s.start_time <= s.end_time <= parent.end_time


def test_server_spans_do_not_override_operation_name(spans):
    # Datadog takes the operation from an `operation.name` attribute. Root and
    # inbound SERVER spans must share one operation (http.server.request) or a
    # service's traffic splits across two operations on its APM page.
    servers = [s for s in spans if s.kind == SpanKind.SERVER]
    assert servers
    assert [s.name for s in servers if "operation.name" in s.attributes] == []


def test_cross_service_call_is_client_then_target_server(spans):
    by_id = {s.context.span_id: s for s in spans}
    inbound = [
        s
        for s in spans
        if s.kind == SpanKind.SERVER
        and s.parent is not None
        and by_id[s.parent.span_id].kind == SpanKind.CLIENT
    ]
    assert inbound, "expected at least one cross-service call"
    for server in inbound:
        client = by_id[server.parent.span_id]
        assert _svc(client) != _svc(server)
        assert client.attributes["peer.service"] == _svc(server)
