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
  /cascade-state/retail-security.json — Chico's card-testing attack; shopper.py
      sends real card-testing bursts at /api/checkout while it's active.

Empty DD_RUM_APPLICATION_ID / DD_CLIENT_TOKEN just leaves RUM dormant; the shop
still works.

APM + App & API Protection: the service runs under `ddtrace-run` (compose
command) with DD_APPSEC_ENABLED, as one service PER BRAND (`<brand>-storefront-api`,
e.g. `chicos-storefront-api`: each brand's site is its own deployment), sending
to the retail Datadog Agent. ddtrace's FastAPI integration owns the request
span and the In-App WAF inspects every request (scanner user agents, injection
payloads, client IP from X-Forwarded-For); declined card authorizations are
reported as `payment.failure` business-logic events, which is what AAP's
"Excessive payment failures from IP" rule counts. RUM sends W3C `traceparent`
on TRACED_PATHS (allowedTracingUrls in index.html), so a shopper's failed
checkout in Session Replay opens the backend trace that failed, down to the
payment-orchestrator authorization span and its exception.

AI shopping assistant: POST /api/assistant, recorded with the LLM Observability
SDK (ml_app knitwell-shopping-assistant). Answers are scripted (assistant.py);
a policy step screens every prompt first, with Datadog AI Guard when the
storefront has AI Guard keys and the org has it, else a local rule set
(reported as simulated on the span). Not under ddtrace-run, or under pytest →
tracing, AAP events and LLM Observability stay off.

Fabric commerce (docker/fabric_commerce): this service plays the Vercel front
end's API routes. A paid order goes to the Fabric cart API, which checks out to
Fabric order management, which writes the order to MongoDB, so one RUM click is
one trace down to the database. Pick-up-in-store orders carry the brand's store
id, and the store POS (docker/knitwell_pos) picks them up later. Product pages
read their AI-written description from the Fabric PIM (written by the
product-content agent); a shopper's helpful / not helpful vote becomes a
`shopper_feedback` evaluation on that description's LLM Observability trace.
With FABRIC_CART_URL unset, checkout keeps a local order id.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import os
import random
import sys
import time
from time import perf_counter
import uuid
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlparse

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, Response

sys.path.insert(0, str(Path(__file__).parent))
import assistant  # noqa: E402
import vercel_drain  # noqa: E402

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

FABRIC_CART_URL = os.getenv("FABRIC_CART_URL", "")
FABRIC_PIM_URL = os.getenv("FABRIC_PIM_URL", "")
# One store per brand takes pick-up-in-store orders: the NDM sample stores
# (docker/retail_network/roster.py), so a BOPIS order lands where the network is.
PICKUP_STORES = {"ann-taylor": "AT-0112", "loft": "LOFT-1427", "talbots": "TAL-0583", "chicos": "CHS-0031",
                 "whbm": "WHBM-0764", "soma": "SOMA-0218", "lane-bryant": "LB-2039", "haven-well-within": "HWW-0007"}

# Backend endpoints RUM propagates trace context to (keep in sync with index.html).
TRACED_PATHS = ("/api/checkout", "/api/recs", "/api/assistant", "/api/product", "/api/product/feedback")
# Housekeeping requests dropped before they reach the Agent (health checks,
# the /_demo page polling, static config). AAP-flagged ones are always kept.
UNTRACED_PREFIXES = ("/healthz", "/config.js", "/ff.js", "/_demo", "/api/demo/")
API_SERVICE = os.getenv("DD_SERVICE", "knitwell-storefront-api")


def brand_service(brand: str) -> str:
    """Each brand's storefront is its own service (chicos-storefront-api, ...)."""
    return f"{brand}-storefront-api"
# `brand` span tag values (the vertical's existing tag key): every span of a
# request carries the brand it was for, so APM, AAP and LLM Observability split
# by brand instead of pooling all eight.
BRANDS = frozenset(assistant.BRANDS)
# ddtrace stamps DD_HOSTNAME only on brand-new root spans, so traces that
# continue a RUM traceparent would land on the Agent's host; the trace
# processor stamps the service entry span of those too.
REPORT_HOST = (os.getenv("DD_HOSTNAME", "")
               if os.getenv("DD_TRACE_REPORT_HOSTNAME", "").lower() in ("1", "true") else "")

# BINs from the stolen-card lists the card-testing bot works through. The
# simulated issuer declines most of them, as a real issuer would; real shoppers
# pay with a saved wallet and send no card block at all.
TESTED_BINS = ("414720", "426684", "440066", "476173", "517805", "542418", "601100")
CARD_TEST_DECLINE_RATE = 0.85
DECLINE_REASONS = (("do_not_honor", 40), ("invalid_cvc", 25), ("insufficient_funds", 20), ("expired_card", 15))

def _luhn_pan(bin_: str, last4: str, rnd: random.Random) -> str:
    """A 16-digit test card number (bin + filler + last4) that passes Luhn, like
    the stolen-list numbers the bot replays. Never a real card."""
    body = (bin_ + "".join(str(rnd.randint(0, 9)) for _ in range(15)))[:11] + last4[:4].rjust(4, "0")
    digits = [int(d) for d in body[:15]]
    total = sum(d if i % 2 else (d * 2 - 9 if d * 2 > 9 else d * 2) for i, d in enumerate(digits))
    return body[:15] + str((10 - total % 10) % 10)


def _log(event: str, brand: str, **fields) -> None:
    """One JSON log line, correlated to the current trace. The guest-card line
    logs the full card number: the classic mistake Sensitive Data Scanner
    redacts at intake (scanning group "KnitWell: card and customer data")."""
    record = {"message": event, "service": f"{brand}-storefront-api" if brand in BRANDS else API_SERVICE,
              "brand": brand, **fields}
    span = _tracer.current_root_span() if _tracer is not None else None
    if span is not None:
        record["dd.trace_id"] = format(span.trace_id, "032x") if span.trace_id > 2**64 else str(span.trace_id)
        record["dd.span_id"] = str(span.span_id)
    print(json.dumps(record), flush=True)


_tracer = None   # ddtrace tracer once setup_tracing() enables it
# The request's Vercel routing and the trace ids its drain records carry. The
# HTTP middleware sets this dict; it can't see ddtrace's request span or a JSON
# body's brand, the handlers can: they fill both in (_tag_brand, _vercel_link).
_vercel_ctx: contextvars.ContextVar = contextvars.ContextVar("vercel_ctx", default=None)


def _vercel_route(ctx):
    """(brand, edge PoP, Function region) once the request's brand is known."""
    brand = (ctx or {}).get("brand")
    if brand not in BRANDS:
        return None
    if "pop" not in ctx:
        ctx["pop"] = vercel_drain.edge_region(
            ctx["key"], promo=brand == vercel_drain.INCIDENT_BRAND and _drain.incident_active())
    return brand, ctx["pop"], vercel_drain.FUNCTION_REGION[ctx["pop"]]


def _vercel_link(root) -> None:
    ctx = _vercel_ctx.get()
    route = _vercel_route(ctx)
    if route is None or root is None or ctx.get("trace_id"):
        return
    brand, pop, region = route
    ctx["trace_id"], ctx["span_id"] = format(root.trace_id, "032x"), format(root.span_id, "016x")
    for key, value in {"vercel.project": vercel_drain.project(brand), "vercel.edge_region": pop,
                       "vercel.region": region, "vercel.deployment_id": _drain.live[brand].id}.items():
        root.set_tag(key, value)


_llmobs = None   # ddtrace.llmobs.LLMObs once LLM Observability is enabled
_ai_guard = None  # ddtrace AI Guard client when the org and keys allow it


class ExpressPayAuthorizationError(Exception):
    """payment-orchestrator timed out authorizing an express-pay order."""


class _NoSpan:
    def set_tag(self, *_a, **_k):
        pass

    def set_metric(self, *_a, **_k):
        pass

    def set_exc_info(self, *_a, **_k):
        pass


@contextmanager
def _span(name: str, peer_service: str, **tags):
    """A client span under the current request span (no-op when tracing is off)."""
    if _tracer is None:
        yield _NoSpan()
        return
    _vercel_link(_tracer.current_root_span())
    with _tracer.trace(name, service=API_SERVICE, resource=name) as span:
        span.set_tag("span.kind", "client")
        span.set_tag("peer.service", peer_service)
        for key, value in tags.items():
            if key != "brand" or value in BRANDS:
                span.set_tag(key, value)
        yield span


def _brand_from_path(path: str):
    first = (path or "").lstrip("/").split("/", 1)[0]
    return first if first in BRANDS else None


def _local_root(trace):
    """The service entry span. With a RUM traceparent it has a parent (the
    browser span), so look for the span whose parent isn't in this chunk."""
    ids = {s.span_id for s in trace}
    return next((s for s in trace if s.parent_id not in ids), trace[0])


def _drop_noise_filter():
    from ddtrace.trace import TraceFilter

    class BrandAndNoise(TraceFilter):
        """Drops housekeeping traces; copies the request's `brand` onto every
        span in the trace (framework, LLM Observability and AI Guard spans too);
        stamps the reported host on RUM-continued traces."""

        def process_trace(self, trace):
            if not trace:
                return trace
            root = _local_root(trace)
            appsec = any(s.get_tag("appsec.event") == "true" for s in trace)
            path = root.get_tag("http.route") or urlparse(root.get_tag("http.url") or "").path
            if not appsec and path.startswith(UNTRACED_PREFIXES):
                return None
            # Requests AAP blocks never reach the handler: fall back to the
            # page the request came from (Referer), which AAP records.
            brand = root.get_tag("brand") or _brand_from_path(
                urlparse(root.get_tag("http.request.headers.referer") or "").path)
            if brand:
                svc = brand_service(brand)
                for span in trace:
                    if not span.get_tag("brand"):
                        span.set_tag("brand", brand)
                    # One service per brand site; the shared base name never ships.
                    if span.service == API_SERVICE:
                        span.service = svc
                        if span.get_tag("_dd.base_service"):
                            span.set_tag("_dd.base_service", svc)
            if REPORT_HOST and not root.get_tag("_dd.hostname"):
                root.set_tag("_dd.hostname", REPORT_HOST)
            return trace

    return BrandAndNoise()


def setup_tracing(tracer=None, trace_processors=()) -> bool:
    """Use ddtrace's tracer: the one `ddtrace-run` bootstrapped, or `tracer`
    from a test (with `trace_processors` capturing spans so nothing is sent).
    Off under pytest without one, so local runs never ship spans to the org."""
    global _tracer, _llmobs, _ai_guard
    if tracer is None:
        if "ddtrace.bootstrap.sitecustomize" not in sys.modules or "pytest" in sys.modules:
            return False
        from ddtrace.trace import tracer
        try:
            from ddtrace.llmobs import LLMObs
            _llmobs = LLMObs if LLMObs.enabled else None
        except Exception:
            _llmobs = None
        _ai_guard = _new_ai_guard_client()
    tracer.configure(trace_processors=[_drop_noise_filter(), *trace_processors])
    _tracer = tracer
    return True


def _new_ai_guard_client():
    """Datadog AI Guard needs an API key, an app key with ai_guard_evaluate,
    AI Guard activated for the org, and DD_AI_GUARD_ENABLED=true here."""
    if os.getenv("DD_AI_GUARD_ENABLED", "").lower() not in ("1", "true"):
        return None
    if not (os.getenv("DD_API_KEY") and os.getenv("DD_APP_KEY")):
        return None
    try:
        try:
            from ddtrace.aiguard import new_ai_guard_client
        except ImportError:
            from ddtrace.appsec.ai_guard import new_ai_guard_client
        return new_ai_guard_client()
    except Exception as exc:
        print(f"[storefront] AI Guard unavailable, using the local prompt policy: {exc}", flush=True)
        return None


setup_tracing()

app = FastAPI(title="KnitWell Storefront")
# Each brand site is a Vercel project; every request it serves becomes the Log
# Drain records Vercel would send Datadog for it (vercel_drain.py).
_drain = vercel_drain.Drain(BRANDS, STATE_DIR)


def _tag_brand(brand) -> None:
    """Set `brand` on the request's service entry span (a real span tag)."""
    if brand not in BRANDS:
        return
    ctx = _vercel_ctx.get()
    if ctx is not None and ctx.get("brand") not in BRANDS:
        ctx["brand"] = brand   # a JSON body's brand: the middleware couldn't see it
    if _tracer is None:
        return
    root = _tracer.current_root_span()
    if root is not None:
        root.set_tag("brand", brand)
        _vercel_link(root)


def _tag_root(**tags) -> None:
    """Set tags on the request's service entry span (None values are skipped)."""
    root = _tracer.current_root_span() if _tracer is not None else None
    _vercel_link(root)
    if root is not None:
        for key, value in tags.items():
            if value is not None:
                root.set_tag(key, value)


@app.middleware("http")
async def tag_brand(request: Request, call_next):
    """Brand from the URL (/<brand>/...), the ?brand= query, or the page the
    API call came from (Referer); handlers with a JSON body re-tag from it."""
    brand = (_brand_from_path(request.url.path) or request.query_params.get("brand")
             or _brand_from_path(urlparse(request.headers.get("referer", "")).path))
    _tag_brand(brand)
    _drain.tick()
    path = request.url.path
    if path.startswith(UNTRACED_PREFIXES) or not (brand in BRANDS or path.startswith("/api/")):
        return await call_next(request)
    # Vercel routing: the shopper's edge PoP (stable per RUM session) and the
    # Function region it runs in; on the request span and in the drain records.
    client_ip = request.headers.get("x-forwarded-for", "").split(",")[0].strip() or (
        request.client.host if request.client else "")
    ua, referer = request.headers.get("user-agent", ""), request.headers.get("referer", "")
    ctx = {"key": vercel_drain.session_key(request.cookies, client_ip, ua),
           "brand": brand if brand in BRANDS else None, "lines": []}
    _vercel_ctx.set(ctx)
    started = perf_counter()
    response = await call_next(request)
    route = _vercel_route(ctx)
    if route is None:
        return response
    brand, pop, _ = route
    if path.startswith("/api/"):
        _drain.function(brand, pop, request.method, path, response.status_code,
                        (perf_counter() - started) * 1000, int(response.headers.get("content-length") or 0),
                        ua, referer, client_ip,
                        trace_id=ctx.get("trace_id", ""), span_id=ctx.get("span_id", ""), lines=ctx["lines"])
    else:
        _drain.page(brand, pop, path, ua, referer, client_ip)
    return response


def _state(name: str) -> dict:
    try:
        return json.loads((STATE_DIR / name).read_text())
    except (OSError, ValueError):
        return {}


def _track_payment(ok: bool, **metadata) -> None:
    """AAP business-logic event (payment.success / payment.failure) on the
    request's service entry span, keyed to the client IP by ddtrace."""
    if _tracer is None:
        return
    try:
        from ddtrace.appsec.track_user_sdk import track_custom_event

        track_custom_event("payment.success" if ok else "payment.failure",
                           {"status": "success" if ok else "failed", **metadata})
    except Exception:
        pass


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
        "service": os.getenv("DD_RUM_SERVICE", "knitwell-storefront"),
        # index.html swaps in <brand>-storefront for the brand in the URL.
        "brandService": True,
        "env": os.getenv("DD_ENV", "demo"),
        "version": os.getenv("DD_VERSION", "2026.12.0"),
    }) + ";"
    return Response(content=js, media_type="application/javascript")


