"""Fabric commerce services for the KnitWell demo: cart, order management, PIM.

KnitWell's storefronts run on fabric (headless commerce): the Vercel front end
calls the Fabric cart API, orders land in Fabric order management (MongoDB), and
product content lives in the Fabric PIM. These are small, real stand-ins for
those three services, one per container (FABRIC_ROLE = cart | oms | pim), each
under `ddtrace-run` with its own service name, all on one real MongoDB:

  fabric-cart-api  POST /v2/carts, POST /v2/carts/{id}/checkout (-> fabric-oms)
  fabric-oms       POST /v3/orders, GET /v3/orders, POST /v3/orders/{id}/pickup
  fabric-pim       GET /v1/products/{sku}, GET /v1/products, PUT /v1/products/{sku}/content

So a shopper's checkout is one trace from the RUM click, through the storefront
API, the cart and OMS, down to the MongoDB insert; a store associate's BOPIS
pickup on the POS reads and updates that same order document. Every span of a
request carries `brand`, copied from the request by a trace filter.

The API paths are modelled on fabric's, not copied from them; this is a demo
service, not fabric's code.
"""

from __future__ import annotations

import hashlib
import logging
import os
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pymongo import ASCENDING, MongoClient, ReturnDocument

sys.path.insert(0, str(Path(__file__).parent))
import catalog  # noqa: E402

ROLE = os.getenv("FABRIC_ROLE", "oms")
MONGO_URL = os.getenv("MONGO_URL", "mongodb://knitwell:knitwell@retail-fabric-mongo:27017/?authSource=admin")
OMS_URL = os.getenv("FABRIC_OMS_URL", "http://retail-fabric-oms:8080")
# A web order picked up in store is "ready" once the store has picked and
# packed it; the demo compresses that to a couple of minutes.
PICKUP_READY_AFTER_SEC = int(os.getenv("PICKUP_READY_AFTER_SEC", "90"))
RETENTION_DAYS = 3
BRANDS = frozenset(catalog.BRANDS)

logging.basicConfig(level=logging.INFO, stream=sys.stdout,
                    format="%(asctime)s %(levelname)s [%(name)s] [dd.trace_id=%(dd.trace_id)s "
                           "dd.span_id=%(dd.span_id)s] %(message)s")
log = logging.getLogger(f"fabric-{ROLE}")

_tracer = None
if "ddtrace.bootstrap.sitecustomize" in sys.modules and "pytest" not in sys.modules:
    from ddtrace.trace import TraceFilter
    from ddtrace.trace import tracer as _tracer

    class _BrandFilter(TraceFilter):
        """Copy the request's `brand` onto every span (HTTP client, MongoDB)."""

        def process_trace(self, trace):
            brand = next((s.get_tag("brand") for s in trace if s.get_tag("brand")), None)
            if brand:
                for span in trace:
                    if not span.get_tag("brand"):
                        span.set_tag("brand", brand)
            root = trace[0] if trace else None
            if root is not None and (root.get_tag("http.route") or "").startswith("/healthz"):
                return None
            return trace

    _tracer.configure(trace_processors=[_BrandFilter()])

# The log format needs the trace fields even outside a span or without ddtrace.
_old_factory = logging.getLogRecordFactory()


def _record(*a, **k):
    rec = _old_factory(*a, **k)
    rec.__dict__.setdefault("dd.trace_id", 0)
    rec.__dict__.setdefault("dd.span_id", 0)
    return rec


logging.setLogRecordFactory(_record)


def tag(**tags) -> None:
    """Set tags on the request's service entry span."""
    if _tracer is None:
        return
    span = _tracer.current_root_span()
    if span is None:
        return
    for key, value in tags.items():
        if key == "brand" and value not in BRANDS:
            continue
        if value is not None:
            span.set_tag(key, value)


_db = None


def db():
    global _db
    if _db is None:
        _db = MongoClient(MONGO_URL, serverSelectionTimeoutMS=3000, appname=f"fabric-{ROLE}")["fabric"]
    return _db


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _clean(doc):
    """A Mongo document as JSON: no _id, datetimes as ISO strings, at any depth."""
    if isinstance(doc, dict):
        return {k: _clean(v) for k, v in doc.items() if k != "_id"}
    if isinstance(doc, list):
        return [_clean(v) for v in doc]
    if isinstance(doc, datetime):
        return doc.isoformat()
    return doc


app = FastAPI(title=f"Fabric {ROLE}")


