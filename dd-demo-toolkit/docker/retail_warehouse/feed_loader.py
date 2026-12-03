"""KnitWell feed loader: keeps the retail-warehouse Postgres tables moving and
reports every run to Datadog Data Observability as OpenLineage job runs.

The warehouse has one schema per brand (ann_taylor, loft, talbots, ...), so each
brand is its own branch in the Data Observability catalog and its own lineage
path. Each cycle (FEED_INTERVAL_SEC, ~1 minute) runs five jobs PER BRAND, named
<job>.<brand> (e.g. inventory_feed.talbots):

  catalog_feed.<brand>      -> knitwell.<schema>.catalog_items
  pricing_feed.<brand>      -> knitwell.<schema>.prices
  inventory_feed.<brand>    -> knitwell.<schema>.inventory_levels
  customer_360_feed.<brand> -> knitwell.<schema>.customer_360
  ai_recommender.<brand>    inventory_levels + catalog_items + prices -> rec_candidates

Every job sends an OpenLineage START, then COMPLETE (or FAIL), with Postgres
dataset namespaces (postgres://<host>:5432, names knitwell.<schema>.<table>) and
a `brand` job tag, so lineage for one brand is its own path:
inventory_feed.talbots -> knitwell.talbots.inventory_levels ->
ai_recommender.talbots -> knitwell.talbots.rec_candidates.

The Talbots incident (verticals/retail/plugins/stale_inventory_recs.py) publishes
/cascade-state/retail-recs.json. While its phase is not "normal", the inventory
feed for that brand loads nothing: talbots.inventory_levels really goes stale,
inventory_feed.talbots ends in FAIL, and ai_recommender.talbots keeps ranking
sizes off the stale snapshot (rec_candidates shows the snapshot age). The other
seven brands are untouched.
"""

import json
import logging
import os
import random
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

BRANDS = ("ann-taylor", "loft", "talbots", "chicos", "whbm", "soma", "lane-bryant", "haven-well-within")

RECS_STATE_FILE = os.environ.get("RECS_STATE_FILE", "/cascade-state/retail-recs.json")
JOB_NAMESPACE = "knitwell"
DATABASE = "knitwell"
PRODUCER = "https://github.com/DataDog/dd-demo-toolkit/tree/main/dd-demo-toolkit/docker/retail_warehouse"
JOB_TYPE_SCHEMA = "https://openlineage.io/spec/facets/2-0-3/JobTypeJobFacet.json"
ERROR_SCHEMA = "https://openlineage.io/spec/facets/1-0-1/ErrorMessageRunFacet.json"
JOB_TAGS_SCHEMA = "https://openlineage.io/spec/facets/1-0-0/TagsJobFacet.json"
RUN_TAGS_SCHEMA = "https://openlineage.io/spec/facets/1-0-0/TagsRunFacet.json"
OUTPUT_STATS_SCHEMA = "https://openlineage.io/spec/facets/1-0-2/OutputStatisticsOutputDatasetFacet.json"
# Any value not reserved for a native integration (SPARK, AIRFLOW, DBT, ...).
INTEGRATION = "knitwell-feeds"
SERVICE = "knitwell-feed-loader"
RECS_PER_BRAND = 10

# job -> (inputs, outputs), as table names in the brand's schema.
JOBS: Dict[str, Tuple[Tuple[str, ...], Tuple[str, ...]]] = {
    "catalog_feed": ((), ("catalog_items",)),
    "pricing_feed": ((), ("prices",)),
    "inventory_feed": ((), ("inventory_levels",)),
    "customer_360_feed": ((), ("customer_360",)),
    "ai_recommender": (("inventory_levels", "catalog_items", "prices"), ("rec_candidates",)),
}


def schema_for(brand: str) -> str:
    """Brand slug -> its Postgres schema (ann-taylor -> ann_taylor)."""
    if brand not in BRANDS:
        raise ValueError(f"unknown brand {brand!r}")
    return brand.replace("-", "_")


def job_name(job: str, brand: str) -> str:
    """Per-brand OpenLineage job name, e.g. inventory_feed.talbots."""
    if job not in JOBS:
        raise ValueError(f"unknown job {job!r}")
    return f"{job}.{schema_for(brand)}"


logger = logging.getLogger("retail_feed_loader")


# -- incident state ------------------------------------------------------------
def stalled_brand(path: str = RECS_STATE_FILE) -> Optional[str]:
    """The brand whose inventory feed is stalled, or None when the Talbots
    incident is normal (or the state file is absent/unreadable)."""
    try:
        with open(path) as f:
            state = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(state, dict) or state.get("phase", "normal") == "normal":
        return None
    return state.get("brand") or "talbots"


