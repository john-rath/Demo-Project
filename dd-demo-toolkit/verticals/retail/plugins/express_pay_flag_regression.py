"""
Retail — Express-Pay v2 Feature-Flag Rollout → Web Checkout Regression on one
brand (LOFT on demand; rotates across brands when RETAIL_EXPRESS_PAY_ROTATION is set).

The "one incident, many lenses" story for the multi-brand retail vertical. A
feature flag (`express-pay-v2`) starts rolling the new express-pay checkout to
LOFT's web storefront during peak. Nothing breaks at first; then checkout
failures climb on LOFT web only, conversion and orders fall, and the flag is
rolled back. Every other brand, LOFT's mobile app, and store POS stay flat —
which is what lets the SDLC, APM, digital and business lenses all point at the
same change.

  Phase 1 — flag_ramp (8 ticks ≈ 2m): flag rollout 0 → 50% on LOFT. Checkout
            still healthy. (1-root-cause)
  Phase 2 — checkout_errors (8 ticks ≈ 2m): LOFT web checkout failure rate
            climbs to ~35%, LCP degrades; checkout-service / payment-orchestrator
            error + latency multipliers ramp via `app_impact`. (2-leading-indicator)
  Phase 3 — revenue_impact (10 ticks ≈ 2m30s): conversion falls ~3.2% → ~1.4%,
            cart abandonment climbs, completed orders drop. (3-symptom)
  Phase 4 — rollback (10 ticks ≈ 2m30s): flag rolled back 50 → 0%; every signal
            returns to baseline. (5-recovery)

Datadog-driven mode (retail-storefront profile): `retail-flag-controller` runs
the rollout as a real Datadog Feature Flags CANARY with the native
"[RUM] Error count" guardrail set to ABORT, and publishes Datadog's live state to
/cascade-state/retail-flag-live.json. The plugin then follows Datadog instead of
its script:
  * the flag-rollout metric is Datadog's actual exposure (10% → 25% → 50%), and
    the blended LOFT web failure rate scales with it (only exposed shoppers fail);
  * revenue_impact is held open (up to CANARY_MAX_EXTRA_TICKS ≈ 12 min) while the canary
    collects evidence;
  * the moment Datadog's guardrail aborts the canary, the incident jumps straight
    to rollback (rollback_reason = "datadog-canary-guardrail"). If Datadog hasn't
    decided by the end of the window, the controller stops the rollout itself
    (rollback_reason = "incident-timeline") so a demo never hangs.
Without a fresh live file (tests, local runs) the scripted timeline above runs.

Rotation (RETAIL_EXPRESS_PAY_ROTATION, a comma list of brand slugs): the same
regression (express-pay authorization timing out in payment-orchestrator) fires
on the next brand in the list every RETAIL_EXPRESS_PAY_INTERVAL_MIN minutes
(default 20), on the clock (:00, :20, :40), so it recurs across brands without
anyone triggering it. A slot is skipped if another run is still going at its
start, and a restart mid-slot waits for the next one. The file
/cascade-state/express-pay-rotation-off pauses it without a restart. One
incident runs at a time, on one brand, so each run stays its own brand's story.
A manual trigger can name its brand (the trigger file's content); empty means
LOFT. Canary mode (Datadog-driven) is LOFT only.

This is the vertical's only plugin, so STYLE_GUIDE §9.3 bifurcation holds by
construction:

  | Axis           | Value                                                    |
  |----------------|----------------------------------------------------------|
  | Spatial        | brand:loft, device_type:web_storefront (+ LOFT release)  |
  | Namespace      | retail.checkout.* / retail.storefront.* / flag_rollout   |
  | incident_domain| checkout-release                                         |
  | Temporal       | first event after 4–8 ticks; 80–120 ticks between events |

The plugin OWNS the checkout + storefront conversion metrics for every
storefront node (those metrics carry drift 0 in config.yaml), holding them at a
per-channel baseline outside the incident. Counters are written as integers and
gauges are rounded so nothing emits spurious precision.
"""

import json
import logging
import os
import random
import time
from typing import Any, Dict, List, Optional

from dd_demo_toolkit.simulator.plugins import IncidentPlugin

logger = logging.getLogger("retail_express_pay_flag_incident")

