"""
Fabric commerce, the product-content agent's evaluators, and the store POS
(docker/fabric_commerce, docker/knitwell_pos). Hermetic: pure functions and
hand-built ddtrace spans, no MongoDB, no Agent.
"""

import importlib.util
import random
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
FABRIC = ROOT / "docker" / "fabric_commerce"
POS = ROOT / "docker" / "knitwell_pos"
sys.path.insert(0, str(FABRIC))

import catalog  # noqa: E402
import content_lib as cl  # noqa: E402


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_catalog_matches_the_storefront_spa():
    """Same SKUs, names and prices as products() in index.html, so the PIM
    describes the products shoppers actually see."""
    html = (ROOT / "docker" / "knitwell_storefront" / "static" / "index.html").read_text()
    assert "price: 49 + ((i * 17 + cat.length * 7) % 90)" in html
    p = catalog.products("loft", "Dresses")[0]
    assert (p["sku"], p["name"], p["price"]) == ("loft-dresses-0", "Linen-Blend Dress", 98)
    assert len(catalog.all_products()) == 8 * 4 * 8
    assert catalog.products("soma", "Bras")[2]["sku"] == "soma-bras-2"


def test_attribute_accuracy_catches_an_invented_fiber_claim():
    p = catalog.find("talbots-jackets-4")  # Cashmere-Blend: 10% cashmere
    good = f"A timeless classic. Crafted in {p['attributes']['fiber_content']}. Hand wash cold or dry clean."
    bad = "A timeless classic. Crafted in pure cashmere. Hand wash cold or dry clean."
    assert cl.attribute_accuracy(good, p)["value"] == "pass"
    result = cl.attribute_accuracy(bad, p)
    assert result["value"] == "fail" and "pure cashmere" in result["reasoning"]
    washable = good.replace("Hand wash cold or dry clean.", "Easy care: machine washable.")
    assert cl.attribute_accuracy(washable, p)["value"] == "fail"


def test_compliance_rules_are_per_brand():
    assert cl.compliance("Slimming lines flatter your shape.", "lane-bryant")["value"] == "fail"
    assert cl.compliance("Slimming lines flatter your shape.", "talbots")["value"] == "pass"
    assert cl.compliance("Heals sore muscles while you move.", "haven-well-within")["value"] == "fail"
    assert cl.compliance("Wrinkle-proof, so it always looks fresh.", "loft")["value"] == "fail"


def test_brand_voice_scores_generic_copy_low():
    p = catalog.find("chicos-dresses-3")
    on_voice = cl.generate(p, "claude-sonnet-4-5", "3.2.0", random.Random(7))
    if "voice_drift" in on_voice["faults"]:
        pytest.skip("seed drew a drifted draft")
    assert cl.brand_voice(on_voice["text"], "chicos")["value"] >= 0.5
    generic = "Introducing the Ponte Dress, a must-have for your wardrobe."
    assert cl.brand_voice(generic, "chicos")["value"] == 0.0


def test_prompt_v33_drift_lowers_attribute_accuracy():
    """The content-drift incident: prompt 3.3 drops PIM grounding, so the
    evaluator fails far more drafts from the same model."""
    products = [p for p in catalog.all_products() if p["brand"] == "talbots"]

    def fail_rate(version):
        rnd = random.Random(11)
        fails = sum(cl.attribute_accuracy(cl.generate(p, "gpt-4o", version, rnd)["text"], p)["value"] == "fail"
                    for p in products for _ in range(10))
        return fails / (len(products) * 10)

    assert fail_rate("3.2.0") < 0.12
    assert fail_rate("3.3.0") > 0.3


def test_revised_drafts_carry_no_banned_claim():
    p = catalog.find("lane-bryant-pants-1")
    for seed in range(200):
        out = cl.generate(p, "gpt-4o-mini", "3.2.0", random.Random(seed), revise_banned=True)
        assert cl.compliance(out["text"], "lane-bryant")["value"] == "pass"


