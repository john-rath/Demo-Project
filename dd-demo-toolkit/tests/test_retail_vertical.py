"""
Regression tests for the retail vertical's simulation contract.

`dd-demo validate` lints the deployable assets but never loads config.yaml
through ConfigLoader or runs the cascade plugin, so the failure modes below
(fleet placement, plugin isolation, clamp-flattened excursions, fractional
counters, the wrong LLM library) would all validate clean and only show up on
stage.

Hermetic and offline: builds the engine in-process and drives the plugin
directly against the fleet — never touches the Datadog API or a container.
"""

import importlib.util
import itertools
import socket
import urllib.error
from pathlib import Path

import pytest

from dd_demo_toolkit.config import ConfigLoader
from dd_demo_toolkit.simulator.engine import SimulatorEngine

VERTICAL = "retail"
PREFIX = "retail."
PLUGIN_PATH = (
    Path(__file__).parent.parent
    / "verticals"
    / VERTICAL
    / "plugins"
    / "express_pay_flag_regression.py"
)
SUPPORTED_LANGUAGES = {"java", "dotnet", "python", "go", "swift"}
PER_BRAND_TYPES = {
    "oms_node",
    "rec_engine_node",
    "ai_gateway_node",
    "data_pipeline",
    "release_pipeline",
    "cloud_cost_feed",
}
BRAND_REGION_TYPES = {
    "web_storefront",
    "mobile_app",
    "pos_store_cluster",
    "pos_lane",
    "payment_terminal",
    "mobile_pos",
    "rfid_reader",
    "store_sdwan_edge",
    "store_wifi",
}
# Corporate data-center platforms belong to no brand (config `location:` override).
DATACENTER_CATEGORY = "corp_datacenter"


@pytest.fixture(scope="module")
def config():
    return ConfigLoader("verticals").load_vertical(VERTICAL)


@pytest.fixture()
def engine(config, monkeypatch):
    # Retail enables host_infra (REST API); keep these tests offline even when
    # the shell has real keys exported.
    monkeypatch.delenv("DD_API_KEY", raising=False)
    monkeypatch.delenv("DD_APP_KEY", raising=False)
    return SimulatorEngine(config)


