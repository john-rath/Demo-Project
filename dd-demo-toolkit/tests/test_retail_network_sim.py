"""
Hermetic tests for the retail network simulation (docker/retail_network).

The simulation turns roster.py into snmpsim walks + the Datadog Agent's snmp
check config, so devices land in Network Device Monitoring with native vendor
profiles. These tests pin the invariants that broke (or would silently break)
it while it was built:

* the committed agent conf.yaml is regenerated from the roster (stale file =
  devices missing from NDM, or polled with the wrong community);
* every device gets its own IP outside Docker's dynamic range, and the compose
  network matches the roster;
* LLDP neighbors are symmetric and point at real interfaces (topology map);
* snmprec values never contain the '|' separator (a sysLocation with
  "city | store" corrupted the walk);
* counters integrate from the device's boot time (they were built before
  boot was set and integrated from 1970);
* the variation module's counters are monotonic at the intended average rate;
* profile autofill picks healthy mapping values and respects curated/skip OIDs.
"""

from __future__ import annotations

import importlib
import math
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
NETSIM = REPO / "docker" / "retail_network"
sys.path.insert(0, str(NETSIM))

roster = importlib.import_module("roster")
walkgen = importlib.import_module("walkgen")
profiles = importlib.import_module("profiles")

from dd_demo_toolkit.config import ConfigLoader  # noqa: E402
from dd_demo_toolkit.simulator.engine import SimulatorEngine  # noqa: E402
from dd_demo_toolkit_ui.process_supervisor import ProcessSupervisor  # noqa: E402

AGENT_CONF = REPO / "docker" / "datadog" / "retail-network" / "snmp.yaml"


@pytest.fixture(scope="module")
def estate():
    return roster.build_estate()


def test_device_identity_is_unique(estate):
    for attr in ("ip", "community", "hostname"):
        values = [getattr(d, attr) for d in estate]
        assert len(values) == len(set(values)), f"duplicate {attr}"


def test_ips_sit_in_subnet_outside_docker_dynamic_range(estate):
    import ipaddress

    subnet = ipaddress.ip_network(roster.SUBNET)
    dynamic = ipaddress.ip_network(roster.IPAM_RANGE)
    for d in estate:
        ip = ipaddress.ip_address(d.ip)
        assert ip in subnet and ip not in dynamic, d.hostname


def test_compose_network_matches_roster():
    compose = yaml.safe_load((REPO / "docker-compose.yaml").read_text())
    ipam = compose["networks"]["retail-netsim"]["ipam"]["config"][0]
    assert ipam["subnet"] == roster.SUBNET
    assert ipam["ip_range"] == roster.IPAM_RANGE
    for svc in ("retail-netsim", "datadog-agent-netsim"):
        s = compose["services"][svc]
        assert s["profiles"] == ["retail-network"]
        static = s["networks"]["retail-netsim"]["ipv4_address"]
        assert static.startswith(roster.IPAM_RANGE.rsplit(".", 1)[0] + ".")


def test_committed_agent_conf_is_current(estate):
    assert AGENT_CONF.read_text() == walkgen.render_agent_conf(estate), (
        "regenerate: cd docker/retail_network && "
        "python walkgen.py agent-conf > ../datadog/retail-network/snmp.yaml"
    )
    conf = yaml.safe_load(AGENT_CONF.read_text())
    assert len(conf["instances"]) == len(estate)


def test_agent_tags_reuse_existing_keys(estate):
    allowed = {"brand", "region", "category", "vertical", "dd-demo-toolkit", "team", "device_hostname"}
    for d in estate:
        keys = {t.split(":", 1)[0] for t in roster.agent_tags(d)}
        assert keys <= allowed, keys - allowed


def test_sample_stores_match_simulator_fleet():
    """NDM sample stores sit in the same brand -> region cells as the sim fleet."""
    fleet = SimulatorEngine(ConfigLoader().load_vertical("retail")).fleet
    fleet_regions = {d.location["brand"]: d.location["region"] for d in fleet if d.type == "store_sdwan_edge"}
    stores = {d.brand: d.region for d in roster.build_estate() if d.category == "store_network"}
    assert len(stores) == 8
    for brand, region in stores.items():
        assert brand in fleet_regions
    categories = {d.category for d in fleet}
    assert {"store_network", "corp_datacenter"} <= categories


