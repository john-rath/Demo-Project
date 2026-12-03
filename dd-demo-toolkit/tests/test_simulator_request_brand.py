"""Regression: the retail APM services must split by brand, not blend.

Bug (2026-12-03, KnitWell): the ten simulated commerce services carried no
`brand` on spans, logs or retail.app.* metrics (0 of ~8,900 spans/h), so APM
showed one blended pool per service. KnitWell's ask is the opposite: every brand
its own filterable slice. `traces.request_dimensions: [brand]` now stamps a
brand on every request, and an error an incident causes lands on the incident's
brand (express-pay on LOFT), so only LOFT shows the regression in APM.
"""

import random

import pytest
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from dd_demo_toolkit.config import ConfigLoader
from dd_demo_toolkit.simulator.engine import SimulatorEngine

BRANDS = {"ann-taylor", "loft", "talbots", "chicos", "whbm", "soma", "lane-bryant", "haven-well-within"}


def _engine(vertical, monkeypatch):
    monkeypatch.delenv("DD_API_KEY", raising=False)
    monkeypatch.delenv("DD_APP_KEY", raising=False)
    engine = SimulatorEngine(ConfigLoader("verticals").load_vertical(vertical))
    monkeypatch.setattr(engine, "service_loggers", {})
    exporter = InMemorySpanExporter()
    for name in engine.services:
        tp = TracerProvider(resource=Resource.create({"service.name": name}))
        tp.add_span_processor(SimpleSpanProcessor(exporter))
        engine.tracers[name] = tp.get_tracer(name)
    counted = []

    class _Counter:
        def add(self, value, attributes=None):
            counted.append(dict(attributes or {}))

    prefix = engine.env_prefix
    engine.instruments[f"{prefix}.app.requests_total"] = _Counter()
    engine.instruments[f"{prefix}.app.errors_total"] = _Counter()
    return engine, exporter, counted


def test_every_retail_span_and_app_metric_carries_one_brand(monkeypatch):
    random.seed(11)
    engine, exporter, counted = _engine("retail", monkeypatch)
    for _ in range(5):
        for name in engine.services:
            engine._generate_service_trace(name)
    spans = exporter.get_finished_spans()
    assert spans
    assert {s.attributes.get("brand") for s in spans} <= BRANDS
    assert all(s.attributes.get("brand") for s in spans), "a span without brand"
    by_trace = {}
    for s in spans:
        by_trace.setdefault(s.context.trace_id, set()).add(s.attributes["brand"])
    assert all(len(b) == 1 for b in by_trace.values()), "one trace, one brand"
    assert counted and all(c.get("brand") in BRANDS for c in counted)


def test_incident_caused_errors_land_on_the_incident_brand(monkeypatch):
    random.seed(5)
    engine, exporter, _ = _engine("retail", monkeypatch)
    engine.incident_state["retail_express_pay_flag"] = {
        "brand": "loft",
        "app_impact": {"checkout-service": {"error_mult": 40.0, "latency_mult": 1.0}},
    }
    for _ in range(300):
        engine._generate_service_trace("checkout-service")
    roots = [s for s in exporter.get_finished_spans()
             if s.parent is None and s.resource.attributes["service.name"] == "checkout-service"]
    errors = [s for s in roots if s.status.status_code.name == "ERROR"]
    loft = [s for s in errors if s.attributes["brand"] == "loft"]
    assert len(errors) > 50
    # Base-rate errors (about 1%) still land anywhere; the incident's do not.
    assert len(loft) / len(errors) > 0.9


def test_verticals_without_request_dimensions_are_unchanged(monkeypatch):
    random.seed(3)
    engine, exporter, counted = _engine("manufacturing", monkeypatch)
    for name in engine.services:
        engine._generate_service_trace(name)
    assert exporter.get_finished_spans()
    assert not any("brand" in s.attributes for s in exporter.get_finished_spans())
    assert not any("brand" in c for c in counted)


@pytest.mark.parametrize("display,slug", [("LOFT", "loft"), ("Chico's", "chicos"), ("Haven Well Within", "haven-well-within")])
def test_llm_obs_brand_slugs_match_the_brand_tag(display, slug):
    from dd_demo_toolkit.simulator.llm_obs import _RETAIL_BRAND_SLUGS

    assert _RETAIL_BRAND_SLUGS[display] == slug
    assert set(_RETAIL_BRAND_SLUGS.values()) == BRANDS
