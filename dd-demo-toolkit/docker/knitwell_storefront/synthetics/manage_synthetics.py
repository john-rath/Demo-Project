"""Create / update / delete the real Datadog Synthetics for the KnitWell storefront.

The storefront is not public: it is the `retail-storefront` compose service, so
every test runs from a Synthetics **private location** whose worker sits on the
compose network and reaches `http://retail-storefront:8080` by service DNS.

What it manages (all tagged vertical:retail, dd-demo-toolkit:true,
team:dd-demo-retail, service:knitwell-storefront):

Every brand stays separate: each test exercises ONE brand, carries
`brand:<slug>` and is named with the brand's display name.

  * One checkout journey per brand, "[Retail] <Brand> checkout journey": home,
    category, PDP, add to bag, checkout with standard pay, `#order-id` visible.
    It is a browser test for the brands in RETAIL_SYNTHETICS_BROWSER_BRANDS and a
    multistep API test, "[Retail] <Brand> checkout journey (API)", for the rest
    (the AOP org caps browser tests at 5). `all` makes all 8 browser tests.
  * 1 browser test "[Retail] LOFT express pay checkout": the same journey, but it
    pays with Express Pay whenever the `express-pay-v2` flag offers it, plus a
    few fresh-shopper express probes. Green normally (the flag is at 0%, so it
    pays standard); red during the LOFT express-pay incident while the standard
    pay tests stay green.
  * One API test per brand, "[Retail] <Brand> checkout API (standard pay)", on
    POST /api/checkout for that brand.

Idempotent: tests are matched by name and updated in place (PUT), created when
missing; tests this script names but the current plan doesn't (e.g. a brand's
API journey after it moves to a browser test) are deleted first, which frees
quota. `delete` removes only tests this script names. The private location is
found by name, so its ID never has to live in `.env`.

Usage (wrapped by `make retail-synthetics-create` / `-delete`, run under
`op run` so the keys resolve; stdlib only, so the host python3 is enough):

    python manage_synthetics.py private-location   # create PL + write worker config
    python manage_synthetics.py create             # create or update every test
    python manage_synthetics.py run                # trigger every live test now
    python manage_synthetics.py pause-browser      # pause / resume the browser tests
    python manage_synthetics.py resume-browser
    python manage_synthetics.py delete             # delete the tests (PL is kept)
    python manage_synthetics.py delete-private-location

Env:
    DD_API_KEY, DD_APP_KEY, DD_SITE         Datadog auth
    RETAIL_SYNTHETICS_PRIVATE_LOCATION_ID   optional "pl:..."; else looked up by name
    DD_RUM_APPLICATION_ID                   optional; links browser tests to the
                                            "KnitWell Storefront" RUM app
    RETAIL_STOREFRONT_URL                   default http://retail-storefront:8080
    RETAIL_SYNTHETICS_PL_CONFIG             default <toolkit>/.secrets/synthetics-pl-config.json
    RETAIL_SYNTHETICS_BROWSER_BRANDS        brands with a browser journey: comma-separated
                                            slugs or `all` (default: the 4 biggest brands,
                                            ann-taylor,loft,talbots,chicos)
"""

from __future__ import annotations

import json
import os
import ssl
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional

PL_NAME = "KnitWell Stores Lab (demo)"
PL_DESCRIPTION = (
    "Synthetics worker on the KnitWell demo compose network; reaches the private "
    "retail-storefront service. Managed by dd-demo-toolkit."
)
DEFAULT_URL = "http://retail-storefront:8080"
# <toolkit>/docker/knitwell_storefront/synthetics/ in the repo; the Make targets
# mount just this folder at /synthetics and pass RETAIL_SYNTHETICS_PL_CONFIG.
def toolkit_dir(script: Path) -> Path:
    return script.parents[3] if len(script.parents) > 3 else script.parent


TOOLKIT_DIR = toolkit_dir(Path(__file__).resolve())
DEFAULT_PL_CONFIG = TOOLKIT_DIR / ".secrets" / "synthetics-pl-config.json"

TAGS = ["vertical:retail", "dd-demo-toolkit:true", "team:dd-demo-retail", "service:knitwell-storefront"]