STATE_KEY = "retail_express_pay_flag"
TRIGGER_KEY = "express-pay"
CASCADE_STATE_DIR = "/cascade-state"
CHECKOUT_STATE_FILE = os.path.join(CASCADE_STATE_DIR, "retail-checkout.json")
LIVE_FLAG_FILE = os.path.join(CASCADE_STATE_DIR, "retail-flag-live.json")
LIVE_FLAG_MAX_AGE_SEC = 60
TARGET_BRAND = "loft"  # manual triggers without a brand, auto timer, canary mode
TARGET_CHANNEL = "web_storefront"
STOREFRONT_TYPES = ("web_storefront", "mobile_app")
BRANDS = ("ann-taylor", "loft", "talbots", "chicos", "whbm", "soma", "lane-bryant", "haven-well-within")
ROTATION_OFF_FILE = "express-pay-rotation-off"
# Start a rotation slot only this soon after it opens, so a restart at :27
# waits for :40 instead of firing off the clock.
ROTATION_GRACE_SEC = 90


def _clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


def _rotation() -> List[str]:
    raw = os.getenv("RETAIL_EXPRESS_PAY_ROTATION", "")
    return [b for b in (s.strip() for s in raw.split(",")) if b in BRANDS]


def _rotation_interval_sec() -> int:
    try:
        return max(60, int(float(os.getenv("RETAIL_EXPRESS_PAY_INTERVAL_MIN", "20")) * 60))
    except ValueError:
        return 20 * 60


