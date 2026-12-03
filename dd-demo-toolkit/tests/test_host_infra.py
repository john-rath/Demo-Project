"""
Regression tests for host tags + system metrics on virtual service hosts.

Bug (2026-12-03): the Infrastructure List filtered by ``team:dd-demo-retail``
showed "No hosts found". Retail's service hosts (``pos-gw-01``, ``payments-01``,
...) existed, created by trace ``host.name``, but had no host tags: the
simulator set ``team`` only as an OTel resource attribute, which lands on
spans/logs, never on the host. With no Agent they had no ``system.*`` metrics
either, so CPU was blank. Device metrics carried no ``host.name`` at all, so
the collector's fallback filed them under ``wm-fleet-simulator``.

Fix: ``simulator/host_infra.ServiceHostEmitter`` (config ``host_infra.enabled``)
PUTs host tags and submits system metrics per host, and the device-metric
resource carries its own ``<vertical>-simulator`` host.
"""

import pytest

from dd_demo_toolkit.config import ConfigLoader
from dd_demo_toolkit.simulator.engine import SimulatorEngine
from dd_demo_toolkit.simulator.host_infra import ServiceHostEmitter
from dd_demo_toolkit.utils.otel import simulator_hostname

SYSTEM_METRICS = {
    "system.cpu.user", "system.cpu.system", "system.cpu.iowait", "system.cpu.idle",
    "system.cpu.num_cores",
    "system.load.1", "system.load.5", "system.load.15",
    "system.load.norm.1", "system.load.norm.5", "system.load.norm.15",
    "system.mem.total", "system.mem.used", "system.mem.usable", "system.mem.pct_usable",
    "system.disk.in_use", "system.net.bytes_rcvd", "system.net.bytes_sent", "system.io.util",
}


class FakeClient:
    def __init__(self, fail_tags_for=()):
        self.series = []
        self.host_tags = {}
        self.fail_tags_for = set(fail_tags_for)

    def submit_series(self, series):
        self.series.extend(series)
        return {"errors": []}

    def update_host_tags(self, host, tags, source="user"):
        assert source == "user"  # STYLE_GUIDE 1.10
        if host in self.fail_tags_for:
            raise RuntimeError("429 rate limited")
        self.host_tags[host] = list(tags)
        return {"host": host, "tags": tags}


@pytest.fixture(scope="module")
def retail_config():
    return ConfigLoader("verticals").load_vertical("retail")


@pytest.fixture()
def offline_engine(retail_config, monkeypatch):
    """Retail engine with host_infra wired to a FakeClient (no network)."""
    fake = FakeClient()
    monkeypatch.setenv("DD_API_KEY", "x" * 32)
    monkeypatch.setenv("DD_APP_KEY", "y" * 40)
    monkeypatch.setattr("dd_demo_toolkit.utils.dd_api.DatadogAPIClient", lambda: fake)
    return SimulatorEngine(retail_config), fake


def _emitter(retail_config, client, **kw):
    services = SimulatorEngine.__new__(SimulatorEngine)
    services.config = retail_config
    services.services = {}
    SimulatorEngine._build_services(services)
    return ServiceHostEmitter(client, "retail", services.services, **kw), services.services


def test_every_service_host_gets_team_and_vertical_host_tags(retail_config):
    client = FakeClient()
    emitter, services = _emitter(retail_config, client)
    for _ in range(3):  # tag budget is 5/cycle; 10 hosts need 2 cycles
        emitter.tick(now=emitter._last_emit + 60)

    expected_hosts = {s.host for s in services.values()}
    assert {"pos-gw-01", "payments-01", "recs-01"} <= expected_hosts
    assert set(client.host_tags) == expected_hosts
    for host, tags in client.host_tags.items():
        assert "team:dd-demo-retail" in tags
        assert "vertical:retail" in tags
        assert "dd-demo-toolkit:true" in tags
        assert any(t.startswith("service:") for t in tags)