# Slug (the storefront path) → display name, in the storefront's brand-bar order.
BRANDS = {
    "ann-taylor": "Ann Taylor",
    "loft": "LOFT",
    "talbots": "Talbots",
    "chicos": "Chico's",
    "whbm": "White House Black Market",
    "soma": "Soma",
    "lane-bryant": "Lane Bryant",
    "haven-well-within": "Haven Well Within",
}
# 4 browser journeys + the LOFT express test = the AOP org's 5 browser tests.
DEFAULT_BROWSER_BRANDS = ("ann-taylor", "loft", "talbots", "chicos")
EXPRESS_BRAND = "loft"
EXPRESS_PROBES = 3  # fresh-shopper express attempts after the main journey

BROWSER_TICK_SEC = 300
API_TICK_SEC = 60

# Cloud POS sale tests. Chico's only: the AOP org caps multistep API tests at 5
# and the four API checkout journeys use the rest (402 "Quota reached for multi
# tests"). Soma and WHBM also run the cloud POS (docker/knitwell_pos
# POS_PILOT_BRANDS) and fit here once the quota is raised; the other five run
# the legacy Xstore lanes, which have no HTTP register to test.
POS_BRANDS = ("chicos",)
DEFAULT_POS_URL = "http://retail-pos:8080"

# Clicks Express Pay when the express-pay-v2 flag offers it, else Place order.
# Synchronous on purpose: the next step waits for the outcome.
PAY_EXPRESS_IF_OFFERED_JS = (
    "const b = document.querySelector('#pay-express') || document.querySelector('#pay-standard');\n"
    "if (!b) return false;\n"
    "b.click();\n"
    "return true;"
)


# ---------------------------------------------------------------------------
# Payload builders (pure: hermetic tests exercise these directly)
# ---------------------------------------------------------------------------


def browser_test_name(brand: str) -> str:
    return f"[Retail] {BRANDS[brand]} checkout journey"


def api_journey_name(brand: str) -> str:
    return f"[Retail] {BRANDS[brand]} checkout journey (API)"


def api_test_name(brand: str) -> str:
    return f"[Retail] {BRANDS[brand]} checkout API (standard pay)"


def pos_test_name(brand: str) -> str:
    return f"[Retail] {BRANDS[brand]} cloud POS sale"


EXPRESS_TEST_NAME = f"[Retail] {BRANDS[EXPRESS_BRAND]} express pay checkout"
# Names earlier versions created; pruned on create, removed on delete.
LEGACY_NAMES = {"[Retail] Checkout API (standard pay)"}


def known_names() -> set:
    """Every test name this script can create, in any mode."""
    names = {EXPRESS_TEST_NAME} | LEGACY_NAMES
    for b in BRANDS:
        names |= {browser_test_name(b), api_journey_name(b), api_test_name(b)}
    return names | {pos_test_name(b) for b in POS_BRANDS}


def browser_brands(value: Optional[str]) -> List[str]:
    """Parse RETAIL_SYNTHETICS_BROWSER_BRANDS ("all", "", or comma-separated slugs)."""
    if value is None or not value.strip():
        return list(DEFAULT_BROWSER_BRANDS)
    if value.strip().lower() == "all":
        return list(BRANDS)
    picked = [v.strip() for v in value.split(",") if v.strip()]
    unknown = [v for v in picked if v not in BRANDS]
    if unknown:
        raise ValueError(f"unknown brand slug(s) {unknown}; use {', '.join(BRANDS)} or all")
    return [b for b in BRANDS if b in picked]


def _css(selector: str) -> Dict[str, Any]:
    return {"userLocator": {"failTestOnCannotLocate": True, "values": [{"type": "css", "value": selector}]}}


def _click(name: str, selector: str) -> Dict[str, Any]:
    return {"name": name, "type": "click", "allowFailure": False, "timeout": 30,
            "params": {"element": _css(selector)}}


def _present(name: str, selector: str, timeout: int = 30) -> Dict[str, Any]:
    return {"name": name, "type": "assertElementPresent", "allowFailure": False, "timeout": timeout,
            "params": {"element": _css(selector)}}


