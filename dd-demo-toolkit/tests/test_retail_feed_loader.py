"""KnitWell warehouse + feed loader (docker/retail_warehouse, profile retail-dataobs).

Hermetic: a fake psycopg connection and an in-memory OpenLineage emitter. Covers
the per-brand layout (one schema, one set of jobs and one lineage path per
brand), the Talbots stall (only talbots inventory is skipped, only while the
incident is not normal), the OpenLineage RunEvent shape Datadog's custom-jobs
intake needs, and the compose / Agent / grant wiring.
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
        m = re.match(r"SELECT sku, size, on_hand FROM (\w+)\.inventory_levels", sql)
        if m:
            self._result = [(f"{m.group(1)[:2].upper()}-0001", z, 20) for z in ("S", "M")]
        elif sql.startswith("SELECT sku, list_price_usd"):
            self._result = [("XX-0001", 89.99), ("XX-0002", 59.99)]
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

    def cursor(self):
        return FakeCursor(self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        pass

    def upserted_schemas(self):
        return {re.search(r"INTO (\w+)\.inventory_levels", sql).group(1)
                for sql, rows in self.executemany_calls if "inventory_levels" in sql and rows}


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


# -- per-brand layout ---------------------------------------------------------
def test_each_brand_has_its_own_schema_and_jobs():
    assert fl.schema_for("ann-taylor") == "ann_taylor"
    assert fl.schema_for("haven-well-within") == "haven_well_within"
    assert len({fl.schema_for(b) for b in fl.BRANDS}) == 8
    assert all(re.fullmatch(r"[a-z_]+", fl.schema_for(b)) for b in fl.BRANDS)
    assert fl.job_name("inventory_feed", "talbots") == "inventory_feed.talbots"
    with pytest.raises(ValueError):
        fl.schema_for("talbots; DROP TABLE x")


def test_talbots_lineage_is_its_own_path():
    host = "retail-warehouse"
    feed = fl.build_run_event("START", "inventory_feed", "talbots", "r", host)
    rec = fl.build_run_event("START", "ai_recommender", "talbots", "r2", host)
    assert feed["job"]["name"] == "inventory_feed.talbots"
    assert feed["inputs"] == []
    assert [d["name"] for d in feed["outputs"]] == ["knitwell.talbots.inventory_levels"]
    assert rec["job"]["name"] == "ai_recommender.talbots"
    assert {d["name"] for d in rec["inputs"]} == {
        "knitwell.talbots.inventory_levels", "knitwell.talbots.catalog_items", "knitwell.talbots.prices"}
    assert [d["name"] for d in rec["outputs"]] == ["knitwell.talbots.rec_candidates"]
    # no dataset of another brand ever appears in a Talbots run
    loft = fl.build_run_event("START", "ai_recommender", "loft", "r3", host)
    names = {d["name"] for d in loft["inputs"] + loft["outputs"]}
    assert all(n.startswith("knitwell.loft.") for n in names)
    assert "outputFacets" not in feed["outputs"][0]  # no stats on START


# -- the stall -----------------------------------------------------------------
@pytest.mark.parametrize("phase", ["feed_stall", "stale_grounding", "lift_collapse", "backfill"])
def test_incident_phase_stalls_talbots(tmp_path, phase):
    assert fl.stalled_brand(_state(tmp_path, phase)) == "talbots"


def test_normal_or_missing_state_stalls_nothing(tmp_path):
    assert fl.stalled_brand(_state(tmp_path, "normal")) is None
    assert fl.stalled_brand(str(tmp_path / "absent.json")) is None
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    assert fl.stalled_brand(str(bad)) is None


def test_cycle_during_incident_fails_only_talbots_inventory(tmp_path):
    conn, em = FakeConn(), MemoryEmitter()
    results = fl.run_cycle(conn, em, "retail-warehouse", random.Random(1),
                           state_path=_state(tmp_path, "feed_stall"))
    assert set(results) == set(fl.BRANDS)
    assert conn.upserted_schemas() == {fl.schema_for(b) for b in fl.BRANDS} - {"talbots"}
    assert results["talbots"]["inventory_feed"] == "FAIL"
    for brand, jobs in results.items():
        for job, status in jobs.items():
            if (brand, job) != ("talbots", "inventory_feed"):
                assert status == "COMPLETE", (brand, job)
    fail = [e for e in em.events if e["eventType"] == "FAIL"]
    assert len(fail) == 1 and fail[0]["job"]["name"] == "inventory_feed.talbots"
    msg = fail[0]["run"]["facets"]["errorMessage"]["message"]
    assert msg.startswith("talbots") and "14 min ago" in msg
    assert {"key": "incident_domain", "value": "data-quality", "source": "USER"} in \
        fail[0]["run"]["facets"]["tags"]["tags"]
    # the recommender still ran for Talbots, off the stale snapshot
    assert any("INSERT INTO talbots.rec_candidates" in sql for sql, _ in conn.executed)


def test_cycle_when_normal_loads_every_brand(tmp_path):
    conn, em = FakeConn(), MemoryEmitter()
    results = fl.run_cycle(conn, em, "retail-warehouse", random.Random(1),
                           state_path=_state(tmp_path, "normal"))
    assert conn.upserted_schemas() == {fl.schema_for(b) for b in fl.BRANDS}
    assert {s for jobs in results.values() for s in jobs.values()} == {"COMPLETE"}


def test_each_job_sends_start_then_terminal_event_with_same_run_id(tmp_path):
    em = MemoryEmitter()
    fl.run_cycle(FakeConn(), em, "retail-warehouse", random.Random(1),
                 state_path=_state(tmp_path, "normal"))
    by_run = {}
    for e in em.events:
        by_run.setdefault(e["run"]["runId"], []).append((e["job"]["name"], e["eventType"]))
    assert len(by_run) == len(fl.JOBS) * len(fl.BRANDS)
    for seq in by_run.values():
        assert [t for _, t in seq] == ["START", "COMPLETE"]
    assert {seq[0][0] for seq in by_run.values()} == {
        fl.job_name(j, b) for j in fl.JOBS for b in fl.BRANDS}


def test_failed_work_rolls_back_and_sends_fail():
    em = MemoryEmitter()

    def boom():
        raise RuntimeError("disk full")

    assert fl.run_job(FakeConn(), em, "retail-warehouse", "catalog_feed", "loft", boom) == "FAIL"
    assert [e["eventType"] for e in em.events] == ["START", "FAIL"]
    assert "disk full" in em.events[1]["run"]["facets"]["errorMessage"]["message"]


# -- OpenLineage shape ---------------------------------------------------------
def test_run_event_shape_matches_datadog_custom_jobs():
    ev = fl.build_run_event("COMPLETE", "ai_recommender", "ann-taylor", "run-1", "retail-warehouse",
                            row_counts={"rec_candidates": 10})
    assert ev["eventType"] == "COMPLETE" and ev["run"]["runId"] == "run-1"
    assert ev["producer"].startswith("https://")
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", ev["eventTime"])
    job = ev["job"]
    assert job["namespace"] == "knitwell" and job["name"] == "ai_recommender.ann_taylor"
    jt = job["facets"]["jobType"]
    assert jt["processingType"] == "BATCH" and jt["jobType"] == "JOB"
    assert jt["integration"] not in {"SPARK", "AIRFLOW", "DBT", "BIGQUERY", "SNOWFLAKE",
                                     "TRINO", "ICEBERG", "TABLEAU"}
    assert jt["_producer"] and jt["_schemaURL"].endswith("JobTypeJobFacet.json")
    tags = {t["key"]: t for t in job["facets"]["tags"]["tags"]}
    assert tags["brand"]["value"] == "ann-taylor"
    assert tags["vertical"]["value"] == "retail" and tags["team"]["value"] == "dd-demo-retail"
    assert tags["_dd.ol_service"]["value"] == "knitwell-feed-loader"
    assert all(t["source"] == "USER" for t in tags.values())
    ns = "postgres://retail-warehouse:5432"
    assert all(d["namespace"] == ns for d in ev["inputs"] + ev["outputs"])
    (out,) = ev["outputs"]
    assert out["name"] == "knitwell.ann_taylor.rec_candidates"
    assert out["outputFacets"]["outputStatistics"]["rowCount"] == 10


def test_rejects_unknown_event_type_job_or_brand():
    with pytest.raises(ValueError):
        fl.build_run_event("ABORTED", "catalog_feed", "loft", "r", "h")
    with pytest.raises(ValueError):
        fl.build_run_event("START", "nope", "loft", "r", "h")
    with pytest.raises(ValueError):
        fl.build_run_event("START", "catalog_feed", "gap", "r", "h")


def test_emitter_without_api_key_never_hits_the_network(monkeypatch):
    def no_network(*a, **k):
        raise AssertionError("network call")

    monkeypatch.setattr(fl.urllib.request, "urlopen", no_network)
    em = fl.LineageEmitter("", "datadoghq.com")
    assert em.url == "https://data-obs-intake.datadoghq.com/api/v1/lineage"
    assert em.emit(fl.build_run_event("START", "catalog_feed", "loft", "r", "h")) is False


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
    schemas = {fl.schema_for(b) for b in fl.BRANDS}
    assert set(inst["relations"][0]["schemas"]) == schemas
    for q in inst["custom_queries"]:  # every brand schema, tagged with its brand slug
        for brand in fl.BRANDS:
            assert f"'{brand}' AS brand" in q["query"] and f" {fl.schema_for(brand)}." in q["query"]


def test_init_sql_has_a_schema_per_brand_and_documented_grants():
    sql = (WAREHOUSE / "init" / "01_knitwell.sql").read_text()
    for brand in fl.BRANDS:
        assert f"('{brand}', '{fl.schema_for(brand)}'," in sql
    for table in ("catalog_items", "prices", "inventory_levels", "customer_360", "rec_candidates"):
        assert f"CREATE TABLE %1$I.{table}" in sql
    for stmt in (
        "CREATE USER datadog WITH PASSWORD",
        "GRANT pg_monitor TO datadog;",
        "GRANT SELECT ON pg_stat_database TO datadog;",
        "'GRANT USAGE ON SCHEMA %I TO datadog'",
        "'GRANT SELECT ON ALL TABLES IN SCHEMA %I TO datadog'",
        "'ALTER DEFAULT PRIVILEGES FOR ROLE knitwell IN SCHEMA %I GRANT SELECT ON TABLES TO datadog'",
    ):
        assert stmt in sql
    assert re.search(r"on_hand\s+integer", sql)
    tables = sql.split("CREATE TABLE %1$I.catalog_items")[1].split("$t$")[0]
    assert not re.search(r"^\s*brand\s", tables, re.M)  # the schema is the brand: no brand column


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