@app.on_event("startup")
def _startup() -> None:
    for attempt in range(30):
        try:
            d = db()
            ttl = RETENTION_DAYS * 86400
            if ROLE == "cart":
                d.carts.create_index("created_at", expireAfterSeconds=ttl)
            elif ROLE == "oms":
                d.orders.create_index([("order_id", ASCENDING)], unique=True)
                d.orders.create_index([("store_id", ASCENDING), ("status", ASCENDING), ("created_at", ASCENDING)])
                d.orders.create_index("created_at", expireAfterSeconds=ttl)
            elif ROLE == "pim":
                d.products.create_index([("sku", ASCENDING)], unique=True)
                d.products.create_index([("brand", ASCENDING), ("content.generated_at", ASCENDING)])
                _seed_products(d)
            log.info("fabric %s ready on MongoDB", ROLE)
            return
        except Exception as exc:  # Mongo still starting
            log.warning("waiting for MongoDB (%s): %s", attempt, exc)
            time.sleep(2)


@app.get("/healthz")
def healthz() -> dict:
    return {"ok": True, "role": ROLE}


# ---------------------------------------------------------------------------
# fabric-cart-api
# ---------------------------------------------------------------------------

@app.post("/v2/carts")
async def create_cart(request: Request) -> JSONResponse:
    body = await request.json()
    brand = str(body.get("brand", ""))
    tag(brand=brand, **{"cart.channel": body.get("channel", "web")})
    items = body.get("items") or []
    cart = {"cart_id": f"cart_{uuid.uuid4().hex[:12]}", "brand": brand, "channel": body.get("channel", "web"),
            "customer_id": body.get("customer_id"), "items": items,
            "subtotal": round(sum(float(i.get("price", 0)) * int(i.get("qty", 1)) for i in items), 2),
            "status": "open", "created_at": _now()}
    db().carts.insert_one(dict(cart))
    return JSONResponse(_clean(cart), status_code=201)


@app.post("/v2/carts/{cart_id}/checkout")
async def checkout_cart(cart_id: str, request: Request) -> JSONResponse:
    body = await request.json()
    cart = db().carts.find_one({"cart_id": cart_id})
    if not cart:
        return JSONResponse({"error": "CartNotFound", "cart_id": cart_id}, status_code=404)
    tag(brand=cart["brand"])
    payload = {"brand": cart["brand"], "channel": cart["channel"], "cart_id": cart_id,
               "customer_id": cart.get("customer_id"), "items": cart["items"], "total": cart["subtotal"],
               "payment": body.get("payment", {}), "fulfillment": body.get("fulfillment", {"type": "ship"})}
    async with httpx.AsyncClient(timeout=5) as client:
        resp = await client.post(f"{OMS_URL}/v3/orders", json=payload)
    if resp.status_code >= 400:
        log.error("OMS rejected order for cart %s: %s", cart_id, resp.text[:200])
        return JSONResponse({"error": "OrderCreateFailed", "detail": resp.text[:200]}, status_code=502)
    db().carts.update_one({"cart_id": cart_id}, {"$set": {"status": "converted", "converted_at": _now()}})
    order = resp.json()
    tag(**{"order.id": order.get("order_id")})
    return JSONResponse(order, status_code=201)


# ---------------------------------------------------------------------------
# fabric-oms
# ---------------------------------------------------------------------------

@app.post("/v3/orders")
async def create_order(request: Request) -> JSONResponse:
    body = await request.json()
    brand = str(body.get("brand", ""))
    fulfillment = body.get("fulfillment") or {"type": "ship"}
    channel = body.get("channel", "web")
    tag(brand=brand, **{"order.channel": channel, "order.fulfillment": fulfillment.get("type", "ship")})
    order = {
        "order_id": body.get("order_id") or f"KW-{uuid.uuid4().hex[:8].upper()}",
        "brand": brand, "channel": channel, "cart_id": body.get("cart_id"),
        "customer_id": body.get("customer_id"), "items": body.get("items") or [],
        "total": round(float(body.get("total") or 0), 2), "payment": body.get("payment", {}),
        "fulfillment": fulfillment, "store_id": fulfillment.get("store_id"),
        # Six-character code the shopper shows at the counter. MD5 here is the
        # deliberate weak-hash finding for Code Security (IAST) in the demo.
        "pickup_code": hashlib.md5(str(body.get("cart_id") or uuid.uuid4()).encode()).hexdigest()[:6].upper()
        if fulfillment.get("type") == "pickup" else None,
        # Store sales are complete at the register; web orders wait to ship or
        # to be picked up.
        "status": "completed" if channel in ("store", "pos") else
                  ("allocated" if fulfillment.get("type") == "pickup" else "released_to_dc"),
        "created_at": _now(),
    }
    # order.id joins the web checkout trace to the in-store pickup trace:
    # `@order.id:KW-...` in APM returns both (tap to pickup).
    tag(**{"order.id": order["order_id"]})
    db().orders.insert_one(dict(order))
    log.info("order %s created: brand=%s channel=%s fulfillment=%s total=%.2f", order["order_id"], brand,
             channel, fulfillment.get("type", "ship"), order["total"])
    return JSONResponse(_clean(order), status_code=201)


