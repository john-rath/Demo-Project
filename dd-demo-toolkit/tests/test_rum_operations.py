"""RUM operations (Journey Monitoring): retail ships journeys and the manager deploys them."""

from pathlib import Path

from dd_demo_toolkit.resources.manager import ResourceManager
from dd_demo_toolkit.resources.rum_operations import OPERATIONS_ENDPOINT, RUMOperationManager

RETAIL = Path(__file__).resolve().parent.parent / "verticals" / "retail"


class _FakeAPI:
    def __init__(self, existing=None):
        self.existing = existing or []
        self.posted = []
        self.deleted = []

    def _request(self, method, endpoint, json_data=None, params=None):
        if method == "POST":
            self.posted.append(json_data)
            return {"data": {"id": f"op-{len(self.posted)}"}}
        if method == "DELETE":
            self.deleted.append(endpoint.rsplit("/", 1)[-1])
            return {}
        assert endpoint == OPERATIONS_ENDPOINT
        return {"data": self.existing}


def test_registered_resource_type():
    assert "rum_operations" in ResourceManager.RESOURCE_TYPES


def test_retail_deploy_creates_three_journeys(monkeypatch):
    monkeypatch.setenv("DD_RUM_APPLICATION_ID", "app-uuid")
    api = _FakeAPI()
    res = RUMOperationManager().deploy(str(RETAIL), api, vertical_name="retail")
    assert res["total_errors"] == 0 and res["total_created"] == 3
    attrs = [p["data"]["attributes"] for p in api.posted]
    assert {a["name"] for a in attrs} == {"kw-checkout", "kw-browse-to-purchase", "kw-ai-recommendations"}
    for a in attrs:
        assert "vertical:retail" in a["tags"] and "dd-demo-toolkit:true" in a["tags"]
        assert a["start"]["query"].startswith("@application.id:app-uuid ")


def test_missing_app_id_reports_error(monkeypatch):
    monkeypatch.delenv("DD_RUM_APPLICATION_ID", raising=False)

    class NoApps(_FakeAPI):
        def _request(self, method, endpoint, json_data=None, params=None):
            return {"data": []}

    res = RUMOperationManager().deploy(str(RETAIL), NoApps(), vertical_name="retail")
    assert res["total_created"] == 0 and res["total_errors"] == 1


def test_teardown_only_deletes_matching_vertical():
    api = _FakeAPI([
        {"id": "a", "attributes": {"name": "x", "tags": ["vertical:retail"]}},
        {"id": "b", "attributes": {"name": "y", "tags": ["vertical:finance"]}},
    ])
    res = RUMOperationManager().teardown(api, "retail")
    assert res["deleted_ids"] == ["a"] and api.deleted == ["a"]
