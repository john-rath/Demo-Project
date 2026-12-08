"""
KnitWell product descriptions: LLM Obs Experiments (retail vertical).

The deck's "evaluate before you ship" practice for AI-written product copy: a
versioned dataset of real PIM records from the four focus brands (Chico's,
Talbots, Ann Taylor, LOFT) run head-to-head across candidate models and prompt
versions, scored by the SAME evaluators the live product-content agent is
scored by in production (docker/fabric_commerce/content_lib.py): attribute
accuracy against the PIM record, compliance, brand voice and length, plus cost
per description.

Runs continuously beside the storefront (retail-storefront compose profile),
reusing the EY experiment runner's image, with catalog.py and content_lib.py
mounted in. No model-provider credentials: copy is composed per candidate's
quality profile, as in production.

Required env (resolved by `op run` via `make up`): DD_API_KEY, DD_APP_KEY, DD_SITE
Optional: EXPERIMENT_PROJECT, EXPERIMENT_DATASET, EXPERIMENT_INTERVAL_SEC
"""

from __future__ import annotations

import logging
import os
import random
import signal
import sys
import time
from typing import Any, Dict

import catalog
import content_lib as cl
from ddtrace.llmobs import LLMObs

_INTERVAL_SEC = int(os.environ.get("EXPERIMENT_INTERVAL_SEC", "3600"))
_running = True

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("product-description-experiment")

FOCUS_BRANDS = ("chicos", "talbots", "ann-taylor", "loft")
# Cost per 1k tokens (input, output), USD, list price: drives cost_per_description.
PRICE_PER_1K = {"claude-sonnet-4-5": (0.003, 0.015), "gpt-4o": (0.0025, 0.01), "gpt-4o-mini": (0.00015, 0.0006)}
CANDIDATES = {f"{m}__prompt-v{v}": (m, v) for m in cl.MODELS for v in ("3.2.0", "3.3.0")}


def _stop(signum, _frame):
    global _running
    log.info("signal %s received; stopping after current iteration", signum)
    _running = False


def _records() -> list:
    """Two products per category for each focus brand: 32 PIM records."""
    out = []
    for brand in FOCUS_BRANDS:
        for cat in catalog.cats_for(brand):
            for p in catalog.products(brand, cat)[::4]:
                out.append({"input_data": {"sku": p["sku"], "brand": brand, "name": p["name"], "category": cat,
                                           "attributes": p["attributes"]},
                            "expected_output": {"fiber_content": p["attributes"]["fiber_content"],
                                                "care": p["attributes"]["care"], "brand": brand}})
    return out


def _build_task(candidate: str):
    model, prompt_version = CANDIDATES[candidate]

    def task(input_data: Dict[str, Any], config: Dict[str, Any]) -> Dict[str, Any]:
        rnd = random.Random(hash((input_data["sku"], candidate, int(time.time() // 86400))) & 0xFFFFFFFF)
        out = cl.generate(dict(input_data), model, prompt_version, rnd)
        cin, cout = PRICE_PER_1K[model]
        return {"description": out["text"], "model": model, "prompt_version": prompt_version,
                "cost_usd": round(out["input_tokens"] / 1000 * cin + out["output_tokens"] / 1000 * cout, 6)}

    task.__name__ = "describe__" + candidate.replace(".", "_").replace("-", "_")
    return task


def _product(input_data) -> dict:
    return {"brand": input_data["brand"], "attributes": input_data["attributes"]}


def attribute_accuracy(input_data, output_data, expected_output) -> str:
    return cl.attribute_accuracy(output_data["description"], _product(input_data))["value"]


def compliance(input_data, output_data, expected_output) -> str:
    return cl.compliance(output_data["description"], input_data["brand"])["value"]


def brand_voice(input_data, output_data, expected_output) -> float:
    return float(cl.brand_voice(output_data["description"], input_data["brand"])["value"])


def length_ok(input_data, output_data, expected_output) -> str:
    return cl.length_ok(output_data["description"])["value"]


def cost_per_description(input_data, output_data, expected_output) -> float:
    return float(output_data.get("cost_usd", 0.0))


def _get_or_create_dataset(name: str):
    try:
        return LLMObs.pull_dataset(dataset_name=name)
    except Exception:
        return LLMObs.create_dataset(
            dataset_name=name,
            description=("KnitWell PDP copy eval set: 32 Fabric PIM records from Chico's, Talbots, Ann Taylor and "
                         "LOFT, with the fiber content and care each description must state correctly."),
            records=_records(),
        )


def run_candidate(candidate: str, dataset_name: str) -> None:
    model, prompt_version = CANDIDATES[candidate]
    experiment = LLMObs.experiment(
        name=f"knitwell_pdp_copy__{candidate}",
        task=_build_task(candidate),
        dataset=_get_or_create_dataset(dataset_name),
        evaluators=[attribute_accuracy, compliance, brand_voice, length_ok, cost_per_description],
        description=(f"KnitWell product descriptions: model={model}, prompt v{prompt_version}. Attribute accuracy "
                     "vs the PIM record, compliance, brand voice, length, cost per description."),
        config={"model_name": model, "prompt_version": prompt_version, "vertical": "retail"},
    )
    experiment.run()
    log.info("experiment %s finished: %s", candidate, getattr(experiment, "url", ""))


def main() -> None:
    api_key, app_key = os.environ.get("DD_API_KEY"), os.environ.get("DD_APP_KEY")
    if not api_key or not app_key:
        log.error("DD_API_KEY and DD_APP_KEY must be set (use `op run`).")
        sys.exit(2)
    LLMObs.enable(site=os.environ.get("DD_SITE", "datadoghq.com"), api_key=api_key, app_key=app_key,
                  project_name=os.environ.get("EXPERIMENT_PROJECT", "KnitWell Product Content"))
    dataset_name = os.environ.get("EXPERIMENT_DATASET", "knitwell_pdp_copy_eval_v1")
    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)
    cycle = 0
    while _running:
        cycle += 1
        log.info("===== experiment cycle #%d =====", cycle)
        for candidate in CANDIDATES:
            try:
                run_candidate(candidate, dataset_name)
            except Exception as exc:
                log.exception("cycle %d: %s failed: %s", cycle, candidate, exc)
        if _INTERVAL_SEC <= 0:
            break
        for _ in range(_INTERVAL_SEC):
            if not _running:
                break
            time.sleep(1)
    try:
        LLMObs.disable()
    except Exception:
        pass


if __name__ == "__main__":
    main()
