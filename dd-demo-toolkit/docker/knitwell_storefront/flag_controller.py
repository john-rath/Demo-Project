"""Flag controller — makes `express-pay-v2` a real Datadog Feature Flag.

On start it provisions, idempotently, through the Datadog Feature Flags API:
  * a flag environment `demo` (matches the storefront's DD_ENV / RUM env),
  * the boolean flag `express-pay-v2` (variants on / off, default off),
  * the flag enabled in that environment,
  * one targeting rule: `brand ONE_OF [<incident brand>]` → on X% / off (100-X)%.

Canary mode (default): when an express-pay incident is triggered it starts a
real Datadog Feature Flags CANARY on the LOFT rule (10% → 25% → 50%, a step a
minute) guarded by the native "[RUM] Error count" metric with ABORT. Datadog
compares treatment vs control on the storefront's real RUM errors and aborts the
rollout itself; the controller publishes Datadog's live exposure / abort state
to /cascade-state/retail-flag-live.json, which the simulator plugin follows, and
posts Datadog events for start / abort. Scripted mode (FLAG_MODE=scripted)
mirrors the plugin's rollout percentage onto the rule instead, on whichever
brand the incident is on (the express-pay rotation moves it between brands;
canary mode is LOFT only). Keys come from `op run` at `make up`; this never runs
in the browser.
"""

from __future__ import annotations

import calendar
import json
import logging
import os
import time
import urllib.error
import urllib.request
from pathlib import Path

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s flag-controller %(message)s")
log = logging.getLogger("flag-controller")

SITE = os.getenv("DD_SITE", "datadoghq.com")
API = f"https://api.{SITE}/api/v2"
HEADERS = {
    "DD-API-KEY": os.getenv("DD_API_KEY", ""),
    "DD-APPLICATION-KEY": os.getenv("DD_APP_KEY", ""),
    "Content-Type": "application/json",
}
FLAG_KEY = os.getenv("FLAG_KEY", "express-pay-v2")
FLAG_ENV = os.getenv("FLAG_ENV", "demo")
TARGET_BRAND = os.getenv("FLAG_TARGET_BRAND", "loft")
STATE_FILE = Path(os.getenv("CASCADE_STATE_DIR", "/cascade-state")) / "retail-checkout.json"
POLL_SEC = float(os.getenv("FLAG_POLL_SEC", "5"))


def _allocation_key(brand: str) -> str:
    return f"{brand}-express-pay-canary"


ALLOCATION_KEY = _allocation_key(TARGET_BRAND)  # canary mode


def _call(method: str, path: str, body: dict | None = None) -> dict:
    req = urllib.request.Request(API + path, method=method, headers=HEADERS,
                                 data=json.dumps(body).encode() if body is not None else None)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = r.read()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"{method} {path} → {e.code}: {e.read().decode()[:400]}") from None


def _find(items: list, **match) -> dict | None:
    for it in items or []:
        attrs = it.get("attributes", {})
        if all(attrs.get(k) == v for k, v in match.items()):
            return it
    return None


def ensure_environment() -> str:
    envs = _call("GET", "/feature-flags/environments").get("data", [])
    env = _find(envs, name=FLAG_ENV)
    if env:
        return env["id"]
    env = _call("POST", "/feature-flags/environments", {"data": {"type": "environments", "attributes": {
        "name": FLAG_ENV, "queries": [FLAG_ENV], "is_production": False,
        "observe_full_evaluation_data": True, "require_feature_flag_approval": False}}})["data"]
    log.info("created flag environment %r (%s)", FLAG_ENV, env["id"])
    return env["id"]