def _journey_to_checkout(brand: str) -> List[Dict[str, Any]]:
    name = BRANDS[brand]
    return [
        # Selectors must match ONE element: browser steps fail on "Multiple
        # elements found" (seen on the first real runs under Rosetta).
        _present(f"{name} home page loads", ".cats > .cat-link:first-child"),
        _click("Open the first category", ".cats > .cat-link:first-child"),
        _click("Open a product (PDP)", ".grid > .product-card:first-child"),
        _click("Pick size M", '.size[data-size="M"]'),
        _click("Add to bag", "#add-to-cart"),
        _click("Go to checkout", "#checkout"),
    ]


def browser_steps(brand: str, express: bool = False, base_url: str = DEFAULT_URL) -> List[Dict[str, Any]]:
    steps = _journey_to_checkout(brand)
    if not express:
        steps += [
            _click("Place order (standard pay)", "#pay-standard"),
            _present("Order confirmation shows #order-id", "#order-id"),
        ]
        return steps
    steps += [
        {"name": "Pay with Express Pay when offered", "type": "assertFromJavascript",
         "allowFailure": False, "timeout": 30, "params": {"code": PAY_EXPRESS_IF_OFFERED_JS}},
        _present("Order confirmation shows #order-id", "#order-id", timeout=20),
    ]
    # Each fresh page load is a new shopper, so a new express-pay-v2 bucket:
    # during the canary only part of LOFT traffic sees Express Pay.
    for i in range(1, EXPRESS_PROBES + 1):
        steps += [
            {"name": f"Express probe {i}: fresh shopper at checkout", "type": "goToUrl",
             "allowFailure": False, "timeout": 30, "params": {"value": f"{base_url}/{brand}/checkout"}},
            {"name": f"Express probe {i}: pay with Express Pay when offered", "type": "assertFromJavascript",
             "allowFailure": False, "timeout": 30, "params": {"code": PAY_EXPRESS_IF_OFFERED_JS}},
            _present(f"Express probe {i}: order confirmed", "#order-id", timeout=20),
        ]
    return steps


def rum_settings(rum_app_id: Optional[str], client_token_id: Optional[int] = None) -> Dict[str, Any]:
    """Link the browser tests to the "KnitWell Storefront" RUM app, so each run's
    RUM session shows up there (and the run links to its session)."""
    if not rum_app_id:
        return {"isEnabled": False}
    settings: Dict[str, Any] = {"isEnabled": True, "applicationId": rum_app_id}
    if client_token_id:
        settings["clientTokenId"] = int(client_token_id)
    return settings


def browser_test_payload(brand: str, pl_id: str, base_url: str = DEFAULT_URL,
                         rum_app_id: Optional[str] = None, express: bool = False,
                         client_token_id: Optional[int] = None) -> Dict[str, Any]:
    name = BRANDS[brand]
    if express:
        title = EXPRESS_TEST_NAME
        message = (
            f"{name} express pay checkout is failing from the KnitWell Stores Lab private location. "
            "Standard pay journeys are separate tests: if they are green, suspect the express-pay-v2 flag."
        )
    else:
        title = browser_test_name(brand)
        message = f"{name} web checkout journey (home, PDP, bag, checkout, confirmation) is failing."
    return {
        "name": title,
        "type": "browser",
        "status": "live",
        "message": message,
        "tags": TAGS + [f"brand:{brand}"],
        "locations": [pl_id],
        "config": {
            "request": {"method": "GET", "url": f"{base_url}/{brand}"},
            "assertions": [],
            "variables": [],
        },
        "options": {
            "tick_every": BROWSER_TICK_SEC,
            "min_failure_duration": 0,
            "min_location_failed": 1,
            "device_ids": ["laptop_large"],
            # Standard pay has a 1% baseline issuer decline; one retry keeps that
            # noise off the board without hiding a real regression.
            "retry": {"count": 1, "interval": 1000},
            "rumSettings": rum_settings(rum_app_id, client_token_id),
            "monitor_options": {"renotify_interval": 0},
        },
        "steps": browser_steps(brand, express=express, base_url=base_url),
    }


def _checkout_request(brand: str, base_url: str) -> Dict[str, Any]:
    return {
        "method": "POST",
        "url": f"{base_url}/api/checkout",
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps({"brand": brand, "method": "standard", "total": 98}),
        "timeout": 15,
    }


