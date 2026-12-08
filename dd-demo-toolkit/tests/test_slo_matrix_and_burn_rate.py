"""
SLO matrices, time-slice SLOs and burn-rate alerts (2026-12-08).

The retail vertical needs one SLO per brand (each its own budget, alert and
`brand:` tag) for ~40 SLO shapes, so `slos.yaml` grew `matrices:` +
`for_each:`. Latency and gauge SLOs are time-slice SLOs (no percentiles), sent
as `sli_specification.time_slice`. Each count SLO's aligned monitor is a
burn-rate alert the SLO manager creates with the new SLO's ID; SLO teardown
removes those alerts first, so none is left pointing at a deleted SLO.
Hermetic: an in-memory fake API, no network.
"""

import textwrap

import pytest
import yaml

from dd_demo_toolkit.resources.slos import SLOManager, expand_slos, list_all_slos
from dd_demo_toolkit.validation import slos as slo_validation

_SLOS_YAML = textwrap.dedent("""
    burn: &burn
      threshold: 14.4
      name: "[Retail] SLO Burn: ${slo_name}"
    matrices:
      brand:
        - {brand: loft, brand_name: LOFT}
        - {brand: soma, brand_name: Soma}
    slos:
      - name: "${brand_name}: Checkout API Success ≥ 95%"
        for_each: brand
        type: metric
        target: 95.0
        timeframe: "30d"
        query:
          numerator: "sum:trace.fastapi.request.hits{service:${brand}-storefront-api}.as_count() - sum:trace.fastapi.request.errors{service:${brand}-storefront-api}.as_count()"
          denominator: "sum:trace.fastapi.request.hits{service:${brand}-storefront-api}.as_count()"
        burn_rate_alert: *burn
        tags: ["brand:${brand}", "team:backend-engineering"]
      - name: "${brand_name}: Storefront LCP Under 2.5s"
        for_each: brand
        type: time_slice
        target: 95.0
        timeframe: "7d"
        time_slice:
          query: "avg:rum.measure.view.largest_contentful_paint{service:${brand}-storefront}"
          formula: "query1 / 1000000"
          comparator: "<"
          threshold: 2500
        tags: ["brand:${brand}"]
      - name: "All Brands: Fabric OMS Availability ≥ 99.9%"
        type: metric
        target: 99.9
        query:
          numerator: "sum:a{*}.as_count()"
          denominator: "sum:b{*}.as_count()"
""")


class _FakeAPI:
    def __init__(self, slos=None, monitors=None, fail_monitor_create=False):
        self.slos = list(slos or [])
        self.monitors = list(monitors or [])
        self.created_slos, self.created_monitors = [], []
        self.deleted_slos, self.deleted_monitors = [], []
        self.slo_list_params = []
        self.fail_monitor_create = fail_monitor_create

    def create_slo(self, payload):
        slo_id = f"slo{len(self.created_slos)}"
        self.created_slos.append(payload)
        return {"data": [{"id": slo_id, "name": payload["name"]}]}

    def create_monitor(self, payload):
        if self.fail_monitor_create:
            raise RuntimeError("400 - bad monitor")
        self.created_monitors.append(payload)
        return {"id": 1000 + len(self.created_monitors)}

    def _request(self, method, endpoint, json_data=None, params=None):
        assert (method, endpoint) == ("GET", "/api/v1/slo")
        self.slo_list_params.append(params)
        offset, limit = params["offset"], params["limit"]
        return {"data": self.slos[offset:offset + limit]}

    def list_monitors(self):
        return {"monitors": self.monitors}

    def delete_monitor(self, monitor_id):
        assert monitor_id not in self.deleted_monitors
        self.deleted_monitors.append(monitor_id)

    def delete_slo(self, slo_id):
        # Order matters: the alerts on this SLO must already be gone.
        live = {m["slo_id"] for m in self.monitors
                if m["type"] == "slo alert" and m["id"] not in self.deleted_monitors
                and "vertical:retail" in m["tags"]}
        assert slo_id not in live, f"SLO {slo_id} deleted before its burn-rate alert"
        self.deleted_slos.append(slo_id)


@pytest.fixture
def vertical(tmp_path):
    (tmp_path / "slos.yaml").write_text(_SLOS_YAML)
    return tmp_path


def test_for_each_emits_one_slo_per_row_with_values_substituted():
    slos = expand_slos(yaml.safe_load(_SLOS_YAML))
    assert [s["name"] for s in slos] == [
        "LOFT: Checkout API Success ≥ 95%",
        "Soma: Checkout API Success ≥ 95%",
        "LOFT: Storefront LCP Under 2.5s",
        "Soma: Storefront LCP Under 2.5s",
        "All Brands: Fabric OMS Availability ≥ 99.9%",
    ]
    soma = slos[1]
    assert "for_each" not in soma
    assert soma["tags"] == ["brand:soma", "team:backend-engineering"]
    assert "service:soma-storefront-api" in soma["query"]["denominator"]
    # The alert's own placeholder is filled at deploy time, not by the matrix.
    assert soma["burn_rate_alert"]["name"] == "[Retail] SLO Burn: ${slo_name}"
    # Copies are independent: tagging one must not leak into its sibling.
    slos[0]["tags"].append("x:y")
    assert "x:y" not in soma["tags"]


