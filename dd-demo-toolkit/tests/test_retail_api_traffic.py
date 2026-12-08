"""
Browser-free API traffic in the KnitWell shopper (storefront) and cashier (cloud
POS) scripts: every brand endpoint gets a steady stream above Watchdog's
0.5 req/s floor, and each request is shaped like the browser's. Hermetic: the
arrival schedule is pure, and no request is sent.
"""

import collections
import importlib.util
import itertools
import random
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent / "docker"
WATCHDOG_FLOOR_RPS = 0.5


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def shopper():
    return _load("knitwell_shopper_api_under_test", ROOT / "knitwell_storefront" / "shopper.py")


@pytest.fixture()
def cashier():
    return _load("knitwell_cashier_api_under_test", ROOT / "knitwell_pos" / "cashier.py")


def _rates(module, streams, seconds=3600):
    arrivals = module.api_arrivals(streams, module.API_RPS, 0.0, random.Random(7))
    times = list(itertools.takewhile(lambda a: a[0] < seconds, arrivals))
    assert [t for t, _, _ in times] == sorted(t for t, _, _ in times)
    counts = collections.Counter((b, e) for _, b, e in times)
    return {s: counts[s] / seconds for s in streams}


def test_every_storefront_endpoint_clears_the_watchdog_floor(shopper):
    streams = [(b, e) for b in shopper.BRAND_WEIGHTS for e in shopper.API_ENDPOINTS]
    assert len(streams) == 24   # 8 brands x recs, product, checkout
    for stream, rps in _rates(shopper, streams).items():
        assert rps > WATCHDOG_FLOOR_RPS, stream


def test_every_pilot_register_endpoint_clears_the_watchdog_floor(cashier):
    streams = [(b, e) for b in cashier.PILOT for e in cashier.API_ENDPOINTS]
    assert {b for b, _ in streams} == {"chicos", "soma", "whbm"}
    for stream, rps in _rates(cashier, streams).items():
        assert rps > WATCHDOG_FLOOR_RPS, stream


def test_storefront_requests_carry_the_brand_and_ship(shopper):
    rnd, skus = random.Random(3), [("loft-tops-0", 59.0), ("loft-tops-1", 76.0)]
    for endpoint in ("recs", "product"):
        method, url, body = shopper.api_request("loft", endpoint, skus, rnd)
        assert (method, body) == ("GET", None)
        assert f"/api/{endpoint}?brand=loft&sku=loft-tops-" in url
    methods = collections.Counter()
    for _ in range(400):
        method, url, body = shopper.api_request("loft", "checkout", skus, rnd)
        assert (method, url) == ("POST", f"{shopper.STOREFRONT_URL}/api/checkout")
        assert body["brand"] == "loft" and body["fulfillment"] == "ship"   # never floods store pickups
        assert "card" not in body   # wallet checkout, never the card-testing path
        assert body["items"][0]["price"] == body["total"]
        methods[body["method"]] += 1
    # Express checkouts are what an express-pay regression fails.
    assert 0.4 < methods["express"] / 400 < 0.6
    assert set(methods) == {"express", "standard"}


def test_storefront_request_without_skus_still_names_the_brand(shopper):
    _, url, _ = shopper.api_request("talbots", "recs", [], random.Random(1))
    assert "brand=talbots" in url


def test_register_requests_match_the_browser_cashier(cashier):
    rnd, skus = random.Random(5), [("chicos-tops-0", "Linen Tee", 59.0)]
    path, body = cashier.api_request("chicos", "scan", skus, rnd)
    assert path == "/api/pos/scan" and body["sku"] == "chicos-tops-0" and body["brand"] == "chicos"
    tenders = collections.Counter()
    for _ in range(500):
        path, body = cashier.api_request("chicos", "tender", skus, rnd)
        assert path == "/api/pos/tender" and body["channel"] == "store"
        assert body["items"] == [{"sku": "chicos-tops-0", "name": "Linen Tee", "price": 59.0}]
        assert body["lane"] in ("lane-1", "lane-2", "lane-3")
        tenders[body["method"]] += 1
    assert set(tenders) == {"card", "wallet", "gift_card"}
    assert tenders["card"] > tenders["wallet"] > tenders["gift_card"]


def test_rate_is_configurable_and_zero_turns_it_off(monkeypatch):
    monkeypatch.setenv("API_RPS_PER_ENDPOINT", "0")
    shopper = _load("knitwell_shopper_api_off", ROOT / "knitwell_storefront" / "shopper.py")
    cashier = _load("knitwell_cashier_api_off", ROOT / "knitwell_pos" / "cashier.py")
    assert shopper.API_RPS == 0 and cashier.API_RPS == 0
