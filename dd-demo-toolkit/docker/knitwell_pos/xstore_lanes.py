"""Legacy Xstore POS lanes: the "before" side of KnitWell's POS re-platform.

Every brand NOT in the cloud POS pilot (POS_PILOT_BRANDS) still rings up on a
thick-client Xstore register: no RUM, a hop to the in-store Xstore Office server
for every price lookup, the payment terminal, then the POS store gateway that
forwards the sale to Fabric order management. Each transaction is a real APM
trace (service `xstore-pos`) ending in a real Fabric OMS call, so its orders sit
beside the cloud POS's and the web's in MongoDB. Each brand's lanes are their
own service, `<brand>-xstore-pos` (e.g. `talbots-xstore-pos`). Lanes also hand over the
brand's pick-up-in-store web orders.

Slower and flakier than the cloud POS, as old registers are: more terminal
timeouts, and now and then the store server is unreachable and the lane falls
back to offline mode (the sale is queued, not lost).
"""

from __future__ import annotations

import os
import random
import sys
import threading
import time
import uuid
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).parent))
from stores import BRAND_NAMES, PILOT_BRANDS, STORES  # noqa: E402

OMS_URL = os.getenv("FABRIC_OMS_URL", "http://retail-fabric-oms:8080")
PIM_URL = os.getenv("FABRIC_PIM_URL", "http://retail-fabric-pim:8080")
SERVICE = "xstore-pos"
LANES = int(os.getenv("XSTORE_LANES_PER_STORE", "3"))
TXN_GAP_SEC = (float(os.getenv("XSTORE_TXN_GAP_MIN", "18")), float(os.getenv("XSTORE_TXN_GAP_MAX", "45")))
TERMINAL = "Verifone MX915"
DECLINE_RATE, TIMEOUT_RATE, OFFLINE_RATE = 0.04, 0.02, 0.03

from ddtrace.trace import TraceFilter, tracer  # noqa: E402


class _Brand(TraceFilter):
    """Copy the lane's `brand` onto every span (the Fabric OMS HTTP calls too)."""

    def process_trace(self, trace):
        brand = next((s.get_tag("brand") for s in trace if s.get_tag("brand")), None)
        if brand:
            for s in trace:
                if not s.get_tag("brand"):
                    s.set_tag("brand", brand)
                if s.service == SERVICE:
                    s.service = f"{brand}-xstore-pos"
                    if s.get_tag("_dd.base_service"):
                        s.set_tag("_dd.base_service", s.service)
        return trace


tracer.configure(trace_processors=[_Brand()])


class TerminalTimeoutError(Exception):
    """The lane's payment terminal didn't answer in time."""


class StoreServerUnreachable(Exception):
    """Xstore Office didn't answer: the lane drops to offline mode."""


def _child(name: str, peer: str, brand: str, **tags):
    span = tracer.trace(name, service=SERVICE, resource=name)
    span.set_tag("span.kind", "client")
    span.set_tag("peer.service", peer)
    span.set_tag("brand", brand)
    for k, v in tags.items():
        span.set_tag(k, v)
    return span


def _catalog(client: httpx.Client, brand: str) -> list:
    try:
        resp = client.get(f"{PIM_URL}/v1/products", params={"brand": brand, "limit": 40, "stale_first": "false"})
        return [{"sku": p["sku"], "price": p["price"]} for p in resp.json().get("products", [])]
    except Exception:
        return []


