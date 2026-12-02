"""
Retail — Talbots Inventory-Feed Stall → AI Recommends Out-of-Stock → Lost Lift.

The data → AI → revenue story. Talbots' inventory feed stops landing on time
(freshness climbs, row volume drops). The LLM recommender keeps answering, but
it is grounded on a stale snapshot, so a growing share of what it recommends is
out of stock in the shopper's size. Click-through barely moves (the
recommendations still look good), but conversion lift vs control collapses and
AI-attributed revenue falls. The feed is backfilled and everything recovers.

  Phase 1 — feed_stall (8 ticks ≈ 2m): Talbots inventory-feed freshness
            5 → ~45 min, volume 100% → ~55% of expected. Recs still fine.
            (1-root-cause)
  Phase 2 — stale_grounding (8 ticks ≈ 2m): out-of-stock share of Talbots
            recommendations climbs ~3% → ~38%. (2-leading-indicator)
  Phase 3 — lift_collapse (10 ticks ≈ 2m30s): Talbots rec conversion lift
            ~12% → ~1.5%, AI-attributed revenue falls ~70%. (3-symptom)
  Phase 4 — backfill (10 ticks ≈ 2m30s): feed catches up; out-of-stock share,
            lift and revenue return to baseline. (5-recovery)

Bifurcated from express_pay_flag_regression.py along all four STYLE_GUIDE §9.3
axes:

  | Axis           | express-pay (LOFT)                     | this plugin (Talbots)                 |
  |----------------|----------------------------------------|---------------------------------------|
  | Spatial        | brand:loft web storefront + release    | brand:talbots inventory-feed + recs   |
  | Namespace      | retail.checkout/storefront/sdlc.*      | retail.data.* / retail.ai.*           |
  | incident_domain| checkout-release                       | data-quality                          |
  | Temporal       | first 4–8 ticks, then every 80–120     | first 60–70 ticks, then every 120–160 |

The plugin OWNS freshness/volume on every data_pipeline node and lift /
attributed revenue / out-of-stock % on every rec_engine_node (all drift 0 in
config.yaml), holding a per-feed / per-brand baseline outside the incident.
"""

import json
import logging
import os
import random
from typing import Any, Dict, List, Optional

from dd_demo_toolkit.simulator.plugins import IncidentPlugin

logger = logging.getLogger("retail_stale_inventory_incident")

STATE_KEY = "retail_stale_inventory_recs"
TRIGGER_KEY = "stale-inventory"
CASCADE_STATE_DIR = "/cascade-state"
RECS_STATE_FILE = os.path.join(CASCADE_STATE_DIR, "retail-recs.json")
TARGET_BRAND = "talbots"
TARGET_FEED = "inventory-feed"


def _clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


