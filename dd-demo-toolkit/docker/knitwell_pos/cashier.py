"""Store associates on the cloud POS pilot (Playwright/Chromium, real RUM).

Runs in the traffic-generator image beside the storefront shoppers. Each loop is
one register session at a pilot brand's store (POS_PILOT_BRANDS): a few sales
(scan 1 to 4 items, tender by card, Apple Pay or gift card, retry on a terminal
decline), the BOPIS pickups waiting at that store, and now and then the
endless-aisle kiosk. Every tap is a RUM action in "KnitWell Store POS", linked to
its backend trace down to the Fabric OMS order in MongoDB.
"""

from __future__ import annotations

import multiprocessing
import os
import random
import time

POS_URL = os.getenv("POS_URL", "http://retail-pos:8080")
PILOT = [b.strip() for b in os.getenv("POS_PILOT_BRANDS", "chicos,soma,whbm").split(",") if b.strip()]
GAP_SEC = float(os.getenv("CASHIER_GAP_SEC", "6"))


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
    for p in procs:
        p.start()
    for p in procs:
        p.join()


if __name__ == "__main__":
    main()
