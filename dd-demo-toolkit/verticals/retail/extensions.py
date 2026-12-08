"""
Retail extensions: the KnitWell assets the generic managers can't express,
deployed by `dd-demo setup` (the UI's Deploy) and removed by teardown, so a
rebuild through the UI matches the live demo and nothing lingers.

  * Data Observability: one freshness monitor per brand on its own
    `<schema>.inventory_levels` table (custom SQL over `updated_at`; Postgres has
    no table last-modified time). Anchored by schema + table NAME, not the
    catalog entity ID, so it deploys on a fresh org before the warehouse has
    ever run; the Agent receives the SQL over Remote Configuration once the
    table is in the catalog (verified 2026-12-08: delivered in about 80s).
    Plus the OpenLineage job-failure monitor, one group per brand's inventory
    feed job. It needs the `aastra` query dialect (a catalog search for the
    jobs): with the `metric` dialect the API accepts it but it stays No Data.
    Monitors carry the toolkit tags, so MonitorManager's teardown removes them.
  * APM retention filter: keeps every storefront trace (RUM -> APM linking,
    Session Replay -> error trace), matched by name, created when missing.
  * Synthetics: the per-brand checkout tests, via the same script as
    `make retail-synthetics-create` (mounted into the setup container). Needs
    the private location (`make retail-synthetics-pl`, once per org); without
    it the tests are skipped with a note. Teardown deletes the tests and keeps
    the private location, whose config the running worker depends on.
"""

import importlib.util
import logging
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

# (brand slug, warehouse schema, display name)
BRANDS = (
    ("ann-taylor", "ann_taylor", "Ann Taylor"),
    ("loft", "loft", "LOFT"),
    ("talbots", "talbots", "Talbots"),
    ("chicos", "chicos", "Chico's"),
    ("whbm", "whbm", "White House Black Market"),
    ("soma", "soma", "Soma"),
    ("lane-bryant", "lane_bryant", "Lane Bryant"),
    ("haven-well-within", "haven_well_within", "Haven Well Within"),
)
STALE_CRITICAL_SEC = 300
STALE_WARNING_SEC = 180

RETENTION_FILTER = {
    "name": "[Retail] KnitWell storefronts, Fabric, POS and AI content traces",
    "query": ("env:demo service:(*-storefront-api OR knitwell-storefront-api OR fabric-* "
              "OR *-cloud-pos OR *-xstore-pos OR product-content-agent)"),
}

SYNTHETICS_SCRIPT = Path(__file__).resolve().parents[2] / "docker" / "knitwell_storefront" / "synthetics" \
    / "manage_synthetics.py"


def stale_monitor_name(display: str) -> str:
    return f"[KnitWell] {display}: inventory stale over 5 min"


def stale_monitor(slug: str, schema: str, display: str, vertical_name: str = "retail") -> Dict[str, Any]:
    table = f"{schema}.inventory_levels"
    return {
        "name": stale_monitor_name(display),
        "type": "data-quality alert",
        "query": f'formula("query1").last("15m") > {STALE_CRITICAL_SEC}',
        "message": (
            f"{display} inventory (`knitwell.{table}`, retail-warehouse) has not loaded for "
            f"{{{{value}}}} seconds (normal: under 2 minutes). The {display} inventory feed job is "
            f"`inventory_feed.{schema}`.\n\nEach brand is its own schema, so other brands are "
            f"unaffected. Downstream: `ai_recommender.{schema}` keeps ranking sizes off the stale "
            f"snapshot (`{schema}.rec_candidates.snapshot_age_min`)."
        ),
        "tags": [f"vertical:{vertical_name}", "dd-demo-toolkit:true", "team:dd-demo-retail",
                 "incident_domain:data-quality", "env:demo", f"brand:{slug}",
                 "service:inventory-availability-api"],
        "priority": 3,
        "options": {
            "thresholds": {"critical": STALE_CRITICAL_SEC, "warning": STALE_WARNING_SEC},
            "notify_no_data": False,
            "include_tags": True,
            "variables": [{
                "data_source": "data_quality_metrics",
                "name": "query1",
                "measure": "custom",
                "filter": ("search for table where "
                           f"`name:inventory_levels AND schema:{schema} AND database:knitwell`"),
                "monitor_options": {
                    "crontab_override": "*/5 * * * *",
                    "custom_sql": ("SELECT round(extract(epoch FROM now() - max(updated_at)))::int "
                                   f"AS dd_value FROM {table}"),
                    "model_type_override": "freshness",
                },
            }],
        },
    }


def rows_monitor_name(display: str) -> str:
    return f"[KnitWell] {display}: inventory row count"