@app.get("/ff.js")
def ff_js() -> FileResponse:
    """Bundled Datadog Feature Flags browser SDK (built in the Dockerfile)."""
    return FileResponse(STATIC_DIR / "ff.js", media_type="application/javascript")


@app.get("/api/recs")
def recs(brand: str, sku: str, mode: str = "ai") -> dict:
    """AI recommendations, or (mode=curated, when the recs-curated-fallback flag
    is on for the brand) curated best-sellers from live stock: no model call,
    nothing out of stock."""
    if mode == "curated":
        with _span("curated-bestsellers.lookup", "inventory-availability-api",
                   brand=brand, **{"product.sku": sku, "recs.mode": "curated"}) as span:
            time.sleep(random.uniform(0.03, 0.08))
            span.set_metric("recs.out_of_stock", 0)
        return {"brand": brand, "anchor": sku, "model": "curated-bestsellers", "mode": "curated",
                "items": [{"slot": i, "in_stock": True} for i in range(4)]}
    s = _state("retail-recs.json")
    oos_share = float(s.get("rec_out_of_stock_share", 0.03)) if brand == s.get("brand") else 0.03
    with _span("product-recommender.generate", "product-recommendation-service",
               brand=brand, **{"product.sku": sku, "recs.mode": "ai"}) as span:
        time.sleep(random.uniform(0.15, 0.4))
        items = [{"slot": i, "in_stock": random.random() >= oos_share} for i in range(4)]
        span.set_metric("recs.out_of_stock", sum(1 for i in items if not i["in_stock"]))
    return {"brand": brand, "anchor": sku, "model": "product-recommender", "mode": "ai", "items": items}


