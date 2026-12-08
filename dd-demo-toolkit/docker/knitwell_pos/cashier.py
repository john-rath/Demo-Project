"""Store associates on the cloud POS pilot (Playwright/Chromium, real RUM).

Runs in the traffic-generator image beside the storefront shoppers. Each loop is
one register session at a pilot brand's store (POS_PILOT_BRANDS): a few sales
(scan 1 to 4 items, tender by card, Apple Pay or gift card, retry on a terminal
decline), the BOPIS pickups waiting at that store, and now and then the
endless-aisle kiosk. Every tap is a RUM action in "KnitWell Store POS", linked to
its backend trace down to the Fabric OMS order in MongoDB.

One more process (`api_traffic`, no browser) keeps each pilot brand's scan and
tender endpoints above Watchdog's 0.5 req/s floor, so a POS regression moves a
baselined error rate or latency (API_RPS_PER_ENDPOINT, 0 turns it off).
"""

from __future__ import annotations

import collections
import heapq
import json
import multiprocessing
import os
import random
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

POS_URL = os.getenv("POS_URL", "http://retail-pos:8080")
PILOT = [b.strip() for b in os.getenv("POS_PILOT_BRANDS", "chicos,soma,whbm").split(",") if b.strip()]
GAP_SEC = float(os.getenv("CASHIER_GAP_SEC", "6"))
API_RPS = float(os.getenv("API_RPS_PER_ENDPOINT", "0.8"))
API_ENDPOINTS = ("scan", "tender")
API_TENDERS = (("card", 70), ("wallet", 22), ("gift_card", 8))   # the browser cashier's mix
API_MAX_IN_FLIGHT = 32
API_MAX_LAG_SEC = 5
_API_SKUS = {}   # brand -> [(sku, name, price)] from the POS catalog


def _pause(page, lo=0.6, hi=1.8):
    page.wait_for_timeout(int(random.uniform(lo, hi) * 1000))


def _click(page, selector, timeout=5000) -> bool:
    try:
        page.click(selector, timeout=timeout)
        return True
    except Exception:
        return False


def _sale(page) -> str:
    items = page.locator(".item")
    try:
        items.first.wait_for(timeout=8000)
    except Exception:
        return "no_items"
    for _ in range(random.randint(1, 4)):
        items.nth(random.randrange(items.count())).click()
        _pause(page, 0.5, 1.4)
    tender = random.choices(["#tender-card", "#tender-wallet", "#tender-gift"], weights=[70, 22, 8])[0]
    for attempt in range(2):
        if not _click(page, tender):
            return "no_tender"
        try:
            page.wait_for_selector("#receipt-id, .banner.err", timeout=10000)
        except Exception:
            return "timeout"
        if page.locator("#receipt-id").count():
            return "sold"
        tender = "#tender-wallet"  # declined at the terminal: try another tender
        _pause(page, 1, 2)
    return "declined"


def _pickups(page) -> int:
    if not _click(page, "#tab-pickup"):
        return 0
    _pause(page, 1.5, 2.5)
    done = 0
    for _ in range(3):
        btn = page.locator("button.pickup")
        if not btn.count():
            break
        btn.first.click()
        done += 1
        _pause(page, 1, 2)
    _click(page, "#tab-sale")
    return done


def _flush(page):
    try:
        page.goto("about:blank", wait_until="load", timeout=5000)
        page.wait_for_timeout(1500)
    except Exception:
        pass


def run_session(browser) -> str:
    brand = random.choice(PILOT)
    kiosk = random.random() < 0.15
    ctx = browser.new_context(viewport={"width": 1280, "height": 800})
    page = ctx.new_page()
    out = []
    try:
        if kiosk:
            page.goto(f"{POS_URL}/kiosk/{brand}", wait_until="load", timeout=20000)
            _pause(page, 1, 2)
            out.append(f"kiosk:{_sale(page)}")
        else:
            page.goto(f"{POS_URL}/pos/{brand}/lane-{random.randint(1, 3)}", wait_until="load", timeout=20000)
            _pause(page, 1, 2)
            for _ in range(random.randint(2, 5)):
                out.append(_sale(page))
                _pause(page, 1.5, 4)
                _click(page, "#tab-sale")
            if random.random() < 0.6:
                out.append(f"pickups={_pickups(page)}")
    except Exception as exc:
        out.append(f"error {exc}"[:80])
    finally:
        _flush(page)
        ctx.close()
    return f"{brand}: {', '.join(out)}"