def _checkout_assertions() -> List[Dict[str, Any]]:
    return [
        {"type": "statusCode", "operator": "is", "target": 200},
        {"type": "responseTime", "operator": "lessThan", "target": 3000},
        {"type": "body", "operator": "validatesJSONPath",
         "target": {"jsonPath": "$.ok", "operator": "is", "targetValue": "true"}},
        {"type": "body", "operator": "validatesJSONPath",
         "target": {"jsonPath": "$.order_id", "operator": "contains", "targetValue": "KW-"}},
    ]


def _first_sku(brand: str) -> str:
    """The storefront's first product SKU (index.html products(): slug(brand)-slug(cat)-0)."""
    first_cat = {"soma": "bras", "haven-well-within": "leggings"}.get(brand, "dresses")
    return f"{brand}-{first_cat}-0"


def api_test_payload(brand: str, pl_id: str, base_url: str = DEFAULT_URL) -> Dict[str, Any]:
    return {
        "name": api_test_name(brand),
        "type": "api",
        "subtype": "http",
        "status": "live",
        "message": f"{BRANDS[brand]} POST /api/checkout (standard pay) is failing or slow.",
        "tags": TAGS + [f"brand:{brand}"],
        "locations": [pl_id],
        "config": {
            "request": _checkout_request(brand, base_url),
            "assertions": _checkout_assertions(),
        },
        "options": {
            "tick_every": API_TICK_SEC,
            "min_failure_duration": 0,
            "min_location_failed": 1,
            "retry": {"count": 1, "interval": 500},
            "monitor_options": {"renotify_interval": 0},
        },
    }


def _http_step(name: str, request: Dict[str, Any], assertions: List[Dict[str, Any]]) -> Dict[str, Any]:
    return {"name": name, "subtype": "http", "allowFailure": False, "isCritical": True,
            "retry": {"count": 0, "interval": 300}, "request": request, "assertions": assertions}


def _page_ok() -> List[Dict[str, Any]]:
    return [{"type": "statusCode", "operator": "is", "target": 200},
            {"type": "body", "operator": "contains", "target": "KnitWell"}]


def api_journey_payload(brand: str, pl_id: str, base_url: str = DEFAULT_URL) -> Dict[str, Any]:
    """The checkout journey over HTTP, for brands without a browser test slot:
    the same pages and backend calls the browser makes, for this brand only."""
    name, sku = BRANDS[brand], _first_sku(brand)
    steps = [
        _http_step(f"{name} home page", {"method": "GET", "url": f"{base_url}/{brand}", "timeout": 15},
                   _page_ok()),
        _http_step(f"{name} product page (PDP)",
                   {"method": "GET", "url": f"{base_url}/{brand}/p/{sku}", "timeout": 15}, _page_ok()),
        _http_step(f"{name} AI recommendations",
                   {"method": "GET", "url": f"{base_url}/api/recs?brand={brand}&sku={sku}", "timeout": 15},
                   [{"type": "statusCode", "operator": "is", "target": 200},
                    {"type": "body", "operator": "validatesJSONPath",
                     "target": {"jsonPath": "$.brand", "operator": "is", "targetValue": brand}}]),
        _http_step(f"{name} checkout page",
                   {"method": "GET", "url": f"{base_url}/{brand}/checkout", "timeout": 15}, _page_ok()),
        _http_step(f"{name} place order (standard pay)", _checkout_request(brand, base_url),
                   _checkout_assertions()),
    ]
    return {
        "name": api_journey_name(brand),
        "type": "api",
        "subtype": "multi",
        "status": "live",
        "message": f"{name} web checkout journey (home, PDP, recs, checkout, order) is failing.",
        "tags": TAGS + [f"brand:{brand}"],
        "locations": [pl_id],
        "config": {"steps": steps, "assertions": []},
        "options": {
            "tick_every": BROWSER_TICK_SEC,
            "min_failure_duration": 0,
            "min_location_failed": 1,
            "retry": {"count": 1, "interval": 1000},
            "monitor_options": {"renotify_interval": 0},
        },
    }