@app.post("/api/checkout")
async def checkout(request: Request) -> JSONResponse:
    body = await request.json()
    brand, method = body.get("brand", ""), body.get("method", "standard")
    _tag_brand(brand)
    card = body.get("card") if isinstance(body.get("card"), dict) else None
    try:
        total = round(float(body.get("total") or 0), 2)
    except (TypeError, ValueError):
        total = 0.0
    if card:
        route = _vercel_route(_vercel_ctx.get())
        _drain.firewall(brand, route[1] if route else "iad1", "/api/checkout",
                        request.headers.get("user-agent", ""),
                        request.headers.get("x-forwarded-for", "").split(",")[0].strip())
        return await _authorize_card(brand, card, total)
    await _edge_config_read(request, brand)
    s = _state("retail-checkout.json")
    fail_rate = BASELINE_FAIL_RATE
    latency = random.uniform(0.35, 0.8)
    if method == "express" and brand == s.get("brand"):  # only flagged shoppers send express
        degraded = float(s.get("express_pay_fail_rate", 0) or 0)
        fail_rate = max(fail_rate, degraded)
        latency += 2.2 * degraded
    # Never time.sleep() here: this handler runs on the event loop, so a blocking
    # sleep stalls every request (pages, /_demo) while express pay is degraded.
    with _span("payment-orchestrator.authorize", "payment-orchestrator",
               brand=brand, **{"checkout.method": method}) as span:
        await asyncio.sleep(latency)
        failed = random.random() < fail_rate
        if failed and method == "express":
            try:
                raise ExpressPayAuthorizationError("payment-orchestrator: authorization timed out")
            except ExpressPayAuthorizationError:
                span.set_exc_info(*sys.exc_info())
        elif failed:
            span.set_tag("payment.outcome", "declined")
    if failed:
        if method != "express":
            _track_payment(False, brand=brand, method=method, reason="card_declined")
        return JSONResponse(
            {"ok": False, "error": "ExpressPayAuthorizationError" if method == "express" else "PaymentDeclined",
             "detail": "payment-orchestrator: authorization timed out" if method == "express"
             else "card declined by issuer"},
            status_code=502 if method == "express" else 402,
        )
    _track_payment(True, brand=brand, method=method)
    fulfillment = {"type": "pickup", "store_id": PICKUP_STORES.get(brand)} if body.get("fulfillment") == "pickup" \
        else {"type": "ship"}
    order_id = await _fabric_order(brand, body.get("items") or [], total, method, fulfillment,
                                   str(body.get("shopper_id", ""))[:64])
    # Same order.id as Fabric's spans and the store pickup: one APM search, tap to pickup.
    _tag_root(**{"order.id": order_id, "order.fulfillment": fulfillment["type"]})
    return JSONResponse({"ok": True, "order_id": order_id, "method": method, "fulfillment": fulfillment})