def ensure_flag() -> str:
    flags = _call("GET", "/feature-flags?page[limit]=100").get("data", [])
    flag = _find(flags, key=FLAG_KEY)
    if flag:
        return flag["id"]
    flag = _call("POST", "/feature-flags", {"data": {"type": "feature-flags", "attributes": {
        "key": FLAG_KEY, "name": "Express Pay v2 (one-tap checkout)",
        "description": "New one-tap express-pay checkout. Rolled out per brand as a canary; LOFT first.",
        "value_type": "BOOLEAN", "distribution_channel": "ALL", "default_variant_key": "off",
        "require_approval": False, "staleness_status": "ACTIVE",
        "tags": ["team:backend-engineering", "service:checkout-service"],
        "variants": [{"key": "on", "name": "Express Pay v2", "value": "true"},
                     {"key": "off", "name": "Standard checkout", "value": "false"}]}}})["data"]
    log.info("created flag %r (%s)", FLAG_KEY, flag["id"])
    return flag["id"]


def variant_ids(flag_id: str) -> dict:
    """{variant_key: variant_id}. Allocations must reference variants by UUID
    (`variant_key` is rejected with "not a valid UUID" despite the docs)."""
    flag = _call("GET", f"/feature-flags/{flag_id}")["data"]
    return {v["key"]: v["id"] for v in flag["attributes"].get("variants", []) if v.get("id")}


def _allocation_id(flag_id: str, env_id: str, key: str = ALLOCATION_KEY) -> str | None:
    """ID of our targeting rule if it already exists. The PUT replaces the
    allocation set, but re-sending an existing key without its `id` is a 409."""
    flag = _call("GET", f"/feature-flags/{flag_id}")["data"]["attributes"]
    for env in flag.get("feature_flag_environments", []):
        if env.get("environment_id") == env_id:
            for alloc in env.get("allocations") or []:
                if alloc.get("key") == key:
                    return alloc.get("id")
    return None


def set_rollout(flag_id: str, env_id: str, pct: float, variants: dict, brand: str = TARGET_BRAND) -> None:
    """One rule, on `brand` only. A new brand's key replaces the previous brand's
    rule (the PUT sets the whole allocation list), so only one brand is ever exposed."""
    pct = max(0.0, min(100.0, float(pct)))
    key = _allocation_key(brand)
    alloc_id = _allocation_id(flag_id, env_id, key)
    _call("PUT", f"/feature-flags/{flag_id}/environments/{env_id}/allocations", {"data": [{
        "type": "allocations", "attributes": {
            **({"id": alloc_id} if alloc_id else {}),
            "key": key, "name": f"{brand.upper()} express-pay canary",
            "type": "FEATURE_GATE",
            "targeting_rules": [{"conditions": [
                {"attribute": "brand", "operator": "ONE_OF", "value": [brand]}]}],
            "variant_weights": [{"variant_id": variants["on"], "value": pct},
                                {"variant_id": variants["off"], "value": 100.0 - pct}]}}]})
    log.info("%s rollout on brand=%s → %.0f%%", FLAG_KEY, brand, pct)


# ---------------------------------------------------------------------------
# Two modes:
#   scripted (default, the demo mode): the controller mirrors the simulator's
#     rollout (0 → 50% in 2 min, rollback on schedule) onto the real flag's
#     targeting rule — fast and deterministic, every change in the flag's
#     history.
#   canary (FLAG_MODE=canary): Datadog Feature Flags drives the rollout and its
#     native "[RUM] Error count" guardrail aborts it. Real, but paced by
#     Datadog's analysis (~12 min window) — pre-run it before a meeting rather
#     than waiting on it live.
# ---------------------------------------------------------------------------

