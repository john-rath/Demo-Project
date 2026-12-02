"""Real-browser shopper traffic for the KnitWell storefront (Playwright/Chromium).

Runs in the existing traffic-generator image (docker/traffic_generator) with
this script mounted in, so it reuses the same Chromium setup as the Sensing
Hospital generator. Each loop is one RUM session: pick a brand (weighted toward
the bigger ones), browse a category, open a product, look at the AI
recommendations, and with realistic drop-off add to bag, check out, and pay.
When express-pay-v2 is offered it's used most of the time; when it fails the
shopper retries (rage click) and then either falls back to standard checkout or
abandons. That's what makes the LOFT incident visible in RUM: errors, frustration
signals and a broken funnel tied to the flag evaluation.
"""

from __future__ import annotations

import json
import multiprocessing
import os
import random
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

STOREFRONT_URL = os.getenv("STOREFRONT_URL", "http://retail-storefront:8080")
STATE_DIR = Path(os.getenv("CASCADE_STATE_DIR", "/cascade-state"))
SESSION_GAP_SEC = float(os.getenv("SESSION_GAP_SEC", "2"))
BRAND_WEIGHTS = {
    "loft": 18, "ann-taylor": 15, "talbots": 15, "chicos": 13, "whbm": 11,
    "lane-bryant": 12, "soma": 10, "haven-well-within": 6,
}


def _focus() -> tuple:
    """(brand, checkout_bias) while a retail incident is live, else (None, 0).

    During an incident the affected brand gets most of the traffic and its
    shoppers push through to checkout, so the incident reliably shows up in
    real RUM sessions within a minute or two (think: peak-hour promo traffic)."""
    for name, bias in (("retail-checkout.json", 0.9), ("retail-recs.json", 0.3)):
        try:
            st = json.loads((STATE_DIR / name).read_text())
        except (OSError, ValueError):
            continue
        if st.get("phase", "normal") != "normal":
            return st.get("brand"), bias
    return None, 0.0


def _pause(page, lo=0.8, hi=2.4):
    page.wait_for_timeout(int(random.uniform(lo, hi) * 1000))


def _click(page, selector, timeout=5000) -> bool:
    try:
        page.hover(selector, timeout=timeout)
        page.click(selector, timeout=timeout)
        return True
    except Exception:
        return False


_DO_LOG_JS = """() => { try {
  const api = globalThis[Symbol.for('@openfeature/web-sdk/api')];
  return !!api.getClient().getBooleanDetails('express-pay-v2', false).flagMetadata.doLog;
} catch (e) { return false; } }"""


def _await_exposure(page, sent: dict, timeout_s: float = 45) -> None:
    """Datadog Feature Flags batches exposure events and flushes them ~20-30s
    after evaluation. A shopper who is in the canary (doLog=true) must not close
    the tab before that flush, or the canary never learns which variant the
    shopper saw and its guardrail can't compare treatment vs control."""
    try:
        if sent["exposures"] or not page.evaluate(_DO_LOG_JS):
            return
    except Exception:
        return
    deadline = time.time() + timeout_s
    while not sent["exposures"] and time.time() < deadline:
        page.wait_for_timeout(1000)


def _flush(page):
    """Send buffered vitals/replay before the context closes (see traffic_generator.py)."""
    try:
        page.evaluate("""() => {
          try { Object.defineProperty(document, 'visibilityState', {value:'hidden', configurable:true}); } catch(e){}
          document.dispatchEvent(new Event('visibilitychange'));
          window.dispatchEvent(new Event('pagehide'));
        }""")
        page.wait_for_timeout(1200)
    except Exception:
        pass


def _checkout(page) -> str:
    if not _click(page, "#checkout"):
        return "no_checkout"
    _pause(page)
    method = "#pay-express" if page.locator("#pay-express").count() and random.random() < 0.8 else "#pay-standard"
    for attempt in range(3):
        _click(page, method)
        try:
            page.wait_for_selector("#order-id, .banner.err", timeout=12000)
        except Exception:
            return "timeout"
        if page.locator("#order-id").count():
            return f"ordered ({method[5:]})"
        # Payment failed: hammer the button (rage click), then fall back or leave.
        if attempt == 0:
            for _ in range(3):
                _click(page, method, timeout=1500)
                page.wait_for_timeout(250)
            page.wait_for_timeout(1500)
        elif method == "#pay-express" and random.random() < 0.5:
            method = "#pay-standard"
        else:
            return f"abandoned_after_error ({method[5:]})"
    return f"abandoned_after_error ({method[5:]})"


def run_session(browser) -> tuple:
    focus, bias = _focus()
    if focus and random.random() < 0.65:
        brand = focus
    else:
        brand = random.choices(list(BRAND_WEIGHTS), weights=list(BRAND_WEIGHTS.values()))[0]
    committed = brand == focus and random.random() < bias
    mobile = random.random() < 0.35
    ctx = browser.new_context(viewport={"width": 390, "height": 844} if mobile else {"width": 1366, "height": 860},
                              user_agent=None)
    page = ctx.new_page()
    sent = {"exposures": False}
    page.on("request", lambda r: sent.__setitem__("exposures", sent["exposures"] or "/api/v2/exposures" in r.url))
    outcome = "bounced"
    try:
        page.goto(f"{STOREFRONT_URL}/{brand}", wait_until="load", timeout=25000)
        _pause(page, 1.5, 3)
        if not committed and random.random() < 0.12:
            return brand, outcome
        cats = page.locator(".cat-link")
        if cats.count():
            cats.nth(random.randrange(cats.count())).click()
        _pause(page)
        cards = page.locator(".product-card")
        if not cards.count():
            return brand, outcome
        cards.nth(random.randrange(cards.count())).click()
        outcome = "browsed"
        page.wait_for_selector(".rec-card", timeout=8000)
        _pause(page, 1.5, 3.5)
        sizes = page.locator(".size")
        if sizes.count():
            sizes.nth(random.randrange(sizes.count())).click()
        if random.random() < 0.3:
            recs = page.locator(".rec-card")
            recs.nth(random.randrange(recs.count())).click()
            _pause(page)
            page.go_back()
            _pause(page)
        if (committed or random.random() < 0.65) and _click(page, "#add-to-cart"):
            outcome = "carted"
            _pause(page, 1, 2.5)
            if committed or random.random() < 0.6:
                outcome = _checkout(page)
        _pause(page, 2, 5)
    except Exception as e:
        print(f"[shopper] session error ({brand}): {e}", flush=True)
    finally:
        _await_exposure(page, sent)
        _flush(page)
        ctx.close()
    return brand, outcome


def worker(worker_id: int) -> None:
    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--no-sandbox", "--disable-dev-shm-usage"])
        n = 0
        while True:
            n += 1
            brand, outcome = run_session(browser)
            print(f"[shopper w{worker_id}] session #{n} {brand}: {outcome}", flush=True)
            time.sleep(SESSION_GAP_SEC)


def main() -> None:
    # Playwright's sync API is per-thread, so parallel shoppers are processes.
    workers = max(1, int(os.getenv("SHOPPER_WORKERS", "3")))
    print(f"[shopper] {workers} worker(s) driving real browser sessions at {STOREFRONT_URL}", flush=True)
    procs = [multiprocessing.Process(target=worker, args=(i,), daemon=True) for i in range(workers)]
    for proc in procs:
        proc.start()
    for proc in procs:
        proc.join()


if __name__ == "__main__":
    main()