def test_system_metrics_attach_to_each_host_with_sane_precision(retail_config):
    client = FakeClient()
    emitter, services = _emitter(retail_config, client)
    sent, _ = emitter.tick(now=1_000)

    assert sent == len(services) * len(SYSTEM_METRICS)
    by_host = {}
    for s in client.series:
        assert s["type"] == 3
        (res,) = s["resources"]
        assert res["type"] == "host"
        by_host.setdefault(res["name"], set()).add(s["metric"])
        value = s["points"][0]["value"]
        assert value == round(value, 2)  # no long float tails
        if s["metric"].startswith("system.cpu.") and s["metric"] != "system.cpu.num_cores":
            assert 0.0 <= value <= 100.0
        if s["metric"] in ("system.mem.pct_usable", "system.disk.in_use"):
            assert 0.0 <= value <= 1.0
    assert all(metrics == SYSTEM_METRICS for metrics in by_host.values())


def test_emit_is_throttled_and_failed_tags_retry(retail_config):
    client = FakeClient(fail_tags_for={"pos-gw-01"})
    emitter, _ = _emitter(retail_config, client, min_interval_sec=10)

    assert emitter.tick(now=1_000)[0] > 0
    assert emitter.tick(now=1_005) == (0, len(emitter._tagged))  # inside interval
    emitter.tick(now=1_020)
    emitter.tick(now=1_040)
    assert "pos-gw-01" not in client.host_tags

    client.fail_tags_for.clear()
    emitter.tick(now=1_060)
    assert "pos-gw-01" in client.host_tags


def test_incident_latency_raises_host_cpu(retail_config):
    hot = {"checkout-service": 4.0}
    client = FakeClient()
    emitter, _ = _emitter(retail_config, client, latency_mult=lambda svc: hot.get(svc, 1.0))
    healthy = []
    degraded = []
    for i in range(30):
        client.series.clear()
        emitter.tick(now=1_000 + 60 * i)
        for s in client.series:
            if s["metric"] == "system.cpu.idle":  # the CPU column is 100 - idle
                v = 100 - s["points"][0]["value"]
                (degraded if s["resources"][0]["name"] == "checkout-01" else healthy).append(v)
    base = emitter.hosts["checkout-01"]["cpu_base"]
    assert sum(degraded) / len(degraded) > base * 1.8


def test_retail_engine_enables_host_infra_including_simulator_host(offline_engine):
    engine, fake = offline_engine
    assert engine.host_infra is not None
    assert "retail-simulator" in engine.host_infra.hosts

    engine.tick()
    hosts = {s["resources"][0]["name"] for s in fake.series}
    assert {"retail-simulator", "pos-gw-01", "checkout-01"} <= hosts


def test_unresolved_op_reference_disables_host_infra(retail_config, monkeypatch):
    monkeypatch.setenv("DD_API_KEY", "op://Employee/dd-demo/api-key")
    monkeypatch.setenv("DD_APP_KEY", "op://Employee/dd-demo/app-key")
    monkeypatch.setattr(
        "dd_demo_toolkit.utils.dd_api.DatadogAPIClient",
        lambda: pytest.fail("must not build a client from op:// literals"),
    )
    assert SimulatorEngine(retail_config).host_infra is None


def test_host_infra_is_off_unless_configured(monkeypatch):
    monkeypatch.setattr(
        "dd_demo_toolkit.utils.dd_api.DatadogAPIClient",
        lambda: pytest.fail("host_infra must default off"),
    )
    cfg = {
        "vertical": {"name": "t", "display_name": "Test", "env_prefix": "test"},
        "services": [{"name": "svc", "host": "svc-01", "language": "go",
                      "operations": [{"name": "GET /", "latency_base_ms": 5,
                                      "latency_p99_ms": 9, "error_rate": 0.0}]}],
    }
    assert SimulatorEngine(cfg).host_infra is None


@pytest.mark.parametrize("vertical,expected", [
    ("retail", "retail-simulator"),
    ("waste_management", "waste-management-simulator"),  # RFC1123: no underscores
])
def test_simulator_hostname_is_rfc1123(vertical, expected):
    assert simulator_hostname(vertical) == expected


def test_device_metrics_carry_their_own_host(retail_config, monkeypatch):
    monkeypatch.delenv("DD_API_KEY", raising=False)
    monkeypatch.delenv("DD_APP_KEY", raising=False)
    engine = SimulatorEngine(retail_config)
    attrs = engine.meter_provider._sdk_config.resource.attributes
    assert attrs["host.name"] == "retail-simulator"