class ExpressPayFlagRegression(IncidentPlugin):
    """Flag rollout on one brand's web checkout → checkout failures → lost
    conversion and orders → rollback, isolated to one brand's web storefront."""

    FLAG_RAMP_TICKS = 8
    CHECKOUT_ERRORS_TICKS = 8
    REVENUE_IMPACT_TICKS = 10
    ROLLBACK_TICKS = 10
    EVENT_TICKS = FLAG_RAMP_TICKS + CHECKOUT_ERRORS_TICKS + REVENUE_IMPACT_TICKS + ROLLBACK_TICKS

    PEAK_ROLLOUT_PCT = 50
    # How long revenue_impact may be held open waiting for Datadog's canary
    # verdict (48 ticks ≈ 12 min) before the timeline rolls back on its own.
    CANARY_MAX_EXTRA_TICKS = 48

    # Healthy per-channel baselines (mirror config.yaml ranges).
    BASELINES: Dict[str, Dict[str, float]] = {
        "web_storefront": {"orders": 18, "fail_rate": 0.012, "conv": 3.2, "abandon": 69.0, "lcp": 1800},
        "mobile_app":     {"orders": 12, "fail_rate": 0.010, "conv": 2.6, "abandon": 72.0, "lcp": 1500},
    }
    # Where the target (LOFT web) lands at the worst of the incident.
    PEAK_FAIL_RATE = 0.35
    TROUGH_CONV = 1.4
    PEAK_ABANDON = 86.0
    # Peak web LCP: well into "needs improvement" (2.5–4s) so the 3-minute LCP
    # monitor clears 2500ms during the impact; baseline sits near 1800ms.
    PEAK_LCP = 3400
    # Fraction of normal checkout attempts still arriving at peak impact
    # (shoppers who bounce before checkout once conversion collapses).
    TROUGH_ATTEMPT_FACTOR = 0.7

    # Peak app-level multipliers published via incident_state["app_impact"].
    # The engine emits ~1 trace per service per tick (~20 per 5 minutes), so
    # checkout-service needs a large multiplier (~40% error at peak) for its
    # 5-minute error-rate monitor to clear 10% with margin while staying near 1%
    # otherwise.
    APP_IMPACT_PEAK = {
        "checkout-service": {"error_mult": 40.0, "latency_mult": 2.2},
        "payment-orchestrator": {"error_mult": 3.0, "latency_mult": 1.6},
    }

    ORDERS_METRIC = "retail.checkout.orders_total"
    FAILURES_METRIC = "retail.checkout.failures_total"
    CONV_METRIC = "retail.storefront.conversion_rate_pct"
    ABANDON_METRIC = "retail.storefront.cart_abandonment_pct"
    LCP_METRIC = "retail.storefront.lcp_ms"
    FLAG_METRIC = "retail.sdlc.flag_rollout_pct"

    def __init__(self) -> None:
        self._ticks_until_next = random.randint(4, 8)
        self._active_tick: Optional[int] = None
        self._storefronts: List[Any] = []
        self._releases: List[Any] = []
        self._live: Optional[Dict[str, Any]] = None
        self._extra_ticks = 0
        self._rollback_reason: Optional[str] = None
        self._target = TARGET_BRAND
        self._rotation_slot: Optional[int] = None
        logger.info(
            "Retail express-pay flag cascade initialized. First event in ~%ds",
            self._ticks_until_next * 15,
        )
        if _rotation():
            logger.info("Express-pay rotation on: %s, every %d min",
                        ", ".join(_rotation()), _rotation_interval_sec() // 60)

    def get_incident_name(self) -> str:
        return "Retail: Express-Pay v2 Flag Rollout → Web Checkout Regression"

    def reset(self) -> None:
        self._ticks_until_next = random.randint(4, 8)
        self._active_tick = None
        self._storefronts = []
        self._releases = []
        self._live = None
        self._extra_ticks = 0
        self._rollback_reason = None
        self._target = TARGET_BRAND
        self._rotation_slot = None

    @staticmethod
    def _now() -> float:
        return time.time()

    def _slot(self) -> int:
        return int(self._now() // _rotation_interval_sec())

    def _rotation_due(self) -> Optional[str]:
        """The brand whose rotation slot opens now, once per slot; else None."""
        brands = _rotation()
        if not brands or os.path.exists(os.path.join(CASCADE_STATE_DIR, ROTATION_OFF_FILE)):
            return None
        interval, now = _rotation_interval_sec(), self._now()
        slot = int(now // interval)
        if slot == self._rotation_slot or now - slot * interval > ROTATION_GRACE_SEC:
            return None
        self._rotation_slot = slot
        return brands[slot % len(brands)]

    def _next_rotation(self) -> Dict[str, Any]:
        brands = _rotation()
        if not brands or os.path.exists(os.path.join(CASCADE_STATE_DIR, ROTATION_OFF_FILE)):
            return {"enabled": False}
        interval = _rotation_interval_sec()
        slot = self._slot() + 1
        return {"enabled": True, "every_min": interval // 60, "next_brand": brands[slot % len(brands)],
                "next_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(slot * interval))}

    @staticmethod
    def _requested_brand() -> Optional[str]:
        """Brand named in a pending on-demand trigger (`make incident NAME=express-pay
        BRAND=soma`); None when the trigger is empty or names an unknown brand."""
        from dd_demo_toolkit.simulator import plugins as plugin_base

        try:
            with open(os.path.join(plugin_base.CASCADE_STATE_DIR, f"trigger-{TRIGGER_KEY}")) as f:
                brand = f.read().strip()
        except OSError:
            return None
        return brand if brand in BRANDS else None

    # -- tick entry point ----------------------------------------------
    def on_tick(self, tick_count: int, fleet: List[Any], engine: Any) -> None:
        if not self._storefronts and not self._releases:
            for d in fleet:
                dtype = self._attr(d, "type", "device_type")
                if dtype in STOREFRONT_TYPES:
                    self._storefronts.append(d)
                elif dtype == "release_pipeline":
                    self._releases.append(d)
            logger.info(
                "Indexed %d storefront nodes + %d release pipelines",
                len(self._storefronts),
                len(self._releases),
            )

        self._live = self._read_live()
        self._advance_clock()
        phase, phase_tick = self._current_phase()
        intensity = self._intensity(phase, phase_tick)
        self._write_flag(phase, phase_tick)
        # Only shoppers the flag exposes hit the broken flow, so the blended web
        # symptom scales with the live exposure (1.0 at the 50% peak).
        blended = intensity * min(1.0, self._target_rollout() / self.PEAK_ROLLOUT_PCT) if self._live else intensity

        if hasattr(engine, "incident_state"):
            if phase == "normal":
                engine.incident_state.pop(STATE_KEY, None)
            else:
                engine.incident_state[STATE_KEY] = {
                    "phase": phase,
                    "phase_tick": phase_tick,
                    "incident_domain": "checkout-release",
                    "signal_chain_root": "express-pay-v2-flag",
                    "brand": self._target,
                    "channel": TARGET_CHANNEL,
                    "rollback_reason": self._rollback_reason,
                    "app_impact": {
                        svc: {
                            "error_mult": 1.0 + (m["error_mult"] - 1.0) * blended,
                            "latency_mult": 1.0 + (m["latency_mult"] - 1.0) * blended,
                        }
                        for svc, m in self.APP_IMPACT_PEAK.items()
                    },
                }

        self._write_storefronts(phase, phase_tick, blended)
        self._publish_state(phase, intensity)
        if phase != "normal":
            logger.info("RETAIL EXPRESS-PAY CASCADE [%s t=%d] intensity=%.2f",
                        phase, phase_tick, intensity)

    # -- phase / clock -------------------------------------------------
    def _current_phase(self) -> tuple:
        if self._active_tick is None:
            return ("normal", 0)
        t = self._active_tick
        a = self.FLAG_RAMP_TICKS
        b = a + self.CHECKOUT_ERRORS_TICKS
        c = b + self.REVENUE_IMPACT_TICKS
        d = c + self.ROLLBACK_TICKS
        if t < a:
            return ("flag_ramp", t)
        if t < b:
            return ("checkout_errors", t - a)
        if t < c:
            return ("revenue_impact", t - b)
        if t < d:
            return ("rollback", t - c)
        return ("normal", 0)

    def _advance_clock(self) -> None:
        # On-demand trigger (make incident NAME=express-pay / storefront /_demo). Consumed
        # even while an incident is running so a stale request never lingers.
        requested = self._requested_brand()
        triggered = self.trigger_requested(TRIGGER_KEY)
        if self._active_tick is not None:
            if _rotation():
                self._rotation_slot = self._slot()  # busy at a slot's start: skip that slot
            phase, t = self._current_phase()
            rollback_at = self.FLAG_RAMP_TICKS + self.CHECKOUT_ERRORS_TICKS + self.REVENUE_IMPACT_TICKS
            if self._live and self._live.get("status") == "aborted" and phase in (
                    "flag_ramp", "checkout_errors", "revenue_impact"):
                self._active_tick = rollback_at
                self._rollback_reason = "datadog-canary-guardrail"
                logger.info("RETAIL EXPRESS-PAY: Datadog canary guardrail ABORTED the rollout → rollback")
                return
            if (self._live and self._live.get("status") == "running" and phase == "revenue_impact"
                    and t == self.REVENUE_IMPACT_TICKS - 1 and self._extra_ticks < self.CANARY_MAX_EXTRA_TICKS):
                self._extra_ticks += 1  # hold: let the canary finish collecting evidence
                return
            if self._active_tick + 1 == rollback_at and not self._rollback_reason:
                self._rollback_reason = "incident-timeline"
            self._active_tick += 1
            if self._active_tick >= self.EVENT_TICKS:
                self._active_tick = None
                self._ticks_until_next = random.randint(80, 120)
                logger.info("Retail express-pay cascade complete. Next event in ~%dm",
                            self._ticks_until_next * 15 // 60)
        else:
            self._ticks_until_next -= 1
            rotated = None if triggered else self._rotation_due()
            # With a rotation configured it IS the schedule; the random timer stays off.
            auto = not _rotation() and self.incidents_auto() and self._ticks_until_next <= 0
            if triggered or rotated or auto:
                self._active_tick = 0
                self._extra_ticks = 0
                self._rollback_reason = None
                # Canary mode drives Datadog's LOFT rule only.
                self._target = TARGET_BRAND if self._live else (requested if triggered else rotated) or TARGET_BRAND
                logger.info("RETAIL EXPRESS-PAY CASCADE STARTING (flag rollout on %s web) [%s]", self._target,
                            "on demand" if triggered else "rotation" if rotated else "auto")

    def _intensity(self, phase: str, t: int) -> float:
        """0 during the silent flag ramp, rising through checkout_errors, 1 at
        revenue impact, decaying through rollback — so app symptoms lag the flag."""
        if phase == "checkout_errors":
            return (t + 1) / self.CHECKOUT_ERRORS_TICKS
        if phase == "revenue_impact":
            return 1.0
        if phase == "rollback":
            return max(0.0, 1.0 - (t + 1) / self.ROLLBACK_TICKS)
        return 0.0

    # -- state writers -------------------------------------------------
    @staticmethod
    def _attr(device: Any, name: str, dict_key: Optional[str] = None) -> Any:
        value = getattr(device, name, None)
        if value is None and isinstance(device, dict):
            value = device.get(dict_key or name)
        return value

    def _brand(self, device: Any) -> Optional[str]:
        location = self._attr(device, "location") or {}
        return location.get("brand")

    def _set_state(self, device: Any, metric: str, value: float) -> None:
        state = getattr(device, "state", None)
        if state is None and isinstance(device, dict):
            state = device.setdefault("state", {})
        if state is not None:
            state[metric] = value

    def _read_live(self) -> Optional[Dict[str, Any]]:
        """Datadog's live canary state from the flag controller, or None when
        absent or stale (no controller → scripted timeline)."""
        try:
            if time.time() - os.path.getmtime(LIVE_FLAG_FILE) > LIVE_FLAG_MAX_AGE_SEC:
                return None
            with open(LIVE_FLAG_FILE) as f:
                live = json.load(f)
        except (OSError, ValueError):
            return None
        return live if live.get("source") == "datadog" else None

    def _target_rollout(self) -> float:
        for r in self._releases:
            if self._brand(r) == self._target:
                return float((self._attr(r, "state") or {}).get(self.FLAG_METRIC, 0.0))
        return 0.0

    def _publish_state(self, phase: str, intensity: float) -> None:
        """Share the live phase with the real KnitWell storefront (retail-storefront
        compose profile) via the cascade-state volume, so genuine RUM sessions on
        the incident's brand hit express-pay errors at the same moment the simulated
        metrics do.
        No-op when the volume isn't mounted (local runs, tests)."""
        if not os.path.isdir(CASCADE_STATE_DIR):
            return
        payload = {
            "phase": phase,
            "brand": self._target,
            "flag": "express-pay-v2",
            "flag_rollout_pct": self._target_rollout(),
            # Half of the brand's web traffic is on the flag at peak, so express-pay users
            # fail at ~2x the blended web failure rate the metrics show.
            "express_pay_fail_rate": round(min(0.9, self.PEAK_FAIL_RATE * intensity * 2), 3),
            "rollback_reason": self._rollback_reason,
            "rollout_source": "datadog-canary" if self._live else "simulator",
            "rotation": self._next_rotation(),
        }
        tmp = CHECKOUT_STATE_FILE + ".tmp"
        try:
            with open(tmp, "w") as f:
                json.dump(payload, f)
            os.replace(tmp, CHECKOUT_STATE_FILE)
        except OSError as exc:
            logger.debug("could not publish checkout state: %s", exc)

    def _write_flag(self, phase: str, t: int) -> None:
        if self._live:
            # Datadog Feature Flags owns the rollout: report its real exposure.
            rollout = float(self._live.get("exposure_pct", 0) or 0) if phase != "normal" else 0
            for r in self._releases:
                self._set_state(r, self.FLAG_METRIC, rollout if self._brand(r) == self._target else 0.0)
            return
        if phase == "flag_ramp":
            rollout = self.PEAK_ROLLOUT_PCT * (t + 1) / self.FLAG_RAMP_TICKS
        elif phase in ("checkout_errors", "revenue_impact"):
            rollout = self.PEAK_ROLLOUT_PCT
        elif phase == "rollback":
            rollout = self.PEAK_ROLLOUT_PCT * max(0.0, 1.0 - (t + 1) / self.ROLLBACK_TICKS)
        else:
            rollout = 0
        for r in self._releases:
            # Only the incident's brand got the rollout; every other brand stays at 0%.
            value = rollout if self._brand(r) == self._target else 0
            self._set_state(r, self.FLAG_METRIC, float(5 * round(value / 5)))

    def _write_storefronts(self, phase: str, t: int, intensity: float) -> None:
        # Revenue symptoms (conversion, abandonment, fewer attempts) trail the
        # checkout errors: they only start building in revenue_impact.
        if phase == "revenue_impact":
            revenue = min(1.0, (t + 1) / 4)
        elif phase == "rollback":
            revenue = intensity
        else:
            revenue = 0.0

        for d in self._storefronts:
            dtype = self._attr(d, "type", "device_type")
            base = self.BASELINES.get(dtype)
            if not base:
                continue
            hit = dtype == TARGET_CHANNEL and self._brand(d) == self._target
            fail_rate = base["fail_rate"]
            conv, abandon, lcp = base["conv"], base["abandon"], base["lcp"]
            attempts = base["orders"]
            if hit:
                fail_rate += (self.PEAK_FAIL_RATE - fail_rate) * intensity
                lcp += (self.PEAK_LCP - lcp) * intensity
                conv += (self.TROUGH_CONV - conv) * revenue
                abandon += (self.PEAK_ABANDON - abandon) * revenue
                attempts *= 1.0 - (1.0 - self.TROUGH_ATTEMPT_FACTOR) * revenue

            attempted = max(0, int(round(random.gauss(attempts, 1.5))))
            failures = sum(1 for _ in range(attempted) if random.random() < fail_rate)
            self._set_state(d, self.ORDERS_METRIC, float(attempted - failures))
            self._set_state(d, self.FAILURES_METRIC, float(failures))
            self._set_state(d, self.CONV_METRIC, round(_clamp(random.gauss(conv, 0.08), 0.5, 5.0), 2))
            self._set_state(d, self.ABANDON_METRIC, round(_clamp(random.gauss(abandon, 0.8), 55, 92), 1))
            self._set_state(d, self.LCP_METRIC, float(round(_clamp(random.gauss(lcp, 60), 900, 4800))))