def pos_test_payload(brand: str, pl_id: str, pos_url: str = DEFAULT_POS_URL) -> Dict[str, Any]:
    """One sale on the brand's cloud POS register: catalog, scan, tender. Gift card,
    because the simulated terminal declines a share of cards on purpose and a
    synthetic must not fail at random; the sale still runs the payment
    orchestrator and lands in Fabric OMS, the same path as the store's."""
    name = BRANDS[brand]
    json_headers = {"Content-Type": "application/json"}
    item = '{"sku": "{{ SKU }}", "name": "{{ ITEM }}", "price": {{ PRICE }}}'
    steps = [
        {**_http_step(f"{name} register catalog",
                      {"method": "GET", "url": f"{pos_url}/api/pos/catalog?brand={brand}", "timeout": 15},
                      [{"type": "statusCode", "operator": "is", "target": 200},
                       {"type": "body", "operator": "validatesJSONPath",
                        "target": {"jsonPath": "$.products[0].sku", "operator": "contains", "targetValue": brand}}]),
         "extractedValues": [
             {"name": var, "type": "http_body", "secure": False,
              "parser": {"type": "json_path", "value": f"$.products[0].{field}"}}
             for var, field in (("SKU", "sku"), ("ITEM", "name"), ("PRICE", "price"))]},
        _http_step(f"{name} scan item",
                   {"method": "POST", "url": f"{pos_url}/api/pos/scan", "headers": json_headers, "timeout": 15,
                    "body": f'{{"brand": "{brand}", "lane": "synthetics", "sku": "{{{{ SKU }}}}"}}'},
                   [{"type": "statusCode", "operator": "is", "target": 200},
                    {"type": "body", "operator": "validatesJSONPath",
                     "target": {"jsonPath": "$.ok", "operator": "is", "targetValue": "true"}}]),
        _http_step(f"{name} tender (gift card)",
                   {"method": "POST", "url": f"{pos_url}/api/pos/tender", "headers": json_headers, "timeout": 15,
                    "body": f'{{"brand": "{brand}", "lane": "synthetics", "method": "gift_card", "items": [{item}]}}'},
                   [{"type": "statusCode", "operator": "is", "target": 200},
                    {"type": "responseTime", "operator": "lessThan", "target": 5000},
                    {"type": "body", "operator": "validatesJSONPath",
                     "target": {"jsonPath": "$.ok", "operator": "is", "targetValue": "true"}},
                    {"type": "body", "operator": "validatesJSONPath",
                     "target": {"jsonPath": "$.order_id", "operator": "contains", "targetValue": "KW-S"}}]),
    ]
    return {
        "name": pos_test_name(brand),
        "type": "api",
        "subtype": "multi",
        "status": "live",
        "message": f"{name} cloud POS can't ring a sale (catalog, scan or tender into Fabric OMS is failing).",
        "tags": [t for t in TAGS if not t.startswith("service:")] + [f"service:{brand}-cloud-pos", f"brand:{brand}"],
        "locations": [pl_id],
        "config": {"steps": steps, "assertions": []},
        "options": {
            "tick_every": BROWSER_TICK_SEC,
            "min_failure_duration": 0,
            "min_location_failed": 1,
            "retry": {"count": 1, "interval": 1000},
            "monitor_options": {"renotify_interval": 0},
        },
    }


def all_test_payloads(pl_id: str, base_url: str = DEFAULT_URL, rum_app_id: Optional[str] = None,
                      client_token_id: Optional[int] = None,
                      browser: Optional[List[str]] = None, pos_url: str = DEFAULT_POS_URL) -> List[Dict[str, Any]]:
    """The full plan: per brand, one checkout journey (browser or API) and one
    checkout API test; the LOFT express-pay browser test; and a sale on each
    cloud POS brand's register."""
    browser = list(DEFAULT_BROWSER_BRANDS) if browser is None else browser
    tests = []
    for b in BRANDS:
        if b in browser:
            tests.append(browser_test_payload(b, pl_id, base_url, rum_app_id, client_token_id=client_token_id))
        else:
            tests.append(api_journey_payload(b, pl_id, base_url))
    tests.append(browser_test_payload(EXPRESS_BRAND, pl_id, base_url, rum_app_id, express=True,
                                      client_token_id=client_token_id))
    tests += [api_test_payload(b, pl_id, base_url) for b in BRANDS]
    tests += [pos_test_payload(b, pl_id, pos_url) for b in POS_BRANDS]
    return tests


def private_location_payload() -> Dict[str, Any]:
    return {"name": PL_NAME, "description": PL_DESCRIPTION, "tags": ["vertical:retail", "dd-demo-toolkit:true"]}