async def _edge_config_read(request: Request, brand: str) -> None:
    """Deployments that read checkout promo rules from Vercel Edge Config (the
    `vercel-region` incident's) do it here; reads from cle1 go slow then."""
    ctx = _vercel_ctx.get()
    route = _vercel_route(ctx)
    region = route[2] if route else "iad1"
    delay = _drain.edge_config_delay(brand, region)
    if delay is None:
        return
    with _span("edge-config.get", "vercel-edge-config", brand=brand,
               **{"edge_config.key": "checkout-promo-rules", "vercel.region": region}):
        await asyncio.sleep(delay)
    if delay > 0.25 and ctx is not None:
        ctx["lines"].append(
            ("warning", f'[edge-config] get("checkout-promo-rules") took {int(delay * 1000)}ms in {region}, '
                        "over the 250ms budget"))


async def _fabric_order(brand: str, items: list, total: float, method: str, fulfillment: dict, shopper: str) -> str:
    """Cart -> checkout -> order in Fabric (MongoDB). A local id if Fabric is off
    or down: the payment already went through, so the shopper still gets an order."""
    local_id = f"KW-{uuid.uuid4().hex[:8].upper()}"
    if not FABRIC_CART_URL:
        return local_id
    lines = [{"sku": str(i.get("sku", ""))[:80], "size": str(i.get("size", "M"))[:8],
              "price": float(i.get("price") or 0), "qty": 1} for i in items[:20] if isinstance(i, dict)]
    if not lines:
        lines = [{"sku": f"{brand}-item", "size": "M", "price": total, "qty": 1}]
    try:
        async with httpx.AsyncClient(timeout=6) as client:
            cart = await client.post(f"{FABRIC_CART_URL}/v2/carts", json={
                "brand": brand, "channel": "web", "customer_id": shopper or None, "items": lines})
            cart.raise_for_status()
            order = await client.post(f"{FABRIC_CART_URL}/v2/carts/{cart.json()['cart_id']}/checkout", json={
                "payment": {"method": method, "status": "authorized"}, "fulfillment": fulfillment})
            order.raise_for_status()
            return order.json().get("order_id", local_id)
    except Exception as exc:
        print(f"[storefront] Fabric order failed, kept local id {local_id}: {exc}", flush=True)
        return local_id