# -- feed values (integers only) -----------------------------------------------
def next_on_hand(current: int, rng: random.Random) -> int:
    """One minute of a store-network SKU/size: a few units sell, low stock restocks."""
    if current < 5 and rng.random() < 0.3:
        return current + rng.randint(30, 60)
    return max(0, current - rng.choice((0, 0, 1, 1, 2)))


def next_sale_price(list_price: float, rng: random.Random) -> float:
    """Whole-dollar markdowns ending in .99, never above list."""
    if rng.random() < 0.15:
        return list_price
    off = rng.choice((0, 0, 0, 10, 20))
    return round(max(list_price - off, 9.99), 2)


# -- OpenLineage ---------------------------------------------------------------
def dataset(brand: str, table: str, host: str, port: int = 5432) -> Dict[str, str]:
    return {"namespace": f"postgres://{host}:{port}", "name": f"{DATABASE}.{schema_for(brand)}.{table}"}


def _tags(schema_url: str, pairs: Iterable[Tuple[str, str]]) -> Dict[str, Any]:
    return {
        "_producer": PRODUCER,
        "_schemaURL": schema_url,
        "tags": [{"key": k, "value": v, "source": "USER"} for k, v in pairs],
    }


def build_run_event(
    event_type: str,
    job: str,
    brand: str,
    run_id: str,
    host: str,
    event_time: Optional[datetime] = None,
    error: Optional[str] = None,
    row_counts: Optional[Dict[str, int]] = None,
    run_tags: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """An OpenLineage RunEvent for one brand's run of one of JOBS, in the shape
    Datadog's custom-jobs intake requires (jobType job facet is mandatory)."""
    if event_type not in ("START", "RUNNING", "COMPLETE", "FAIL"):
        raise ValueError(f"unsupported eventType {event_type}")
    name = job_name(job, brand)
    inputs, outputs = JOBS[job]
    when = (event_time or datetime.now(timezone.utc)).astimezone(timezone.utc)
    run: Dict[str, Any] = {"runId": run_id}
    run_facets: Dict[str, Any] = {}
    if run_tags:
        run_facets["tags"] = _tags(RUN_TAGS_SCHEMA, sorted(run_tags.items()))
    if error:
        run_facets["errorMessage"] = {
            "_producer": PRODUCER,
            "_schemaURL": ERROR_SCHEMA,
            "message": error,
            "programmingLanguage": "Python",
        }
    if run_facets:
        run["facets"] = run_facets

    out_datasets = []
    for table in outputs:
        ds: Dict[str, Any] = dataset(brand, table, host)
        if row_counts and table in row_counts and event_type != "START":
            ds["outputFacets"] = {
                "outputStatistics": {
                    "_producer": PRODUCER,
                    "_schemaURL": OUTPUT_STATS_SCHEMA,
                    "rowCount": int(row_counts[table]),
                }
            }
        out_datasets.append(ds)

    return {
        "eventTime": when.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "eventType": event_type,
        "producer": PRODUCER,
        "schemaURL": "https://openlineage.io/spec/2-0-2/OpenLineage.json#/$defs/RunEvent",
        "run": run,
        "job": {
            "namespace": JOB_NAMESPACE,
            "name": name,
            "facets": {
                "jobType": {
                    "_producer": PRODUCER,
                    "_schemaURL": JOB_TYPE_SCHEMA,
                    "processingType": "BATCH",
                    "integration": INTEGRATION,
                    "jobType": "JOB",
                },
                "tags": _tags(JOB_TAGS_SCHEMA, (
                    ("_dd.ol_service", SERVICE),
                    ("brand", brand),
                    ("team", "dd-demo-retail"),
                    ("vertical", "retail"),
                    ("env", "demo"),
                )),
            },
        },
        "inputs": [dataset(brand, t, host) for t in inputs],
        "outputs": out_datasets,
    }


class LineageEmitter:
    """POSTs RunEvents to Datadog's OpenLineage intake. Without an API key it
    only logs (local dry runs)."""

    def __init__(self, api_key: str, site: str, timeout: float = 10.0) -> None:
        self.api_key = api_key
        self.url = f"https://data-obs-intake.{site}/api/v1/lineage"
        self.timeout = timeout

    def emit(self, event: Dict[str, Any]) -> bool:
        if not self.api_key:
            logger.debug("dry run, not sending %s %s", event["eventType"], event["job"]["name"])
            return False
        req = urllib.request.Request(
            self.url,
            data=json.dumps(event).encode(),
            method="POST",
            headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return 200 <= resp.status < 300
        except urllib.error.HTTPError as exc:
            logger.warning("OpenLineage intake rejected %s %s: %s %s", event["eventType"],
                           event["job"]["name"], exc.code, exc.read()[:300])
        except (urllib.error.URLError, OSError) as exc:
            logger.warning("OpenLineage intake unreachable: %s", exc)
        return False


# -- warehouse writes (schema names come from schema_for, a fixed whitelist) --
def rank_recommendations_sql(schema: str) -> str:
    return f"""
WITH ranked AS (
    SELECT i.sku, i.size, c.product_name, i.on_hand, i.updated_at,
           row_number() OVER (ORDER BY i.on_hand DESC, i.sku, i.size) AS rank
    FROM {schema}.inventory_levels i
    JOIN {schema}.catalog_items c USING (sku)
    JOIN {schema}.prices p USING (sku)
    WHERE i.on_hand > 0
)
INSERT INTO {schema}.rec_candidates
    (rank, sku, size, product_name, on_hand_at_snapshot, inventory_snapshot_at,
     snapshot_age_min, generated_at)
SELECT rank, sku, size, product_name, on_hand, updated_at,
       round(extract(epoch FROM now() - updated_at) / 60)::int, now()
FROM ranked WHERE rank <= {RECS_PER_BRAND}
ON CONFLICT (rank) DO UPDATE SET
    sku = EXCLUDED.sku, size = EXCLUDED.size, product_name = EXCLUDED.product_name,
    on_hand_at_snapshot = EXCLUDED.on_hand_at_snapshot,
    inventory_snapshot_at = EXCLUDED.inventory_snapshot_at,
    snapshot_age_min = EXCLUDED.snapshot_age_min, generated_at = EXCLUDED.generated_at
"""


def stale_minutes(conn: Any, brand: str) -> int:
    with conn.cursor() as cur:
        cur.execute("SELECT round(extract(epoch FROM now() - max(updated_at)) / 60)::int "
                    f"FROM {schema_for(brand)}.inventory_levels")
        row = cur.fetchone()
    return int(row[0] or 0) if row else 0


def load_inventory(conn: Any, brand: str, rng: random.Random) -> int:
    schema = schema_for(brand)
    with conn.cursor() as cur:
        cur.execute(f"SELECT sku, size, on_hand FROM {schema}.inventory_levels")
        rows = [(s, z, next_on_hand(int(q), rng)) for s, z, q in cur.fetchall()]
        cur.executemany(
            f"INSERT INTO {schema}.inventory_levels (sku, size, on_hand, updated_at) "
            "VALUES (%s, %s, %s, now()) ON CONFLICT (sku, size) "
            "DO UPDATE SET on_hand = EXCLUDED.on_hand, updated_at = EXCLUDED.updated_at", rows)
    return len(rows)


def load_catalog(conn: Any, brand: str) -> int:
    with conn.cursor() as cur:
        cur.execute(f"UPDATE {schema_for(brand)}.catalog_items SET updated_at = now()")
        return cur.rowcount


def load_prices(conn: Any, brand: str, rng: random.Random) -> int:
    schema = schema_for(brand)
    with conn.cursor() as cur:
        cur.execute(f"SELECT sku, list_price_usd FROM {schema}.prices")
        rows = [(next_sale_price(float(lp), rng), s) for s, lp in cur.fetchall()]
        cur.executemany(f"UPDATE {schema}.prices SET sale_price_usd = %s, updated_at = now() "
                        "WHERE sku = %s", rows)
    return len(rows)


def load_customer_360(conn: Any, brand: str) -> int:
    schema = schema_for(brand)
    with conn.cursor() as cur:
        cur.execute(
            f"UPDATE {schema}.customer_360 SET lifetime_orders = lifetime_orders + 1, "
            f"last_order_at = now() WHERE customer_id IN "
            f"(SELECT customer_id FROM {schema}.customer_360 ORDER BY random() LIMIT 5)")
        cur.execute(f"UPDATE {schema}.customer_360 SET updated_at = now()")
        return cur.rowcount


def run_recommender(conn: Any, brand: str) -> int:
    with conn.cursor() as cur:
        cur.execute(rank_recommendations_sql(schema_for(brand)))
        return cur.rowcount


# -- one cycle -----------------------------------------------------------------
def run_job(conn: Any, emitter: LineageEmitter, host: str, job: str, brand: str, work, *,
            fail_message=None, run_tags: Optional[Dict[str, str]] = None) -> str:
    """START -> work() -> COMPLETE/FAIL for one brand's run of one job. `work`
    returns the output row count; `fail_message()` returns an error string to
    end the run as FAIL instead (work is then skipped)."""
    run_id = str(uuid.uuid4())
    name = job_name(job, brand)
    extra = {"run_id": run_id, "job": name, "brand": brand}
    emitter.emit(build_run_event("START", job, brand, run_id, host, run_tags=run_tags))
    error = fail_message() if fail_message else None
    if error:
        emitter.emit(build_run_event("FAIL", job, brand, run_id, host, error=error, run_tags=run_tags))
        logger.warning("%s FAIL: %s", name, error, extra=extra)
        return "FAIL"
    try:
        rows = work()
        conn.commit()
    except Exception as exc:  # the run fails, the loop keeps going
        conn.rollback()
        logger.exception("%s failed", name, extra=extra)
        emitter.emit(build_run_event("FAIL", job, brand, run_id, host,
                                     error=f"{type(exc).__name__}: {exc}", run_tags=run_tags))
        return "FAIL"
    emitter.emit(build_run_event("COMPLETE", job, brand, run_id, host,
                                 row_counts={JOBS[job][1][0]: rows}, run_tags=run_tags))
    logger.info("%s COMPLETE (%d rows)", name, rows, extra=extra)
    return "COMPLETE"


def run_brand(conn: Any, emitter: LineageEmitter, host: str, brand: str, rng: random.Random,
              stalled: Optional[str]) -> Dict[str, str]:
    """One brand's five jobs. Only the stalled brand's inventory feed fails."""

    def stall_error() -> Optional[str]:
        if brand != stalled:
            return None
        return (f"{brand} inventory drop not received from the vendor feed "
                f"(last load {stale_minutes(conn, brand)} min ago); 0 rows loaded")

    return {
        "catalog_feed": run_job(conn, emitter, host, "catalog_feed", brand,
                                lambda: load_catalog(conn, brand)),
        "pricing_feed": run_job(conn, emitter, host, "pricing_feed", brand,
                                lambda: load_prices(conn, brand, rng)),
        "inventory_feed": run_job(conn, emitter, host, "inventory_feed", brand,
                                  lambda: load_inventory(conn, brand, rng), fail_message=stall_error,
                                  run_tags={"incident_domain": "data-quality"} if brand == stalled else None),
        "customer_360_feed": run_job(conn, emitter, host, "customer_360_feed", brand,
                                     lambda: load_customer_360(conn, brand)),
        "ai_recommender": run_job(conn, emitter, host, "ai_recommender", brand,
                                  lambda: run_recommender(conn, brand)),
    }


def run_cycle(conn: Any, emitter: LineageEmitter, host: str, rng: random.Random,
              state_path: str = RECS_STATE_FILE) -> Dict[str, Dict[str, str]]:
    stalled = stalled_brand(state_path)
    return {brand: run_brand(conn, emitter, host, brand, rng, stalled) for brand in BRANDS}


# -- entry point ---------------------------------------------------------------
class JsonFormatter(logging.Formatter):
    """JSON logs; openlineage.run_id ties each line to its job run in Datadog."""

    def format(self, record: logging.LogRecord) -> str:
        out: Dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, timezone.utc).isoformat(),
            "status": record.levelname.lower(),
            "logger": record.name,
            "message": record.getMessage(),
        }
        if getattr(record, "run_id", None):
            out["openlineage"] = {"run_id": record.run_id, "job_name": getattr(record, "job", None)}
            out["brand"] = getattr(record, "brand", None)
        if record.exc_info:
            out["error"] = {"stack": self.formatException(record.exc_info)}
        return json.dumps(out)