def sale(client: httpx.Client, brand: str, store_id: str, lane: str, items: list) -> str:
    with tracer.trace("xstore.transaction", service=SERVICE, resource="POS Sale", span_type="web") as root:
        root.set_tag("span.kind", "server")
        for k, v in {"brand": brand, "pos.store_id": store_id, "pos.lane": lane, "pos.platform": "xstore-legacy",
                     "pos.items": len(items)}.items():
            root.set_tag(k, v)
        offline = random.random() < OFFLINE_RATE
        for it in items:
            with _child("xstore-office.price_lookup", "xstore-office", brand, **{"product.sku": it["sku"]}) as s:
                if offline:
                    try:
                        raise StoreServerUnreachable(f"Xstore Office at {store_id} did not answer (offline mode)")
                    except StoreServerUnreachable:
                        s.set_exc_info(*sys.exc_info())
                    break
                time.sleep(random.uniform(0.12, 0.45))
        total = round(sum(i["price"] for i in items), 2)
        method = random.choices(["card", "wallet", "gift_card"], weights=[70, 22, 8])[0]
        with _child("payment-terminal.authorize", "verifone-terminal", brand,
                    **{"terminal.model": TERMINAL, "pos.tender": method}) as s:
            time.sleep(random.uniform(0.9, 2.6))
            r = random.random()
            if r < TIMEOUT_RATE:
                try:
                    raise TerminalTimeoutError(f"{TERMINAL} on {lane} timed out after 30s")
                except TerminalTimeoutError:
                    s.set_exc_info(*sys.exc_info())
                    root.set_exc_info(*sys.exc_info())
                return "terminal_timeout"
            if r < TIMEOUT_RATE + DECLINE_RATE and method != "gift_card":
                s.set_tag("payment.outcome", "declined")
                root.set_tag("payment.outcome", "declined")
                return "declined"
            s.set_tag("payment.outcome", "approved")
        if offline:
            root.set_tag("pos.offline", "true")
            return "queued_offline"
        with _child("pos-store-gateway.post_transaction", "pos-store-gateway", brand):
            time.sleep(random.uniform(0.15, 0.6))
            order_id = f"KW-X{uuid.uuid4().hex[:7].upper()}"
            root.set_tag("order.id", order_id)
            resp = client.post(f"{OMS_URL}/v3/orders", json={
                "brand": brand, "channel": "store", "items": items, "total": total,
                "payment": {"method": method, "status": "captured", "terminal": TERMINAL},
                "fulfillment": {"type": "in_store", "store_id": store_id},
                "order_id": order_id})
            resp.raise_for_status()
        return "sold"


def pickups(client: httpx.Client, brand: str, store_id: str, lane: str) -> int:
    with tracer.trace("xstore.transaction", service=SERVICE, resource="BOPIS Pickup", span_type="web") as root:
        root.set_tag("span.kind", "server")
        for k, v in {"brand": brand, "pos.store_id": store_id, "pos.lane": lane, "pos.platform": "xstore-legacy",
                     "order.fulfillment": "pickup"}.items():
            root.set_tag(k, v)
        with _child("pos-store-gateway.list_pickups", "pos-store-gateway", brand):
            time.sleep(random.uniform(0.2, 0.7))
            orders = client.get(f"{OMS_URL}/v3/orders", params={"store_id": store_id, "status": "ready_for_pickup",
                                                                 "limit": 3}).json().get("orders", [])
        done = 0
        for o in orders[:2]:
            # One span per order, tagged order.id, so `@order.id:KW-...` finds the
            # store pickup next to the web checkout (one transaction can pick up two).
            with _child("pos-store-gateway.pickup", "pos-store-gateway", brand,
                        **{"order.id": o["order_id"], "order.fulfillment": "pickup"}):
                r = client.post(f"{OMS_URL}/v3/orders/{o['order_id']}/pickup", json={"associate": f"xstore-{lane}",
                                                                                     "lane": lane})
            done += r.status_code == 200
        root.set_metric("pos.pickups", done)
        return done


def lane_loop(brand: str, lane_no: int) -> None:
    store_id = STORES[brand][0]
    lane = f"lane-{lane_no}"
    client = httpx.Client(timeout=6)
    time.sleep(random.uniform(0, 30))
    cat = []
    n = 0
    while True:
        try:
            if not cat:
                cat = _catalog(client, brand)
            n += 1
            if lane_no == 1 and n % 4 == 0:
                outcome = f"pickups={pickups(client, brand, store_id, lane)}"
            elif cat:
                outcome = sale(client, brand, store_id, lane, random.sample(cat, k=random.randint(1, 4)))
            else:
                outcome = "no catalog yet"
            if n % 20 == 0:
                print(f"[xstore] {BRAND_NAMES[brand]} {store_id} {lane}: txn #{n} {outcome}", flush=True)
        except Exception as exc:
            print(f"[xstore] {store_id} {lane}: {exc}", flush=True)
        time.sleep(random.uniform(*TXN_GAP_SEC))


def main() -> None:
    legacy = [b for b in STORES if b not in PILOT_BRANDS]
    print(f"[xstore] legacy lanes: {', '.join(BRAND_NAMES[b] for b in legacy)} x {LANES} lanes", flush=True)
    threads = [threading.Thread(target=lane_loop, args=(b, i), daemon=True) for b in legacy for i in range(1, LANES + 1)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()


if __name__ == "__main__":
    main()