def test_fabric_clean_serializes_nested_datetimes():
    """The PIM's product doc nests content.generated_at; a raw datetime there
    made every product with AI copy a 500 on the storefront's PDP fetch."""
    pytest.importorskip("pymongo")
    pytest.importorskip("httpx")
    fabric = _load(FABRIC / "fabric.py", "fabric_under_test")
    now = datetime(2026, 12, 8, tzinfo=timezone.utc)
    doc = {"_id": "x", "sku": "loft-tops-1", "created_at": now,
           "content": {"description": "Easy.", "generated_at": now}, "items": [{"at": now}]}
    out = fabric._clean(doc)
    assert "_id" not in out
    assert out["content"]["generated_at"] == now.isoformat() and out["items"][0]["at"] == now.isoformat()


def test_pos_stores_match_the_storefront_pickup_stores():
    sys.path.insert(0, str(POS))
    stores = _load(POS / "stores.py", "pos_stores_under_test")
    sf = (ROOT / "docker" / "knitwell_storefront" / "storefront.py").read_text()
    for brand, (store_id, _city) in stores.STORES.items():
        assert f'"{brand}": "{store_id}"' in sf
    assert set(stores.PILOT_BRANDS) <= set(stores.STORES)


def test_retail_workflows_act_through_native_actions_without_connections():
    """The act steps must run in a tenant with no Slack or HTTP connections:
    Case Management and Feature Flags actions need none, Slack and the event
    action do (verified live, AOP 2026-12-07)."""
    import yaml

    from dd_demo_toolkit.resources.workflows import WorkflowManager

    wfs = yaml.safe_load((ROOT / "verticals" / "retail" / "workflows.yaml").read_text())["workflows"]
    needs_connection = {"com.datadoghq.slack.send_simple_message", "com.datadoghq.dd.events.createEvent",
                        "com.datadoghq.http.request", "com.datadoghq.core.noop"}
    acts = {}
    for wf in wfs:
        spec = WorkflowManager()._build_workflow_payload(wf, "retail")["data"]["attributes"]["spec"]
        ids = [s["actionId"] for s in spec["steps"]]
        assert not needs_connection & set(ids), (wf["name"], ids)
        acts[wf["name"]] = ids
    assert "com.datadoghq.dd.featureflags.enableFeatureFlag" in acts["[Retail] Recommender Fallback on Stale Inventory Feed"]
    assert "com.datadoghq.dd.casem.createCase" in acts["[Retail] Block Card-Testing Attack at the Edge"]


def test_storefront_logs_card_numbers_that_pass_luhn():
    """Sensitive Data Scanner's card rules check Luhn: the demo's logged numbers
    must pass it, or nothing is redacted and the story falls flat."""
    import ast

    src = (ROOT / "docker" / "knitwell_storefront" / "storefront.py").read_text()
    fn = next(n for n in ast.parse(src).body if isinstance(n, ast.FunctionDef) and n.name == "_luhn_pan")
    ns = {"random": random}
    exec(compile(ast.Module([fn], []), "luhn", "exec"), ns)
    for seed in range(50):
        pan = ns["_luhn_pan"]("414720", "1234", random.Random(seed))
        digits = [int(d) for d in reversed(pan)]
        total = sum(d if i % 2 == 0 else (d * 2 - 9 if d * 2 > 9 else d * 2) for i, d in enumerate(digits))
        assert len(pan) == 16 and pan.startswith("414720") and total % 10 == 0


# --- order.id: one APM search, tap to pickup ------------------------------------
# Regression (2026-12-08): a web pickup order and its in-store pickup were two
# traces with no shared tag; only the order id inside a log line or a URL joined
# them. Every entry span that creates, checks out or picks up an order now
# carries `order.id`, so `@order.id:KW-...` in APM returns both traces.


class _Coll:
    def __init__(self, doc=None):
        self.doc, self.inserted = doc, []

    def insert_one(self, d):
        self.inserted.append(d)

    def find_one(self, _q):
        return self.doc

    def find_one_and_update(self, _q, _u, return_document=None):
        return self.doc

    def update_one(self, *_a, **_k):
        return None


def _capture(module, name):
    seen = {}
    setattr(module, name, lambda **tags: seen.update({k: v for k, v in tags.items() if v is not None}))
    return seen


@pytest.fixture()
def fabric(monkeypatch):
    pytest.importorskip("pymongo")
    pytest.importorskip("httpx")
    return _load(FABRIC / "fabric.py", "fabric_order_id_under_test")