def main() -> None:
    import psycopg

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    logging.basicConfig(level=logging.INFO, handlers=[handler])

    host = os.environ.get("OL_POSTGRES_HOST", "retail-warehouse")
    interval = int(os.environ.get("FEED_INTERVAL_SEC", "60"))
    emitter = LineageEmitter(os.environ.get("DD_API_KEY", ""), os.environ.get("DD_SITE", "datadoghq.com"))
    dsn = (f"host={os.environ.get('PGHOST', 'retail-warehouse')} port={os.environ.get('PGPORT', '5432')} "
           f"dbname={os.environ.get('PGDATABASE', 'knitwell')} user={os.environ.get('PGUSER', 'knitwell')} "
           f"password={os.environ.get('PGPASSWORD', 'knitwell')} application_name={SERVICE}")
    rng = random.Random()
    logger.info("feed loader up: every %ds, lineage namespace postgres://%s:5432", interval, host)
    conn = None
    while True:
        started = time.monotonic()
        try:
            if conn is None or conn.closed:
                conn = psycopg.connect(dsn)
            run_cycle(conn, emitter, host, rng)
        except psycopg.OperationalError as exc:
            logger.warning("warehouse unavailable: %s", exc)
            conn = None
        time.sleep(max(1.0, interval - (time.monotonic() - started)))


if __name__ == "__main__":
    main()
