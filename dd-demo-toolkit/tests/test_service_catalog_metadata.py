"""Catalog entity metadata: services.yaml `defaults:`, lifecycle, "Part of"
(application), links, and dashboard / runbook titles resolved to the live
asset URL at deploy time (their IDs change on every rebuild)."""

from pathlib import Path

import yaml

from dd_demo_toolkit.resources.services import ServiceCatalogManager

RETAIL = Path(__file__).resolve().parents[1] / "verticals" / "retail"


class FakeAPI:
    site = "datadoghq.com"

    def __init__(self, dashboards=(), notebooks=()):
        self.registered = []
        self._dashboards = [{"id": i, "title": t} for i, t in dashboards]
        self._notebooks = [{"id": i, "attributes": {"name": n}} for i, n in notebooks]
        self.list_calls = 0

    def register_service(self, payload):
        self.registered.append(payload)
        return {}

    def list_dashboards(self):
        self.list_calls += 1
        return {"dashboards": self._dashboards}

    def list_notebooks(self):
        self.list_calls += 1
        return {"data": self._notebooks}


def _write(tmp_path, doc):
    (tmp_path / "services.yaml").write_text(yaml.safe_dump(doc, allow_unicode=True))
    return str(tmp_path)


def test_defaults_metadata_and_title_links(tmp_path):
    path = _write(tmp_path, {
        "defaults": {"lifecycle": "production",
                     "links": [{"name": "Arch", "type": "doc", "url": "https://example.com/arch"}]},
        "services": [{
            "dd-service": "loft-storefront-api", "application": "KnitWell Digital Commerce",
            "dashboards": ["Command Center", "Missing board"], "runbooks": ["Checkout RCA"],
            "links": [{"name": "Source", "type": "repo", "url": "https://github.com/x/y", "provider": "github"}],
        }, {"dd-service": "xstore", "lifecycle": "legacy"}],
    })
    api = FakeAPI(dashboards=[("abc-123-def", "Command Center")], notebooks=[(42, "Checkout RCA")])
    result = ServiceCatalogManager().deploy(path, api, vertical_name="retail")

    assert result["total_errors"] == 0
    loft, xstore = api.registered
    assert loft["application"] == "KnitWell Digital Commerce"
    assert loft["lifecycle"] == "production"
    assert xstore["lifecycle"] == "legacy"  # service value wins over the default
    assert [(l["type"], l["url"]) for l in loft["links"]] == [
        ("doc", "https://example.com/arch"),
        ("repo", "https://github.com/x/y"),
        ("dashboard", "https://app.datadoghq.com/dashboard/abc-123-def"),
        ("runbook", "https://app.datadoghq.com/notebook/42"),
    ]  # the unknown dashboard title is skipped, not linked
    assert "dashboards" not in loft and "runbooks" not in loft  # never sent to the API
    assert api.list_calls == 2  # dashboards and notebooks listed once per deploy


def test_emoji_titles_become_plain_link_names(tmp_path):
    """The catalog API 400s on emoji in a link name; the notebook still matches by
    its full title."""
    title = "\U0001f6cd\ufe0f LOFT Web Checkout Regression RCA (flag \u2192 checkout)"
    path = _write(tmp_path, {"services": [{"dd-service": "a", "runbooks": [title]}]})
    api = FakeAPI(notebooks=[(7, title)])
    ServiceCatalogManager().deploy(path, api, vertical_name="retail")
    (link,) = api.registered[0]["links"]
    assert link["name"] == "LOFT Web Checkout Regression RCA (flag \u2192 checkout)"
    assert link["url"].endswith("/notebook/7")


def test_dry_run_never_lists_assets(tmp_path):
    path = _write(tmp_path, {"services": [{"dd-service": "a", "dashboards": ["X"]}]})
    api = FakeAPI()
    ServiceCatalogManager().deploy(path, api, dry_run=True, vertical_name="retail")
    assert api.list_calls == 0


def test_every_retail_service_names_real_assets():
    """Each retail service is Part of a system and links to a dashboard; every
    dashboard / runbook title it names exists in the vertical."""
    doc = yaml.safe_load((RETAIL / "services.yaml").read_text())
    boards = {yaml.safe_load(p.read_text())["title"] for p in (RETAIL / "dashboards").glob("*.json")}
    notebooks = {nb["name"] for nb in yaml.safe_load((RETAIL / "notebooks.yaml").read_text())["notebooks"]}
    assert doc["defaults"]["lifecycle"] == "production"
    for svc in doc["services"]:
        assert svc.get("application"), svc["dd-service"]
        assert svc.get("dashboards"), svc["dd-service"]
        assert set(svc["dashboards"]) <= boards, svc["dd-service"]
        assert set(svc.get("runbooks", [])) <= notebooks, svc["dd-service"]
        for link in svc.get("links", []):
            assert link["type"] in ("repo", "doc", "runbook", "dashboard", "other")
            assert link["url"].startswith("http"), link
