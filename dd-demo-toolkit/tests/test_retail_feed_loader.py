"""KnitWell warehouse + feed loader (docker/retail_warehouse, profile retail-dataobs).

Hermetic: a fake psycopg connection and an in-memory OpenLineage emitter. Covers
the Talbots stall (only Talbots inventory is skipped, only while the incident is
not normal), the OpenLineage RunEvent shape Datadog's custom-jobs intake needs,
and the compose / Agent / grant wiring.
"""

import importlib.util
import json
import random
import re
from pathlib import Path

import pytest
import yaml

from dd_demo_toolkit_ui.process_supervisor import ProcessSupervisor

REPO = Path(__file__).resolve().parent.parent
WAREHOUSE = REPO / "docker" / "retail_warehouse"

_spec = importlib.util.spec_from_file_location("retail_feed_loader", WAREHOUSE / "feed_loader.py")
fl = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fl)


# -- fakes ---------------------------------------------------------------------
class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self.rowcount = 0
        self._result = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.conn.executed.append((sql, params))
        if sql.startswith("SELECT brand, sku, size, on_hand"):
            brands = params[0]
            self._result = [r for r in self.conn.inventory if r[0] in brands]
        elif sql.startswith("SELECT brand, sku, list_price_usd"):
            self._result = [("talbots", "TB-0001", 89.99), ("loft", "LF-0001", 59.99)]
        elif "max(updated_at)" in sql:
            self._result = [(14,)]
        else:
            self._result = []
        self.rowcount = len(self._result) or 5

    def executemany(self, sql, rows):
        rows = list(rows)
        self.conn.executemany_calls.append((sql, rows))
        self.rowcount = len(rows)

    def fetchall(self):
        return self._result

    def fetchone(self):
        return self._result[0] if self._result else None