def test_for_each_naming_a_missing_matrix_is_an_error():
    with pytest.raises(KeyError, match="nope"):
        expand_slos({"slos": [{"name": "x", "type": "metric", "for_each": "nope"}]})


def test_deploy_sends_time_slice_spec_and_creates_a_burn_rate_alert_per_count_slo(vertical):
    api = _FakeAPI()
    result = SLOManager().deploy(str(vertical), api, vertical_name="retail")

    assert result["total_created"] == 5 and result["total_errors"] == 0
    lcp = api.created_slos[2]
    assert lcp["type"] == "time_slice" and "query" not in lcp
    assert lcp["thresholds"] == [{"target": 95.0, "timeframe": "7d"}]
    assert lcp["sli_specification"] == {"time_slice": {
        "comparator": "<",
        "threshold": 2500,
        "query_interval_seconds": 300,
        "query": {
            "formulas": [{"formula": "query1 / 1000000"}],
            "queries": [{"data_source": "metrics", "name": "query1",
                         "query": "avg:rum.measure.view.largest_contentful_paint{service:loft-storefront}"}],
        },
    }}

    # Only the two count SLOs that ask for one get an alert, on their own IDs.
    assert len(api.created_monitors) == 2 and len(result["alert_ids"]) == 2
    loft_alert = api.created_monitors[0]
    assert loft_alert["type"] == "slo alert"
    assert loft_alert["name"] == "[Retail] SLO Burn: LOFT: Checkout API Success ≥ 95%"
    assert loft_alert["query"] == (
        'burn_rate("slo0").over("30d").long_window("1h").short_window("5m") > 14.4'
    )
    assert loft_alert["options"]["thresholds"] == {"critical": 14.4}
    # Same tags as the SLO, so the vertical's monitor teardown removes it.
    assert {"vertical:retail", "dd-demo-toolkit:true", "brand:loft"} <= set(loft_alert["tags"])
    assert 'burn_rate("slo1")' in api.created_monitors[1]["query"]


def test_a_failed_alert_is_an_error_but_the_slo_stays(vertical):
    api = _FakeAPI(fail_monitor_create=True)
    result = SLOManager().deploy(str(vertical), api, vertical_name="retail")
    assert result["total_created"] == 5
    assert result["total_errors"] == 2
    assert all("Burn-rate alert" in e for e in result["errors"])


def test_teardown_deletes_this_verticals_slo_alerts_before_its_slos():
    tags = ["vertical:retail", "dd-demo-toolkit:true"]
    slos = [{"id": f"s{i}", "name": f"slo {i}", "tags": tags} for i in range(3)]
    slos.append({"id": "other", "name": "customer SLO", "tags": ["team:payments"]})
    monitors = [
        {"id": 1, "type": "slo alert", "tags": tags, "slo_id": "s0"},
        {"id": 2, "type": "slo alert", "tags": tags, "slo_id": "s1"},
        {"id": 3, "type": "slo alert", "tags": ["team:payments"], "slo_id": "other"},
        {"id": 4, "type": "query alert", "tags": tags, "slo_id": None},
    ]
    api = _FakeAPI(slos=slos, monitors=monitors)

    result = SLOManager().teardown(api, vertical_name="retail")

    assert result["total_errors"] == 0, result["errors"]
    assert api.deleted_monitors == [1, 2]  # not the customer's alert, not query alerts
    assert sorted(api.deleted_slos) == ["s0", "s1", "s2"]
    assert result["deleted_alert_ids"] == [1, 2]


def test_slo_listing_pages_past_the_first_thousand():
    slos = [{"id": f"s{i}", "tags": []} for i in range(2500)]
    api = _FakeAPI(slos=slos)
    assert len(list_all_slos(api)) == 2500
    assert [p["offset"] for p in api.slo_list_params] == [0, 1000, 2000]


def test_validator_checks_the_expanded_slos(tmp_path):
    path = tmp_path / "slos.yaml"
    path.write_text(textwrap.dedent("""
        matrices:
          brand: [{brand: loft}]
        slos:
          - name: "${brand_name}: typo'd placeholder"
            for_each: brand
            type: metric
            query:
              numerator: "sum:a{brand:${brand}}.as_count()"
              denominator: "sum:b{brand:${brand}}.as_count()"
          - name: "bad slice"
            type: time_slice
            time_slice: {query: "p95:x{*}", comparator: "!=", threshold: "fast", query_interval_seconds: 30}
    """))
    findings = slo_validation.validate(path)
    by_rule = {}
    for f in findings:
        by_rule.setdefault(f.rule_id, []).append(f.message)
    assert any("${brand_name}" in m for m in by_rule["DDS006"])
    assert len(by_rule["DDS007"]) == 3  # comparator, threshold, interval
    assert by_rule["DDS002"]  # percentile in a time-slice query