def rows_monitor(slug: str, schema: str, display: str, vertical_name: str = "retail") -> Dict[str, Any]:
    """Built-in Row Count on the brand's inventory table: what fills the table page's Row Count chart."""
    return {
        "name": rows_monitor_name(display),
        "type": "data-quality alert",
        "query": 'formula("query1").last("15m") < 1',
        "message": (f"{display} inventory (`knitwell.{schema}.inventory_levels`, retail-warehouse) "
                    "has no rows ({{value}})."),
        "tags": [f"vertical:{vertical_name}", "dd-demo-toolkit:true", "team:dd-demo-retail",
                 "incident_domain:data-quality", "env:demo", f"brand:{slug}",
                 "service:inventory-availability-api"],
        "priority": 4,
        "options": {
            "thresholds": {"critical": 1},
            "notify_no_data": False,
            "include_tags": True,
            "variables": [{
                "data_source": "data_quality_metrics",
                "name": "query1",
                "measure": "row_count",
                "filter": ("search for table where "
                           f"`name:inventory_levels AND schema:{schema} AND database:knitwell`"),
                "monitor_options": {"crontab_override": "*/5 * * * *"},
            }],
        },
    }


JOB_MONITOR_NAME = "[KnitWell] Inventory feed job failing, by brand (OpenLineage)"


def job_monitor(vertical_name: str = "retail") -> Dict[str, Any]:
    """Failed runs of each brand's `inventory_feed.<schema>` job, one group per job."""
    return {
        "name": JOB_MONITOR_NAME,
        "type": "data-jobs alert",
        "query": 'formula("failed_runs(run_query)").by(entity_id,name).last("1h") > 0',
        "message": (
            "Inventory feed job `{{name.name}}` failed (OpenLineage, `retail-feed-loader`). That "
            "brand's `inventory_levels` table stops loading and goes stale; each brand is its own "
            "job and schema, so the other brands keep loading."
        ),
        "tags": [f"vertical:{vertical_name}", "dd-demo-toolkit:true", "team:dd-demo-retail",
                 "incident_domain:data-quality", "env:demo", "service:inventory-availability-api"],
        "priority": 3,
        "options": {
            "thresholds": {"critical": 0},
            "notify_no_data": False,
            "include_tags": True,
            "variables": [{
                "name": "run_query",
                "job_type": "custom.ol.knitwell-feeds",
                "query_dialect": "aastra",
                "jobs_query": ("search for data_job where "
                               "`integration:knitwell-feeds AND name:inventory_feed.*`"),
            }],
        },
    }


def _result() -> Dict[str, Any]:
    return {"created_names": [], "deleted_names": [], "skipped": [], "errors": [],
            "total_created": 0, "total_deleted": 0, "total_errors": 0}


def _fail(result: Dict[str, Any], msg: str) -> None:
    logger.error(msg)
    result["errors"].append(msg)
    result["total_errors"] += 1


# -- Data Observability monitors ---------------------------------------------

def _deploy_stale_monitors(api_client, vertical_name: str, dry_run: bool, result: Dict[str, Any]) -> None:
    existing = {}
    if not dry_run:
        listed = api_client.list_monitors()
        for m in listed if isinstance(listed, list) else listed.get("monitors", []):
            existing.setdefault(m.get("name"), m.get("id"))
    bodies = [stale_monitor(slug, schema, display, vertical_name) for slug, schema, display in BRANDS]
    bodies += [rows_monitor(slug, schema, display, vertical_name) for slug, schema, display in BRANDS]
    for body in bodies + [job_monitor(vertical_name)]:
        if dry_run:
            result["created_names"].append(body["name"])
            result["total_created"] += 1
            continue
        try:
            if existing.get(body["name"]):  # deploy without --clean: update in place, never duplicate
                api_client._request("PUT", f"/api/v1/monitor/{existing[body['name']]}", body)
            else:
                api_client._request("POST", "/api/v1/monitor", body)
            result["created_names"].append(body["name"])
            result["total_created"] += 1
        except RuntimeError as e:
            _fail(result, f"monitor {body['name']!r}: {e}")


# -- APM retention filter ------------------------------------------------------

def _retention_filters(api_client) -> List[Dict[str, Any]]:
    return api_client._request("GET", "/api/v2/apm/config/retention-filters").get("data", [])


