"""
Regression tests for full host data on virtual service hosts.

Bug (2026-12-03): in the Infrastructure List ``inventory-01`` (and every other
retail service host) showed blank CPU / IOWait / Load and an empty host-info
panel. ``/api/v1/hosts`` returned ``metrics: {cpu: null, iowait: null,
load: null}`` and empty ``meta``. Those columns read ``system.cpu.idle``,
``system.cpu.iowait`` and ``system.load.norm.15``, but ``host_infra`` only sent
cpu.user, load.1, mem.pct_usable and disk.in_use. The panel (OS, CPU model,
cores, IP) comes from OTel host metadata, which the service resources never
carried.

Fix: ``ServiceHostEmitter`` sends the Agent's core ``system.*`` set from a
stable per-host ``host_profile``; host_infra verticals stamp
``datadog.host.use_as_metadata`` + ``os.*`` / ``host.cpu.*`` / ``host.ip`` on
their service resources and emit the hostmetrics CPU-count metrics per host.
"""

import pytest
from opentelemetry.sdk.metrics.export import MetricExporter, MetricExportResult

from dd_demo_toolkit.config import ConfigLoader
from dd_demo_toolkit.simulator.engine import SimulatorEngine
from dd_demo_toolkit.simulator.host_infra import (
    ServiceHostEmitter,
    host_metadata_metrics,
    host_profile,
    host_resource_attributes,
)


class FakeClient:
    def __init__(self):
        self.series = []

    def submit_series(self, series):
        self.series.extend(series)

    def update_host_tags(self, host, tags, source="user"):
        return {}


class FakeMetricExporter(MetricExporter):
    """Collects OTLP metric batches in memory (no collector)."""

    def __init__(self):
        super().__init__()
        self.batches = []

    def export(self, metrics_data, timeout_millis=10_000, **kwargs):
        self.batches.append(metrics_data)
        return MetricExportResult.SUCCESS

    def force_flush(self, timeout_millis=10_000):
        return True

    def shutdown(self, timeout_millis=30_000, **kwargs):
        pass


@pytest.fixture(scope="module")
def loader():
    return ConfigLoader("verticals")


@pytest.fixture()
def no_keys(monkeypatch):
    monkeypatch.delenv("DD_API_KEY", raising=False)
    monkeypatch.delenv("DD_APP_KEY", raising=False)


def _values(emitter, ticks=1, start=1_000):
    """{host: {metric: value}} from the last of ``ticks`` emits."""
    client = emitter.client
    for i in range(ticks):
        client.series.clear()
        emitter.tick(now=start + 60 * i)
    out = {}
    for s in client.series:
        out.setdefault(s["resources"][0]["name"], {})[s["metric"]] = s["points"][0]["value"]
    return out


def _emitter(services, **kw):
    return ServiceHostEmitter(FakeClient(), "retail", services, **kw)


@pytest.fixture(scope="module")
def retail_services(loader):
    eng = SimulatorEngine.__new__(SimulatorEngine)
    eng.config = loader.load_vertical("retail")
    eng.services = {}
    SimulatorEngine._build_services(eng)
    return eng.services


def test_infra_list_columns_have_their_metrics(retail_services):
    """cpu = 100 - idle, iowait, load = load.norm.15: all present per host."""
    values = _values(_emitter(retail_services))
    assert "inventory-01" in values
    for host, m in values.items():
        busy = m["system.cpu.user"] + m["system.cpu.system"] + m["system.cpu.iowait"]
        assert abs(busy + m["system.cpu.idle"] - 100.0) <= 0.2, host
        assert m["system.cpu.iowait"] > 0
        assert 0 < m["system.load.norm.15"] < 2


def test_values_are_consistent_with_the_host_hardware(retail_services):
    values = _values(_emitter(retail_services), ticks=3)
    for host, m in values.items():
        p = host_profile(host)
        cores = p["logical_cores"]
        assert m["system.cpu.num_cores"] == cores
        assert m["system.load.1"] == pytest.approx(
            m["system.load.norm.1"] * cores, abs=0.005 * cores + 0.01)
        # MiB, like the Agent: Datadog scales system.mem.* x1024^2, so bytes
        # showed 16 GiB hosts as 16 PiB (live, 2026-12-03).
        assert m["system.mem.total"] == p["mem_total"] // 2 ** 20
        assert m["system.mem.total"] in (8192, 16384, 32768)
        assert m["system.mem.used"] + m["system.mem.usable"] == m["system.mem.total"]
        assert m["system.mem.usable"] / m["system.mem.total"] == pytest.approx(
            m["system.mem.pct_usable"], abs=0.01)
        assert m["system.net.bytes_rcvd"] > m["system.net.bytes_sent"] > 0
        assert 0 <= m["system.io.util"] <= 100
        # MiB / byte metrics are whole numbers, percents one decimal.
        for name in ("system.mem.total", "system.mem.used", "system.net.bytes_rcvd"):
            assert m[name] == int(m[name])
        for name in ("system.cpu.user", "system.cpu.idle", "system.io.util"):
            assert m[name] == round(m[name], 1)