FLAG_MODE = os.getenv("FLAG_MODE", "scripted")
LIVE_FILE = STATE_FILE.parent / "retail-flag-live.json"
GUARDRAIL_METRIC_NAME = os.getenv("GUARDRAIL_METRIC_NAME", "[RUM] Error count")
# (exposure, is_pause_record). With UNIFORM_INTERVALS every step lasts
# CANARY_STEP_MS (per-step interval_ms is ignored). Datadog only evaluates
# guardrails while a schedule is still progressing — once it reaches its LAST
# step it is "fully rolled out", the canary window closes and stop is refused —
# so the 50% demo peak is followed by a PAUSE record: the rollout holds at 50%,
# the canary keeps evaluating, and it can still be stopped. 100% only ever
# happens if someone resumes it.
# (exposure, is_pause_record, grouped_step_index): the pause record belongs to
# the 50% step's group — Datadog requires non-pause ratios to strictly increase.
CANARY_STEPS = ((0.10, False, 0), (0.25, False, 1), (0.50, False, 2), (0.50, True, 2), (1.0, False, 3))
# Datadog's canary evaluation window is the schedule's timed length (steps ×
# interval, pause record included) — after it the experiment is
# READY_FOR_DECISION and the guardrail no longer acts. 3-minute steps give a
# 12-minute window: enough analysis runs for a significant result.
CANARY_STEP_MS = int(os.getenv("CANARY_STEP_MS", "180000"))
RESULTS_REFRESH_SEC = int(os.getenv("CANARY_RESULTS_REFRESH_SEC", "120"))


def guardrail_metric_id() -> str:
    """The native RUM error-count metric Datadog provisions with a flag."""
    metrics = _call("GET", "/experiments/metrics?page[limit]=100").get("data", [])
    metric = _find(metrics, name=GUARDRAIL_METRIC_NAME)
    if not metric:
        raise RuntimeError(f"guardrail metric {GUARDRAIL_METRIC_NAME!r} not found")
    return metric["id"]


def configure_canary(flag_id: str, env_id: str, variants: dict, metric_id: str) -> tuple:
    """Create a FRESH LOFT CANARY — 10% (2 min) → 25% (2 min) → 50% (held) —
    ABORT on the error-count guardrail, not yet started. Returns
    (exposure_schedule_id, experiment_id).

    The allocation set is cleared first: re-PUTting an existing allocation keeps
    its schedule (and its progress), and a schedule past its last step can't be
    stopped, so removing and recreating the rule is the only reliable reset to 0%."""
    _call("PUT", f"/feature-flags/{flag_id}/environments/{env_id}/allocations", {"data": []})
    resp = _call("PUT", f"/feature-flags/{flag_id}/environments/{env_id}/allocations", {"data": [{
        "type": "allocations", "attributes": {
            "key": ALLOCATION_KEY, "name": f"{TARGET_BRAND.upper()} express-pay canary", "type": "CANARY",
            "targeting_rules": [{"conditions": [
                {"attribute": "brand", "operator": "ONE_OF", "value": [TARGET_BRAND]}]}],
            "variant_weights": [{"variant_id": variants["on"], "value": 100}],
            "exposure_schedule": {
                "control_variant_id": variants["off"],
                "rollout_options": {"strategy": "UNIFORM_INTERVALS", "autostart": False,
                                    "selection_interval_ms": CANARY_STEP_MS},
                "rollout_steps": [{"exposure_ratio": r, "interval_ms": None, "is_pause_record": pause,
                                   "grouped_step_index": g} for r, pause, g in CANARY_STEPS]},
            "guardrail_metrics": [{"metric_id": metric_id, "trigger_action": "ABORT"}]}}]})
    attrs = resp["data"][0]["attributes"]
    return attrs["exposure_schedule"]["id"], attrs.get("experiment_id")


def refresh_results(experiment_id: str | None) -> str:
    """Ask Datadog to run the canary's analysis now (the guardrail can only act
    on computed results). Returns 'requested', 'busy' (one already queued) or
    'error'."""
    if not experiment_id:
        return "error"
    try:
        _call("POST", f"/experiments/{experiment_id}/results/refresh", {})
        return "requested"
    except RuntimeError as e:
        return "busy" if "→ 409" in str(e) else "error"


def results_ready(experiment_id: str | None) -> bool:
    if not experiment_id:
        return False
    try:
        _call("GET", f"/experiments/{experiment_id}/results")
        return True
    except RuntimeError:
        return False


