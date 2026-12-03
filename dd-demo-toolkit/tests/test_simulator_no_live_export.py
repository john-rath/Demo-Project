"""
Regression: building or ticking a SimulatorEngine in a test must never export
telemetry to a collector.

Before the guard, every local pytest run created OTLP exporters pointed at
localhost:4317, which the live otel-collector publishes. Each test engine then
shipped its untouched device state (range midpoints: flag rollout 50%, feed
freshness 31 min, the same on every brand) into the demo org as host
``retail-simulator``, so per-brand monitors and Bits investigations fired on
all eight brands at once.
"""

import pytest
from opentelemetry.sdk._logs.export import InMemoryLogExporter
from opentelemetry.sdk.metrics.export import MetricExporter, MetricExportResult
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from dd_demo_toolkit.config import ConfigLoader
from dd_demo_toolkit.simulator import llm_obs
from dd_demo_toolkit.simulator.engine import SimulatorEngine
from dd_demo_toolkit.utils import otel


class NullMetricExporter(MetricExporter):
    def export(self, metrics_data, timeout_millis=10_000, **kwargs):
        return MetricExportResult.SUCCESS

    def force_flush(self, timeout_millis=10_000):
        return True

    def shutdown(self, timeout_millis=30_000, **kwargs):
        pass


# Each OTLP exporter the toolkit can build, swapped for an in-memory stand-in.
EXPORTERS = [
    (otel, "OTLPMetricExporter", NullMetricExporter),
    (otel, "OTLPSpanExporter", InMemorySpanExporter),
    (otel, "OTLPLogExporter", InMemoryLogExporter),
    (llm_obs, "OTLPSpanExporter", InMemorySpanExporter),
]


@pytest.fixture()
def created(monkeypatch):
    """Record every OTLP exporter the toolkit constructs (nothing leaves the process)."""
    made = []
    for module, name, stand_in in EXPORTERS:

        def build(*_a, _n=name, _cls=stand_in, **_kw):
            made.append(_n)
            return _cls()

        monkeypatch.setattr(module, name, build)
    monkeypatch.delenv("DD_API_KEY", raising=False)
    monkeypatch.delenv("DD_APP_KEY", raising=False)
    return made


@pytest.fixture()
def retail_engine():
    engines = []

    def build():
        engines.append(SimulatorEngine(ConfigLoader("verticals").load_vertical("retail")))
        return engines[-1]

    yield build
    for engine in engines:
        engine.shutdown()


def test_export_is_off_under_pytest_even_without_sdk_disabled(monkeypatch):
    monkeypatch.delenv("OTEL_SDK_DISABLED", raising=False)
    assert otel.telemetry_export_enabled() is False


def test_retail_engine_builds_no_exporters(created, retail_engine):
    engine = retail_engine()
    engine.tick()
    assert created == []
    assert engine.llm_obs is not None and engine.llm_obs._eval._enabled is False


def test_guard_is_what_stops_export(created, retail_engine, monkeypatch):
    # With the guard lifted the same engine wires exporters, so the test above
    # is not passing vacuously.
    monkeypatch.setattr(otel, "telemetry_export_enabled", lambda: True)
    monkeypatch.setattr(llm_obs, "telemetry_export_enabled", lambda: True)
    retail_engine()
    assert {"OTLPMetricExporter", "OTLPSpanExporter", "OTLPLogExporter"} <= set(created)


def test_empty_endpoint_env_falls_back_to_default(monkeypatch):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "")
    assert otel.otlp_endpoint() == "localhost:4317"
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "otel-collector:4317")
    assert otel.otlp_endpoint() == "otel-collector:4317"
    assert otel.otlp_endpoint("other:4317") == "other:4317"