def worker_config(config: Dict[str, Any]) -> Dict[str, Any]:
    """The storefront lives on a private compose IP (172.x), which the worker's
    default blocked ranges refuse; this location exists to reach exactly that."""
    return {**config, "enableDefaultBlockedIpRanges": False}


def is_managed(test: Dict[str, Any]) -> bool:
    """A test this script owns: the managed tags AND a name it creates, so other
    sessions' knitwell-storefront tests are never updated or deleted."""
    tags = set(test.get("tags") or [])
    service_ok = "service:knitwell-storefront" in tags or any(
        t == f"service:{b}-cloud-pos" for t in tags for b in POS_BRANDS)
    return {"dd-demo-toolkit:true", "vertical:retail"} <= tags and service_ok \
        and test.get("name") in known_names()


# ---------------------------------------------------------------------------
# Datadog API (stdlib only)
# ---------------------------------------------------------------------------


def _ssl_context() -> ssl.SSLContext:
    # Some Homebrew Pythons ship without a CA bundle; prefer certifi's if present.
    try:
        import certifi

        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


class DatadogClient:
    def __init__(self, api_key: str, app_key: str, site: str = "datadoghq.com") -> None:
        self.base = f"https://api.{site}"
        self.ctx = _ssl_context()
        self.headers = {"DD-API-KEY": api_key, "DD-APPLICATION-KEY": app_key,
                        "Content-Type": "application/json", "Accept": "application/json"}

    def request(self, method: str, path: str, body: Optional[Dict[str, Any]] = None) -> Any:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=self.headers)
        try:
            with urllib.request.urlopen(req, timeout=60, context=self.ctx) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"{method} {path} -> {e.code}: {e.read()[:400].decode(errors='replace')}") from None
        return json.loads(raw) if raw else {}


def list_tests(client) -> List[Dict[str, Any]]:
    return client.request("GET", "/api/v1/synthetics/tests").get("tests", [])


def find_private_location(client, name: str = PL_NAME) -> Optional[Dict[str, Any]]:
    for loc in client.request("GET", "/api/v1/synthetics/locations").get("locations", []):
        if loc.get("name") == name and str(loc.get("id", "")).startswith("pl:"):
            return loc
    return None