class StaleInventoryRecs(IncidentPlugin):
    """Inventory-feed staleness on one brand → out-of-stock recommendations →
    collapsed conversion lift, isolated to brand:talbots."""

    FEED_STALL_TICKS = 8
    STALE_GROUNDING_TICKS = 8
    LIFT_COLLAPSE_TICKS = 10
    BACKFILL_TICKS = 10
    EVENT_TICKS = FEED_STALL_TICKS + STALE_GROUNDING_TICKS + LIFT_COLLAPSE_TICKS + BACKFILL_TICKS

    # Healthy freshness (minutes) per feed; volume baseline ~100% of expected.
    FEED_FRESHNESS = {"catalog-feed": 6.0, "pricing-feed": 4.0, "inventory-feed": 5.0, "customer-360": 9.0}
    PEAK_FRESHNESS = 45.0
    TROUGH_VOLUME = 55.0

    # Relative size of each brand's recommender business (attributed revenue).
    BRAND_SCALE: Dict[str, float] = {
        "ann-taylor": 1.1, "loft": 1.3, "talbots": 1.2, "chicos": 1.0,
        "whbm": 0.9, "soma": 0.8, "lane-bryant": 1.0, "haven-well-within": 0.4,
    }
    BASE_REVENUE = 5200.0
    BASE_LIFT = 12.0
    BASE_OOS = 3.0
    PEAK_OOS = 38.0
    TROUGH_LIFT = 1.5
    TROUGH_REVENUE_FACTOR = 0.3

    FRESHNESS_METRIC = "retail.data.freshness_min"
    VOLUME_METRIC = "retail.data.volume_pct_of_expected"
    LIFT_METRIC = "retail.ai.rec_conversion_lift_pct"
    REVENUE_METRIC = "retail.ai.rec_attributed_revenue_usd"
    OOS_METRIC = "retail.ai.rec_out_of_stock_pct"

    def __init__(self) -> None:
        self._ticks_until_next = random.randint(60, 70)
        self._active_tick: Optional[int] = None
        self._feeds: List[Any] = []
        self._recs: List[Any] = []
        logger.info("Retail stale-inventory cascade initialized. First event in ~%dm",
                    self._ticks_until_next * 15 // 60)

    def get_incident_name(self) -> str:
        return "Retail — Talbots Inventory-Feed Stall → Out-of-Stock AI Recommendations"

    def reset(self) -> None:
        self._ticks_until_next = random.randint(60, 70)
        self._active_tick = None
        self._feeds = []
        self._recs = []

    # -- tick entry point ----------------------------------------------
    def on_tick(self, tick_count: int, fleet: List[Any], engine: Any) -> None:
        if not self._feeds and not self._recs:
            for d in fleet:
                dtype = self._attr(d, "type", "device_type")
                if dtype == "data_pipeline":
                    self._feeds.append(d)
                elif dtype == "rec_engine_node":
                    self._recs.append(d)
            logger.info("Indexed %d data pipelines + %d recommender nodes",
                        len(self._feeds), len(self._recs))

        self._advance_clock()
        phase, phase_tick = self._current_phase()

        if hasattr(engine, "incident_state"):
            if phase == "normal":
                engine.incident_state.pop(STATE_KEY, None)
            else:
                engine.incident_state[STATE_KEY] = {
                    "phase": phase,
                    "phase_tick": phase_tick,
                    "incident_domain": "data-quality",
                    "signal_chain_root": "talbots-inventory-feed-stall",
                    "brand": TARGET_BRAND,
                }

        stall, grounding, impact = self._progress(phase, phase_tick)
        self._write_feeds(stall)
        self._write_recs(grounding, impact)
        self._publish_state(phase, grounding)
        if phase != "normal":
            logger.info("RETAIL STALE-INVENTORY CASCADE [%s t=%d]", phase, phase_tick)

    # -- phase / clock -------------------------------------------------
    def _current_phase(self) -> tuple:
        if self._active_tick is None:
            return ("normal", 0)
        t = self._active_tick
        a = self.FEED_STALL_TICKS
        b = a + self.STALE_GROUNDING_TICKS
        c = b + self.LIFT_COLLAPSE_TICKS
        d = c + self.BACKFILL_TICKS
        if t < a:
            return ("feed_stall", t)
        if t < b:
            return ("stale_grounding", t - a)
        if t < c:
            return ("lift_collapse", t - b)
        if t < d:
            return ("backfill", t - c)
        return ("normal", 0)

    def _advance_clock(self) -> None:
        # On-demand trigger (make incident NAME=stale-inventory / storefront /_demo). Consumed
        # even while an incident is running so a stale request never lingers.
        triggered = self.trigger_requested(TRIGGER_KEY)
        if self._active_tick is not None:
            self._active_tick += 1
            if self._active_tick >= self.EVENT_TICKS:
                self._active_tick = None
                self._ticks_until_next = random.randint(120, 160)
                logger.info("Retail stale-inventory cascade complete. Next event in ~%dm",
                            self._ticks_until_next * 15 // 60)
        else:
            self._ticks_until_next -= 1
            auto = self.incidents_auto() and self._ticks_until_next <= 0
            if triggered or auto:
                self._active_tick = 0
                logger.info("RETAIL STALE-INVENTORY CASCADE STARTING (Talbots inventory feed) [%s]", "on demand" if triggered else "auto")

    def _progress(self, phase: str, t: int) -> tuple:
        """(feed stall, stale grounding, revenue impact), each 0..1. Each layer
        lags the one before it, so the data signal leads the AI signal, which
        leads the business signal."""
        if phase == "feed_stall":
            return ((t + 1) / self.FEED_STALL_TICKS, 0.0, 0.0)
        if phase == "stale_grounding":
            return (1.0, (t + 1) / self.STALE_GROUNDING_TICKS, 0.0)
        if phase == "lift_collapse":
            return (1.0, 1.0, min(1.0, (t + 1) / 4))
        if phase == "backfill":
            decay = max(0.0, 1.0 - (t + 1) / self.BACKFILL_TICKS)
            # The feed recovers first; recommendations follow as caches refresh.
            return (max(0.0, decay - 0.2), decay, decay)
        return (0.0, 0.0, 0.0)

    # -- state writers -------------------------------------------------
    @staticmethod
    def _attr(device: Any, name: str, dict_key: Optional[str] = None) -> Any:
        value = getattr(device, name, None)
        if value is None and isinstance(device, dict):
            value = device.get(dict_key or name)
        return value

    def _brand(self, device: Any) -> Optional[str]:
        return (self._attr(device, "location") or {}).get("brand")

    def _set_state(self, device: Any, metric: str, value: float) -> None:
        state = getattr(device, "state", None)
        if state is None and isinstance(device, dict):
            state = device.setdefault("state", {})
        if state is not None:
            state[metric] = value

    def _publish_state(self, phase: str, grounding: float) -> None:
        """Share the live phase with the real KnitWell storefront via the
        cascade-state volume, so Talbots shoppers in genuine RUM sessions see
        out-of-stock recommendations while the simulated metrics show them.
        No-op when the volume isn't mounted (local runs, tests)."""
        if not os.path.isdir(CASCADE_STATE_DIR):
            return
        payload = {
            "phase": phase,
            "brand": TARGET_BRAND,
            "rec_out_of_stock_share": round(self.BASE_OOS / 100 + (self.PEAK_OOS - self.BASE_OOS) / 100 * grounding, 3),
        }
        tmp = RECS_STATE_FILE + ".tmp"
        try:
            with open(tmp, "w") as f:
                json.dump(payload, f)
            os.replace(tmp, RECS_STATE_FILE)
        except OSError as exc:
            logger.debug("could not publish recs state: %s", exc)

    def _write_feeds(self, stall: float) -> None:
        for d in self._feeds:
            feed = self._attr(d, "model")
            fresh = self.FEED_FRESHNESS.get(feed, 6.0)
            volume = 100.0
            if feed == TARGET_FEED and self._brand(d) == TARGET_BRAND:
                fresh += (self.PEAK_FRESHNESS - fresh) * stall
                volume += (self.TROUGH_VOLUME - volume) * stall
            self._set_state(d, self.FRESHNESS_METRIC,
                            round(_clamp(random.gauss(fresh, 0.6), 2, 60), 1))
            self._set_state(d, self.VOLUME_METRIC,
                            round(_clamp(random.gauss(volume, 0.8), 40, 103), 1))

    def _write_recs(self, grounding: float, impact: float) -> None:
        for d in self._recs:
            brand = self._brand(d)
            oos, lift = self.BASE_OOS, self.BASE_LIFT
            revenue = self.BASE_REVENUE * self.BRAND_SCALE.get(brand, 1.0)
            if brand == TARGET_BRAND:
                oos += (self.PEAK_OOS - oos) * grounding
                lift += (self.TROUGH_LIFT - lift) * impact
                revenue *= 1.0 - (1.0 - self.TROUGH_REVENUE_FACTOR) * impact
            self._set_state(d, self.OOS_METRIC, round(_clamp(random.gauss(oos, 0.5), 0, 50), 1))
            self._set_state(d, self.LIFT_METRIC, round(_clamp(random.gauss(lift, 0.4), 0, 18), 1))
            self._set_state(d, self.REVENUE_METRIC,
                            float(round(_clamp(random.gauss(revenue, revenue * 0.03), 200, 9000))))
