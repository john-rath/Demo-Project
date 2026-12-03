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
  * ``POST /api/v2/series`` each emit: the Agent's core ``system.*`` set
    (cpu user/system/iowait/idle, load 1/5/15 and normalized, mem in MiB like
    the Agent, disk, net, io), attached to the host via ``resources``. The Infrastructure List's
    CPU, IOWait and Load columns read ``system.cpu.idle``,
    ``system.cpu.iowait`` and ``system.load.norm.15``. CPU and load follow the
    service's active-incident latency multiplier, so a degraded service's host
    runs hot.

The host-info panel (OS, CPU model, cores, IP) is not fed by metrics. It comes
from OTel resource attributes with ``datadog.host.use_as_metadata`` (see
``host_resource_attributes`` and ``utils/otel.py``), which the collector's
Datadog exporter turns into host metadata. ``host_profile`` keeps both paths on
the same per-host hardware so the panel's cores match ``system.cpu.num_cores``.

Config-gated per vertical (config.yaml -> host_infra.enabled, default False).
Credentials come from DD_API_KEY / DD_APP_KEY, resolved by ``op run`` and
passed through compose ``environment:``.
"""

import logging
import math
import random
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

_GAUGE = 3  # /api/v2/series MetricIntakeType.GAUGE

# Host-tag PUTs per emit; hosts not yet tagged retry on the next cycle.
_HOST_TAGS_PER_CYCLE = 5

_MIB = 1024 ** 2
_GIB = 1024 ** 3

# Cloud-VM CPUs a retail service fleet plausibly runs on. Keys are the OTel
# host.cpu.* resource attributes the host-info panel reads; mhz is nominal.
_CPU_MODELS = [
    {
        "host.cpu.vendor.id": "GenuineIntel",
        "host.cpu.model.name": "Intel(R) Xeon(R) Platinum 8375C CPU @ 2.90GHz",
        "host.cpu.family": "6",
        "host.cpu.model.id": "106",
        "host.cpu.stepping": "6",
        "host.cpu.cache.l2.size": 1310720,
        "mhz": 2900,
    },
    {
        "host.cpu.vendor.id": "GenuineIntel",
        "host.cpu.model.name": "Intel(R) Xeon(R) Platinum 8259CL CPU @ 2.50GHz",
        "host.cpu.family": "6",
        "host.cpu.model.id": "85",
        "host.cpu.stepping": "7",
        "host.cpu.cache.l2.size": 1048576,
        "mhz": 2500,
    },
    {
        "host.cpu.vendor.id": "AuthenticAMD",
        "host.cpu.model.name": "AMD EPYC 7R13 Processor",
        "host.cpu.family": "25",
        "host.cpu.model.id": "1",
        "host.cpu.stepping": "1",
        "host.cpu.cache.l2.size": 524288,
        "mhz": 2650,
    },
]

_OS_DESCRIPTION = "Ubuntu 22.04.4 LTS"


def host_profile(host: str) -> Dict[str, Any]:
    """
    Stable virtual hardware for a host: CPU model, vCPUs, RAM, IP, MAC and the
    metric baselines. Seeded by hostname, so a simulator restart keeps the same
    machine instead of reshuffling the host-info panel.
    """
    rng = random.Random(f"dd-demo-host:{host}")
    vcpus = rng.choice([2, 4, 8])
    cpu = dict(rng.choice(_CPU_MODELS))
    return {
        "cpu": cpu,
        "logical_cores": vcpus,
        "physical_cores": vcpus // 2,  # cloud vCPUs are hyperthreads
        "mem_total": vcpus * 4 * _GIB,  # general-purpose 4 GiB per vCPU
        "ip": f"10.40.{rng.randint(1, 30)}.{rng.randint(10, 250)}",
        "mac": "02:42:" + ":".join(f"{rng.randint(0, 255):02x}" for _ in range(4)),
        "cpu_base": round(rng.uniform(18, 42), 1),
        "mem_used": round(rng.uniform(45, 68), 1),
        "disk_in_use": round(rng.uniform(0.35, 0.65), 2),
        "net_base": rng.randint(150_000, 900_000),  # bytes/s at 1x load
    }


def host_resource_attributes(host: str) -> Dict[str, Any]:
    """
    OTel resource attributes that fill the Infrastructure List host-info panel
    (docs: opentelemetry/mapping/host_metadata). ``datadog.host.use_as_metadata``
    opts the resource in: without it a gateway collector ignores host info.
    """
    p = host_profile(host)
    attrs = {k: v for k, v in p["cpu"].items() if k.startswith("host.cpu.")}
    attrs.update({
        "datadog.host.use_as_metadata": True,
        "os.type": "linux",
        "os.description": _OS_DESCRIPTION,
        "host.arch": "amd64",
        "host.ip": [p["ip"]],
        "host.mac": [p["mac"]],
    })
    return attrs


def host_metadata_metrics(host: str) -> Dict[str, int]:
    """
    OTel host metrics the panel reads for Cores / Logical Processors / MHz.
    Names and units follow the hostmetrics receiver (frequency in Hz, memory
    in bytes). ``system.memory.limit`` is not in the mapping docs; sent in
    case the exporter maps it to the memory field.
    """
    p = host_profile(host)
    return {
        "system.cpu.logical.count": p["logical_cores"],
        "system.cpu.physical.count": p["physical_cores"],
        "system.cpu.frequency": p["cpu"]["mhz"] * 1_000_000,
        "system.memory.limit": p["mem_total"],
    }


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
            # Per-host hardware and baselines so hosts don't all look identical.
            self.hosts[host] = {"service": service, **host_profile(host)}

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
        cores = h["logical_cores"]
        # Incident load pushes CPU up, kept inside a believable band.
        busy = h["cpu_base"] * (1 + 0.45 * (mult - 1)) + random.uniform(-3, 3)
        busy = min(97.0, max(2.0, busy))
        user = round(busy * 0.72, 1)
        system = round(busy * 0.22, 1)
        iowait = round(busy * 0.06 + random.uniform(0.0, 0.4), 1)
        idle = round(max(0.0, 100.0 - user - system - iowait), 1)

        # Load tracks busy cores; the 5/15-minute averages lag like the
        # kernel's exponential averages, so a cascade shows up in load.1 first.
        norm1 = busy / 100.0 * random.uniform(0.85, 1.1)
        for key, window in (("load5", 300.0), ("load15", 900.0)):
            prev = h.get(key, norm1)
            alpha = 1 - math.exp(-self.min_interval / window)
            h[key] = prev + alpha * (norm1 - prev)

        mem_used = min(95.0, h["mem_used"] + random.uniform(-2, 2) + 4 * (mult - 1))
        pct_usable = round((100 - mem_used) / 100.0, 2)
        # The Agent sends system.mem.* in MiB and Datadog scales them x1024^2
        # for display, so bytes here would read as 16 PiB.
        total_mib = h["mem_total"] // _MIB
        usable = int(total_mib * pct_usable)
        net = h["net_base"] * (1 + 0.3 * (mult - 1))
        return {
            "system.cpu.user": user,
            "system.cpu.system": system,
            "system.cpu.iowait": iowait,
            "system.cpu.idle": idle,
            "system.cpu.num_cores": cores,
            "system.load.1": round(norm1 * cores, 2),
            "system.load.5": round(h["load5"] * cores, 2),
            "system.load.15": round(h["load15"] * cores, 2),
            "system.load.norm.1": round(norm1, 2),
            "system.load.norm.5": round(h["load5"], 2),
            "system.load.norm.15": round(h["load15"], 2),
            "system.mem.total": total_mib,
            "system.mem.usable": usable,
            "system.mem.used": total_mib - usable,
            "system.mem.pct_usable": pct_usable,
            "system.disk.in_use": round(h["disk_in_use"] + random.uniform(-0.01, 0.01), 2),
            "system.net.bytes_rcvd": int(net * random.uniform(0.9, 1.1)),
            "system.net.bytes_sent": int(net * 0.6 * random.uniform(0.9, 1.1)),
            "system.io.util": round(min(100.0, 3 + iowait * 4 + random.uniform(0, 2)), 1),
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