def test_fabric_order_and_pickup_spans_carry_the_order_id(fabric, monkeypatch):
    from fastapi.testclient import TestClient

    orders = _Coll()
    monkeypatch.setattr(fabric, "db", lambda: type("DB", (), {"orders": orders})())
    tags = _capture(fabric, "tag")
    r = TestClient(fabric.app).post("/v3/orders", json={
        "brand": "chicos", "channel": "web", "total": 98, "fulfillment": {"type": "pickup", "store_id": "CHS-0031"}})
    order_id = r.json()["order_id"]
    assert r.status_code == 201 and tags["order.id"] == order_id and tags["order.fulfillment"] == "pickup"

    orders.doc = {"order_id": order_id, "brand": "chicos", "store_id": "CHS-0031", "status": "picked_up"}
    tags.clear()
    r = TestClient(fabric.app).post(f"/v3/orders/{order_id}/pickup", json={"lane": "lane-3"})
    assert r.status_code == 200 and tags["order.id"] == order_id and tags["brand"] == "chicos"


def test_fabric_cart_checkout_span_carries_the_new_order_id(fabric, monkeypatch):
    from fastapi.testclient import TestClient

    carts = _Coll({"cart_id": "cart_1", "brand": "chicos", "channel": "web", "items": [], "subtotal": 98})
    monkeypatch.setattr(fabric, "db", lambda: type("DB", (), {"carts": carts})())

    class _Resp:
        status_code, text = 201, ""

        def json(self):
            return {"order_id": "KW-ABCD1234"}

    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return None

        async def post(self, *a, **k):
            return _Resp()

    monkeypatch.setattr(fabric.httpx, "AsyncClient", _Client)
    tags = _capture(fabric, "tag")
    r = TestClient(fabric.app).post("/v2/carts/cart_1/checkout", json={"fulfillment": {"type": "pickup"}})
    assert r.status_code == 201 and tags["order.id"] == "KW-ABCD1234"


def test_pos_pickup_span_carries_the_order_id(monkeypatch):
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    sys.path.insert(0, str(POS))
    pos = _load(POS / "pos.py", "pos_order_id_under_test")

    class _Resp:
        status_code, text = 200, ""

    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return None

        async def post(self, *a, **k):
            return _Resp()

    monkeypatch.setattr(pos.httpx, "AsyncClient", _Client)
    tags = _capture(pos, "_tag")
    r = TestClient(pos.app).post("/api/pos/pickup", json={"brand": "chicos", "order_id": "KW-52DC188F", "lane": "lane-3"})
    assert r.status_code == 200
    assert tags["order.id"] == "KW-52DC188F" and tags["pos.store_id"] == "CHS-0031"

    # Another lane racing for the same order gets a 409 and must not claim it.
    _Resp.status_code = 409
    tags.clear()
    r = TestClient(pos.app).post("/api/pos/pickup", json={"brand": "chicos", "order_id": "KW-52DC188F", "lane": "lane-2"})
    assert r.status_code == 409 and "order.id" not in tags


def test_xstore_pickup_gives_each_order_its_own_tagged_span(monkeypatch):
    """Legacy Xstore lanes pick up to two orders in one transaction: each pickup
    is its own span with its order.id (one tag can't hold both)."""
    pytest.importorskip("ddtrace")
    from ddtrace.trace import tracer as global_tracer

    sys.path.insert(0, str(POS))
    try:
        xstore = _load(POS / "xstore_lanes.py", "xstore_order_id_under_test")
    finally:
        global_tracer.configure(trace_processors=[])  # the module installs its own filter

    spans = []

    class _Span:
        def __init__(self, name):
            self.name, self.tags = name, {}
            spans.append(self)

        def set_tag(self, k, v):
            self.tags[k] = v

        def set_metric(self, *a):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(xstore, "tracer", type("T", (), {"trace": lambda self, name, **k: _Span(name)})())
    monkeypatch.setattr(xstore.time, "sleep", lambda _s: None)

    class _Client:
        def get(self, *a, **k):
            return type("R", (), {"json": lambda self: {"orders": [{"order_id": "KW-A"}, {"order_id": "KW-B"}]}})()

        def post(self, *a, **k):
            return type("R", (), {"status_code": 200})()

    assert xstore.pickups(_Client(), "ann-taylor", "AT-0112", "lane-1") == 2
    tagged = sorted(s.tags.get("order.id") for s in spans if s.name == "pos-store-gateway.pickup")
    assert tagged == ["KW-A", "KW-B"]
