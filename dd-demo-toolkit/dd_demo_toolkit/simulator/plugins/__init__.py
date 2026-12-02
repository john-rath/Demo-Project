"""
Plugin system for SimulatorEngine to inject incidents and modify behavior.

On-demand triggers: a plugin that calls ``trigger_requested(<key>)`` each tick
can be fired immediately (no waiting on its idle timer) by creating
``/cascade-state/trigger-<key>`` — e.g. ``make incident NAME=<key>`` or the
retail storefront's /_demo page. ``incidents_auto()`` reports whether random
auto-scheduling is on (env ``DD_DEMO_INCIDENT_MODE``: ``auto`` default, or
``manual`` so incidents only ever run when triggered — the mode for live demos).
"""

import os
from abc import ABC, abstractmethod
from typing import Any, Dict, List, Optional

CASCADE_STATE_DIR = os.getenv("CASCADE_STATE_DIR", "/cascade-state")


class IncidentPlugin(ABC):
    """
    Abstract base class for incident plugins.

    Plugins are called on each tick to simulate incidents by modifying device states,
    injecting errors, or triggering anomalies.
    """

    @abstractmethod
    def on_tick(self, tick_count: int, fleet: List[Dict[str, Any]], engine: Any) -> None:
        """
        Called on each simulator tick.

        Args:
            tick_count: Current tick number (starts at 0).
            fleet: List of device profiles in the fleet.
            engine: Reference to the SimulatorEngine instance for accessing meters/tracers.
        """
        pass

    @abstractmethod
    def get_incident_name(self) -> str:
        """
        Get a human-readable name for this incident plugin.

        Returns:
            String name of the incident (e.g., "High Latency Spike", "Device Failure").
        """
        pass

    def reset(self) -> None:
        """
        Optional: Reset plugin state. Called when simulator is reset.
        """
        pass

    @staticmethod
    def trigger_requested(key: str, state_dir: Optional[str] = None) -> bool:
        """Consume an on-demand trigger for ``key``: True (and the trigger file
        is removed) if ``<state_dir>/trigger-<key>`` exists, else False."""
        path = os.path.join(state_dir or CASCADE_STATE_DIR, f"trigger-{key}")
        try:
            os.remove(path)
            return True
        except OSError:
            return False

    @staticmethod
    def incidents_auto() -> bool:
        """False when DD_DEMO_INCIDENT_MODE=manual: never auto-start; run
        incidents only when triggered."""
        return os.getenv("DD_DEMO_INCIDENT_MODE", "auto").strip().lower() != "manual"


__all__ = ["IncidentPlugin"]