def _deploy_retention_filter(api_client, dry_run: bool, result: Dict[str, Any]) -> None:
    name = RETENTION_FILTER["name"]
    if dry_run:
        result["created_names"].append(name)
        result["total_created"] += 1
        return
    try:
        if any((f.get("attributes") or {}).get("name") == name for f in _retention_filters(api_client)):
            result["skipped"].append(f"retention filter {name!r} (exists)")
            return
        api_client._request("POST", "/api/v2/apm/config/retention-filters", {"data": {
            "type": "apm_retention_filter",
            "attributes": {"name": name, "enabled": True, "filter_type": "spans-sampling-processor",
                           "rate": 1.0, "filter": {"query": RETENTION_FILTER["query"]}}}})
        result["created_names"].append(name)
        result["total_created"] += 1
    except RuntimeError as e:
        _fail(result, f"retention filter {name!r}: {e}")


def _teardown_retention_filter(api_client, dry_run: bool, result: Dict[str, Any]) -> None:
    try:
        for f in _retention_filters(api_client):
            if (f.get("attributes") or {}).get("name") == RETENTION_FILTER["name"]:
                if not dry_run:
                    api_client._request("DELETE", f"/api/v2/apm/config/retention-filters/{f['id']}")
                result["deleted_names"].append(RETENTION_FILTER["name"])
                result["total_deleted"] += 1
    except RuntimeError as e:
        _fail(result, f"retention filter teardown: {e}")


# -- Synthetics ----------------------------------------------------------------

def _synthetics():
    """The KnitWell Synthetics script and a client for it, or (None, reason)."""
    if not SYNTHETICS_SCRIPT.is_file():
        return None, f"{SYNTHETICS_SCRIPT} not found"
    api_key, app_key = os.getenv("DD_API_KEY", ""), os.getenv("DD_APP_KEY", "")
    if not (api_key and app_key):
        return None, "DD_API_KEY / DD_APP_KEY not set"
    spec = importlib.util.spec_from_file_location("knitwell_manage_synthetics", SYNTHETICS_SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return (module, module.DatadogClient(api_key, app_key, os.getenv("DD_SITE", "datadoghq.com"))), None


def _deploy_synthetics(dry_run: bool, result: Dict[str, Any]) -> None:
    loaded, why = _synthetics()
    if not loaded:
        result["skipped"].append(f"Synthetics tests ({why})")
        return
    ms, client = loaded
    try:
        loc = ms.find_private_location(client)
        if not loc:
            result["skipped"].append(f"Synthetics tests (no private location {ms.PL_NAME!r}: "
                                     "run `make retail-synthetics-pl` once, then Deploy again)")
            return
        rum_app = os.getenv("DD_RUM_APPLICATION_ID") or None
        payloads = ms.all_test_payloads(loc["id"], os.getenv("RETAIL_STOREFRONT_URL", ms.DEFAULT_URL), rum_app,
                                        ms.rum_client_token_id(client, rum_app),
                                        browser=ms.browser_brands(os.getenv("RETAIL_SYNTHETICS_BROWSER_BRANDS")))
        if not dry_run:
            ms.upsert_tests(client, payloads)
        result["created_names"] += [p["name"] for p in payloads]
        result["total_created"] += len(payloads)
    except (RuntimeError, ValueError, SystemExit) as e:
        _fail(result, f"Synthetics tests: {e}")


def _teardown_synthetics(dry_run: bool, result: Dict[str, Any]) -> None:
    loaded, why = _synthetics()
    if not loaded:
        result["skipped"].append(f"Synthetics tests ({why})")
        return
    ms, client = loaded
    try:
        if dry_run:
            names = [t["name"] for t in ms.list_tests(client) if ms.is_managed(t)]
        else:
            names = ms.delete_tests(client)
        result["deleted_names"] += list(names)
        result["total_deleted"] += len(names)
    except RuntimeError as e:
        _fail(result, f"Synthetics teardown: {e}")


# -- hooks -----------------------------------------------------------------------

def deploy(api_client, vertical_name: str, dry_run: bool = False) -> Dict[str, Any]:
    result = _result()
    try:
        _deploy_stale_monitors(api_client, vertical_name, dry_run, result)
    except RuntimeError as e:
        _fail(result, f"Data Observability monitors: {e}")
    _deploy_retention_filter(api_client, dry_run, result)
    _deploy_synthetics(dry_run, result)
    for note in result["skipped"]:
        logger.warning("retail extensions skipped: %s", note)
    return result


def teardown(api_client, vertical_name: Optional[str], dry_run: bool = False) -> Dict[str, Any]:
    """The Data Observability monitors go with MonitorManager (vertical tag)."""
    result = _result()
    _teardown_retention_filter(api_client, dry_run, result)
    _teardown_synthetics(dry_run, result)
    for note in result["skipped"]:
        logger.warning("retail extensions skipped: %s", note)
    return result
