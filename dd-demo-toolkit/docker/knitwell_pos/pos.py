"""KnitWell store POS: the cloud POS pilot, beside the legacy Xstore lanes.

KnitWell's 2027 list has a POS re-platform on it. This is that comparison, live:

  * Cloud POS pilot (this service, one per brand: `<brand>-cloud-pos`): a browser register at
    /pos/<brand> with the Datadog RUM Browser SDK (RUM app "KnitWell Store POS"),
    so every scan, tender and pickup at the counter is a real RUM action with
    Session Replay, linked by trace context to its backend trace: payment
    terminal -> payment-orchestrator -> Fabric OMS -> MongoDB. Pilot brands:
    POS_PILOT_BRANDS (Chico's, Soma and WHBM by default, the Fort Myers brands).
  * Legacy Xstore lanes (xstore_lanes.py, `<brand>-xstore-pos`) at every other
    brand's store: thick-client registers with no RUM, a store-server hop and a
    batch-ish gateway, slower and with more terminal timeouts.

Both sell into the same Fabric order management, and both hand over the web's
pick-up-in-store orders (BOPIS): the order a shopper placed in RUM is the one
the associate scans at the counter. /kiosk/<brand> is the endless-aisle kiosk:
order a size the store doesn't have, shipped home.

Runs under `ddtrace-run`; every span carries `brand`.
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import sys
import uuid
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlparse

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, Response

sys.path.insert(0, str(Path(__file__).parent))
from stores import BRAND_NAMES, PILOT_BRANDS, STORES  # noqa: E402,F401

STATIC_DIR = Path(__file__).parent / "static"
OMS_URL = os.getenv("FABRIC_OMS_URL", "http://retail-fabric-oms:8080")
PIM_URL = os.getenv("FABRIC_PIM_URL", "http://retail-fabric-pim:8080")
SERVICE = os.getenv("DD_SERVICE", "knitwell-cloud-pos")
TERMINAL = "Verifone M450"
TERMINAL_DECLINE_RATE = 0.025
_SITE = os.getenv("DD_SITE", "datadoghq.com")
_CDN = {"datadoghq.com": "us1", "us3.datadoghq.com": "us3", "us5.datadoghq.com": "us5",
        "datadoghq.eu": "eu1", "ap1.datadoghq.com": "ap1"}.get(_SITE, "us1")

_tracer = None
if "ddtrace.bootstrap.sitecustomize" in sys.modules and "pytest" not in sys.modules:
    from ddtrace.trace import TraceFilter
    from ddtrace.trace import tracer as _tracer

    class _BrandAndNoise(TraceFilter):
        def process_trace(self, trace):
            if not trace:
                return trace
            ids = {s.span_id for s in trace}
            root = next((s for s in trace if s.parent_id not in ids), trace[0])
            route = root.get_tag("http.route") or urlparse(root.get_tag("http.url") or "").path
            if not route.startswith("/api/pos/") or route == "/api/pos/catalog":
                return None  # page loads, static config and catalog fetches
            brand = next((s.get_tag("brand") for s in trace if s.get_tag("brand")), None)
            if brand:
                svc = f"{brand}-cloud-pos"   # each brand's registers are their own service
                for s in trace:
                    if not s.get_tag("brand"):
                        s.set_tag("brand", brand)
                    if s.service == SERVICE:
                        s.service = svc
                        if s.get_tag("_dd.base_service"):
                            s.set_tag("_dd.base_service", svc)
            return trace

    _tracer.configure(trace_processors=[_BrandAndNoise()])


class _NoSpan:
    def set_tag(self, *_a, **_k):
        pass

    def set_metric(self, *_a, **_k):
        pass


@contextmanager
def _span(name: str, peer: str, **tags):
    if _tracer is None:
        yield _NoSpan()
        return
    with _tracer.trace(name, service=SERVICE, resource=name) as span:
        span.set_tag("span.kind", "client")
        span.set_tag("peer.service", peer)
        for k, v in tags.items():
            span.set_tag(k, v)
        yield span


def _tag(**tags) -> None:
    if _tracer is None:
        return
    root = _tracer.current_root_span()
    if root is not None:
        for k, v in tags.items():
            if v is not None:
                root.set_tag(k, v)


app = FastAPI(title="KnitWell Cloud POS")


@app.get("/healthz")
def healthz() -> dict:
    return {"ok": True}


@app.get("/config.js")
def config_js() -> Response:
    cfg = {"applicationId": os.getenv("DD_RUM_APPLICATION_ID", ""), "clientToken": os.getenv("DD_CLIENT_TOKEN", ""),
           "site": _SITE, "cdnRegion": _CDN, "service": os.getenv("DD_RUM_SERVICE", "knitwell-store-pos"),
           "env": os.getenv("DD_ENV", "demo"), "version": os.getenv("DD_VERSION", "2026.12.0"),
           "stores": {b: {"store_id": s[0], "city": s[1], "name": BRAND_NAMES[b]} for b, s in STORES.items()},
           "pilot": list(PILOT_BRANDS)}
    return Response("window.POS_CONFIG = " + json.dumps(cfg) + ";", media_type="application/javascript")


@app.get("/api/pos/catalog")
async def pos_catalog(brand: str) -> dict:
    async with httpx.AsyncClient(timeout=4) as client:
        resp = await client.get(f"{PIM_URL}/v1/products", params={"brand": brand, "limit": 40, "stale_first": "false"})
    return {"products": [{"sku": p["sku"], "name": p["name"], "price": p["price"]}
                         for p in resp.json().get("products", [])]}


@app.post("/api/pos/scan")
async def scan(request: Request) -> JSONResponse:
    body = await request.json()
    brand, sku = str(body.get("brand", "")), str(body.get("sku", ""))
    _tag(brand=brand, **{"pos.store_id": STORES.get(brand, ("", ""))[0], "pos.lane": body.get("lane")})
    async with httpx.AsyncClient(timeout=4) as client:
        resp = await client.get(f"{PIM_URL}/v1/products/{sku}")
    if resp.status_code != 200:
        return JSONResponse({"ok": False, "error": "ItemNotFound", "sku": sku}, status_code=404)
    p = resp.json()
    with _span("inventory-availability.lookup", "inventory-availability-api", brand=brand, **{"product.sku": sku}):
        await asyncio.sleep(random.uniform(0.03, 0.09))
    return JSONResponse({"ok": True, "sku": sku, "name": p["name"], "price": p["price"]})


@app.post("/api/pos/tender")
async def tender(request: Request) -> JSONResponse:
    body = await request.json()
    brand = str(body.get("brand", ""))
    store_id = STORES.get(brand, ("", ""))[0]
    method = str(body.get("method", "card"))
    items = [i for i in (body.get("items") or []) if isinstance(i, dict)][:30]
    total = round(sum(float(i.get("price") or 0) for i in items), 2)
    channel = str(body.get("channel", "store"))
    _tag(brand=brand, **{"pos.store_id": store_id, "pos.lane": body.get("lane"), "pos.platform": "cloud-pos",
                         "pos.tender": method})
    # Card present at the terminal, then the same payment orchestrator the web uses.
    with _span("payment-terminal.authorize", "verifone-terminal", brand=brand,
               **{"terminal.model": TERMINAL, "pos.tender": method}) as span:
        await asyncio.sleep(random.uniform(0.35, 0.9))
        declined = method != "gift_card" and random.random() < TERMINAL_DECLINE_RATE
        span.set_tag("payment.outcome", "declined" if declined else "approved")
    if declined:
        return JSONResponse({"ok": False, "error": "TerminalDeclined", "detail": "card declined at the terminal"},
                            status_code=402)
    with _span("payment-orchestrator.authorize", "payment-orchestrator", brand=brand, **{"checkout.method": method}):
        await asyncio.sleep(random.uniform(0.08, 0.22))
    fulfillment = {"type": "ship"} if channel == "kiosk" else {"type": "in_store", "store_id": store_id}
    order = {"brand": brand, "channel": channel, "items": items, "total": total,
             "payment": {"method": method, "status": "captured", "terminal": TERMINAL},
             "fulfillment": fulfillment, "order_id": f"KW-S{uuid.uuid4().hex[:7].upper()}"}
    async with httpx.AsyncClient(timeout=5) as client:
        resp = await client.post(f"{OMS_URL}/v3/orders", json=order)
    if resp.status_code >= 400:
        return JSONResponse({"ok": False, "error": "OrderCreateFailed", "detail": resp.text[:200]}, status_code=502)
    order_id = resp.json()["order_id"]
    _tag(**{"order.id": order_id, "order.fulfillment": fulfillment["type"]})
    return JSONResponse({"ok": True, "order_id": order_id, "total": total, "store_id": store_id})


@app.get("/api/pos/pickups")
async def pickups(brand: str) -> dict:
    store_id = STORES.get(brand, ("", ""))[0]
    _tag(brand=brand, **{"pos.store_id": store_id})
    async with httpx.AsyncClient(timeout=4) as client:
        resp = await client.get(f"{OMS_URL}/v3/orders", params={"store_id": store_id, "status": "ready_for_pickup",
                                                                 "limit": 5})
    return {"store_id": store_id, "orders": [{"order_id": o["order_id"], "total": o["total"],
                                              "items": len(o.get("items", []))} for o in resp.json().get("orders", [])]}


@app.post("/api/pos/pickup")
async def pickup(request: Request) -> JSONResponse:
    body = await request.json()
    brand, order_id = str(body.get("brand", "")), str(body.get("order_id", ""))
    _tag(brand=brand, **{"pos.store_id": STORES.get(brand, ("", ""))[0], "pos.lane": body.get("lane"),
                         "order.fulfillment": "pickup"})
    async with httpx.AsyncClient(timeout=4) as client:
        resp = await client.post(f"{OMS_URL}/v3/orders/{order_id}/pickup",
                                 json={"associate": body.get("associate"), "lane": body.get("lane")})
    if resp.status_code != 200:
        return JSONResponse({"ok": False, "error": "PickupFailed", "detail": resp.text[:200]}, status_code=409)
    # Only the lane that actually hands the order over carries order.id (like the
    # OMS span), so `@order.id:` shows the pickup, not another lane's lost race.
    _tag(**{"order.id": order_id})
    return JSONResponse({"ok": True, "order_id": order_id})


@app.get("/{path:path}")
def spa(path: str) -> FileResponse:
    return FileResponse(STATIC_DIR / "pos.html")
