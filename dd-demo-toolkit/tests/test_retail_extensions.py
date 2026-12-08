"""
Regression (2026-12-08): a UI Deploy (`dd-demo setup --clean`) must rebuild the
whole KnitWell demo and a teardown must leave nothing behind.

Before, the per-brand Data Observability monitors, the storefront trace
retention filter and the Synthetics tests were created by hand or by separate
make targets. The vertical-scoped monitor teardown deleted the Data
Observability monitors (they carry `vertical:retail`) and Deploy never
recreated them; the retention filter and the Synthetics tests were never torn
down. `verticals/retail/extensions.py` now owns them, through the generic
`extensions` resource type. Hermetic: fake API clients only.
"""

import importlib.util
from pathlib import Path

import pytest

from dd_demo_toolkit.resources.extensions import ExtensionManager
from dd_demo_toolkit.resources.manager import ResourceManager

ROOT = Path(__file__).parent.parent
EXT_PATH = ROOT / "verticals" / "retail" / "extensions.py"


@pytest.fixture()
def ext(monkeypatch):
    spec = importlib.util.spec_from_file_location("retail_extensions_under_test", EXT_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeAPI:
    def __init__(self, monitors=None, filters=None):
        self.monitors = list(monitors or [])
        self.filters = list(filters or [])
        self.calls = []

    def list_monitors(self):
        return {"monitors": self.monitors}

    def _request(self, method, endpoint, json_data=None, params=None):
        self.calls.append((method, endpoint, json_data))
        if endpoint == "/api/v2/apm/config/retention-filters" and method == "GET":
            return {"data": self.filters}
        return {}


class FakeSynthetics:
    PL_NAME = "KnitWell Stores Lab (demo)"
    DEFAULT_URL = "http://retail-storefront:8080"

    def __init__(self, has_pl=True):
        self.has_pl, self.upserted, self.deleted = has_pl, None, False

    def find_private_location(self, client):
        return {"id": "pl:knitwell"} if self.has_pl else None

    def rum_client_token_id(self, client, rum_app):
        return None

    def browser_brands(self, value):
        return ["loft"]

    def all_test_payloads(self, pl_id, url, rum_app, token, browser=None):
        return [{"name": "[Retail] LOFT checkout journey", "locations": [pl_id]}]

    def upsert_tests(self, client, payloads):
        self.upserted = payloads

    def list_tests(self, client):
        return []

    def is_managed(self, test):
        return True

    def delete_tests(self, client):
        self.deleted = True
        return ["abc-def-ghi"]


def test_extensions_run_last_in_every_deploy_and_teardown():
    assert list(ResourceManager.RESOURCE_TYPES)[-1] == "extensions"
    from dd_demo_toolkit.cli import ALL_RESOURCE_TYPES

    assert ALL_RESOURCE_TYPES[-1] == "extensions", "setup --clean must tear down and rebuild them too"


def test_deploy_creates_one_name_anchored_freshness_monitor_per_brand(ext, monkeypatch):
    synth = FakeSynthetics()
    monkeypatch.setattr(ext, "_synthetics", lambda: ((synth, object()), None))
    api = FakeAPI()
    result = ext.deploy(api, "retail")
    posts = [b for m, e, b in api.calls if m == "POST" and e == "/api/v1/monitor"]
    assert [p["name"] for p in posts].count(ext.JOB_MONITOR_NAME) == 1
    posts = [p for p in posts if p["name"] != ext.JOB_MONITOR_NAME]
    rows = [p for p in posts if p["name"].endswith("inventory row count")]
    assert len(rows) == 8, "built-in Row Count per brand fills the table page's Row Count chart"
    assert {p["options"]["variables"][0]["measure"] for p in rows} == {"row_count"}
    posts = [p for p in posts if p not in rows]
    assert len(posts) == 8 and result["total_errors"] == 0
    brands = {next(t for t in p["tags"] if t.startswith("brand:")) for p in posts}
    assert len(brands) == 8, "one monitor per brand, never a blended one"
    for p in posts:
        assert p["type"] == "data-quality alert"
        assert {"vertical:retail", "dd-demo-toolkit:true"} <= set(p["tags"]), "teardown must find it"
        var = p["options"]["variables"][0]
        schema = var["monitor_options"]["custom_sql"].rsplit("FROM ", 1)[1].split(".")[0]
        # Anchored by name (portable to a fresh org), on the brand's own table.
        assert var["filter"] == ("search for table where "
                                 f"`name:inventory_levels AND schema:{schema} AND database:knitwell`")
        assert "entity_id" not in var["filter"]
    # Retention filter created; Synthetics tests upserted on the private location.
    assert any(e == "/api/v2/apm/config/retention-filters" and m == "POST" for m, e, _ in api.calls)
    assert synth.upserted and synth.upserted[0]["locations"] == ["pl:knitwell"]


def test_deploy_without_clean_updates_instead_of_duplicating(ext, monkeypatch):
    monkeypatch.setattr(ext, "_synthetics", lambda: (None, "not mounted"))
    name = ext.stale_monitor_name("LOFT")
    api = FakeAPI(monitors=[{"id": 42, "name": name}],
                  filters=[{"id": "rf1", "attributes": {"name": ext.RETENTION_FILTER["name"]}}])
    result = ext.deploy(api, "retail")
    assert ("PUT", "/api/v1/monitor/42") in [(m, e) for m, e, _ in api.calls]
    assert sum(1 for m, e, _ in api.calls if m == "POST" and e == "/api/v1/monitor") == 16
    assert not any(m == "POST" and "retention-filters" in e for m, e, _ in api.calls), "filter duplicated"
    assert any("Synthetics" in s for s in result["skipped"])


def test_deploy_creates_the_openlineage_job_monitor_with_the_aastra_dialect(ext, monkeypatch):
    """Regression (2026-12-08): the job monitor was created by hand once, stayed No Data
    (metric dialect), and the next Deploy's vertical teardown deleted it for good."""
    monkeypatch.setattr(ext, "_synthetics", lambda: (None, "not mounted"))
    api = FakeAPI()
    ext.deploy(api, "retail")
    body = next(b for m, e, b in api.calls
                if m == "POST" and e == "/api/v1/monitor" and b["name"] == ext.JOB_MONITOR_NAME)
    assert body["type"] == "data-jobs alert"
    assert body["query"].startswith('formula("failed_runs(run_query)").by(entity_id,name)')
    assert {"vertical:retail", "dd-demo-toolkit:true"} <= set(body["tags"]), "teardown must find it"
    var = body["options"]["variables"][0]
    assert var["name"] == "run_query" and var["query_dialect"] == "aastra"
    assert var["job_type"].startswith("custom.ol.")
    # A catalog search by name, so it covers each brand's job and deploys on a fresh org.
    assert var["jobs_query"].startswith("search for data_job where ")
    assert "name:inventory_feed.*" in var["jobs_query"] and "entity_id" not in var["jobs_query"]


def test_deploy_skips_synthetics_until_the_private_location_exists(ext, monkeypatch):
    synth = FakeSynthetics(has_pl=False)
    monkeypatch.setattr(ext, "_synthetics", lambda: ((synth, object()), None))
    result = ext.deploy(FakeAPI(), "retail")
    assert synth.upserted is None
    assert any("retail-synthetics-pl" in s for s in result["skipped"]) and result["total_errors"] == 0


def test_teardown_removes_the_retention_filter_and_synthetics_but_keeps_the_location(ext, monkeypatch):
    synth = FakeSynthetics()
    monkeypatch.setattr(ext, "_synthetics", lambda: ((synth, object()), None))
    api = FakeAPI(filters=[{"id": "rf1", "attributes": {"name": ext.RETENTION_FILTER["name"]}},
                           {"id": "other", "attributes": {"name": "Error Default"}}])
    result = ext.teardown(api, "retail")
    deletes = [e for m, e, _ in api.calls if m == "DELETE"]
    assert deletes == ["/api/v2/apm/config/retention-filters/rf1"], "only our filter"
    assert synth.deleted and result["total_deleted"] == 2
    assert not any("private-locations" in e for m, e, _ in api.calls)


def test_vertical_teardown_removes_the_freshness_monitors(ext):
    """MonitorManager owns their removal (vertical tag), so teardown leaves none."""
    from dd_demo_toolkit.resources.monitors import MonitorManager

    body = ext.stale_monitor("loft", "loft", "LOFT")
    deleted = []

    class API(FakeAPI):
        def delete_monitor(self, monitor_id):
            deleted.append(monitor_id)
            return {}

    api = API(monitors=[{"id": 7, "name": body["name"], "type": body["type"], "tags": body["tags"]}])
    MonitorManager().teardown(api, "retail")
    assert deleted == [7]


def test_extension_manager_is_a_no_op_without_the_file_and_sweeps_all(tmp_path, monkeypatch):
    (tmp_path / "plain").mkdir()
    (tmp_path / "hooked").mkdir()
    (tmp_path / "hooked" / "extensions.py").write_text(
        "def teardown(api, vertical, dry_run=False):\n"
        "    return {'total_deleted': 3, 'total_errors': 0}\n")
    mgr = ExtensionManager(verticals_dir=str(tmp_path))
    assert mgr.deploy(str(tmp_path / "plain"), object()) == {"total_created": 0, "total_errors": 0}
    assert mgr.teardown(object(), "plain")["total_deleted"] == 0
    assert mgr.teardown(object(), None)["total_deleted"] == 3, "--all-verticals runs every hook"
