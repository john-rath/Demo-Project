"""The real Feature Flag behind the Talbots stale-feed fallback.

`recs-curated-fallback` (boolean, default off) with one targeting rule:
`brand ONE_OF [talbots]` -> on. The flag stays DISABLED in env `demo` until the
"[Retail] Recommender Fallback on Stale Inventory Feed" workflow enables it
(native Datadog Feature Flags action, run by the stale-inventory monitor). Then
Talbots shoppers' browsers evaluate it true, and the "Complete the look" widget
asks /api/recs for curated in-stock best-sellers instead of the AI picks.

This sidecar provisions the flag idempotently and, once the Talbots incident is
back to `normal` (/cascade-state/retail-recs.json), disables it again: the
"feed recovered, AI recs back on" step. `python recs_fallback.py --ids` prints
the flag and environment IDs for workflows.yaml.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import time
from pathlib import Path

import flag_controller as fc

FLAG_KEY = "recs-curated-fallback"
BRAND = os.getenv("RECS_FALLBACK_BRAND", "talbots")
STATE = Path(os.getenv("CASCADE_STATE_DIR", "/cascade-state")) / "retail-recs.json"
POLL_SEC = 15

log = logging.getLogger("recs-fallback")


def ensure_flag() -> str:
    flags = fc._call("GET", "/feature-flags?page[limit]=100").get("data", [])
    flag = fc._find(flags, key=FLAG_KEY)
    if flag:
        return flag["id"]
    flag = fc._call("POST", "/feature-flags", {"data": {"type": "feature-flags", "attributes": {
        "key": FLAG_KEY, "name": "Recommendations: curated fallback",
        "description": "Serve curated in-stock best-sellers instead of AI recommendations while a brand's "
                       "inventory feed is stale. Turned on by the stale-feed workflow, off when the feed recovers.",
        "value_type": "BOOLEAN", "distribution_channel": "ALL", "default_variant_key": "off",
        "require_approval": False, "staleness_status": "ACTIVE",
        "tags": ["team:ai-platform", "service:product-recommendation-service"],
        "variants": [{"key": "on", "name": "Curated best-sellers", "value": "true"},
                     {"key": "off", "name": "AI recommendations", "value": "false"}]}}})["data"]
    log.info("created flag %r (%s)", FLAG_KEY, flag["id"])
    return flag["id"]


def ensure_rule(flag_id: str, env_id: str) -> None:
    variants = fc.variant_ids(flag_id)
    key = f"{BRAND}-curated-fallback"
    alloc_id = fc._allocation_id(flag_id, env_id, key)
    fc._call("PUT", f"/feature-flags/{flag_id}/environments/{env_id}/allocations", {"data": [{
        "type": "allocations", "attributes": {
            **({"id": alloc_id} if alloc_id else {}),
            "key": key, "name": f"{BRAND} curated fallback", "type": "FEATURE_GATE",
            "targeting_rules": [{"conditions": [{"attribute": "brand", "operator": "ONE_OF", "value": [BRAND]}]}],
            "variant_weights": [{"variant_id": variants["on"], "value": 100.0},
                                {"variant_id": variants["off"], "value": 0.0}]}}]})


def enabled(flag_id: str, env_id: str) -> bool:
    flag = fc._call("GET", f"/feature-flags/{flag_id}")["data"]["attributes"]
    for env in flag.get("feature_flag_environments") or []:
        if env.get("environment_id") == env_id:
            return str(env.get("status", "")).upper() == "ENABLED"
    return False


def phase() -> str:
    try:
        return json.loads(STATE.read_text()).get("phase", "normal")
    except (OSError, ValueError):
        return "normal"


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s recs-fallback %(message)s")
    while True:
        try:
            env_id, flag_id = fc.ensure_environment(), ensure_flag()
            ensure_rule(flag_id, env_id)
            break
        except RuntimeError as e:
            log.error("provisioning failed, retrying in 30s: %s", e)
            time.sleep(30)
    if "--ids" in sys.argv:
        print(json.dumps({"feature_flag_id": flag_id, "environment_id": env_id}))
        return
    log.info("%s ready (rule brand=%s); waiting for the stale-feed workflow", FLAG_KEY, BRAND)
    while True:
        try:
            if phase() == "normal" and enabled(flag_id, env_id):
                fc._call("POST", f"/feature-flags/{flag_id}/environments/{env_id}/disable", {})
                log.info("%s feed recovered -> %s DISABLED (AI recommendations back on)", BRAND, FLAG_KEY)
        except RuntimeError as e:
            log.error("loop error: %s", e)
        time.sleep(POLL_SEC)


if __name__ == "__main__":
    main()