def canary_state(flag_id: str, env_id: str) -> dict:
    """Datadog's view of the canary: idle / running / aborted and live exposure.
    The API has no status field — exposure follows absolute_start_time through
    the steps; a guardrail abort shows up in guardrail_triggers."""
    flag = _call("GET", f"/feature-flags/{flag_id}")["data"]["attributes"]
    for env in flag.get("feature_flag_environments") or []:
        if env.get("environment_id") != env_id:
            continue
        for alloc in env.get("allocations") or []:
            if alloc.get("key") != ALLOCATION_KEY:
                continue
            sched = alloc.get("exposure_schedule") or {}
            triggers = sched.get("guardrail_triggers") or []
            start = sched.get("absolute_start_time")
            if triggers:
                return {"status": "aborted", "exposure_pct": 0.0, "guardrail_triggers": triggers}
            if not start:
                return {"status": "idle", "exposure_pct": 0.0}
            started = calendar.timegm(time.strptime(start[:19], "%Y-%m-%dT%H:%M:%S"))  # UTC
            interval = (sched.get("rollout_options") or {}).get("selection_interval_ms") or CANARY_STEP_MS
            elapsed_ms, ratio = (time.time() - started) * 1000, 0.0
            steps = sorted(sched.get("rollout_steps") or [], key=lambda x: x["order_position"])
            for i, step in enumerate(steps):
                if step.get("is_pause_record"):
                    return {"status": "running", "exposure_pct": round(ratio * 100, 1), "paused": True}
                ratio = step["exposure_ratio"]
                if elapsed_ms < (i + 1) * interval:
                    break
            return {"status": "running", "exposure_pct": round(ratio * 100, 1)}
    return {"status": "idle", "exposure_pct": 0.0}


def _phase() -> str:
    try:
        return json.loads(STATE_FILE.read_text()).get("phase", "normal")
    except (OSError, ValueError):
        return "normal"


def _publish(state: dict) -> None:
    tmp = LIVE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps({"source": "datadog", "flag": FLAG_KEY, "brand": TARGET_BRAND,
                               "updated_at": time.time(), **state}))
    tmp.replace(LIVE_FILE)


def _event(title: str, text: str, alert_type: str) -> None:
    try:
        req = urllib.request.Request(
            f"https://api.{SITE}/api/v1/events", method="POST",
            headers={"DD-API-KEY": HEADERS["DD-API-KEY"], "Content-Type": "application/json"},
            data=json.dumps({"title": title, "text": text, "alert_type": alert_type,
                             "source_type_name": "feature_flags",
                             "tags": ["vertical:retail", "dd-demo-toolkit:true", f"brand:{TARGET_BRAND}",
                                      f"feature_flag:{FLAG_KEY}", "incident_domain:checkout-release"]}).encode())
        urllib.request.urlopen(req, timeout=30).read()
    except (urllib.error.URLError, OSError) as e:
        log.warning("event post failed: %s", e)