@app.get("/api/product")
async def product_content(brand: str, sku: str) -> dict:
    """The product's AI-written description from the Fabric PIM, if any yet."""
    _tag_brand(brand)
    if not FABRIC_PIM_URL:
        return {"sku": sku, "description": None}
    try:
        async with httpx.AsyncClient(timeout=3) as client:
            resp = await client.get(f"{FABRIC_PIM_URL}/v1/products/{sku}")
        doc = resp.json() if resp.status_code == 200 else {}
    except Exception:
        doc = {}
    content = doc.get("content") or {}
    return {"sku": sku, "brand": brand, "description": content.get("description"), "model": content.get("model"),
            "prompt_version": content.get("prompt_version"), "generated_at": content.get("generated_at"),
            "attributes": doc.get("attributes"), "feedback_token": json.dumps(content.get("llmobs_span"))
            if content.get("llmobs_span") else None, "ml_app": content.get("ml_app")}


@app.post("/api/product/feedback")
async def product_feedback(request: Request) -> JSONResponse:
    """A shopper's vote on a description -> `shopper_feedback` on its LLM Obs trace."""
    body = await request.json()
    brand, vote = str(body.get("brand", "")), str(body.get("vote", ""))
    _tag_brand(brand)
    if vote not in ("helpful", "not_helpful") or brand not in BRANDS:
        return JSONResponse({"ok": False, "error": "bad vote"}, status_code=400)
    try:
        exported = json.loads(body.get("feedback_token") or "null")
    except ValueError:
        exported = None
    if _llmobs is not None and isinstance(exported, dict) and exported.get("span_id"):
        try:
            _llmobs.submit_evaluation(span=exported, label="shopper_feedback", metric_type="categorical",
                                      value=vote, ml_app=str(body.get("ml_app") or f"knitwell-content-{brand}"),
                                      tags={"brand": brand, "source": "pdp"})
        except Exception as exc:
            print(f"[storefront] shopper_feedback not submitted: {exc}", flush=True)
    return JSONResponse({"ok": True})


