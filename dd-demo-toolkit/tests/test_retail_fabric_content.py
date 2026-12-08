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
