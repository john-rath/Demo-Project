"""
KnitWell storefront Synthetics (docker/knitwell_storefront/synthetics/manage_synthetics.py):
payload builders, idempotent create-or-update by name, delete by tag, and the
private-location worker config. Hermetic: an in-memory fake Datadog client.
"""

import importlib.util
import json
import os
import re
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / "docker" / "knitwell_storefront" / "synthetics" / "manage_synthetics.py"
INDEX_HTML = SCRIPT.parent.parent / "static" / "index.html"
PL = "pl:knitwell-stores-lab-demo-abc"


@pytest.fixture(scope="module")
def ms():
    spec = importlib.util.spec_from_file_location("kw_manage_synthetics", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeDatadog:
    def __init__(self, tests=None, locations=None):
        self.tests = {t["public_id"]: t for t in (tests or [])}
        self.locations = locations or []
        self.calls = []
        self._n = 0

    def request(self, method, path, body=None):
        self.calls.append((method, path))
        if method == "GET" and path == "/api/v1/synthetics/tests":
            return {"tests": list(self.tests.values())}
        if method == "GET" and path == "/api/v1/synthetics/locations":
            return {"locations": self.locations}
        if method == "POST" and path in ("/api/v1/synthetics/tests/browser", "/api/v1/synthetics/tests/api"):
            self._n += 1
            pid = f"new-{self._n:03d}"
            self.tests[pid] = {**body, "public_id": pid}
            return {"public_id": pid}
        if method == "PUT" and path.startswith("/api/v1/synthetics/tests/"):
            pid = path.rsplit("/", 1)[1]
            self.tests[pid] = {**body, "public_id": pid}
            return {"public_id": pid}
        if method == "POST" and path == "/api/v1/synthetics/tests/delete":
            for pid in body["public_ids"]:
                self.tests.pop(pid)
            return {}
        if method == "POST" and path == "/api/v1/synthetics/private-locations":
            return {"private_location": {"id": "pl:new-loc", "name": body["name"]},
                    "config": {"id": "pl:new-loc", "privateKey": "SECRET", "enableDefaultBlockedIpRanges": True}}
        raise AssertionError(f"unexpected call {method} {path}")


def _selectors(test):
    return [v["value"] for s in test["steps"] if "element" in s.get("params", {})
            for v in s["params"]["element"]["userLocator"]["values"]]


def _brand(t):
    brands = [tag.split(":", 1)[1] for tag in t["tags"] if tag.startswith("brand:")]
    assert len(brands) == 1, t["name"]  # exactly one brand per test, never a blended pool
    return brands[0]


def test_default_plan_fits_the_aop_browser_quota_and_covers_every_brand(ms):
    tests = ms.all_test_payloads(PL, rum_app_id="rum-app")
    browser = [t for t in tests if t["type"] == "browser"]
    assert len(browser) == 5  # 4 brand journeys + LOFT express = the AOP org quota
    assert {_brand(t) for t in browser} == set(ms.DEFAULT_BROWSER_BRANDS)
    names = {t["name"] for t in tests}
    for slug, name in ms.BRANDS.items():
        journey = f"[Retail] {name} checkout journey"
        assert (journey in names) != (journey + " (API)" in names)  # exactly one journey kind
        assert f"[Retail] {name} checkout API (standard pay)" in names
    assert ms.EXPRESS_TEST_NAME in names
    assert len(ms.BRANDS) == 8 and len(tests) == 20


def test_all_browser_mode_once_the_quota_is_raised(ms):
    tests = ms.all_test_payloads(PL, browser=ms.browser_brands("all"))
    browser = [t for t in tests if t["type"] == "browser"]
    assert len(browser) == 9
    assert not [t for t in tests if t["name"].endswith("(API)")]
    for slug, name in ms.BRANDS.items():
        assert any(t["name"] == f"[Retail] {name} checkout journey" for t in browser)


def test_browser_brands_parsing(ms):
    assert ms.browser_brands(None) == list(ms.DEFAULT_BROWSER_BRANDS)
    assert ms.browser_brands("") == list(ms.DEFAULT_BROWSER_BRANDS)
    assert ms.browser_brands("ALL") == list(ms.BRANDS)
    assert ms.browser_brands("soma, loft") == ["loft", "soma"]
    with pytest.raises(ValueError):
        ms.browser_brands("loft,old-navy")


def test_every_test_is_one_brand_named_by_its_display_name(ms):
    for t in ms.all_test_payloads(PL):
        brand = _brand(t)
        assert t["name"].startswith(f"[Retail] {ms.BRANDS[brand]} ")
        blob = json.dumps(t)
        for other in ms.BRANDS:
            if other != brand:
                assert f"/{other}" not in blob and f'\\"brand\\": \\"{other}\\"' not in blob, (t["name"], other)


def test_every_test_runs_from_the_private_location_with_the_managed_tags(ms):
    for t in ms.all_test_payloads(PL):
        assert t["locations"] == [PL]
        service = f"service:{_brand(t)}-cloud-pos" if "cloud POS" in t["name"] else "service:knitwell-storefront"
        assert {"vertical:retail", "dd-demo-toolkit:true", "team:dd-demo-retail", service} <= set(t["tags"])
        assert ms.is_managed(t)
        # Only existing tag keys (STYLE_GUIDE §2): brand is a retail location dimension.
        assert {tag.split(":", 1)[0] for tag in t["tags"]} <= {"vertical", "dd-demo-toolkit", "team",
                                                               "service", "brand"}


def test_brand_journey_shape(ms):
    t = ms.browser_test_payload("talbots", PL, base_url="http://retail-storefront:8080")
    assert t["config"]["request"]["url"] == "http://retail-storefront:8080/talbots"
    assert t["options"]["tick_every"] == 300
    assert _selectors(t) == [".cats > .cat-link:first-child", ".cats > .cat-link:first-child", ".grid > .product-card:first-child", '.size[data-size="M"]',
                             "#add-to-cart", "#checkout", "#pay-standard", "#order-id"]
    last = t["steps"][-1]
    assert last["type"] == "assertElementPresent"
    assert "#pay-express" not in json.dumps(t)  # standard pay only


def test_selectors_exist_in_the_storefront(ms):
    html = INDEX_HTML.read_text()
    ids = set(re.findall(r'id="([\w-]+)"', html))
    classes = {c for attr in re.findall(r'class="([^"]+)"', html) for c in attr.split()}
    for t in ms.all_test_payloads(PL):
        for sel in _selectors(t) if t["type"] == "browser" else []:
            kind, token = sel[0], re.match(r"^[#.]([\w-]+)", sel).group(1)
            assert token in (ids if kind == "#" else classes), sel
    assert {"pay-express", "pay-standard", "order-id"} <= ids


def test_express_test_pays_express_when_offered_with_fresh_shopper_probes(ms):
    t = ms.browser_test_payload("loft", PL, express=True)
    assert t["name"] == "[Retail] LOFT express pay checkout"
    js = [s for s in t["steps"] if s["type"] == "assertFromJavascript"]
    assert len(js) == 1 + ms.EXPRESS_PROBES
    code = js[0]["params"]["code"]
    assert code.index("#pay-express") < code.index("#pay-standard")  # express preferred
    gotos = [s["params"]["value"] for s in t["steps"] if s["type"] == "goToUrl"]
    assert gotos == ["http://retail-storefront:8080/loft/checkout"] * ms.EXPRESS_PROBES
    # Every payment attempt is followed by an order-id assertion.
    for i, s in enumerate(t["steps"]):
        if s["type"] == "assertFromJavascript":
            assert _selectors({"steps": [t["steps"][i + 1]]}) == ["#order-id"]


def test_rum_settings(ms):
    assert ms.rum_settings(None) == {"isEnabled": False}
    assert ms.rum_settings("app-1", 42) == {"isEnabled": True, "applicationId": "app-1", "clientTokenId": 42}
    t = ms.browser_test_payload("soma", PL, rum_app_id="app-1", client_token_id=42)
    assert t["options"]["rumSettings"]["applicationId"] == "app-1"


def test_api_checkout_test_per_brand(ms):
    for slug in ms.BRANDS:
        t = ms.api_test_payload(slug, PL)
        req = t["config"]["request"]
        assert (req["method"], req["url"]) == ("POST", "http://retail-storefront:8080/api/checkout")
        assert json.loads(req["body"]) == {"brand": slug, "method": "standard", "total": 98}
        assert _brand(t) == slug
        kinds = {a["type"] for a in t["config"]["assertions"]}
        assert kinds == {"statusCode", "responseTime", "body"}


def test_api_journey_walks_the_brand_pages_then_orders(ms):
    t = ms.api_journey_payload("soma", PL)
    assert (t["type"], t["subtype"], t["name"]) == ("api", "multi", "[Retail] Soma checkout journey (API)")
    urls = [s["request"]["url"] for s in t["config"]["steps"]]
    base = "http://retail-storefront:8080"
    assert urls == [f"{base}/soma", f"{base}/soma/p/soma-bras-0", f"{base}/api/recs?brand=soma&sku=soma-bras-0",
                    f"{base}/soma/checkout", f"{base}/api/checkout"]
    order = t["config"]["steps"][-1]
    assert order["request"]["method"] == "POST" and json.loads(order["request"]["body"])["brand"] == "soma"
    assert all(s["isCritical"] and s["subtype"] == "http" for s in t["config"]["steps"])


def test_first_sku_matches_the_storefront_catalog(ms):
    html = INDEX_HTML.read_text()
    cats = dict(re.findall(r"'([\w-]+)': \['(\w+)'", html))  # CATS overrides: brand -> first category
    default = re.search(r"DEFAULT_CATS = \['(\w+)'", html).group(1)
    for slug in ms.BRANDS:
        assert ms._first_sku(slug) == f"{slug}-{cats.get(slug, default).lower()}-0"


def test_cloud_pos_sale_per_pilot_brand(ms):
    """Regression (2026-12-08): the deck's tap-to-pickup story had Synthetics on the
    web checkout only; nothing tested the store register."""
    pos = [t for t in ms.all_test_payloads(PL) if "cloud POS" in t["name"]]
    assert sorted(_brand(t) for t in pos) == sorted(ms.POS_BRANDS) == ["chicos", "soma", "whbm"]
    for t in pos:
        brand = _brand(t)
        assert t["type"] == "api" and t["subtype"] == "multi"
        catalog, scan, tender = t["config"]["steps"]
        assert catalog["request"]["url"] == f"{ms.DEFAULT_POS_URL}/api/pos/catalog?brand={brand}"
        assert {v["name"] for v in catalog["extractedValues"]} == {"SKU", "ITEM", "PRICE"}
        assert scan["request"]["url"].endswith("/api/pos/scan") and "{{ SKU }}" in scan["request"]["body"]
        body = tender["request"]["body"]
        assert tender["request"]["url"].endswith("/api/pos/tender")
        # Gift card: the simulated terminal declines a share of cards on purpose.
        assert '"method": "gift_card"' in body and "{{ PRICE }}" in body
        filled = json.loads(body.replace("{{ SKU }}", "x").replace("{{ ITEM }}", "y").replace("{{ PRICE }}", "9"))
        assert filled["brand"] == brand and filled["items"] == [{"sku": "x", "name": "y", "price": 9}]
        assert any(isinstance(a["target"], dict) and a["target"].get("targetValue") == "KW-S"
                   for a in tender["assertions"])


def test_upsert_creates_then_updates_in_place(ms, capsys):
    dd = FakeDatadog()
    first = ms.upsert_tests(dd, ms.all_test_payloads(PL))
    assert len(first) == 20 and len(dd.tests) == 20
    second = ms.upsert_tests(dd, ms.all_test_payloads(PL))
    assert second == first  # same public IDs: updated, not duplicated
    assert len(dd.tests) == 20
    assert sum(1 for m, _ in dd.calls if m == "PUT") == 20


def test_switching_to_all_browser_prunes_the_api_journeys_first(ms):
    dd = FakeDatadog()
    ms.upsert_tests(dd, ms.all_test_payloads(PL))
    legacy = {"public_id": "t8g-se5-rvk", "name": "[Retail] Checkout API (standard pay)", "type": "api",
              "tags": ms.TAGS + ["brand:loft"]}
    dd.tests[legacy["public_id"]] = legacy
    ms.upsert_tests(dd, ms.all_test_payloads(PL, browser=ms.browser_brands("all")))
    names = {t["name"] for t in dd.tests.values()}
    assert not any(n.endswith("(API)") for n in names)
    assert "[Retail] Checkout API (standard pay)" not in names
    assert sum(1 for t in dd.tests.values() if t["type"] == "browser") == 9
    delete_at = dd.calls.index(("POST", "/api/v1/synthetics/tests/delete"))
    first_create = next(i for i, c in enumerate(dd.calls) if i > delete_at and c[0] == "POST")
    assert delete_at < first_create


def test_upsert_ignores_same_name_tests_it_does_not_manage(ms):
    foreign = {"public_id": "abc-def-ghi", "name": "[Retail] Soma checkout journey", "type": "browser",
               "tags": ["team:someone-else"]}
    dd = FakeDatadog(tests=[foreign])
    ms.upsert_tests(dd, [ms.browser_test_payload("soma", PL)])
    assert dd.tests["abc-def-ghi"] == foreign
    assert len(dd.tests) == 2


def test_delete_only_removes_managed_tests(ms):
    hospital = {"public_id": "62e-mdm-v4h", "name": "[Sensing Hospital] Care Portal", "type": "browser",
                "tags": ["dd-demo-toolkit:true", "vertical:healthcare"]}
    dd = FakeDatadog(tests=[hospital])
    ms.upsert_tests(dd, ms.all_test_payloads(PL))
    other_session = {"public_id": "zzz-zzz-zzz", "name": "[Retail] AAP probe", "type": "api",
                     "tags": ms.TAGS}
    dd.tests[other_session["public_id"]] = other_session
    deleted = ms.delete_tests(dd)
    assert len(deleted) == 20
    assert sorted(dd.tests) == ["62e-mdm-v4h", "zzz-zzz-zzz"]  # same tags, not our name: kept


def test_private_location_created_once_and_config_written_privately(ms, tmp_path, capsys):
    cfg = tmp_path / ".secrets" / "synthetics-pl-config.json"
    dd = FakeDatadog()
    assert ms.ensure_private_location(dd, cfg) == "pl:new-loc"
    assert oct(os.stat(cfg).st_mode & 0o777) == "0o600"
    written = json.loads(cfg.read_text())
    assert written["enableDefaultBlockedIpRanges"] is False  # must reach the 172.x storefront
    assert "SECRET" not in capsys.readouterr().out
    # Second run finds it by name and doesn't create another.
    dd.locations = [{"id": "pl:new-loc", "name": ms.PL_NAME}]
    assert ms.ensure_private_location(dd, cfg) == "pl:new-loc"
    assert sum(1 for c in dd.calls if c == ("POST", "/api/v1/synthetics/private-locations")) == 1


def test_private_location_payload(ms):
    p = ms.private_location_payload()
    assert p["name"] == "KnitWell Stores Lab (demo)"
    assert "vertical:retail" in p["tags"]


def test_existing_location_without_local_config_is_an_error(ms, tmp_path):
    dd = FakeDatadog(locations=[{"id": "pl:x", "name": ms.PL_NAME}])
    with pytest.raises(SystemExit):
        ms.ensure_private_location(dd, tmp_path / "missing.json")


def test_no_em_dashes_in_test_content(ms):
    blob = json.dumps(ms.all_test_payloads(PL), ensure_ascii=False)
    assert "—" not in blob


def test_upsert_keeps_going_past_a_rejected_test_then_fails(ms):
    class QuotaDatadog(FakeDatadog):
        def request(self, method, path, body=None):
            if method == "POST" and path.endswith("/tests/browser") and \
                    sum(1 for t in self.tests.values() if t["type"] == "browser") >= 3:
                raise RuntimeError("POST /api/v1/synthetics/tests/browser -> 402: Quota reached")
            return super().request(method, path, body)

    dd = QuotaDatadog()
    with pytest.raises(SystemExit, match="2 test"):
        ms.upsert_tests(dd, ms.all_test_payloads(PL))
    assert sum(1 for t in dd.tests.values() if t["type"] == "api") == 15  # API tests still deployed


def test_pause_browser_only_touches_our_browser_tests_and_run_skips_paused(ms):
    class StatusDatadog(FakeDatadog):
        def request(self, method, path, body=None):
            if method == "PUT" and path.endswith("/status"):
                self.tests[path.split("/")[-2]]["status"] = body["new_status"]
                self.calls.append((method, path))
                return True
            if method == "POST" and path == "/api/v1/synthetics/tests/trigger":
                self.calls.append((method, path))
                self.triggered = [t["public_id"] for t in body["tests"]]
                return {}
            return super().request(method, path, body)

    dd = StatusDatadog()
    ms.upsert_tests(dd, ms.all_test_payloads(PL))
    paused = ms.set_browser_status(dd, "paused")
    assert len(paused) == 5 and all(dd.tests[p]["type"] == "browser" for p in paused)
    ms.trigger_tests(dd)
    assert len(dd.triggered) == 15 and not set(dd.triggered) & set(paused)



def test_toolkit_dir_when_mounted_alone_like_the_make_targets_do(ms):
    # `make retail-synthetics-*` mounts only the synthetics folder at /synthetics;
    # parents[3] used to raise IndexError there, at import time.
    assert ms.toolkit_dir(Path("/synthetics/manage_synthetics.py")) == Path("/synthetics")
    assert ms.toolkit_dir(SCRIPT.resolve()) == SCRIPT.resolve().parents[3]