@pytest.fixture()
def plugin_cls():
    spec = importlib.util.spec_from_file_location("retail_express_pay", PLUGIN_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.ExpressPayFlagRegression


def _iter_metrics(config):
    for cat in config["device_categories"].values():
        for device in cat["devices"]:
            for metric in device.get("metrics", []):
                yield device, metric


def _ranges(config):
    return {m["name"]: tuple(m["range"]) for _d, m in _iter_metrics(config)}


def test_every_service_can_actually_emit(config):
    for svc in config["services"]:
        assert svc["language"] in SUPPORTED_LANGUAGES, svc["name"]
        assert svc["operations"], f"{svc['name']} has no operations"
        for dep in svc.get("dependencies") or []:
            assert dep.get("operation"), f"{svc['name']} → {dep['service']} has no operation"


def test_metrics_are_namespaced_ranged_and_counters_exact(config):
    for device, metric in _iter_metrics(config):
        name = metric["name"]
        assert name.startswith(PREFIX), name
        lo, hi = metric["range"]
        assert lo < hi, f"{name} has a degenerate range"
        assert "drift" in metric, f"{name} relies on the engine's default drift"
        if metric["type"] == "counter":
            # Counters add their state each tick: drift or a fractional
            # midpoint would emit fractional orders/transactions.
            assert metric["drift"] == 0, f"{name} on {device['type']} drifts"
            assert (lo + hi) % 2 == 0, f"{name} has a fractional midpoint"


def test_no_environment_scale(config):
    assert "environment_scale" not in config


def test_fleet_covers_every_brand_and_region(engine, config):
    brands = set(config["locations"]["dimensions"][0]["values"])
    regions = set(config["locations"]["dimensions"][1]["values"])
    by_type = {}
    for device in engine.fleet:
        # Shared across all brands by design: the data centers and the
        # cross-brand model eval set (one node per candidate model).
        if device.category == DATACENTER_CATEGORY or device.type == "rec_eval_node":
            assert "brand" not in device.location, device.type
            continue
        key = (device.type, device.model)
        by_type.setdefault(key, set()).add((device.location["brand"], device.location["region"]))

    for (dtype, model), placements in by_type.items():
        if dtype in BRAND_REGION_TYPES:
            assert placements == set(itertools.product(brands, regions)), (dtype, model)
        elif dtype in PER_BRAND_TYPES:
            assert {b for b, _ in placements} == brands, (dtype, model)


def _run_cascade(engine, plugin):
    """Run one full incident and capture per-phase aggregates."""
    plugin._ticks_until_next = 1
    samples = []
    for tick in range(plugin.EVENT_TICKS + 4):
        plugin.on_tick(tick, engine.fleet, engine)
        for device in engine.fleet:
            engine._update_device(device)  # drift + clamp, as the engine does
        state = engine.incident_state.get("retail_express_pay_flag")
        samples.append((state["phase"] if state else "normal", dict(state or {}), _snapshot(engine)))
    return samples


def _snapshot(engine):
    snap = {}
    for device in engine.fleet:
        if device.type in ("web_storefront", "mobile_app"):
            key = (device.location["brand"], device.type)
            agg = snap.setdefault(key, {"orders": 0.0, "failures": 0.0, "conv": []})
            agg["orders"] += device.state["retail.checkout.orders_total"]
            agg["failures"] += device.state["retail.checkout.failures_total"]
            agg["conv"].append(device.state["retail.storefront.conversion_rate_pct"])
        elif device.type == "release_pipeline":
            snap[(device.location["brand"], "flag")] = device.state["retail.sdlc.flag_rollout_pct"]
    return snap


def _fail_rate(agg):
    total = agg["orders"] + agg["failures"]
    return agg["failures"] / total if total else 0.0


def test_cascade_is_isolated_to_loft_web_and_recovers(engine, plugin_cls):
    samples = _run_cascade(engine, plugin_cls())
    phases = [p for p, _s, _snap in samples]
    for expected in ("flag_ramp", "checkout_errors", "revenue_impact", "rollback"):
        assert expected in phases

    peak = [snap for phase, _s, snap in samples if phase == "revenue_impact"]
    loft_web_fail = sum(_fail_rate(s[("loft", "web_storefront")]) for s in peak) / len(peak)
    loft_web_conv = sum(sum(s[("loft", "web_storefront")]["conv"]) / 3 for s in peak) / len(peak)
    assert loft_web_fail > 0.2, "LOFT web checkout failures never climbed"
    assert loft_web_conv < 2.0, "LOFT web conversion never dropped"

    # Everything else (LOFT app and every other brand) stays at baseline. The
    # failure rate is judged over the whole peak window, as a monitor would: a
    # single 15s sample is ~35 orders at a 1% fail rate, so across ~15 brand x
    # channel groups and every peak tick, some sample hits 10% by chance alone.
    window = {}
    for snap in peak:
        for key, agg in snap.items():
            if key[1] == "flag" or key == ("loft", "web_storefront"):
                continue
            tot = window.setdefault(key, {"orders": 0.0, "failures": 0.0})
            tot["orders"] += agg["orders"]
            tot["failures"] += agg["failures"]
            assert min(agg["conv"]) > 2.0, key
    for key, tot in window.items():
        assert _fail_rate(tot) < 0.05, key
    for snap in peak:
        # Only LOFT got the flag.
        assert snap[("loft", "flag")] == 50
        assert all(v == 0 for (b, c), v in snap.items() if c == "flag" and b != "loft")

    phase, state, final = samples[-1]
    assert phase == "normal" and not state
    assert _fail_rate(final[("loft", "web_storefront")]) < 0.1
    assert final[("loft", "flag")] == 0


def test_cascade_publishes_app_impact_only_while_active(engine, plugin_cls):
    samples = _run_cascade(engine, plugin_cls())
    ramp = [s for p, s, _ in samples if p == "flag_ramp"]
    peak = [s for p, s, _ in samples if p == "revenue_impact"]
    # Silent ramp: the flag moves before any app symptom.
    assert all(s["app_impact"]["checkout-service"]["error_mult"] == 1.0 for s in ramp)
    assert all(s["app_impact"]["checkout-service"]["error_mult"] > 20 for s in peak)


def test_cascade_writes_integers_inside_config_ranges(engine, plugin_cls, config):
    """Plugin values outside a metric's range get clamped flat (STYLE_GUIDE
    §9.6); fractional counters are spurious precision."""
    ranges = _ranges(config)
    plugin = plugin_cls()
    plugin._ticks_until_next = 1
    owned = (
        plugin.ORDERS_METRIC,
        plugin.FAILURES_METRIC,
        plugin.CONV_METRIC,
        plugin.ABANDON_METRIC,
        plugin.LCP_METRIC,
        plugin.FLAG_METRIC,
    )
    for tick in range(plugin.EVENT_TICKS):
        plugin.on_tick(tick, engine.fleet, engine)
        for device in engine.fleet:
            for metric in owned:
                if metric not in device.state:
                    continue
                value = device.state[metric]
                lo, hi = ranges[metric]
                assert lo <= value <= hi, f"{metric}={value} outside {ranges[metric]}"
                if metric.endswith("_total"):
                    assert value == int(value), f"{metric}={value} is fractional"


def test_llm_obs_uses_retail_recommender_library(engine):
    from dd_demo_toolkit.simulator import llm_obs

    assert engine.llm_obs is not None
    assert engine.llm_obs.ml_app == "product-recommender"
    assert llm_obs.SCENARIOS is llm_obs.RETAIL_SCENARIOS
    assert engine.rum is None, "hospitality-themed RUM emitter must stay off for retail"


def _load_plugin(filename, cls_name):
    path = PLUGIN_PATH.parent / filename
    spec = importlib.util.spec_from_file_location(f"retail_{cls_name}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return getattr(module, cls_name)


def _drive(engine, plugin, state_key, ticks):
    plugin._ticks_until_next = 1
    for tick in range(ticks):
        plugin.on_tick(tick, engine.fleet, engine)
        for device in engine.fleet:
            engine._update_device(device)
        state = engine.incident_state.get(state_key)
        yield state["phase"] if state else "normal"


def _metric(engine, dtype, brand, metric, model=None):
    return [
        d.state[metric]
        for d in engine.fleet
        if d.type == dtype and d.location["brand"] == brand and (model is None or d.model == model)
    ]


def test_stale_inventory_cascade_is_isolated_to_talbots(engine):
    plugin = _load_plugin("stale_inventory_recs.py", "StaleInventoryRecs")()
    peak_oos, peak_fresh, trough_lift, other_lift = [], [], [], []
    for phase in _drive(engine, plugin, "retail_stale_inventory_recs", plugin.EVENT_TICKS + 3):
        if phase == "lift_collapse":
            peak_oos += _metric(engine, "rec_engine_node", "talbots", plugin.OOS_METRIC)
            peak_fresh += _metric(engine, "data_pipeline", "talbots", plugin.FRESHNESS_METRIC, "inventory-feed")
            trough_lift += _metric(engine, "rec_engine_node", "talbots", plugin.LIFT_METRIC)
            for brand in ("loft", "chicos", "soma"):
                other_lift += _metric(engine, "rec_engine_node", brand, plugin.LIFT_METRIC)
                assert max(_metric(engine, "data_pipeline", brand, plugin.FRESHNESS_METRIC)) < 15
    assert min(peak_oos) > 15, "out-of-stock share never crossed the monitor threshold"
    assert min(peak_fresh) > 20, "inventory feed never breached its freshness SLO"
    assert sum(trough_lift) / len(trough_lift) < 5, "lift never fell below target"
    assert min(other_lift) > 8, "another brand's lift moved"
    # Recovered: back at baseline.
    assert _metric(engine, "rec_engine_node", "talbots", plugin.OOS_METRIC)[0] < 6


def test_card_testing_cascade_is_isolated_to_chicos(engine):
    plugin = _load_plugin("card_testing_attack.py", "CardTestingAttack")()
    attack_cards, attack_declines, blocked_declines = [], [], []
    for phase in _drive(engine, plugin, "retail_card_testing_attack", plugin.EVENT_TICKS + 3):
        cards = _metric(engine, "waf_edge_node", "chicos", plugin.CARD_METRIC)[0]
        decline = _metric(engine, "waf_edge_node", "chicos", plugin.DECLINE_METRIC)[0]
        assert cards == int(cards), "card-testing counter is fractional"
        if phase == "attack":
            attack_cards.append(cards)
            attack_declines.append(decline)
        elif phase == "blocked":
            blocked_declines.append(decline)
        for brand in ("loft", "talbots", "soma"):
            assert _metric(engine, "waf_edge_node", brand, plugin.CARD_METRIC)[0] < 10
    # 5-minute monitor window is 20 ticks; the attack must clear 1,500.
    assert sum(attack_cards[-4:]) * 5 > 1500
    assert max(attack_declines) > 20 and max(blocked_declines) < 8


def test_retail_plugins_are_temporally_bifurcated():
    """STYLE_GUIDE §9.3: each later plugin starts ≥50 ticks after, and idles
    ≥30 ticks longer than, the one before it."""
    flag = _load_plugin("express_pay_flag_regression.py", "ExpressPayFlagRegression")()
    recs = _load_plugin("stale_inventory_recs.py", "StaleInventoryRecs")()
    cards = _load_plugin("card_testing_attack.py", "CardTestingAttack")()
    assert recs._ticks_until_next - flag._ticks_until_next >= 50
    assert cards._ticks_until_next - recs._ticks_until_next >= 50


def test_plugins_publish_state_for_the_real_storefront(engine, tmp_path, monkeypatch):
    """The storefront reads this file; its shape is the contract."""
    import json

    spec = importlib.util.spec_from_file_location("retail_express_pay_state", PLUGIN_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "CASCADE_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(module, "CHECKOUT_STATE_FILE", str(tmp_path / "retail-checkout.json"))
    plugin = module.ExpressPayFlagRegression()
    plugin._ticks_until_next = 1
    for tick in range(plugin.FLAG_RAMP_TICKS + plugin.CHECKOUT_ERRORS_TICKS + 2):
        plugin.on_tick(tick, engine.fleet, engine)
    payload = json.loads((tmp_path / "retail-checkout.json").read_text())
    assert payload["brand"] == "loft" and payload["flag"] == "express-pay-v2"
    assert payload["phase"] == "revenue_impact"
    assert payload["flag_rollout_pct"] == 50 and payload["express_pay_fail_rate"] > 0.5


@pytest.mark.parametrize(
    "filename,cls_name,key",
    [
        ("express_pay_flag_regression.py", "ExpressPayFlagRegression", "express-pay"),
        ("stale_inventory_recs.py", "StaleInventoryRecs", "stale-inventory"),
        ("card_testing_attack.py", "CardTestingAttack", "card-testing"),
    ],
)
def test_incident_fires_on_demand_in_manual_mode(engine, tmp_path, monkeypatch, filename, cls_name, key):
    """Demo prep can't wait on idle timers: in manual mode nothing auto-starts,
    and a trigger file starts the incident on the very next tick."""
    from dd_demo_toolkit.simulator import plugins as plugin_base

    monkeypatch.setenv("DD_DEMO_INCIDENT_MODE", "manual")
    monkeypatch.setattr(plugin_base, "CASCADE_STATE_DIR", str(tmp_path))
    plugin = _load_plugin(filename, cls_name)()
    plugin._ticks_until_next = 1  # would auto-start immediately in auto mode
    for tick in range(5):
        plugin.on_tick(tick, engine.fleet, engine)
    assert plugin._active_tick is None, "manual mode auto-started an incident"

    (tmp_path / f"trigger-{key}").touch()
    plugin.on_tick(5, engine.fleet, engine)
    assert plugin._active_tick == 0, "trigger did not start the incident"
    assert not (tmp_path / f"trigger-{key}").exists(), "trigger file was not consumed"


def test_trigger_during_active_incident_is_consumed_not_queued(engine, tmp_path, monkeypatch):
    from dd_demo_toolkit.simulator import plugins as plugin_base

    monkeypatch.setattr(plugin_base, "CASCADE_STATE_DIR", str(tmp_path))
    plugin = _load_plugin("express_pay_flag_regression.py", "ExpressPayFlagRegression")()
    plugin._ticks_until_next = 1
    plugin.on_tick(0, engine.fleet, engine)
    (tmp_path / "trigger-express-pay").touch()
    plugin.on_tick(1, engine.fleet, engine)
    assert plugin._active_tick == 1 and not (tmp_path / "trigger-express-pay").exists()


ROTATION = "loft,ann-taylor,whbm,soma,lane-bryant"


def _rotating_plugin(tmp_path, monkeypatch, rotation=ROTATION):
    """The express-pay plugin with a rotation, a fake clock and its state in tmp_path."""
    from dd_demo_toolkit.simulator import plugins as plugin_base

    monkeypatch.setenv("DD_DEMO_INCIDENT_MODE", "manual")
    monkeypatch.setenv("RETAIL_EXPRESS_PAY_ROTATION", rotation)
    monkeypatch.setenv("RETAIL_EXPRESS_PAY_INTERVAL_MIN", "20")
    monkeypatch.setattr(plugin_base, "CASCADE_STATE_DIR", str(tmp_path))
    spec = importlib.util.spec_from_file_location("retail_express_pay_rotation", PLUGIN_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "CASCADE_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(module, "CHECKOUT_STATE_FILE", str(tmp_path / "retail-checkout.json"))
    plugin = module.ExpressPayFlagRegression()
    clock = {"t": 0.0}
    plugin._now = lambda: clock["t"]
    return plugin, clock


SLOT = 20 * 60
BASE = 1_800_000_000 // SLOT * SLOT  # a slot boundary


def test_rotation_fires_on_the_clock_on_each_brand_in_turn(engine, tmp_path, monkeypatch):
    """The user's ask (2026-12-07): the same express-pay regression recurs on a
    different brand every 20 minutes, in succession, with nobody triggering it."""
    plugin, clock = _rotating_plugin(tmp_path, monkeypatch)
    brands = ROTATION.split(",")
    started = []
    for n in range(6):
        clock["t"] = BASE + n * SLOT - 30  # just before the slot: nothing yet
        plugin.on_tick(0, engine.fleet, engine)
        assert plugin._active_tick is None, "started before its slot"
        for k in range(plugin.EVENT_TICKS + 2):  # the run, 15s ticks, all inside one slot
            clock["t"] = BASE + n * SLOT + 15 * k
            plugin.on_tick(k, engine.fleet, engine)
            if k == 0:
                assert plugin._active_tick == 0, f"slot {n} did not start on the clock"
                started.append(plugin._target)
        assert plugin._active_tick is None, "the run outlived its slot"
    slot0 = BASE // SLOT
    assert started == [brands[(slot0 + n) % len(brands)] for n in range(6)]
    assert set(started) == set(brands), "every brand gets its turn"


def test_rotation_runs_once_per_slot_and_never_off_the_clock(engine, tmp_path, monkeypatch):
    plugin, clock = _rotating_plugin(tmp_path, monkeypatch)
    # A (re)start 7 minutes into a slot waits for the next slot instead of firing late.
    clock["t"] = BASE + 7 * 60
    for _ in range(5):
        plugin.on_tick(0, engine.fleet, engine)
    assert plugin._active_tick is None
    # A manual run still going when the next slot opens: that slot is skipped, not queued.
    (tmp_path / "trigger-express-pay").write_text("")
    plugin.on_tick(0, engine.fleet, engine)
    assert plugin._target == "loft", "an unnamed trigger defaults to LOFT"
    clock["t"] = BASE + SLOT + 10
    plugin.on_tick(1, engine.fleet, engine)
    assert plugin._active_tick == 1, "the running incident restarted"
    plugin._active_tick = None  # it ends inside the grace window
    clock["t"] = BASE + SLOT + 40
    plugin.on_tick(2, engine.fleet, engine)
    assert plugin._active_tick is None, "a busy slot was replayed back to back"


def test_rotation_pauses_with_the_off_file_and_with_an_empty_list(engine, tmp_path, monkeypatch):
    plugin, clock = _rotating_plugin(tmp_path, monkeypatch)
    (tmp_path / "express-pay-rotation-off").touch()
    clock["t"] = BASE + 5
    plugin.on_tick(0, engine.fleet, engine)
    assert plugin._active_tick is None
    (tmp_path / "express-pay-rotation-off").unlink()
    plugin.on_tick(1, engine.fleet, engine)
    assert plugin._active_tick == 0, "resumed inside the same slot's grace window"

    plugin, clock = _rotating_plugin(tmp_path, monkeypatch, rotation="")
    clock["t"] = BASE + 5
    for _ in range(3):
        plugin.on_tick(0, engine.fleet, engine)
    assert plugin._active_tick is None


def test_manual_trigger_can_name_its_brand(engine, tmp_path, monkeypatch):
    plugin, clock = _rotating_plugin(tmp_path, monkeypatch, rotation="")
    clock["t"] = BASE + 7 * 60
    (tmp_path / "trigger-express-pay").write_text("soma\n")
    plugin.on_tick(0, engine.fleet, engine)
    assert plugin._active_tick == 0 and plugin._target == "soma"
    assert not (tmp_path / "trigger-express-pay").exists()


def test_rotated_incident_lands_on_its_brand_only(engine, tmp_path, monkeypatch):
    """Keep brands separate: a Soma run moves Soma's web checkout, flag and app
    errors, and the storefront's state file names Soma; LOFT stays at baseline."""
    import json

    plugin, clock = _rotating_plugin(tmp_path, monkeypatch, rotation="soma")
    clock["t"] = BASE + 5
    samples = []
    for tick in range(plugin.EVENT_TICKS + 2):
        plugin.on_tick(tick, engine.fleet, engine)
        for device in engine.fleet:
            engine._update_device(device)
        state = engine.incident_state.get("retail_express_pay_flag")
        samples.append((state["phase"] if state else "normal", dict(state or {}), _snapshot(engine)))
        if state and state["phase"] == "revenue_impact":
            payload = json.loads((tmp_path / "retail-checkout.json").read_text())
            assert payload["brand"] == "soma" and payload["flag_rollout_pct"] == 50
            assert payload["rotation"]["enabled"] and payload["rotation"]["next_brand"] == "soma"
    peak = [(s, snap) for phase, s, snap in samples if phase == "revenue_impact"]
    assert peak
    for state, snap in peak:
        assert state["brand"] == "soma"
        assert snap[("soma", "flag")] == 50 and snap[("loft", "flag")] == 0
    soma = sum(_fail_rate(snap[("soma", "web_storefront")]) for _s, snap in peak) / len(peak)
    loft = {"orders": 0.0, "failures": 0.0}
    for _s, snap in peak:
        loft["orders"] += snap[("loft", "web_storefront")]["orders"]
        loft["failures"] += snap[("loft", "web_storefront")]["failures"]
    assert soma > 0.2 and _fail_rate(loft) < 0.05


def _flag_controller():
    path = Path(__file__).parent.parent / "docker" / "knitwell_storefront" / "flag_controller.py"
    spec = importlib.util.spec_from_file_location("retail_flag_controller", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_flag_controller_updates_rollout_the_way_the_api_requires(monkeypatch):
    """Regressions from the first live run: allocations must reference variants
    by UUID (variant_key → 400 "not a valid UUID"), and an existing allocation
    must be re-sent with its id (otherwise 409 "key already exists")."""
    fc = _flag_controller()
    calls = []
    flag = {"data": {"id": "flag-1", "attributes": {
        "variants": [{"key": "on", "id": "uuid-on"}, {"key": "off", "id": "uuid-off"}],
        "feature_flag_environments": [{"environment_id": "env-1", "allocations": [
            {"key": fc.ALLOCATION_KEY, "id": "alloc-1"}]}]}}}

    def fake_call(method, path, body=None):
        calls.append((method, path, body))
        return flag if method == "GET" else {}

    monkeypatch.setattr(fc, "_call", fake_call)
    variants = fc.variant_ids("flag-1")
    assert variants == {"on": "uuid-on", "off": "uuid-off"}

    fc.set_rollout("flag-1", "env-1", 35, variants)
    method, path, body = calls[-1]
    assert method == "PUT" and path.endswith("/feature-flags/flag-1/environments/env-1/allocations")
    attrs = body["data"][0]["attributes"]
    assert attrs["id"] == "alloc-1"
    assert attrs["targeting_rules"][0]["conditions"][0] == {
        "attribute": "brand", "operator": "ONE_OF", "value": ["loft"]}
    weights = {w["variant_id"]: w["value"] for w in attrs["variant_weights"]}
    assert weights == {"uuid-on": 35.0, "uuid-off": 65.0}


def test_flag_controller_moves_the_rule_to_the_rotated_brand(monkeypatch, tmp_path):
    """Rotation: the real flag's one rule follows the incident's brand. A new
    brand's rule is created fresh (no stale id), replacing LOFT's."""
    import json

    fc = _flag_controller()
    calls = []
    flag = {"data": {"id": "flag-1", "attributes": {
        "variants": [{"key": "on", "id": "uuid-on"}, {"key": "off", "id": "uuid-off"}],
        "feature_flag_environments": [{"environment_id": "env-1", "allocations": [
            {"key": fc.ALLOCATION_KEY, "id": "alloc-loft"}]}]}}}
    monkeypatch.setattr(fc, "_call", lambda m, p, b=None: calls.append((m, p, b)) or (flag if m == "GET" else {}))
    monkeypatch.setattr(fc, "STATE_FILE", tmp_path / "retail-checkout.json")
    (tmp_path / "retail-checkout.json").write_text(json.dumps({"brand": "soma", "flag_rollout_pct": 25}))
    assert fc._desired() == ("soma", 25.0)

    fc.set_rollout("flag-1", "env-1", 25, {"on": "uuid-on", "off": "uuid-off"}, brand="soma")
    (alloc,) = calls[-1][2]["data"]
    attrs = alloc["attributes"]
    assert attrs["key"] == "soma-express-pay-canary" and "id" not in attrs
    assert attrs["targeting_rules"][0]["conditions"][0]["value"] == ["soma"]
    assert attrs["name"] == "SOMA express-pay canary"


def test_flag_controller_provisioning_is_idempotent(monkeypatch):
    fc = _flag_controller()
    posts = []

    def fake_call(method, path, body=None):
        if method == "POST":
            posts.append(path)
            return {"data": {"id": "new"}}
        if path.startswith("/feature-flags/environments"):
            return {"data": [{"id": "env-1", "attributes": {"name": fc.FLAG_ENV}}]}
        return {"data": [{"id": "flag-1", "attributes": {"key": fc.FLAG_KEY}}]}

    monkeypatch.setattr(fc, "_call", fake_call)
    assert fc.ensure_environment() == "env-1"
    assert fc.ensure_flag() == "flag-1"
    assert posts == [], "re-provisioning created duplicates"


def _write_live(path, status, exposure):
    import json

    path.write_text(json.dumps({"source": "datadog", "status": status, "exposure_pct": exposure}))


def _canary_plugin(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("retail_express_pay_canary", PLUGIN_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    live = tmp_path / "retail-flag-live.json"
    monkeypatch.setattr(module, "LIVE_FLAG_FILE", str(live))
    plugin = module.ExpressPayFlagRegression()
    plugin._ticks_until_next = 1
    return plugin, live


def test_canary_mode_reports_datadogs_exposure_and_aborts_on_guardrail(engine, tmp_path, monkeypatch):
    """With Datadog driving the canary, the flag metric is Datadog's exposure and
    a guardrail abort sends the incident straight to rollback."""
    plugin, live = _canary_plugin(tmp_path, monkeypatch)
    _write_live(live, "running", 25.0)
    plugin.on_tick(0, engine.fleet, engine)
    loft = [d for d in engine.fleet if d.type == "release_pipeline" and d.location["brand"] == "loft"][0]
    assert loft.state[plugin.FLAG_METRIC] == 25.0

    for tick in range(1, plugin.FLAG_RAMP_TICKS + 3):  # into checkout_errors
        plugin.on_tick(tick, engine.fleet, engine)
    assert engine.incident_state["retail_express_pay_flag"]["phase"] == "checkout_errors"

    _write_live(live, "aborted", 0.0)
    plugin.on_tick(99, engine.fleet, engine)
    state = engine.incident_state["retail_express_pay_flag"]
    assert state["phase"] == "rollback"
    assert state["rollback_reason"] == "datadog-canary-guardrail"
    assert loft.state[plugin.FLAG_METRIC] == 0.0


def test_canary_mode_holds_impact_open_while_datadog_decides(engine, tmp_path, monkeypatch):
    plugin, live = _canary_plugin(tmp_path, monkeypatch)
    _write_live(live, "running", 50.0)
    impact_end = plugin.FLAG_RAMP_TICKS + plugin.CHECKOUT_ERRORS_TICKS + plugin.REVENUE_IMPACT_TICKS
    for tick in range(impact_end + 5):
        plugin.on_tick(tick, engine.fleet, engine)
    assert engine.incident_state["retail_express_pay_flag"]["phase"] == "revenue_impact", \
        "rolled back on the script while Datadog's canary was still running"
    for tick in range(plugin.CANARY_MAX_EXTRA_TICKS + 2):
        plugin.on_tick(tick, engine.fleet, engine)
    state = engine.incident_state["retail_express_pay_flag"]
    assert state["phase"] == "rollback" and state["rollback_reason"] == "incident-timeline"


def test_flag_controller_derives_canary_state_from_datadog_schedule(monkeypatch):
    import time as _time

    fc = _flag_controller()
    started = _time.strftime("%Y-%m-%dT%H:%M:%S.000000Z", _time.gmtime(_time.time() - 90))
    steps = [{"order_position": i, "exposure_ratio": r, "is_pause_record": p}
             for i, (r, p) in enumerate([(0.1, False), (0.25, False), (0.5, False), (0.5, True), (1.0, False)])]
    opts = {"selection_interval_ms": 60000}

    def flag_with(schedule):
        schedule = {"rollout_options": opts, **schedule}
        return {"data": {"attributes": {"feature_flag_environments": [{"environment_id": "env-1", "allocations": [
            {"key": fc.ALLOCATION_KEY, "exposure_schedule": schedule}]}]}}}

    monkeypatch.setattr(fc, "_call", lambda *a, **k: flag_with(
        {"absolute_start_time": started, "rollout_steps": steps, "guardrail_triggers": []}))
    assert fc.canary_state("flag-1", "env-1") == {"status": "running", "exposure_pct": 25.0}

    # Long after the last timed step, the pause record holds the rollout at 50%
    # (UNIFORM_INTERVALS: every step lasts selection_interval_ms).
    late = _time.strftime("%Y-%m-%dT%H:%M:%S.000000Z", _time.gmtime(_time.time() - 3600))
    monkeypatch.setattr(fc, "_call", lambda *a, **k: flag_with(
        {"absolute_start_time": late, "rollout_steps": steps, "guardrail_triggers": []}))
    assert fc.canary_state("flag-1", "env-1") == {"status": "running", "exposure_pct": 50.0, "paused": True}

    monkeypatch.setattr(fc, "_call", lambda *a, **k: flag_with(
        {"absolute_start_time": None, "rollout_steps": steps, "guardrail_triggers": []}))
    assert fc.canary_state("flag-1", "env-1")["status"] == "idle"

    monkeypatch.setattr(fc, "_call", lambda *a, **k: flag_with(
        {"absolute_start_time": None, "rollout_steps": steps, "guardrail_triggers": [{"metric_id": "m"}]}))
    assert fc.canary_state("flag-1", "env-1")["status"] == "aborted"


def test_flag_controller_canary_reset_recreates_the_rule(monkeypatch):
    """Live-run regressions: re-PUTting an existing allocation keeps its schedule
    (and progress), and a schedule past its last step refuses /stop — so a reset
    must clear the allocation set and recreate the canary. The canary must keep a
    step after the demo peak, or Datadog's evaluation window closes at 50%."""
    fc = _flag_controller()
    puts = []

    def fake_call(method, path, body=None):
        if method == "PUT":
            puts.append(body)
            if body["data"]:
                return {"data": [{"attributes": {"exposure_schedule": {"id": "sched-2"}, "experiment_id": "exp-2"}}]}
        return {}

    monkeypatch.setattr(fc, "_call", fake_call)
    assert fc.configure_canary("flag-1", "env-1", {"on": "u-on", "off": "u-off"}, "metric-1") == ("sched-2", "exp-2")
    assert puts[0] == {"data": []}, "reset must clear the allocation set first"
    attrs = puts[1]["data"][0]["attributes"]
    assert "id" not in attrs and attrs["type"] == "CANARY"
    assert attrs["guardrail_metrics"] == [{"metric_id": "metric-1", "trigger_action": "ABORT"}]
    steps = attrs["exposure_schedule"]["rollout_steps"]
    assert steps[-2]["is_pause_record"] and steps[-2]["exposure_ratio"] == 0.5, \
        "the 50% demo peak must be held by a pause record, not be the last step"


def test_flag_controller_reads_cleared_rule_as_idle(monkeypatch):
    fc = _flag_controller()
    monkeypatch.setattr(fc, "_call", lambda *a, **k: {"data": {"attributes": {
        "feature_flag_environments": [{"environment_id": "env-1", "allocations": None}]}}})
    assert fc.canary_state("flag-1", "env-1") == {"status": "idle", "exposure_pct": 0.0}
    assert fc._allocation_id("flag-1", "env-1") is None


def test_storefront_async_handlers_never_block_the_event_loop():
    """A time.sleep() in an async handler froze the whole storefront (pages and
    /_demo) whenever express pay was degraded: sleep with asyncio in async code."""
    import ast

    path = Path(__file__).parent.parent / "docker" / "knitwell_storefront" / "storefront.py"
    tree = ast.parse(path.read_text())
    offenders = [
        f"{fn.name}:{call.lineno}"
        for fn in ast.walk(tree)
        if isinstance(fn, ast.AsyncFunctionDef)
        for call in ast.walk(fn)
        if isinstance(call, ast.Call)
        and isinstance(call.func, ast.Attribute)
        and call.func.attr == "sleep"
        and isinstance(call.func.value, ast.Name)
        and call.func.value.id == "time"
    ]
    assert not offenders, f"blocking time.sleep in async handlers: {offenders}"


def test_rendered_retail_assets_have_no_em_dashes():
    """House style: no em dashes in anything that renders in Datadog or the shop."""
    root = Path(__file__).parent.parent
    vdir = root / "verticals" / VERTICAL
    files = [*sorted((vdir / "dashboards").glob("*.json")), vdir / "notebooks.yaml",
             vdir / "workflows.yaml", vdir / "monitors.yaml", vdir / "slos.yaml",
             root / "docker" / "knitwell_storefront" / "static" / "index.html",
             root / "docker" / "knitwell_storefront" / "static" / "demo.html"]
    offenders = []
    for f in files:
        for n, line in enumerate(f.read_text().splitlines(), 1):
            if "—" in line and not line.startswith("#"):
                offenders.append(f"{f.relative_to(root)}:{n}")
    assert not offenders, f"em dashes in rendered assets: {offenders}"


def _bits_investigator(tmp_path, monkeypatch):
    monkeypatch.setenv("CASCADE_STATE_DIR", str(tmp_path))
    path = Path(__file__).parent.parent / "docker" / "knitwell_storefront" / "bits_investigator.py"
    spec = importlib.util.spec_from_file_location("retail_bits_investigator", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _alert_event(event_id, monitor_id, priority, transition_type, ts="2026-12-03T15:47:51Z"):
    return {"attributes": {"timestamp": ts, "attributes": {
        "evt": {"id": event_id},
        "monitor": {"id": monitor_id, "priority": priority, "name": f"m{monitor_id}", "groups": ["brand:loft"],
                    "transition": {"transition_type": transition_type}}}}}


def test_bits_investigator_triggers_once_per_p1_alert(tmp_path, monkeypatch):
    """Auto-Investigate can't be set via API and redeploys recreate monitors, so the
    sidecar triggers Bits itself: only P1 alert transitions, each exactly once."""
    bi = _bits_investigator(tmp_path, monkeypatch)
    events = [
        _alert_event("e1", 101, 1, "alert"),            # P1 alert -> investigate
        _alert_event("e2", 101, 1, "alert recovery"),   # recovery -> ignore
        _alert_event("e3", 202, 2, "alert"),            # P2 alert -> ignore
        _alert_event("e4", 303, 1, "alert"),            # another P1 alert -> investigate
    ]
    triggered = []

    def fake_call(method, path, body=None):
        if path == "/events/search":
            assert "vertical:retail" in body["filter"]["query"]
            return {"data": events}
        assert (method, path) == ("POST", "/bits-ai/investigations")
        trig = body["data"]["attributes"]["trigger"]
        assert body["data"]["type"] == "trigger_investigation_request"
        assert trig["type"] == "monitor_alert_trigger"
        triggered.append(trig["monitor_alert_trigger"])
        return {"data": {"attributes": {"investigation_id": f"inv-{len(triggered)}"}}}

    monkeypatch.setattr(bi, "_call", fake_call)
    seen = set()
    assert bi.poll_once(seen) == ["inv-1", "inv-2"]
    assert triggered[0] == {"event_id": "e1", "event_ts": 1796312871000, "monitor_id": 101}
    assert [t["monitor_id"] for t in triggered] == [101, 303]
    assert bi.poll_once(seen) == [], "an alert already investigated must never re-trigger"


def test_bits_investigator_failed_trigger_is_not_retried_in_a_loop(tmp_path, monkeypatch):
    bi = _bits_investigator(tmp_path, monkeypatch)
    calls = []

    def fake_call(method, path, body=None):
        if path == "/events/search":
            return {"data": [_alert_event("e1", 101, 1, "alert")]}
        calls.append(path)
        raise RuntimeError("POST /bits-ai/investigations → 429: slow down")

    monkeypatch.setattr(bi, "_call", fake_call)
    seen = set()
    assert bi.poll_once(seen) == [] and bi.poll_once(seen) == []
    assert len(calls) == 1


@pytest.mark.parametrize("err", [
    urllib.error.URLError(socket.gaierror(-2, "Name or service not known")),
    urllib.error.URLError(ConnectionRefusedError(111, "Connection refused")),
    TimeoutError("timed out"),
])
def test_bits_investigator_network_errors_are_retryable_not_fatal(tmp_path, monkeypatch, err):
    """Regression (2026-12-07): only HTTPError was caught, so a DNS or connection
    failure escaped the poll loop and crashed the watcher (31 restarts in a day)."""
    bi = _bits_investigator(tmp_path, monkeypatch)

    def down(*a, **kw):
        raise err

    monkeypatch.setattr(bi.urllib.request, "urlopen", down)
    with pytest.raises(bi.NetworkError):
        bi._call("POST", "/events/search", {})
    assert issubclass(bi.NetworkError, RuntimeError), "the poll loop's handler must catch it"


def test_bits_investigator_retries_an_alert_after_a_network_blip(tmp_path, monkeypatch):
    bi = _bits_investigator(tmp_path, monkeypatch)
    attempts = []

    def fake_call(method, path, body=None):
        if path == "/events/search":
            return {"data": [_alert_event("e1", 101, 1, "alert")]}
        attempts.append(path)
        if len(attempts) == 1:
            raise bi.NetworkError("POST /bits-ai/investigations → Connection refused")
        return {"data": {"attributes": {"investigation_id": "inv-1"}}}

    monkeypatch.setattr(bi, "_call", fake_call)
    seen = set()
    assert bi.poll_once(seen) == [] and "e1" not in seen, "Datadog never answered: not handled yet"
    assert bi.poll_once(seen) == ["inv-1"] and "e1" in seen
    assert bi.poll_once(seen) == [] and len(attempts) == 2


def test_bits_investigator_initial_scan_waits_out_a_network_blip(tmp_path, monkeypatch):
    """Giving up on the first scan would treat alerts already firing as new incidents."""
    bi = _bits_investigator(tmp_path, monkeypatch)
    results = [bi.NetworkError("DNS"), [{"event_id": "old"}]]

    def fake_transitions():
        r = results.pop(0)
        if isinstance(r, Exception):
            raise r
        return r

    monkeypatch.setattr(bi, "alert_transitions", fake_transitions)
    monkeypatch.setattr(bi.time, "sleep", lambda s: None)
    assert bi._initial_scan() == {"old"}


def test_retail_p1_monitors_open_each_incident_and_all_are_service_scoped():
    """Bits investigates every P1, so P1 must be exactly one opening alert per incident;
    every monitor carries a service tag so Bits can pivot into APM and logs."""
    import yaml

    monitors = yaml.safe_load((Path(__file__).parent.parent / "verticals" / VERTICAL / "monitors.yaml")
                              .read_text())["monitors"]
    p1 = {m["name"]: next(t for t in m["tags"] if t.startswith("incident_domain:"))
          for m in monitors if m.get("priority") == 1}
    assert sorted(p1.values()) == ["incident_domain:ai-recommendation-quality", "incident_domain:checkout-release",
                                   "incident_domain:data-quality", "incident_domain:edge-delivery",
                                   "incident_domain:fraud-security"], p1
    unscoped = [m["name"] for m in monitors if not any(t.startswith("service:") for t in m["tags"])]
    assert not unscoped, unscoped


def test_llm_obs_eval_payload_matches_the_v2_intake_schema():
    """The v2 eval-metric intake 400s on the flat v1-style body: every eval must be a
    `metrics` entry joined to its span, with a decimal span ID and hex 128-bit trace ID."""
    from dd_demo_toolkit.simulator.llm_obs import EvaluationSubmitter

    p = EvaluationSubmitter.build_payload(
        "7bbd8f2cdc7bb52f", "0505305B1B935D09BECBB46D8EE9AB37", "inventory_grounding", "score", 0.91,
        "product-recommender", {"vertical": "retail"})
    assert p["data"]["type"] == "evaluation_metric"
    assert set(p["data"]["attributes"]) == {"metrics"}
    (m,) = p["data"]["attributes"]["metrics"]
    assert m["join_on"] == {"span": {"span_id": str(int("7bbd8f2cdc7bb52f", 16)),
                                     "trace_id": "0505305b1b935d09becbb46d8ee9ab37"}}
    assert m["ml_app"] == "product-recommender" and m["score_value"] == 0.91
    assert "vertical:retail" in m["tags"]

    cat = EvaluationSubmitter.build_payload("1", "2", "intent", "categorical", "gifting", "product-recommender")
    assert cat["data"]["attributes"]["metrics"][0]["categorical_value"] == "gifting"