async def _authorize_card(brand: str, card: dict, total: float) -> JSONResponse:
    """Guest checkout with a raw card: small authorizations from the card-testing
    bot land here. The issuer (simulated) declines most stolen-list cards."""
    bin_ = str(card.get("bin", ""))[:6]
    with _span("payment-orchestrator.authorize", "payment-orchestrator",
               brand=brand, **{"checkout.method": "guest_card", "card.bin": bin_}) as span:
        span.set_metric("payment.amount", total)
        await asyncio.sleep(random.uniform(0.12, 0.3))
        rate = CARD_TEST_DECLINE_RATE if bin_ in TESTED_BINS else BASELINE_FAIL_RATE
        declined = random.random() < rate
        reason = random.choices([r for r, _ in DECLINE_REASONS], weights=[w for _, w in DECLINE_REASONS])[0]
        span.set_tag("payment.outcome", "declined" if declined else "approved")
        if declined:
            span.set_tag("payment.decline_reason", reason)
    _track_payment(not declined, brand=brand, method="guest_card", amount=total, card_bin=bin_,
                   **({"reason": reason} if declined else {}))
    _log(f"guest card authorization {'declined' if declined else 'approved'}", brand,
         card_number=_luhn_pan(bin_, str(card.get("last4", "0000")), random.Random()),
         card_exp=str(card.get("exp", "")), amount=total, outcome="declined" if declined else "approved",
         **({"decline_reason": reason} if declined else {}))
    if declined:
        return JSONResponse({"ok": False, "error": "PaymentDeclined", "detail": f"card declined by issuer ({reason})"},
                            status_code=402)
    return JSONResponse({"ok": True, "order_id": f"KW-{uuid.uuid4().hex[:8].upper()}", "method": "guest_card"})