def test_load_15_lags_load_1_during_an_incident(retail_services):
    hot = {}
    emitter = _emitter(retail_services, latency_mult=lambda svc: hot.get(svc, 1.0))
    calm = _values(emitter, ticks=1)["checkout-01"]
    hot["checkout-service"] = 4.0
    hot_now = _values(emitter, ticks=6, start=2_000)["checkout-01"]
    assert hot_now["system.load.norm.1"] > calm["system.load.norm.1"] * 1.5
    assert hot_now["system.load.norm.15"] < hot_now["system.load.norm.1"]


def test_host_profile_is_stable_across_restarts():
    assert host_profile("inventory-01") == host_profile("inventory-01")
    profiles = [host_profile(f"svc-{i:02d}") for i in range(12)]
    assert len({p["ip"] for p in profiles}) > 1
    assert len({p["cpu"]["host.cpu.model.name"] for p in profiles}) > 1


def test_host_resource_attributes_fill_the_host_info_panel():
    attrs = host_resource_attributes("inventory-01")
    assert attrs["datadog.host.use_as_metadata"] is True
    assert attrs["os.description"]
    assert attrs["host.cpu.model.name"]
    assert attrs["host.cpu.vendor.id"] in ("GenuineIntel", "AuthenticAMD")
    assert attrs["host.ip"][0].startswith("10.")
    metrics = host_metadata_metrics("inventory-01")
    assert metrics["system.cpu.logical.count"] == 2 * metrics["system.cpu.physical.count"]
    assert metrics["system.cpu.frequency"] % 1_000_000 == 0  # Hz, whole MHz


def test_retail_service_resources_carry_host_metadata(loader, no_keys):
    engine = SimulatorEngine(loader.load_vertical("retail"))
    by_host = {tp.resource.attributes["host.name"]: tp.resource.attributes
               for tp in engine.tracer_providers}
    attrs = by_host["inventory-01"]
    assert attrs["service.name"] == "inventory-availability-api"
    assert attrs["datadog.host.use_as_metadata"] is True
    assert attrs["host.cpu.model.name"] == host_resource_attributes("inventory-01")[
        "host.cpu.model.name"]
    assert tuple(attrs["host.ip"]) == tuple(host_resource_attributes("inventory-01")["host.ip"])
    sim = engine.meter_provider._sdk_config.resource.attributes
    assert sim["host.name"] == "retail-simulator"
    assert sim["datadog.host.use_as_metadata"] is True


def test_other_verticals_are_unchanged(loader, no_keys):
    cfg = loader.load_vertical("finance")
    assert not (cfg.get("host_infra") or {}).get("enabled")
    engine = SimulatorEngine(cfg)
    assert engine.host_meter_providers == []
    for tp in engine.tracer_providers:
        assert "datadog.host.use_as_metadata" not in tp.resource.attributes
        assert "os.description" not in tp.resource.attributes


def test_host_meters_emit_cpu_counts_per_host(loader, no_keys, monkeypatch):
    fake = FakeMetricExporter()
    monkeypatch.setattr("dd_demo_toolkit.utils.otel.OTLPMetricExporter", lambda **kw: fake)
    # Export is off under pytest; the exporter is in-memory, so opt back in.
    monkeypatch.setattr("dd_demo_toolkit.utils.otel.telemetry_export_enabled", lambda: True)
    engine = SimulatorEngine(loader.load_vertical("retail"))
    hosts = {svc.host for svc in engine.services.values()} | {"retail-simulator"}
    assert len(engine.host_meter_providers) == len(hosts)
    for mp in engine.host_meter_providers:
        mp.force_flush()

    seen = {}
    for batch in fake.batches:
        for rm in batch.resource_metrics:
            host = rm.resource.attributes.get("host.name")
            assert rm.resource.attributes.get("datadog.host.use_as_metadata") is True
            for sm in rm.scope_metrics:
                if sm.scope.name != "dd-demo-toolkit.host":
                    continue  # the shared device meter uses the same fake
                for metric in sm.metrics:
                    (point,) = metric.data.data_points
                    seen.setdefault(host, {})[metric.name] = point.value
    assert set(seen) == hosts
    assert seen["inventory-01"] == host_metadata_metrics("inventory-01")