def run_canary(flag_id: str, env_id: str, variants: dict) -> None:
    while True:  # never crash-loop on an API rejection: log, back off, retry
        try:
            metric_id = guardrail_metric_id()
            schedule_id, experiment_id = configure_canary(flag_id, env_id, variants, metric_id)
            break
        except RuntimeError as e:
            log.error("canary setup failed, retrying in 30s: %s", e)
            time.sleep(30)
    log.info("canary ready on brand=%s (guardrail %r → ABORT, schedule %s)",
             TARGET_BRAND, GUARDRAIL_METRIC_NAME, schedule_id)
    last_phase, running, announced_abort, last_refresh = _phase(), False, False, 0.0
    while True:
        phase = _phase()
        try:
            if phase == "flag_ramp" and last_phase == "normal":
                schedule_id, experiment_id = configure_canary(flag_id, env_id, variants, metric_id)
                _call("POST", f"/feature-flags/exposure-schedules/{schedule_id}/start", {})
                running, announced_abort, last_refresh = True, False, time.time()
                log.info("incident started → Datadog canary STARTED (10%% → 25%% → 50%%, then pause), experiment %s",
                         experiment_id)
                _event(f"Canary started: {FLAG_KEY} on {TARGET_BRAND.upper()}",
                       "Progressive rollout 10% → 25% → 50% with guardrail [RUM] Error count (ABORT).", "info")
            state = canary_state(flag_id, env_id)
            if running and state["status"] == "running" and time.time() - last_refresh >= RESULTS_REFRESH_SEC:
                log.info("canary analysis refresh: %s", refresh_results(experiment_id))
                last_refresh = time.time()
            state["analysis"] = "results" if results_ready(experiment_id) else "pending"
            if state["status"] == "aborted" and not announced_abort:
                announced_abort, running = True, False
                log.info("Datadog canary guardrail ABORTED %s: %s", FLAG_KEY, state.get("guardrail_triggers"))
                _event(f"Canary aborted by guardrail: {FLAG_KEY} on {TARGET_BRAND.upper()}",
                       "Datadog Feature Flags detected a statistically significant regression in "
                       "[RUM] Error count (treatment vs control) and stopped the rollout.", "error")
            if running and phase in ("rollback", "normal") and state["status"] == "running":
                # The incident window ended before Datadog reached a verdict: end the
                # rollout so the demo never sits at 50%. Re-writing the rule gives a
                # fresh, unstarted schedule (0% exposure) — this also works when a
                # schedule is past its last step, where /stop is refused.
                schedule_id, experiment_id = configure_canary(flag_id, env_id, variants, metric_id)
                running = False
                state = {"status": "stopped", "exposure_pct": 0.0, "analysis": state.get("analysis")}
                log.info("canary undecided at end of incident window → rollout RESET to 0%% by controller")
                _event(f"Rollout stopped: {FLAG_KEY} on {TARGET_BRAND.upper()}",
                       "Incident window ended before the canary reached a verdict; rollout reset to 0%.", "warning")
            _publish(state)
        except RuntimeError as e:
            log.error("canary loop error: %s", e)
        last_phase = phase
        time.sleep(POLL_SEC)


def _desired() -> tuple:
    """(brand, rollout %) the simulator wants on the real flag right now."""
    try:
        state = json.loads(STATE_FILE.read_text())
        return str(state.get("brand") or TARGET_BRAND), float(state.get("flag_rollout_pct", 0) or 0)
    except (OSError, ValueError):
        return TARGET_BRAND, 0.0


def main() -> None:
    if not HEADERS["DD-API-KEY"] or not HEADERS["DD-APPLICATION-KEY"]:
        raise SystemExit("DD_API_KEY / DD_APP_KEY not set (run via `make up`).")
    while True:
        try:
            env_id, flag_id = ensure_environment(), ensure_flag()
            variants = variant_ids(flag_id)
            _call("POST", f"/feature-flags/{flag_id}/environments/{env_id}/enable", {})
            break
        except RuntimeError as e:
            log.error("provisioning failed, retrying in 30s: %s", e)
            time.sleep(30)
    if FLAG_MODE == "canary":
        run_canary(flag_id, env_id, variants)
        return
    # Scripted mode: start from a clean 0% gate (drops any canary rule left by a
    # previous canary-mode run) and retire the canary's live-state file so the
    # simulator runs its own fast timeline.
    while True:
        try:
            _call("PUT", f"/feature-flags/{flag_id}/environments/{env_id}/allocations", {"data": []})
            break
        except RuntimeError as e:
            log.error("could not reset targeting rule, retrying in 30s: %s", e)
            time.sleep(30)
    try:
        LIVE_FILE.unlink()
    except OSError:
        pass
    log.info("scripted mode: %s follows the simulator's rollout and brand", FLAG_KEY)
    applied = None
    while True:
        want = _desired()
        if want != applied:
            try:
                set_rollout(flag_id, env_id, want[1], variants, brand=want[0])
                applied = want
            except RuntimeError as e:
                log.error("rollout update failed: %s", e)
        time.sleep(POLL_SEC)


if __name__ == "__main__":
    main()