class FakeConn:
    def __init__(self):
        self.executed = []
        self.executemany_calls = []
        self.commits = 0
        self.inventory = [(b, f"{b[:2].upper()}-0001", s, 20) for b in fl.BRANDS for s in ("S", "M")]

    def cursor(self):
        return FakeCursor(self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        pass

    def upserted_brands(self):
        brands = set()
        for sql, rows in self.executemany_calls:
            if "inventory_levels" in sql:
                brands |= {r[0] for r in rows}
        return brands


class MemoryEmitter:
    def __init__(self):
        self.events = []

    def emit(self, event):
        json.dumps(event)  # must be JSON-serializable as sent
        self.events.append(event)
        return True


def _state(tmp_path, phase):
    p = tmp_path / "retail-recs.json"
    p.write_text(json.dumps({"phase": phase, "brand": "talbots", "rec_out_of_stock_share": 0.2}))
    return str(p)


# -- the stall -----------------------------------------------------------------
@pytest.mark.parametrize("phase", ["feed_stall", "stale_grounding", "lift_collapse", "backfill"])
def test_incident_phase_stalls_talbots_only(tmp_path, phase):
    assert fl.stalled_brand(_state(tmp_path, phase)) == "talbots"
    brands = fl.inventory_brands("talbots")
    assert "talbots" not in brands
    assert len(brands) == 7 and set(brands) == set(fl.BRANDS) - {"talbots"}


def test_normal_or_missing_state_loads_every_brand(tmp_path):
    assert fl.stalled_brand(_state(tmp_path, "normal")) is None
    assert fl.stalled_brand(str(tmp_path / "absent.json")) is None
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    assert fl.stalled_brand(str(bad)) is None
    assert fl.inventory_brands(None) == list(fl.BRANDS)


def test_cycle_during_incident_skips_talbots_inventory_and_fails_feed_job(tmp_path):
    conn, em = FakeConn(), MemoryEmitter()
    results = fl.run_cycle(conn, em, "retail-warehouse", random.Random(1),
                           state_path=_state(tmp_path, "feed_stall"))
    assert conn.upserted_brands() == set(fl.BRANDS) - {"talbots"}
    assert results["inventory_feed"] == "FAIL"
    assert all(results[j] == "COMPLETE" for j in results if j != "inventory_feed")
    fail = [e for e in em.events if e["eventType"] == "FAIL"]
    assert len(fail) == 1 and fail[0]["job"]["name"] == "inventory_feed"
    msg = fail[0]["run"]["facets"]["errorMessage"]["message"]
    assert "talbots" in msg and "14 min ago" in msg and "7 of 8 brands" in msg
    # the other brands' rows still committed before the run was marked FAIL
    assert conn.commits == 5


def test_cycle_when_normal_loads_talbots_and_completes(tmp_path):
    conn, em = FakeConn(), MemoryEmitter()
    results = fl.run_cycle(conn, em, "retail-warehouse", random.Random(1),
                           state_path=_state(tmp_path, "normal"))
    assert conn.upserted_brands() == set(fl.BRANDS)
    assert set(results.values()) == {"COMPLETE"}


def test_each_job_sends_start_then_terminal_event_with_same_run_id(tmp_path):
    em = MemoryEmitter()
    fl.run_cycle(FakeConn(), em, "retail-warehouse", random.Random(1),
                 state_path=_state(tmp_path, "normal"))
    by_run = {}
    for e in em.events:
        by_run.setdefault(e["run"]["runId"], []).append((e["job"]["name"], e["eventType"]))
    assert len(by_run) == len(fl.JOBS)
    for seq in by_run.values():
        assert [t for _, t in seq] == ["START", "COMPLETE"]
    assert {seq[0][0] for seq in by_run.values()} == set(fl.JOBS)


def test_failed_work_rolls_back_and_sends_fail():
    em = MemoryEmitter()

    def boom():
        raise RuntimeError("disk full")

    assert fl.run_job(FakeConn(), em, "retail-warehouse", "catalog_feed", boom) == "FAIL"
    assert [e["eventType"] for e in em.events] == ["START", "FAIL"]
    assert "disk full" in em.events[1]["run"]["facets"]["errorMessage"]["message"]


# -- OpenLineage shape ---------------------------------------------------------
def test_run_event_shape_matches_datadog_custom_jobs():
    ev = fl.build_run_event("COMPLETE", "ai_recommender", "run-1", "retail-warehouse",
                            row_counts={"rec_candidates": 80})
    assert ev["eventType"] == "COMPLETE" and ev["run"]["runId"] == "run-1"
    assert ev["producer"].startswith("https://")
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", ev["eventTime"])
    job = ev["job"]
    assert job["namespace"] == "knitwell" and job["name"] == "ai_recommender"
    jt = job["facets"]["jobType"]
    assert jt["processingType"] == "BATCH" and jt["jobType"] == "JOB"
    assert jt["integration"] not in {"SPARK", "AIRFLOW", "DBT", "BIGQUERY", "SNOWFLAKE",
                                     "TRINO", "ICEBERG", "TABLEAU"}
    assert jt["_producer"] and jt["_schemaURL"].endswith("JobTypeJobFacet.json")
    tags = {t["key"]: t for t in job["facets"]["tags"]["tags"]}
    assert tags["vertical"]["value"] == "retail" and tags["team"]["value"] == "dd-demo-retail"
    assert tags["_dd.ol_service"]["value"] == "knitwell-feed-loader"
    assert all(t["source"] == "USER" for t in tags.values())

    ns = "postgres://retail-warehouse:5432"
    assert {"namespace": ns, "name": "knitwell.knitwell.inventory_levels"} in ev["inputs"]
    assert {(d["namespace"], d["name"]) for d in ev["inputs"]} == {
        (ns, "knitwell.knitwell.inventory_levels"), (ns, "knitwell.knitwell.catalog_items"),
        (ns, "knitwell.knitwell.prices")}
    (out,) = ev["outputs"]
    assert (out["namespace"], out["name"]) == (ns, "knitwell.knitwell.rec_candidates")
    assert out["outputFacets"]["outputStatistics"]["rowCount"] == 80


def test_lineage_chain_feed_to_inventory_to_recommender():
    host = "retail-warehouse"
    feed = fl.build_run_event("START", "inventory_feed", "r", host)
    rec = fl.build_run_event("START", "ai_recommender", "r2", host)
    assert feed["inputs"] == []
    assert [d["name"] for d in feed["outputs"]] == ["knitwell.knitwell.inventory_levels"]
    assert "knitwell.knitwell.inventory_levels" in [d["name"] for d in rec["inputs"]]
    assert "outputFacets" not in feed["outputs"][0]  # no stats on START


def test_rejects_unknown_event_type():
    with pytest.raises(ValueError):
        fl.build_run_event("ABORTED", "catalog_feed", "r", "h")


def test_emitter_without_api_key_never_hits_the_network(monkeypatch):
    def no_network(*a, **k):
        raise AssertionError("network call")

    monkeypatch.setattr(fl.urllib.request, "urlopen", no_network)
    em = fl.LineageEmitter("", "datadoghq.com")
    assert em.url == "https://data-obs-intake.datadoghq.com/api/v1/lineage"
    assert em.emit(fl.build_run_event("START", "catalog_feed", "r", "h")) is False


# -- sensible values -----------------------------------------------------------
def test_stock_stays_integer_and_non_negative():
    rng = random.Random(7)
    q = 3
    for _ in range(500):
        q = fl.next_on_hand(q, rng)
        assert isinstance(q, int) and q >= 0


def test_sale_prices_are_whole_dollar_markdowns():
    rng = random.Random(3)
    for _ in range(200):
        p = fl.next_sale_price(89.99, rng)
        assert p <= 89.99 and f"{p:.2f}".endswith(".99") and round(p, 2) == p


# -- wiring --------------------------------------------------------------------
def test_compose_wiring():
    services = yaml.safe_load((REPO / "docker-compose.yaml").read_text())["services"]
    assert services["retail-warehouse"]["profiles"] == ["retail-dataobs"]
    assert services["retail-feed-loader"]["profiles"] == ["retail-dataobs"]
    agent = services["datadog-agent-retail"]
    assert agent["profiles"] == ["retail-storefront"]
    assert agent["image"] == "gcr.io/datadoghq/agent:latest"
    env = dict(e.split("=", 1) for e in agent["environment"])
    assert env["DD_REMOTE_CONFIGURATION_ENABLED"] == "true"
    assert env["DD_APM_ENABLED"] == "true" and env["DD_APM_NON_LOCAL_TRAFFIC"] == "true"
    assert {"vertical:retail", "team:dd-demo-retail", "env:demo"} <= set(env["DD_TAGS"].split())
    other_hosts = {dict(e.split("=", 1) for e in s.get("environment", []) if "=" in e).get("DD_HOSTNAME")
                   for n, s in services.items() if n != "datadog-agent-retail"}
    assert env["DD_HOSTNAME"] not in other_hosts
    assert "8126" in agent["expose"]
    for name in ("datadog-agent-retail", "retail-feed-loader"):
        assert "env_file" not in services[name]
        assert any(e.startswith("DD_API_KEY=${DD_API_KEY:?") for e in services[name]["environment"])
    assert "cascade-state:/cascade-state:ro" in services["retail-feed-loader"]["volumes"]


def test_agent_postgres_conf_enables_data_observability():
    conf = yaml.safe_load((REPO / "docker" / "datadog" / "retail" / "conf.d" / "postgres.d"
                           / "conf.yaml").read_text())
    (inst,) = conf["instances"]
    assert inst["host"] == "retail-warehouse" and inst["dbname"] == "knitwell"
    assert inst["dbm"] is True
    assert inst["collect_schemas"]["enabled"] is True
    assert inst["data_observability"]["enabled"] is True
    names = {f"{q['metric_prefix']}.{c['name']}" for q in inst["custom_queries"]
             for c in q["columns"] if c["type"] == "gauge"}
    assert names == {"retail.warehouse.inventory_staleness_min", "retail.warehouse.rec_snapshot_age_min"}


def test_init_sql_has_tables_seed_and_documented_grants():
    sql = (WAREHOUSE / "init" / "01_knitwell.sql").read_text()
    for table in ("catalog_items", "prices", "inventory_levels", "customer_360", "rec_candidates"):
        assert f"CREATE TABLE knitwell.{table}" in sql
    for brand in fl.BRANDS:
        assert f"'{brand}'" in sql
    for stmt in (
        "CREATE USER datadog WITH PASSWORD",
        "GRANT pg_monitor TO datadog;",
        "GRANT SELECT ON pg_stat_database TO datadog;",
        'GRANT USAGE ON SCHEMA "knitwell" TO datadog;',
        'GRANT SELECT ON ALL TABLES IN SCHEMA "knitwell" TO datadog;',
        'ALTER DEFAULT PRIVILEGES FOR ROLE knitwell IN SCHEMA "knitwell"',
    ):
        assert stmt in sql
    assert re.search(r"on_hand\s+integer", sql)


@pytest.mark.parametrize(
    "env,expect",
    [
        ("DD_DEMO_VERTICAL=retail\n", True),
        ("DD_DEMO_VERTICAL=retail\nDD_DEMO_RETAIL_DATAOBS=false\n", False),
        ("DD_DEMO_VERTICAL=finance\n", False),
    ],
)
def test_ui_turns_on_retail_dataobs_for_retail(tmp_path, env, expect):
    (tmp_path / ".env").write_text(env)
    assert ("retail-dataobs" in ProcessSupervisor(project_dir=tmp_path)._profile_args()) is expect


def test_makefile_turns_on_retail_dataobs_for_retail():
    mk = (REPO / "Makefile").read_text()
    assert "--profile retail-dataobs" in mk
    assert "$(_RETAIL_DO_PROFILE)" in mk.split("_LIFECYCLE_PROFILES :=", 1)[1].splitlines()[0]