def test_lldp_links_are_symmetric_and_real(estate):
    for d in estate:
        for local_if, peer, peer_if in d.neighbors:
            d.iface(local_if)
            peer.iface(peer_if)
            assert (peer_if, d, local_if) in peer.neighbors
            li = d.iface(local_if)
            assert li.admin_up and li.oper_up, f"{d.hostname} {local_if} is cabled but down"


def test_counters_integrate_from_device_boot(estate):
    """Regression: counters built before boot was set integrated from 1970."""
    for d in estate:
        assert roster.BOOT_REF - 500 * 86400 < d.boot < roster.BOOT_REF
        for tag, value in d.oids.values():
            if "kind=counter" in value:
                assert f"boot={d.boot}," in value, d.hostname


def test_snmprec_render_is_sorted_and_clean(estate):
    dev = next(d for d in estate if d.hostname == "LOFT1427-FGT01")
    rows = walkgen.build_rows(dev, None)
    text = walkgen.render_snmprec(rows)
    oids = [line.split("|", 1)[0] for line in text.splitlines()]
    assert oids == sorted(oids, key=walkgen.oid_key)
    assert all(line.count("|") == 2 for line in text.splitlines())
    assert rows["1.3.6.1.2.1.1.5.0"] == ("4", "LOFT1427-FGT01")
    assert rows["1.3.6.1.2.1.2.1.0"] == ("2", str(len(dev.interfaces)))
    with pytest.raises(ValueError):
        walkgen.render_snmprec({"1.3.6.1.2.1.1.6.0": ("4", "Estero | FL")})


def test_curated_values_override_standard_rows_and_skip_drops(estate):
    fgt = next(d for d in estate if d.hostname == "LOFT1427-FGT01")
    rows = walkgen.build_rows(fgt, None)
    assert rows["1.3.6.1.2.1.47.1.1.1.1.10.1"][1].startswith("FortiGate-60F ")
    cppm = next(d for d in estate if d.hostname == "ftm-dc1-cppm01")
    assert not any(v[0] == "skip" for v in walkgen.build_rows(cppm, None).values())


# --- variation module ---------------------------------------------------------


def _netsim():
    ns: dict = {}
    exec(compile((NETSIM / "variation" / "netsim.py").read_text(), "netsim.py", "exec"), ns)
    return ns


def test_counter_is_monotonic_at_average_rate():
    ns = _netsim()
    s = {"kind": "counter", "rate": "1000", "amp": "0.7", "peak": "20", "boot": "0", "phase": "0.3", "bits": "64"}
    day = 86400
    samples = [ns["counter_value"](s, t) for t in range(day, 2 * day + 1, 60)]
    assert all(b >= a for a, b in zip(samples, samples[1:]))
    avg_rate = (samples[-1] - samples[0]) / day
    assert math.isclose(avg_rate, 1000, rel_tol=0.01)


def test_counter32_wraps():
    ns = _netsim()
    s = {"kind": "counter", "rate": "10000000", "amp": "0", "boot": "0", "bits": "32"}
    assert ns["counter_value"](s, 10_000) < 2**32


def test_gauge_respects_bounds_and_large_values():
    ns = _netsim()
    bounded = {"base": "95", "amp": "10", "noise": "5", "min": "0", "max": "100"}
    assert all(0 <= ns["gauge_value"](bounded, t) <= 100 for t in range(0, 86400, 900))
    # Counter64-carried gauges (NetApp KB, F5 bytes) must not clamp at 2^32.
    big = {"base": str(40 * 1024**3), "amp": "0", "noise": "0"}
    assert ns["gauge_value"](big, 0) == 40 * 1024**3


# --- profile autofill ---------------------------------------------------------


