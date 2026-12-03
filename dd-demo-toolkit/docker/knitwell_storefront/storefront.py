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

APM: the backend traces /api/checkout and /api/recs with OpenTelemetry through
the shared otel-collector (service `knitwell-storefront-api`). RUM sends W3C
`traceparent` on those calls (allowedTracingUrls in index.html), so a shopper's
failed checkout in Session Replay opens the backend trace that failed, down to
the payment-orchestrator authorization span and its exception. No
OTEL_EXPORTER_OTLP_ENDPOINT (local runs) or pytest → tracing stays off.
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import sys
import time
import uuid
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor
from opentelemetry.trace import SpanKind, Status, StatusCode
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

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

# Backend endpoints RUM propagates trace context to (keep in sync with index.html).
TRACED_PATHS = ("/api/checkout", "/api/recs")
API_SERVICE = os.getenv("STOREFRONT_API_SERVICE", "knitwell-storefront-api")
_propagator = TraceContextTextMapPropagator()
_tracer: trace.Tracer = trace.NoOpTracer()


class ExpressPayAuthorizationError(Exception):
    """payment-orchestrator timed out authorizing an express-pay order."""


def setup_tracing(exporter=None) -> bool:
    """Trace the API through the otel-collector. `exporter` (tests) swaps in
    an in-memory exporter; otherwise tracing needs OTEL_EXPORTER_OTLP_ENDPOINT
    and is off under pytest, so local runs never ship spans to the demo org."""
    global _tracer
    if exporter is not None:
        processor = SimpleSpanProcessor(exporter)
    else:
        endpoint = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "")
        disabled = os.getenv("OTEL_SDK_DISABLED", "").strip().lower() in ("1", "true", "yes")
        if not endpoint or disabled or "pytest" in sys.modules:
            return False
        from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter

        processor = BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint, insecure=True))
    provider = TracerProvider(resource=Resource.create({
        "service.name": API_SERVICE,
        "service.version": os.getenv("DD_VERSION", "2026.12.0"),
        "deployment.environment.name": os.getenv("DD_ENV", "demo"),
        # The simulated web host (already tagged team:dd-demo-retail, with CPU
        # and memory), so the trace's host pivot lands on a populated host.
        "host.name": os.getenv("STOREFRONT_API_HOST", "storefront-web-01"),
        "service.language": "python",
        "service.framework": "fastapi",
        "team": "dd-demo-retail",
    }))
    provider.add_span_processor(processor)
    _tracer = provider.get_tracer("knitwell-storefront")
    return True


setup_tracing()

app = FastAPI(title="KnitWell Storefront")


@app.middleware("http")
async def trace_api(request: Request, call_next):
    """One SERVER span per API call, continuing the RUM browser's trace."""
    path = request.url.path
    if path not in TRACED_PATHS:
        return await call_next(request)
    with _tracer.start_as_current_span(
        f"{request.method} {path}",
        context=_propagator.extract(dict(request.headers)),
        kind=SpanKind.SERVER,
        attributes={"http.request.method": request.method, "url.path": path, "http.route": path},
    ) as span:
        response = await call_next(request)
        span.set_attribute("http.response.status_code", response.status_code)
        if response.status_code >= 500:
            span.set_status(Status(StatusCode.ERROR))
        return response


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
    with _tracer.start_as_current_span(
        "product-recommender.generate",
        kind=SpanKind.CLIENT,
        attributes={
            "peer.service": "product-recommendation-service",
            "brand": brand,
            "product.sku": sku,
        },
    ) as span:
        time.sleep(random.uniform(0.15, 0.4))
        items = [{"slot": i, "in_stock": random.random() >= oos_share} for i in range(4)]
        span.set_attribute("recs.out_of_stock", sum(1 for i in items if not i["in_stock"]))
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
    with _tracer.start_as_current_span(
        "payment-orchestrator.authorize",
        kind=SpanKind.CLIENT,
        attributes={
            "peer.service": "payment-orchestrator",
            "brand": brand,
            "checkout.method": method,
        },
    ) as span:
        await asyncio.sleep(latency)
        failed = random.random() < fail_rate
        if failed and method == "express":
            try:
                raise ExpressPayAuthorizationError("payment-orchestrator: authorization timed out")
            except ExpressPayAuthorizationError as exc:
                span.record_exception(exc)
                span.set_status(Status(StatusCode.ERROR, str(exc)))
        elif failed:
            span.set_attribute("payment.outcome", "declined")
    if failed:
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
