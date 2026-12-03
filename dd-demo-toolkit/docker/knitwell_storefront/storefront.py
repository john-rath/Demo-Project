"""KnitWell multi-brand storefront — a real, RUM-instrumented web shop.

One single-page app serves all eight brands (/<brand>/...). The Datadog RUM
Browser SDK (with Session Replay) runs in the page, so the Playwright shopper
traffic (`shopper.py`) produces genuine RUM sessions, views, actions, errors,
frustration signals and feature-flag evaluations.

The page reacts to the retail vertical's live incidents, which the simulator
plugins publish to the shared `cascade-state` volume:

  /cascade-state/retail-checkout.json — LOFT express-pay degradation; while
      it's active, express-pay checkouts on LOFT fail (and are slow), so RUM
      shows the same incident the simulated metrics and APM show. WHO gets
      express pay is decided by the real Datadog feature flag `express-pay-v2`,
      evaluated in the browser by the Datadog OpenFeature provider (ff.js) and
      rolled out / back by flag_controller.py.
  /cascade-state/retail-recs.json — Talbots inventory-feed stall; while it's
      active, a share of Talbots "complete the look" recommendations come back
      out of stock in the shopper's size.

Empty DD_RUM_APPLICATION_ID / DD_CLIENT_TOKEN just leaves RUM dormant; the shop
still works.
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import time
import uuid
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, Response

STATIC_DIR = Path(__file__).parent / "static"
STATE_DIR = Path(os.getenv("CASCADE_STATE_DIR", "/cascade-state"))

_SITE = os.getenv("DD_SITE", "datadoghq.com")
_SITE_TO_REGION = {
    "datadoghq.com": "us1",
    "us3.datadoghq.com": "us3",
    "us5.datadoghq.com": "us5",
    "datadoghq.eu": "eu1",
    "ap1.datadoghq.com": "ap1",
    "ddog-gov.com": "us1",
}
_CDN_REGION = _SITE_TO_REGION.get(_SITE, "us1")

BASELINE_FAIL_RATE = 0.01

app = FastAPI(title="KnitWell Storefront")


def _state(name: str) -> dict:
    try:
        return json.loads((STATE_DIR / name).read_text())
    except (OSError, ValueError):
        return {}


@app.get("/healthz")
def healthz() -> dict:
    return {"ok": True}


@app.get("/config.js")
def config_js() -> Response:
    js = "window.DD_RUM_CONFIG = " + json.dumps({
        "applicationId": os.getenv("DD_RUM_APPLICATION_ID", ""),
        "clientToken": os.getenv("DD_CLIENT_TOKEN", ""),
        "site": _SITE,
        "cdnRegion": _CDN_REGION,
        "service": os.getenv("DD_SERVICE", "knitwell-storefront"),
        "env": os.getenv("DD_ENV", "demo"),
        "version": os.getenv("DD_VERSION", "2026.12.0"),
    }) + ";"
    return Response(content=js, media_type="application/javascript")


@app.get("/ff.js")
def ff_js() -> FileResponse:
    """Bundled Datadog Feature Flags browser SDK (built in the Dockerfile)."""
    return FileResponse(STATIC_DIR / "ff.js", media_type="application/javascript")


@app.get("/api/recs")
def recs(brand: str, sku: str) -> dict:
    s = _state("retail-recs.json")
    oos_share = float(s.get("rec_out_of_stock_share", 0.03)) if brand == s.get("brand") else 0.03
    time.sleep(random.uniform(0.15, 0.4))
    items = [{"slot": i, "in_stock": random.random() >= oos_share} for i in range(4)]
    return {"brand": brand, "anchor": sku, "model": "product-recommender", "items": items}


@app.post("/api/checkout")
async def checkout(request: Request) -> JSONResponse:
    body = await request.json()
    brand, method = body.get("brand", ""), body.get("method", "standard")
    s = _state("retail-checkout.json")
    fail_rate = BASELINE_FAIL_RATE
    latency = random.uniform(0.35, 0.8)
    if method == "express" and brand == s.get("brand"):  # only flagged shoppers send express
        degraded = float(s.get("express_pay_fail_rate", 0) or 0)
        fail_rate = max(fail_rate, degraded)
        latency += 2.2 * degraded
    # Never time.sleep() here: this handler runs on the event loop, so a blocking
    # sleep stalls every request (pages, /_demo) while express pay is degraded.
    await asyncio.sleep(latency)
    if random.random() < fail_rate:
        return JSONResponse(
            {"ok": False, "error": "ExpressPayAuthorizationError" if method == "express" else "PaymentDeclined",
             "detail": "payment-orchestrator: authorization timed out" if method == "express"
             else "card declined by issuer"},
            status_code=502 if method == "express" else 402,
        )
    return JSONResponse({"ok": True, "order_id": f"KW-{uuid.uuid4().hex[:8].upper()}", "method": method})


# ---------------------------------------------------------------------------
# Demo control (/_demo): fire any retail incident NOW and watch its phase.
# Writes /cascade-state/trigger-<key>; the simulator plugin consumes it on its
# next tick (≤15s). Same mechanism as `make incident NAME=<key>`.
# ---------------------------------------------------------------------------

INCIDENTS = {
    "express-pay": {"title": "LOFT web checkout: express-pay-v2 flag rollout", "state": "retail-checkout.json"},
    "stale-inventory": {"title": "Talbots: inventory feed stall → out-of-stock AI recs", "state": "retail-recs.json"},
    "card-testing": {"title": "Chico's: card-testing bot attack on checkout", "state": "retail-security.json"},
}


@app.get("/api/demo/status")
def demo_status() -> dict:
    return {key: {"title": meta["title"], **_state(meta["state"])} for key, meta in INCIDENTS.items()}


@app.post("/api/demo/trigger/{key}")
def demo_trigger(key: str) -> JSONResponse:
    if key not in INCIDENTS:
        return JSONResponse({"ok": False, "error": f"unknown incident {key!r}"}, status_code=404)
    try:
        (STATE_DIR / f"trigger-{key}").touch()
    except OSError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)
    return JSONResponse({"ok": True, "incident": key, "starts": "next simulator tick (≤15s)"})


@app.get("/_demo")
def demo_page() -> FileResponse:
    return FileResponse(STATIC_DIR / "demo.html")


@app.get("/{path:path}")
def spa(path: str) -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")