def _write_profiles(tmp_path: Path) -> Path:
    (tmp_path / "_base.yaml").write_text(
        yaml.safe_dump({"metric_tags": [{"OID": "1.3.6.1.2.1.1.5.0", "symbol": "sysName", "tag": "snmp_host"}]})
    )
    (tmp_path / "vendor.yaml").write_text(
        yaml.safe_dump(
            {
                "extends": ["_base.yaml"],
                "sysobjectid": "1.3.6.1.4.1.99999.1.*",
                "metrics": [
                    {"symbol": {"OID": "1.3.6.1.4.1.99999.2.1.0", "name": "vendorCpuUsage"}},
                    {"symbol": {"OID": "1.3.6.1.4.1.99999.2.2.0", "name": "vendorPsuStatus"},
                     "mapping": {"1": "failed", "2": "ok", "3": "unknown"}},
                    {
                        "table": {"OID": "1.3.6.1.4.1.99999.3", "name": "vendorFanTable"},
                        "symbols": [{"OID": "1.3.6.1.4.1.99999.3.1.2", "name": "vendorFanRpm"}],
                        "metric_tags": [{"tag": "fan", "symbol": {"OID": "1.3.6.1.4.1.99999.3.1.1", "name": "vendorFanName"}}],
                    },
                ],
            }
        )
    )
    return tmp_path


def test_profile_extends_and_autofill(tmp_path):
    prof = profiles.load_profile(str(_write_profiles(tmp_path)), "vendor")
    assert prof.sysobjectids == ["1.3.6.1.4.1.99999.1.*"]
    dev = roster.Device(
        hostname="T-01", ip="10.240.11.250", profile="vendor", sys_object_id="1.3.6.1.4.1.99999.1.7",
        sys_descr="test", location="lab", category="store_network", region="east",
    )
    dev.tables["vendorFanTable"] = 2
    rows = walkgen.build_rows(dev, prof)
    assert rows["1.3.6.1.4.1.99999.2.2.0"] == ("2", "2")  # healthy mapping key, not the first
    assert rows["1.3.6.1.4.1.99999.2.1.0"][0] == "66:netsim"
    assert {"1.3.6.1.4.1.99999.3.1.1.1", "1.3.6.1.4.1.99999.3.1.1.2", "1.3.6.1.4.1.99999.3.1.2.2"} <= set(rows)
    assert walkgen.check_device(dev, prof) == []
    dev.sys_object_id = "1.3.6.1.4.1.12345.1"
    dev.oids["1.3.6.1.4.1.99999.2.2.0"] = ("2", "9")
    problems = walkgen.check_device(dev, prof)
    assert any("sysObjectID" in p for p in problems) and any("mapping" in p for p in problems)


@pytest.mark.parametrize(
    "mapping,expected",
    [
        ({1: "onBattery", 2: "onLine"}, 2),
        ({1: "idle", 6: "established"}, 6),
        ({0: "none", 1: "green", 3: "red"}, 1),
        ({1: "unknown", 2: "normal", 5: "failed"}, 2),
    ],
)
def test_good_mapping_key(mapping, expected):
    assert walkgen.good_mapping_key(mapping) == expected


# --- activation (Makefile parity in the UI) -----------------------------------


@pytest.mark.parametrize(
    "env,expect_net,expect_sf",
    [
        ("DD_DEMO_VERTICAL=retail\n", True, False),
        ("DD_DEMO_VERTICAL=retail\nDD_DEMO_RETAIL_NETWORK=false\nDD_DEMO_RETAIL_STOREFRONT=true\n", False, True),
        ("DD_DEMO_VERTICAL=healthcare\n", False, False),
    ],
)
def test_ui_profiles_follow_env(tmp_path, env, expect_net, expect_sf):
    (tmp_path / ".env").write_text(env)
    args = ProcessSupervisor(project_dir=tmp_path)._profile_args()
    assert ("retail-network" in args) is expect_net
    assert ("retail-storefront" in args) is expect_sf


@pytest.mark.parametrize("vertical,expect", [("retail", False), ("healthcare", True), ("finance", True)])
def test_ey_experiment_runner_stays_out_of_retail(tmp_path, vertical, expect):
    """Regression (2026-12-08): the EY experiment runner had no profile, so a UI
    Start for KnitWell put EY's LLM Obs project into the KnitWell org."""
    (tmp_path / ".env").write_text(f"DD_DEMO_VERTICAL={vertical}\n")
    assert ("ey-experiment" in ProcessSupervisor(project_dir=tmp_path)._profile_args()) is expect
    makefile = (REPO / "Makefile").read_text()
    assert "_EY_PROFILE := $(if $(filter retail,$(_VERTICAL)),,--profile ey-experiment)" in makefile
    assert "$(_EY_PROFILE)" in makefile.split("_LIFECYCLE_PROFILES :=")[1].splitlines()[0]