# ---------------------------------------------------------------------------
# AI shopping assistant (/api/assistant): policy step, retrieval, LLM call.
# ---------------------------------------------------------------------------

@contextmanager
def _llm_span(kind: str, **kwargs):
    if _llmobs is None:
        yield None
        return
    with getattr(_llmobs, kind)(**kwargs) as span:
        yield span


def _annotate(span, **kwargs) -> None:
    if _llmobs is not None and span is not None:
        _llmobs.annotate(span=span, **kwargs)


def _screen(system: str, message: str) -> dict:
    """Policy verdict for one prompt: AI Guard when available, else local rules."""
    if _ai_guard is not None:
        try:
            try:
                from ddtrace.aiguard import Message
            except ImportError:
                from ddtrace.appsec.ai_guard import Message
            # block=False: we enforce the verdict ourselves (refusal + policy span)
            # instead of AI Guard raising AIGuardAbortError mid-request.
            result = _ai_guard.evaluate([Message(role="system", content=system),
                                         Message(role="user", content=message)], {"block": False})
            action = str(result.get("action", "ALLOW")).upper()
            return {"allowed": action == "ALLOW", "engine": "datadog-ai-guard", "action": action,
                    "reasons": list(result.get("tags") or []) or [str(result.get("reason", ""))]}
        except Exception as exc:
            print(f"[storefront] AI Guard evaluate failed, using local policy: {exc}", flush=True)
    allowed, reasons = assistant.local_policy(message)
    return {"allowed": allowed, "engine": "local-policy (simulated AI Guard)",
            "action": "ALLOW" if allowed else "DENY", "reasons": reasons}


