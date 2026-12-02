"""
Retail — Card-Testing Bot Attack on Chico's Checkout → Blocked at the Edge.

The "security in the AI era" story. A bot network starts testing stolen cards
against Chico's web checkout during peak: small authorizations from rotating IPs.
Payment declines spike (which is what the payments team notices first, and
usually mistakes for a processor problem), bot traffic and card-testing
attempts climb, then an App & API Protection blocking rule kicks in, blocked
requests absorb the attack, declines return to normal, and the attack fades.

  Phase 1 — probe (6 ticks ≈ 1m30s): card-testing attempts 1 → ~60/tick,
            declines 3% → ~12%. (1-root-cause)
  Phase 2 — attack (8 ticks ≈ 2m): ~250 attempts/tick, ~500 bot requests/tick,
            declines ~28%, only ~30% of attack traffic blocked. (3-symptom)
  Phase 3 — blocked (8 ticks ≈ 2m): blocking rule live; ~95% of attack traffic
            blocked, declines back to ~4%. (5-recovery)
  Phase 4 — subsiding (8 ticks ≈ 2m): the botnet gives up; everything returns
            to baseline.

Bifurcated from the other retail plugins along all four STYLE_GUIDE §9.3 axes:

  | Axis           | express-pay (LOFT)   | stale-inventory (Talbots) | this plugin (Chico's)     |
  |----------------|----------------------|---------------------------|---------------------------|
  | Spatial        | loft web + release   | talbots feed + recs       | chicos waf_edge_node      |
  | Namespace      | checkout/storefront  | data.* / ai.*             | security.*                |
  | incident_domain| checkout-release     | data-quality              | fraud-security            |
  | Temporal       | 4–8, then 80–120     | 60–70, then 120–160       | 125–135, then 160–200     |

Owns every retail.security.* metric except requests_inspected on every
waf_edge_node (drift 0 in config.yaml); counters are written as integers.
"""

import json
import logging
import os
import random
from typing import Any, List, Optional

from dd_demo_toolkit.simulator.plugins import IncidentPlugin

logger = logging.getLogger("retail_card_testing_incident")

STATE_KEY = "retail_card_testing_attack"
TRIGGER_KEY = "card-testing"
CASCADE_STATE_DIR = "/cascade-state"
SECURITY_STATE_FILE = os.path.join(CASCADE_STATE_DIR, "retail-security.json")
TARGET_BRAND = "chicos"


def _clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