def ensure_private_location(client, config_path: Path) -> str:
    """Create the private location once and write its worker config (secret)."""
    existing = find_private_location(client)
    if existing:
        if not config_path.exists():
            sys.exit(f"private location {existing['id']} exists but {config_path} is missing; its config "
                     "can't be downloaded again. Run delete-private-location, then private-location.")
        print(f"  = private location exists: {existing['id']}")
        return existing["id"]
    resp = client.request("POST", "/api/v1/synthetics/private-locations", private_location_payload())
    pl_id = resp["private_location"]["id"]
    config_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(config_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(worker_config(resp["config"]), f)
    print(f"  + private location created: {pl_id} (worker config -> {config_path})")
    return pl_id


def upsert_tests(client, payloads: List[Dict[str, Any]]) -> Dict[str, str]:
    """Prune stale tests, then create or update by name. Returns {name: public_id}."""
    existing = [t for t in list_tests(client) if is_managed(t)]
    wanted = {p["name"] for p in payloads}
    stale = [t for t in existing if t["name"] not in wanted]
    if stale:
        # First, so a brand moving API -> browser (or back) frees quota before creates.
        client.request("POST", "/api/v1/synthetics/tests/delete", {"public_ids": [t["public_id"] for t in stale]})
        for t in stale:
            print(f"  - {t.get('type', ''):7} {t['public_id']}  {t['name']} (no longer in the plan)")
    by_name = {t["name"]: t for t in existing if t["name"] in wanted}
    out, failed = {}, []
    for p in payloads:
        kind = p["type"]
        current = by_name.get(p["name"])
        try:
            if current:
                pid = current["public_id"]
                client.request("PUT", f"/api/v1/synthetics/tests/{kind}/{pid}", p)
                print(f"  = {kind:7} {pid}  {p['name']} (updated)")
            else:
                pid = client.request("POST", f"/api/v1/synthetics/tests/{kind}", p)["public_id"]
                print(f"  + {kind:7} {pid}  {p['name']} (created)")
        except RuntimeError as e:
            # Keep going (e.g. an org's browser-test quota): the rest still deploy.
            print(f"  ! {kind:7} {p['name']}: {e}")
            failed.append(p["name"])
            continue
        out[p["name"]] = pid
    if failed:
        raise SystemExit(f"{len(failed)} test(s) not deployed: {', '.join(failed)}")
    return out


def delete_tests(client) -> List[str]:
    ids = [t["public_id"] for t in list_tests(client) if is_managed(t)]
    if ids:
        client.request("POST", "/api/v1/synthetics/tests/delete", {"public_ids": ids})
    print(f"  - deleted {len(ids)} KnitWell synthetic test(s)")
    return ids


def set_browser_status(client, status: str) -> List[str]:
    """Pause/resume the browser tests (e.g. while the worker host can't run Chrome)."""
    ids = [t["public_id"] for t in list_tests(client) if is_managed(t) and t.get("type") == "browser"]
    for pid in ids:
        client.request("PUT", f"/api/v1/synthetics/tests/{pid}/status", {"new_status": status})
    print(f"  {status} {len(ids)} KnitWell browser test(s)")
    return ids


def trigger_tests(client) -> List[str]:
    ids = [t["public_id"] for t in list_tests(client) if is_managed(t) and t.get("status") != "paused"]
    if ids:
        client.request("POST", "/api/v1/synthetics/tests/trigger",
                       {"tests": [{"public_id": i} for i in ids]})
    print(f"  > triggered {len(ids)} KnitWell synthetic test(s)")
    return ids


def rum_client_token_id(client, rum_app_id: Optional[str]) -> Optional[int]:
    """rumSettings wants the numeric ID of the RUM app's client token."""
    if not rum_app_id:
        return None
    try:
        attrs = client.request("GET", f"/api/v2/rum/applications/{rum_app_id}")["data"]["attributes"]
    except (RuntimeError, KeyError) as e:
        print(f"  ! RUM app lookup failed ({e}); browser tests won't be linked to RUM")
        return None
    return attrs.get("api_key_id")


def resolve_pl_id(client) -> str:
    pl_id = os.getenv("RETAIL_SYNTHETICS_PRIVATE_LOCATION_ID", "")
    if pl_id:
        return pl_id
    loc = find_private_location(client)
    if not loc:
        sys.exit(f"no private location named {PL_NAME!r}; run `manage_synthetics.py private-location` first")
    return loc["id"]


def main(argv: List[str]) -> None:
    action = argv[1] if len(argv) > 1 else "create"
    api_key, app_key = os.getenv("DD_API_KEY", ""), os.getenv("DD_APP_KEY", "")
    if not (api_key and app_key):
        sys.exit("missing DD_API_KEY / DD_APP_KEY (run under `op run --env-file=.env --`)")
    client = DatadogClient(api_key, app_key, os.getenv("DD_SITE", "datadoghq.com"))
    config_path = Path(os.getenv("RETAIL_SYNTHETICS_PL_CONFIG", str(DEFAULT_PL_CONFIG)))

    if action == "private-location":
        ensure_private_location(client, config_path)
    elif action == "create":
        pl_id = resolve_pl_id(client)
        rum_app_id = os.getenv("DD_RUM_APPLICATION_ID") or None
        try:
            browser = browser_brands(os.getenv("RETAIL_SYNTHETICS_BROWSER_BRANDS"))
        except ValueError as e:
            sys.exit(str(e))
        print(f"  browser journeys: {', '.join(browser)}; API journeys for the rest")
        payloads = all_test_payloads(pl_id, os.getenv("RETAIL_STOREFRONT_URL", DEFAULT_URL),
                                     rum_app_id, rum_client_token_id(client, rum_app_id), browser=browser,
                                     pos_url=os.getenv("RETAIL_POS_URL", DEFAULT_POS_URL))
        upsert_tests(client, payloads)
    elif action == "run":
        trigger_tests(client)
    elif action in ("pause-browser", "resume-browser"):
        set_browser_status(client, "paused" if action == "pause-browser" else "live")
    elif action == "delete":
        delete_tests(client)
    elif action == "delete-private-location":
        loc = find_private_location(client)
        if loc:
            client.request("DELETE", f"/api/v1/synthetics/private-locations/{loc['id']}")
            print(f"  - deleted private location {loc['id']}")
        else:
            print("  no KnitWell private location to delete")
    else:
        sys.exit(f"unknown action {action!r}")


if __name__ == "__main__":
    main(sys.argv)