@app.get("/v3/orders")
def list_orders(store_id: str = "", status: str = "", brand: str = "", limit: int = 10) -> dict:
    tag(brand=brand or None)
    query = {}
    if brand:
        query["brand"] = brand
    if store_id:
        query["store_id"] = store_id
    if status == "ready_for_pickup":
        query["status"] = "allocated"
        query["created_at"] = {"$lte": _now() - timedelta(seconds=PICKUP_READY_AFTER_SEC)}
    elif status:
        query["status"] = status
    docs = db().orders.find(query).sort("created_at", ASCENDING).limit(max(1, min(limit, 50)))
    out = []
    for d in docs:
        d = _clean(d)
        if status == "ready_for_pickup":
            d["status"] = "ready_for_pickup"
        out.append(d)
    return {"orders": out}


@app.get("/v3/orders/{order_id}")
def get_order(order_id: str) -> JSONResponse:
    doc = db().orders.find_one({"order_id": order_id})
    if not doc:
        return JSONResponse({"error": "OrderNotFound"}, status_code=404)
    tag(brand=doc.get("brand"))
    return JSONResponse(_clean(doc))


@app.post("/v3/orders/{order_id}/pickup")
async def pickup_order(order_id: str, request: Request) -> JSONResponse:
    body = await request.json()
    doc = db().orders.find_one_and_update(
        {"order_id": order_id, "status": "allocated"},
        {"$set": {"status": "picked_up", "picked_up_at": _now(), "picked_up_by": body.get("associate"),
                  "pickup_lane": body.get("lane")}},
        return_document=ReturnDocument.AFTER)
    if not doc:
        return JSONResponse({"error": "OrderNotReadyForPickup", "order_id": order_id}, status_code=409)
    tag(brand=doc.get("brand"), **{"order.fulfillment": "pickup", "order.id": order_id})
    log.info("order %s picked up in store %s", order_id, doc.get("store_id"))
    return JSONResponse(_clean(doc))


# ---------------------------------------------------------------------------
# fabric-pim
# ---------------------------------------------------------------------------

def _seed_products(d) -> None:
    """Insert the storefront catalog's products once (idempotent)."""
    existing = d.products.count_documents({})
    if existing >= len(catalog.all_products()):
        return
    for p in catalog.all_products():
        d.products.update_one({"sku": p["sku"]}, {"$setOnInsert": {**p, "content": None, "created_at": _now()}},
                              upsert=True)
    log.info("seeded the PIM with %d products", d.products.count_documents({}))


@app.get("/v1/products/{sku}")
def get_product(sku: str) -> JSONResponse:
    doc = db().products.find_one({"sku": sku})
    if not doc:
        return JSONResponse({"error": "ProductNotFound", "sku": sku}, status_code=404)
    tag(brand=doc.get("brand"))
    return JSONResponse(_clean(doc))


@app.get("/v1/products")
def list_products(brand: str = "", stale_first: bool = True, limit: int = 20) -> dict:
    """Products for one brand, those never written (or written longest ago) first."""
    tag(brand=brand or None)
    query = {"brand": brand} if brand else {}
    cur = db().products.find(query, {"_id": 0, "content.description": 0})
    if stale_first:
        cur = cur.sort("content.generated_at", ASCENDING)
    return {"products": [_clean(d) for d in cur.limit(max(1, min(limit, 100)))]}


@app.put("/v1/products/{sku}/content")
async def put_content(sku: str, request: Request) -> JSONResponse:
    content = await request.json()
    content["generated_at"] = _now()
    doc = db().products.find_one_and_update({"sku": sku}, {"$set": {"content": content}},
                                            return_document=ReturnDocument.AFTER, projection={"_id": 0})
    if not doc:
        return JSONResponse({"error": "ProductNotFound", "sku": sku}, status_code=404)
    tag(brand=doc.get("brand"), **{"content.model": content.get("model"),
                                   "content.published": str(content.get("published", True)).lower()})
    return JSONResponse({"ok": True, "sku": sku})


if __name__ == "__main__":  # local smoke run
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "8080")))
