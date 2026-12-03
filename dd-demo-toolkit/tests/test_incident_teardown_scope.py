"""
Regression tests for IncidentManager.teardown scoping and resolution.

Bug (2026-12-03): ``list_incidents`` called ``GET /api/v2/incidents`` with a
``filter`` param the endpoint ignores, so it returned the first page of EVERY
incident in the org and ``dd-demo teardown`` tried to resolve them all. The
resolve PATCH sent a top-level ``status`` attribute, which the API ignores, so
nothing was actually resolved either. Incidents also have no tags (the create
payload's ``tags`` was dropped, and a ``tag:`` search query is a 400).

Fix: search ``GET /api/v2/incidents/search?query=teams:dd-demo-<v> AND
state:(active OR stable)`` (paged), stamp ``fields.teams`` on create, keep only
incidents that carry the toolkit team client-side, and resolve by setting
``fields.state`` to ``resolved``.
"""

from dd_demo_toolkit.resources.incidents import IncidentManager
from dd_demo_toolkit.utils.dd_api import DatadogAPIClient


def _incident(iid, teams, state="active", title=None):
    fields = {"state": {"type": "dropdown", "value": state}}
    if teams is not None:
        fields["teams"] = {"type": "autocomplete", "value": teams}
    return {"id": iid, "type": "incidents", "attributes": {"title": title or iid, "fields": fields}}


class _FakeAPI:
    """Returns every incident regardless of query, like the ignored filter did."""

    def __init__(self, incidents, fail_ids=()):
        self._incidents = incidents
        self._fail_ids = set(fail_ids)
        self.queries = []
        self.updates = []

    def list_incidents(self, query):
        self.queries.append(query)
        return {"data": list(self._incidents)}

    def update_incident(self, incident_id, payload):
        self.updates.append((incident_id, payload))
        if incident_id in self._fail_ids:
            raise RuntimeError("500 - boom")
        return {"data": {"id": incident_id}}


_ORG = [
    _incident("retail-1", ["dd-demo-retail"]),
    _incident("retail-stable", ["dd-demo-retail"], state="stable"),
    _incident("retail-done", ["dd-demo-retail"], state="resolved"),
    _incident("health-1", ["dd-demo-healthcare"]),
    _incident("customer-1", ["payments-sre"]),
    _incident("customer-untagged", None),
]


def test_teardown_resolves_only_this_verticals_live_incidents():
    api = _FakeAPI(_ORG)

    res = IncidentManager().teardown(api, vertical_name="retail")

    assert api.queries == ["teams:dd-demo-retail AND state:(active OR stable)"]
    assert sorted(res["resolved_ids"]) == ["retail-1", "retail-stable"]
    assert sorted(i for i, _ in api.updates) == ["retail-1", "retail-stable"]


def test_all_verticals_sweep_never_touches_customer_incidents():
    api = _FakeAPI(_ORG)

    res = IncidentManager().teardown(api, vertical_name=None)

    assert api.queries == ["teams:dd-demo-* AND state:(active OR stable)"]
    assert sorted(res["resolved_ids"]) == ["health-1", "retail-1", "retail-stable"]
    touched = {i for i, _ in api.updates}
    assert not touched & {"customer-1", "customer-untagged", "retail-done"}


def test_resolve_sets_state_field_not_status():
    api = _FakeAPI([_incident("retail-1", ["dd-demo-retail"])])

    IncidentManager().teardown(api, vertical_name="retail")

    (_, payload), = api.updates
    data = payload["data"]
    assert data["id"] == "retail-1"
    assert data["type"] == "incidents"
    assert data["attributes"] == {"fields": {"state": {"type": "dropdown", "value": "resolved"}}}


def test_failed_resolve_is_an_error_not_a_success():
    api = _FakeAPI([_incident("retail-1", ["dd-demo-retail"])], fail_ids={"retail-1"})

    res = IncidentManager().teardown(api, vertical_name="retail")

    assert res["total_resolved"] == 0
    assert res["total_errors"] == 1


def test_dry_run_makes_no_writes():
    api = _FakeAPI(_ORG)

    res = IncidentManager().teardown(api, vertical_name="retail", dry_run=True)

    assert res["total_resolved"] == 2
    assert api.updates == []


def test_declared_incident_carries_team_marker():
    payload = IncidentManager()._build_incident_payload("t", "SEV-3", "retail")
    fields = payload["data"]["attributes"]["fields"]
    assert fields["teams"] == {"type": "autocomplete", "value": ["dd-demo-retail"]}
    assert "tags" not in payload["data"]["attributes"]


def test_list_incidents_uses_search_endpoint_and_pages(monkeypatch):
    client = DatadogAPIClient.__new__(DatadogAPIClient)
    calls = []

    def fake_request(method, endpoint, json_data=None, params=None):
        calls.append((method, endpoint, dict(params or {})))
        offset = params["page[offset]"]
        n = 2 if offset == 0 else 1
        items = [{"data": {"id": f"inc-{offset + k}"}} for k in range(n)]
        return {"data": {"type": "incidents_search_results", "attributes": {"incidents": items}}}

    monkeypatch.setattr(client, "_request", fake_request)

    out = client.list_incidents(query="teams:dd-demo-retail AND state:active", page_size=2)

    assert [c[1] for c in calls] == ["/api/v2/incidents/search"] * 2
    assert calls[0][2]["query"] == "teams:dd-demo-retail AND state:active"
    assert "filter" not in calls[0][2]
    assert [c[2]["page[offset]"] for c in calls] == [0, 2]
    assert [i["id"] for i in out["data"]] == ["inc-0", "inc-1", "inc-2"]
