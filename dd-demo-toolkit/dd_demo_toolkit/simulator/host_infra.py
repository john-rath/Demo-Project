"""
Host-level infrastructure for the simulator's virtual service hosts.

Service traces stamp ``host.name`` (e.g. ``pos-gw-01``) so the hosts appear in
the Infrastructure List, but with no Agent behind them they carry no host tags
and no ``system.*`` metrics: the ``team:dd-demo-<vertical>`` facet matches zero
hosts and the CPU / load columns stay blank. The OTel ``team`` resource
attribute lands on spans/logs, never on the host object.

This emitter closes that gap through the REST API (same approach as the
waste-management backend servers):

  * ``PUT /api/v1/tags/hosts/{host}`` once per host: ``team``, ``vertical``,
    ``env``, ``service`` and ``dd-demo-toolkit`` host tags.
  * ``POST /api/v2/series`` each emit: ``system.cpu.user``, ``system.load.1``,
    ``system.mem.pct_usable`` and ``system.disk.in_use``, attached to the host
    via ``resources``. CPU and load follow the service's active-incident
    latency multiplier, so a degraded service's host runs hot.

Config-gated per vertical (config.yaml -> host_infra.enabled, default False).
Credentials come from DD_API_KEY / DD_APP_KEY, resolved by ``op run`` and
passed through compose ``environment:``.
"""

import logging
import random
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

_GAUGE = 3  # /api/v2/series MetricIntakeType.GAUGE

# Host-tag PUTs per emit; hosts not yet tagged retry on the next cycle.
_HOST_TAGS_PER_CYCLE = 5


class ServiceHostEmitter:
    """Tags each virtual service host and gives it basic system metrics."""

    def __init__(
        self,
        client: Any,
        vertical_name: str,
        services: Dict[str, Any],
        min_interval_sec: float = 10.0,
        latency_mult: Optional[Callable[[str], float]] = None,
        extra_hosts: Optional[Dict[str, str]] = None,
    ):
        """
        Args:
            client: ``DatadogAPIClient`` (or a fake with ``submit_series`` and
                ``update_host_tags``).
            vertical_name: Active vertical, used for the team/vertical tags.
            services: The engine's ``{name: ServiceProfile}`` catalog.
            extra_hosts: ``{host: service}`` for hosts not in the service
                catalog (the simulator's own device-metric host).
            min_interval_sec: Floor between emits, independent of tick rate.
            latency_mult: ``service_name -> latency multiplier`` from active
                incidents; 1.0 when healthy.
        """
        self.client = client
        self.vertical_name = vertical_name
        self.min_interval = min_interval_sec
        self._latency_mult = latency_mult or (lambda _svc: 1.0)
        self._last_emit = 0.0
        self._tagged: set = set()

        # One entry per host; a host shared by several services keeps the first.
        self.hosts: Dict[str, Dict[str, Any]] = {}
        host_services = [(svc.host, svc.name) for svc in services.values()]
        host_services += list((extra_hosts or {}).items())
        for host, service in host_services:
            if host in self.hosts:
                continue
            self.hosts[host] = {
                "service": service,
                # Per-host baselines so hosts don't all look identical.
                "cpu_base": random.uniform(18, 42),
                "mem_used": random.uniform(45, 68),
                "disk_in_use": random.uniform(0.35, 0.65),
            }

    def host_tags(self, host: str) -> List[str]:
        """Host-object tags; existing keys only (team/vertical/env/service)."""
        return [
            f"team:dd-demo-{self.vertical_name}",
            f"vertical:{self.vertical_name}",
            "env:demo",
            f"service:{self.hosts[host]['service']}",
            "dd-demo-toolkit:true",
        ]

    def _metric_values(self, host: str) -> Dict[str, float]:
        h = self.hosts[host]
        mult = max(1.0, float(self._latency_mult(h["service"])))
        # Incident load pushes CPU up, kept inside a believable band.
        cpu = h["cpu_base"] * (1 + 0.45 * (mult - 1)) + random.uniform(-3, 3)
        cpu = min(97.0, max(2.0, cpu))
        mem_used = min(95.0, h["mem_used"] + random.uniform(-2, 2) + 4 * (mult - 1))
        return {
            "system.cpu.user": round(cpu, 1),
            "system.load.1": round(cpu / 100.0 * random.uniform(2.5, 4.5), 2),
            "system.mem.pct_usable": round((100 - mem_used) / 100.0, 2),
            "system.disk.in_use": round(h["disk_in_use"] + random.uniform(-0.01, 0.01), 2),
        }

    def _series(self, ts: int) -> List[Dict[str, Any]]:
        series = []
        for host in self.hosts:
            tags = self.host_tags(host)
            for name, value in self._metric_values(host).items():
                series.append({
                    "metric": name,
                    "type": _GAUGE,
                    "points": [{"timestamp": ts, "value": float(value)}],
                    "resources": [{"name": host, "type": "host"}],
                    "tags": tags,
                })
        return series

    def _sync_host_tags(self) -> None:
        done = 0
        for host in self.hosts:
            if host in self._tagged:
                continue
            if done >= _HOST_TAGS_PER_CYCLE:
                break
            try:
                # Default source="user" (STYLE_GUIDE 1.10).
                self.client.update_host_tags(host, self.host_tags(host))
                self._tagged.add(host)
                done += 1
            except Exception as exc:
                logger.debug("host-tag set deferred for %s: %s", host, exc)

    def tick(self, now: Optional[float] = None) -> Tuple[int, int]:
        """Emit if the interval has elapsed. Returns (series_sent, hosts_tagged)."""
        now = time.time() if now is None else now
        if now - self._last_emit < self.min_interval:
            return 0, len(self._tagged)
        self._last_emit = now
        series = self._series(int(now))
        sent = 0
        try:
            self.client.submit_series(series)
            sent = len(series)
        except Exception as exc:
            logger.warning("host system-metric submit failed: %s", exc)
        self._sync_host_tags()
        return sent, len(self._tagged)