class CardTestingAttack(IncidentPlugin):
    """Card-testing bot attack on one brand's checkout, detected and blocked."""

    PROBE_TICKS = 6
    ATTACK_TICKS = 8
    BLOCKED_TICKS = 8
    SUBSIDING_TICKS = 8
    EVENT_TICKS = PROBE_TICKS + ATTACK_TICKS + BLOCKED_TICKS + SUBSIDING_TICKS

    # Per-tick baselines on every edge node.
    BASE_BOTS = 40
    BASE_CARD_TESTING = 1
    BASE_CRED_STUFFING = 3
    BASE_BLOCKED = 30
    BASE_DECLINE_PCT = 3.0

    PEAK_CARD_TESTING = 250
    PEAK_BOTS = 500
    PEAK_DECLINE_PCT = 28.0

    BOTS_METRIC = "retail.security.bot_requests_total"
    CARD_METRIC = "retail.security.card_testing_attempts_total"
    CRED_METRIC = "retail.security.credential_stuffing_attempts_total"
    BLOCKED_METRIC = "retail.security.blocked_requests_total"
    DECLINE_METRIC = "retail.security.payment_decline_pct"

    def __init__(self) -> None:
        self._ticks_until_next = random.randint(125, 135)
        self._active_tick: Optional[int] = None
        self._edges: List[Any] = []
        logger.info("Retail card-testing cascade initialized. First event in ~%dm",
                    self._ticks_until_next * 15 // 60)

    def get_incident_name(self) -> str:
        return "Retail — Card-Testing Bot Attack on Chico's Checkout (blocked at the edge)"

    def reset(self) -> None:
        self._ticks_until_next = random.randint(125, 135)
        self._active_tick = None
        self._edges = []

    # -- tick entry point ----------------------------------------------
    def on_tick(self, tick_count: int, fleet: List[Any], engine: Any) -> None:
        if not self._edges:
            self._edges = [d for d in fleet if self._attr(d, "type", "device_type") == "waf_edge_node"]
            logger.info("Indexed %d edge security nodes", len(self._edges))

        self._advance_clock()
        phase, phase_tick = self._current_phase()

        if hasattr(engine, "incident_state"):
            if phase == "normal":
                engine.incident_state.pop(STATE_KEY, None)
            else:
                engine.incident_state[STATE_KEY] = {
                    "phase": phase,
                    "phase_tick": phase_tick,
                    "incident_domain": "fraud-security",
                    "signal_chain_root": "chicos-card-testing-botnet",
                    "brand": TARGET_BRAND,
                }

        attack, block = self._levels(phase, phase_tick)
        self._write_edges(attack, block)
        self._publish_state(phase)
        if phase != "normal":
            logger.info("RETAIL CARD-TESTING CASCADE [%s t=%d]", phase, phase_tick)

    # -- phase / clock -------------------------------------------------
    def _current_phase(self) -> tuple:
        if self._active_tick is None:
            return ("normal", 0)
        t = self._active_tick
        a = self.PROBE_TICKS
        b = a + self.ATTACK_TICKS
        c = b + self.BLOCKED_TICKS
        d = c + self.SUBSIDING_TICKS
        if t < a:
            return ("probe", t)
        if t < b:
            return ("attack", t - a)
        if t < c:
            return ("blocked", t - b)
        if t < d:
            return ("subsiding", t - c)
        return ("normal", 0)

    def _advance_clock(self) -> None:
        # On-demand trigger (make incident NAME=card-testing / storefront /_demo). Consumed
        # even while an incident is running so a stale request never lingers.
        triggered = self.trigger_requested(TRIGGER_KEY)
        if self._active_tick is not None:
            self._active_tick += 1
            if self._active_tick >= self.EVENT_TICKS:
                self._active_tick = None
                self._ticks_until_next = random.randint(160, 200)
                logger.info("Retail card-testing cascade complete. Next event in ~%dm",
                            self._ticks_until_next * 15 // 60)
        else:
            self._ticks_until_next -= 1
            auto = self.incidents_auto() and self._ticks_until_next <= 0
            if triggered or auto:
                self._active_tick = 0
                logger.info("RETAIL CARD-TESTING CASCADE STARTING (Chico's checkout) [%s]", "on demand" if triggered else "auto")

    def _levels(self, phase: str, t: int) -> tuple:
        """(attack intensity 0..1, share of attack traffic blocked 0..1)."""
        if phase == "probe":
            return (0.25 * (t + 1) / self.PROBE_TICKS, 0.1)
        if phase == "attack":
            return (min(1.0, 0.25 + 0.75 * (t + 1) / 3), 0.3)
        if phase == "blocked":
            return (1.0, 0.95)
        if phase == "subsiding":
            return (max(0.0, 1.0 - (t + 1) / self.SUBSIDING_TICKS), 0.95)
        return (0.0, 0.0)

    def _publish_state(self, phase: str) -> None:
        """Share the live phase on the cascade-state volume (storefront /_demo
        page). No-op when the volume isn't mounted (local runs, tests)."""
        if not os.path.isdir(CASCADE_STATE_DIR):
            return
        tmp = SECURITY_STATE_FILE + ".tmp"
        try:
            with open(tmp, "w") as f:
                json.dump({"phase": phase, "brand": TARGET_BRAND}, f)
            os.replace(tmp, SECURITY_STATE_FILE)
        except OSError as exc:
            logger.debug("could not publish security state: %s", exc)

    # -- state writers -------------------------------------------------
    @staticmethod
    def _attr(device: Any, name: str, dict_key: Optional[str] = None) -> Any:
        value = getattr(device, name, None)
        if value is None and isinstance(device, dict):
            value = device.get(dict_key or name)
        return value

    def _set_state(self, device: Any, metric: str, value: float) -> None:
        state = getattr(device, "state", None)
        if state is None and isinstance(device, dict):
            state = device.setdefault("state", {})
        if state is not None:
            state[metric] = value

    @staticmethod
    def _count(mean: float, lo: int, hi: int) -> float:
        return float(int(round(_clamp(random.gauss(mean, max(1.0, mean * 0.08)), lo, hi))))

    def _write_edges(self, attack: float, block: float) -> None:
        for d in self._edges:
            brand = (self._attr(d, "location") or {}).get("brand")
            a = attack if brand == TARGET_BRAND else 0.0
            card = self.BASE_CARD_TESTING + (self.PEAK_CARD_TESTING - self.BASE_CARD_TESTING) * a
            bots = self.BASE_BOTS + (self.PEAK_BOTS - self.BASE_BOTS) * a
            attack_traffic = (card - self.BASE_CARD_TESTING) + (bots - self.BASE_BOTS)
            blocked = self.BASE_BLOCKED + attack_traffic * (block if brand == TARGET_BRAND else 0.0)
            # Declines track the card tests that get THROUGH to the processor.
            leak = a * (1.0 - (block if brand == TARGET_BRAND else 0.0)) / 0.7
            decline = self.BASE_DECLINE_PCT + (self.PEAK_DECLINE_PCT - self.BASE_DECLINE_PCT) * min(1.0, leak)
            self._set_state(d, self.CARD_METRIC, self._count(card, 0, 400))
            self._set_state(d, self.BOTS_METRIC, self._count(bots, 0, 800))
            self._set_state(d, self.CRED_METRIC, self._count(self.BASE_CRED_STUFFING, 0, 300))
            self._set_state(d, self.BLOCKED_METRIC, self._count(blocked, 0, 800))
            self._set_state(d, self.DECLINE_METRIC, round(_clamp(random.gauss(decline, 0.4), 1, 40), 1))
