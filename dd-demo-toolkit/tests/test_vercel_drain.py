"""Vercel Log Drain records from the KnitWell storefront (docker/knitwell_storefront/vercel_drain.py)
and the pipeline / log-based metrics that read them (verticals/retail/extensions.py)."""

import importlib.util
import random
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "docker" / "knitwell_storefront"))
import vercel_drain  # noqa: E402

BRANDS = ("chicos", "loft", "talbots")


def _ext():
    spec = importlib.util.spec_from_file_location("retail_ext", ROOT / "verticals" / "retail" / "extensions.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Clock:
    def __init__(self):
        self.t = 1_800_000_000.0

    def __call__(self):
        return self.t


def _drain(tmp_path, clock=None):
    return vercel_drain.Drain(BRANDS, tmp_path, send=False, rnd=random.Random(7), clock=clock or Clock())


def test_never_sends_under_pytest(monkeypatch):
    monkeypatch.setenv("DD_API_KEY", "x" * 32)
    assert vercel_drain.enabled() is False


def test_records_follow_the_log_drain_schema(tmp_path):
    d = _drain(tmp_path)
    d.drain()
    d.page("chicos", "cle1", "/chicos/product/x")
    d.function("chicos", "cle1", "POST", "/api/checkout", 200, 512.3, 120,
               trace_id="a" * 32, span_id="b" * 16, lines=[("warning", "slow")])
    recs = d.drain()
    for r in recs:
        assert r["ddsource"] == "vercel" and r["service"] == "chicos-storefront" == r["projectName"]
        assert r["deploymentId"].startswith("dpl_") and r["environment"] == "production"
        assert "brand:chicos" in r["ddtags"]
        assert r["proxy"]["region"] == "cle1"
    assert {r["source"] for r in recs} == {"edge", "static", "lambda"}
    lam = [r for r in recs if r["source"] == "lambda"]
    assert all(r["executionRegion"] == "cle1" and r["traceId"] == "a" * 32 for r in lam)
    assert lam[-1]["message"].startswith("REPORT RequestId: ") and "Duration: 512.30 ms" in lam[-1]["message"]


def test_pipeline_grok_matches_what_the_drain_writes(tmp_path):
    d = _drain(tmp_path)
    d.drain()
    d.page("loft", "iad1", "/loft")
    d.function("loft", "iad1", "GET", "/api/recs", 200, 41.0, 10)
    msgs = {r["source"]: r["message"] for r in d.drain() if r["message"]}
    rules = _ext().vercel_pipeline()["processors"][0]["grok"]["match_rules"].split("\n")
    # Grok -> regex, enough to prove the literal text lines up.
    def rx(rule):
        body = rule.split(" ", 1)[1]
        body = re.sub(r"%\{number:[^}]+\}", r"[0-9.]+", body)
        body = re.sub(r"%\{integer:[^}]+\}", r"[0-9]+", body)
        body = re.sub(r"%\{notSpace:[^}]+\}", r"\\S+", body)
        body = body.replace("%{data}", ".*?")
        return re.compile("^" + body + "$")
    assert rx(rules[0]).match(msgs["lambda"])
    assert rx(rules[1]).match(msgs["edge"])


def test_region_is_stable_per_session_and_covers_the_pops():
    assert vercel_drain.edge_region("sess-1") == vercel_drain.edge_region("sess-1")
    seen = {vercel_drain.edge_region(f"s{i}") for i in range(2000)}
    assert seen == {p for p, _, _ in vercel_drain.EDGE_REGIONS}
    assert vercel_drain.session_key({"_dd_s": "rum=2&id=abc-123&created=1"}, "1.2.3.4", "ua") == "abc-123"
    assert vercel_drain.session_key({}, "1.2.3.4", "python-urllib") == ""   # per-request PoP


def test_incident_slows_only_chicos_in_cle1_then_rolls_back(tmp_path):
    clock = Clock()
    d = _drain(tmp_path, clock)
    before = d.live["chicos"].id
    assert d.edge_config_delay("chicos", "cle1") is None      # no Edge Config read before the deploy
    (tmp_path / vercel_drain.TRIGGER).touch()
    d.tick()
    assert not (tmp_path / vercel_drain.TRIGGER).exists()
    assert d.live["chicos"].commit == vercel_drain.INCIDENT_COMMIT
    assert d.edge_config_delay("chicos", "cle1") > 1.5
    assert d.edge_config_delay("chicos", "iad1") < 0.05
    assert d.edge_config_delay("loft", "cle1") is None
    assert '"phase": "degraded"' in (tmp_path / vercel_drain.STATE_FILE).read_text()
    clock.t += vercel_drain.INCIDENT_MINUTES * 60 + 5
    d.tick()
    assert d.live["chicos"].id == before                      # Instant Rollback
    assert d.edge_config_delay("chicos", "cle1") is None
    assert '"phase": "normal"' in (tmp_path / vercel_drain.STATE_FILE).read_text()
    assert any("Instant Rollback" in r["message"] for r in d.drain())


def test_log_metrics_use_existing_tag_keys_and_no_percentiles():
    ext = _ext()
    allowed = {"service", "brand", "region", "resource_name", "version", "status"}
    for metric in ext.VERCEL_METRICS:
        assert metric[0].startswith(("retail.vercel.", "vercel.functions.", "vercel.requests", "vercel.builds."))
        body = ext.vercel_metric_body(*metric)["data"]["attributes"]
        assert {g["tag_name"] for g in body["group_by"]} <= allowed
        assert body["compute"].get("include_percentiles", False) is False


def test_a_restart_resumes_a_live_incident_and_clears_a_stale_one(tmp_path):
    clock = Clock()
    d = _drain(tmp_path, clock)
    (tmp_path / vercel_drain.TRIGGER).touch()
    d.tick()
    again = _drain(tmp_path, clock)                           # storefront restarted mid-incident
    assert again.incident_active() and again.edge_config_delay("chicos", "cle1") > 1.5
    clock.t += vercel_drain.INCIDENT_MINUTES * 60 + 5
    later = _drain(tmp_path, clock)                           # restarted after it should have ended
    assert not later.incident_active()
    assert '"phase": "normal"' in (tmp_path / vercel_drain.STATE_FILE).read_text()