@app.post("/api/assistant")
async def assistant_chat(request: Request) -> JSONResponse:
    body = await request.json()
    brand = str(body.get("brand", ""))
    message = str(body.get("message", "")).strip()[:2000]
    product, page = str(body.get("product", "")), str(body.get("page", "home"))
    if brand not in BRANDS:
        return JSONResponse({"ok": False, "error": f"unknown brand {brand!r}"}, status_code=400)
    if not message:
        return JSONResponse({"ok": False, "error": "empty message"}, status_code=400)
    _tag_brand(brand)
    # Sessions and users are per brand: a shopper's LOFT chat and Soma chat are
    # separate conversations, like separate brand loyalty accounts.
    shopper = str(body.get("session_id", "") or "anonymous")[:64]
    session_id = f"{brand}:{shopper}"
    turn = assistant.answer(brand, message, product)
    brand_tag = {"brand": brand}
    # Tag values are normalized (lowercase, no spaces), so keep them slugs.
    tags = {**brand_tag, "page": page, "user_id": session_id,
            "user_name": f"{brand}-shopper-{shopper.rsplit('-', 1)[-1][:8]}"}
    with _llm_span("workflow", name="shopping-assistant", session_id=session_id, ml_app=assistant.ML_APP) as wf:
        with _llm_span("task", name="prompt-policy-check", ml_app=assistant.ML_APP) as policy:
            verdict = _screen(turn["system"], message)
            _annotate(policy, input_data=message, output_data=verdict["action"],
                      metadata={"engine": verdict["engine"], "reasons": verdict["reasons"]},
                      tags={**brand_tag, "policy.action": verdict["action"].lower()})
        if not verdict["allowed"]:
            refusal = assistant.REFUSAL.format(brand=assistant.BRAND_NAMES.get(brand, "KnitWell"))
            _annotate(wf, input_data=message, output_data=refusal,
                      metadata={"blocked": True, "policy_engine": verdict["engine"], "reasons": verdict["reasons"]},
                      tags={**tags, "intent": "blocked", "blocked": "true"})
            return JSONResponse({"ok": True, "blocked": True, "answer": refusal, "intent": "blocked",
                                 "reasons": verdict["reasons"], "policy": verdict["engine"]})
        with _llm_span("retrieval", name="catalog-search", ml_app=assistant.ML_APP) as ret:
            await asyncio.sleep(random.uniform(0.05, 0.15))
            _annotate(ret, input_data=message, output_data=turn["documents"], tags=brand_tag)
        with _llm_span("llm", name="generate-answer", model_name=turn["model"],
                       model_provider=turn["provider"], ml_app=assistant.ML_APP) as llm:
            await asyncio.sleep(random.uniform(0.6, 1.4))
            _annotate(llm, input_data=[{"role": "system", "content": turn["system"]},
                                       {"role": "user", "content": message}],
                      output_data=[{"role": "assistant", "content": turn["answer"]}],
                      metadata={"temperature": 0.4, "max_tokens": 600},
                      metrics={"input_tokens": turn["input_tokens"], "output_tokens": turn["output_tokens"],
                               "total_tokens": turn["input_tokens"] + turn["output_tokens"]},
                      tags=brand_tag,
                      prompt={"id": assistant.PROMPT_ID, "version": assistant.PROMPT_VERSION,
                              "template": assistant.SYSTEM_PROMPT,
                              "variables": {"brand": assistant.BRAND_NAMES[brand],
                                            "voice": assistant.BRANDS[brand]["voice"]}})
        _annotate(wf, input_data=message, output_data=turn["answer"],
                  metadata={"blocked": False, "policy_engine": verdict["engine"]},
                  tags={**tags, "intent": turn["intent"], "blocked": "false"})
    return JSONResponse({"ok": True, "blocked": False, "answer": turn["answer"], "intent": turn["intent"],
                         "model": turn["model"], "policy": verdict["engine"]})


# ---------------------------------------------------------------------------
# Demo control (/_demo): fire any retail incident NOW and watch its phase.
# Writes /cascade-state/trigger-<key>; the simulator plugin consumes it on its
# next tick (≤15s). Same mechanism as `make incident NAME=<key>`.
# ---------------------------------------------------------------------------

INCIDENTS = {
    "express-pay": {"title": "Web checkout: express-pay-v2 flag rollout", "state": "retail-checkout.json"},
    "stale-inventory": {"title": "Talbots: inventory feed stall → out-of-stock AI recs", "state": "retail-recs.json"},
    "card-testing": {"title": "Chico's: card-testing bot attack on checkout", "state": "retail-security.json"},
    # Consumed by the product-content agent (docker/fabric_commerce), not the simulator.
    "content-drift": {"title": "Talbots: PDP copy prompt v3.3 rollout → invented fiber claims",
                      "state": "retail-content.json"},
    # Consumed by the storefront itself (vercel_drain.py).
    "vercel-region": {"title": "Chico's: Vercel checkout slow in cle1 (Edge Config read after a deploy)",
                      "state": vercel_drain.STATE_FILE},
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