# Steady API traffic (no browser, no RUM): Watchdog baselines an endpoint only
# at 0.5 req/s or more, and the browser cashiers give each brand about 0.4.
def api_arrivals(streams, rate: float, start: float, rnd=random):
    """Endless (due, brand, endpoint) in time order: a Poisson stream at `rate`
    req/s for each (brand, endpoint), staggered so they don't fire together."""
    heap = [(start + rnd.uniform(0, 1 / rate), b, e) for b, e in streams]
    heapq.heapify(heap)
    while True:
        due, brand, endpoint = heapq.heappop(heap)
        yield due, brand, endpoint
        heapq.heappush(heap, (due + rnd.expovariate(rate), brand, endpoint))


def api_request(brand: str, endpoint: str, skus: list, rnd=random) -> tuple:
    """(path, body) for one register call, shaped like the browser's."""
    sku, name, price = rnd.choice(skus) if skus else (f"{brand}-item", "Item", 59.0)
    lane = f"lane-{rnd.randint(1, 3)}"
    if endpoint == "scan":
        return "/api/pos/scan", {"brand": brand, "lane": lane, "sku": sku}
    method = rnd.choices([m for m, _ in API_TENDERS], weights=[w for _, w in API_TENDERS])[0]
    return "/api/pos/tender", {"brand": brand, "lane": lane, "method": method, "channel": "store",
                               "items": [{"sku": sku, "name": name, "price": price}]}


def _api_skus(brand: str) -> list:
    if not _API_SKUS.get(brand):
        try:
            url = f"{POS_URL}/api/pos/catalog?{urllib.parse.urlencode({'brand': brand})}"
            with urllib.request.urlopen(url, timeout=5) as resp:
                products = json.loads(resp.read()).get("products", [])
            _API_SKUS[brand] = [(p["sku"], p.get("name", ""), float(p.get("price") or 0)) for p in products]
        except Exception:
            return []
    return _API_SKUS[brand]


def _api_call(brand: str, endpoint: str, codes: collections.Counter, slots) -> None:
    try:
        path, body = api_request(brand, endpoint, _api_skus(brand))
        req = urllib.request.Request(f"{POS_URL}{path}", data=json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                codes[resp.status] += 1
        except urllib.error.HTTPError as e:
            codes[e.code] += 1   # 402 declined at the terminal
        except Exception:
            codes[0] += 1
    finally:
        slots.release()


def api_traffic() -> None:
    streams = [(b, e) for b in PILOT for e in API_ENDPOINTS]
    print(f"[cashier-api] {API_RPS} req/s on each of {len(streams)} register endpoints at {POS_URL}", flush=True)
    codes, slots = collections.Counter(), threading.BoundedSemaphore(API_MAX_IN_FLIGHT)
    pool = ThreadPoolExecutor(max_workers=API_MAX_IN_FLIGHT)
    report = time.monotonic() + 60
    for due, brand, endpoint in api_arrivals(streams, API_RPS, time.monotonic()):
        now = time.monotonic()
        if due > now:
            time.sleep(due - now)
        elif now - due > API_MAX_LAG_SEC:
            codes["dropped"] += 1   # after a stall: skip, don't burst to catch up
            continue
        if not slots.acquire(blocking=False):
            codes["dropped"] += 1   # backend too slow: don't pile up requests
            continue
        pool.submit(_api_call, brand, endpoint, codes, slots)
        if now >= report:
            print(f"[cashier-api] last minute: {dict(codes)}", flush=True)
            codes.clear()
            report = now + 60


def worker(i: int) -> None:
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--no-sandbox", "--disable-dev-shm-usage"])
        n = 0
        while True:
            n += 1
            print(f"[cashier w{i}] session #{n} {run_session(browser)}", flush=True)
            time.sleep(GAP_SEC)


def main() -> None:
    workers = max(1, int(os.getenv("CASHIER_WORKERS", "2")))
    print(f"[cashier] {workers} associate(s) on the cloud POS at {POS_URL} ({', '.join(PILOT)})", flush=True)
    procs = [multiprocessing.Process(target=worker, args=(i,), daemon=True) for i in range(workers)]
    if API_RPS > 0:
        procs.append(multiprocessing.Process(target=api_traffic, daemon=True))
    for p in procs:
        p.start()
    for p in procs:
        p.join()


if __name__ == "__main__":
    main()
