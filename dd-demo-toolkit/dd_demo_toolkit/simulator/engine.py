"""
Core simulator engine for dd-demo-toolkit.

Config-driven simulation of devices and services with realistic metrics, traces,
and logs.  Follows the per-service provider pattern from the original
sensing-hospital demo so that each application service gets its own
TracerProvider and LoggerProvider.  This enables:

  - Datadog APM Service Map (each span carries the correct service resource)
  - Trace ↔ Log correlation (LoggingHandler auto-injects trace_id/span_id)
  - Host-level views (each service appears on its virtual host)
"""

import os
import random
import signal
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional
from contextlib import contextmanager
import logging

from opentelemetry.trace import SpanKind, Status, StatusCode

from dd_demo_toolkit.utils.otel import (
    setup_global_meter,
    setup_host_metadata_meters,
    setup_per_service_providers,
    shutdown_all,
    simulator_hostname,
)
from dd_demo_toolkit.simulator.plugins import IncidentPlugin

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Data-classes
# ---------------------------------------------------------------------------

@dataclass
class MetricConfig:
    """Configuration for a single metric."""
    name: str
    type: str  # "gauge", "counter", "histogram"
    unit: str = ""
    range: List[float] = field(default_factory=lambda: [0, 100])
    drift: float = 0.5  # Gaussian noise std dev
    description: str = ""


@dataclass
class DeviceProfile:
    """Represents a device instance with its configuration and current state."""
    device_id: str
    type: str
    manufacturer: str
    model: str
    firmware: str
    category: str
    location: Dict[str, str]  # {dimension_name: value, ...}
    battery_powered: bool = False
    metrics: List[MetricConfig] = field(default_factory=list)
    state: Dict[str, float] = field(default_factory=dict)  # Current metric values
    service: Optional[str] = None  # maps device metrics to a Datadog service for log correlation

    def __post_init__(self):
        """Initialize metric state with midpoints of ranges."""
        for metric in self.metrics:
            mid = (metric.range[0] + metric.range[1]) / 2.0
            self.state[metric.name] = mid


def _normalize_metrics_config(
    metrics_config: Any,
    env_prefix: str,
    device_type: str,
) -> List[Dict[str, Any]]:
    """
    Coerce a device's ``metrics`` block into the list-of-dicts shape the
    rest of the engine expects.

    Two vertical-config dialects exist in the wild:

    1. BD-style (healthcare, hospitality, manufacturing, insurance, EY
       overlay) — already a list of dicts with explicit ``name``,
       ``type``, ``range``, ``drift``. Pass-through.

    2. Finance-style — a dict keyed by short metric name with a body of
       ``{ baseline, jitter }``. The engine never read this dialect, so
       any finance-based simulator run crashed on ``metric_def.get`` (the
       loop iterates the dict's KEYS, which are strings). We synthesise a
       BD-style entry per pair: full name becomes
       ``<env_prefix>.<device_type>.<short_name>`` (which is what the
       existing finance monitors / dashboards already query for), range
       is baseline ± 3·jitter clamped at 0, drift is jitter.

    Anything else is returned untouched and will fail downstream with a
    clearer error than the original AttributeError.
    """
    if isinstance(metrics_config, list):
        return metrics_config
    if not isinstance(metrics_config, dict):
        return []

    normalized: List[Dict[str, Any]] = []
    for short_name, body in metrics_config.items():
        if not isinstance(body, dict):
            continue
        baseline = float(body.get("baseline", 0))
        jitter = float(body.get("jitter", max(abs(baseline) * 0.05, 1)))
        full_name = f"{env_prefix}.{device_type}.{short_name}"
        normalized.append({
            "name": full_name,
            "type": "gauge",
            "unit": body.get("unit", ""),
            "range": [max(0.0, baseline - 3 * jitter), baseline + 3 * jitter],
            "drift": jitter,
            "description": body.get("description", ""),
        })
    return normalized


def _normalize_operations_config(ops_config: Any) -> List[Dict[str, Any]]:
    """
    Coerce a service's ``operations`` block into the list-of-dicts shape
    the rest of the engine expects (``[{"name": ..., "latency_base_ms":
    ..., "error_rate": ...}, ...]``).

    Two dialects in the wild:

    1. BD-style — list items already have an explicit ``name`` field and
       ``latency_base_ms`` / ``latency_p99_ms``. Pass-through.

    2. Finance-style — list items are SINGLE-KEY dicts where the key is
       the operation name and the value carries ``latency_ms`` /
       ``error_rate``. We flatten to ``{"name": <key>,
       "latency_base_ms": <latency_ms>, ...}`` so the engine reads it
       correctly. Without this, finance operations got
       ``name=None`` and silently degraded to defaults.
    """
    if not isinstance(ops_config, list):
        return []
    normalized: List[Dict[str, Any]] = []
    for op in ops_config:
        if not isinstance(op, dict):
            continue
        if "name" in op:
            normalized.append(op)
            continue
        # Finance-style: single-key dict { op_name: { latency_ms, error_rate } }
        if len(op) == 1:
            op_name, body = next(iter(op.items()))
            if not isinstance(body, dict):
                body = {}
            normalized.append({
                "name": op_name,
                "latency_base_ms": body.get(
                    "latency_base_ms", body.get("latency_ms", 100)
                ),
                "latency_p99_ms": body.get(
                    "latency_p99_ms",
                    body.get("latency_ms", 100) * 3,
                ),
                "error_rate": body.get("error_rate", 0.0),
                "description": body.get("description", ""),
            })
    return normalized


def _normalize_dependencies_config(deps_config: Any) -> List[Dict[str, Any]]:
    """
    Coerce a service's ``dependencies`` block into list-of-dicts shape.

    Two dialects:

    1. BD-style / EY-overlay — list of dicts with ``service`` (and
       optional ``operation``, ``probability``). Pass-through.

    2. Finance-style — bare list of service-name strings. We wrap each
       into ``{"service": <name>, "operation": None, "probability": 1.0}``
       so the engine's ``dep_config.get("service")`` call doesn't crash
       on a string. This is the bug that kept the finance simulator
       from ever booting prior to the EY overlay work.
    """
    if not isinstance(deps_config, list):
        return []
    normalized: List[Dict[str, Any]] = []
    for dep in deps_config:
        if isinstance(dep, str):
            # Use empty string (not None) for `operation` — the engine's
            # cross-service span code does `"POST" in dependency.operation`
            # which crashes on None but cleanly falls through (→ "GET") on "".
            normalized.append({
                "service": dep,
                "operation": "",
                "probability": 1.0,
            })
        elif isinstance(dep, dict):
            # Defensively rewrite an explicit None operation to "" too —
            # otherwise a BD-style entry with `operation: null` would
            # still crash the cross-service-span code.
            if dep.get("operation") is None:
                dep = {**dep, "operation": ""}
            normalized.append(dep)
    return normalized


@dataclass
class ServiceOperation:
    """Configuration for a service operation."""
    name: str
    latency_base_ms: float = 100
    latency_p99_ms: float = 500
    error_rate: float = 0.0
    description: str = ""
    # Optional downstream spans within the same service (db, cache, etc.)
    downstream: List[Dict[str, Any]] = field(default_factory=list)


@dataclass
class ServiceDependency:
    """Represents a dependency from one service to another."""
    service: str
    operation: str
    probability: float = 1.0


@dataclass
class ServiceProfile:
    """Represents a service with its configuration and operations."""
    name: str
    language: str
    framework: str
    host: str  # virtual hostname e.g. "portal-web-01"
    operations: List[ServiceOperation]
    dependencies: List[ServiceDependency] = field(default_factory=list)
    tags: Dict[str, str] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Default downstream spans per service framework (enriches traces)
# ---------------------------------------------------------------------------

_DOWNSTREAM_TEMPLATES = {
    "java": [
        {"name": "db.query", "system": "postgresql", "latency_ms": (2, 30)},
        {"name": "cache.get", "system": "redis", "latency_ms": (0.5, 5)},
    ],
    "dotnet": [
        {"name": "db.query", "system": "mssql", "latency_ms": (3, 40)},
        {"name": "cache.get", "system": "redis", "latency_ms": (0.5, 5)},
    ],
    "python": [
        {"name": "db.query", "system": "postgresql", "latency_ms": (2, 25)},
    ],
    "go": [
        {"name": "db.query", "system": "postgresql", "latency_ms": (1, 15)},
    ],
    "swift": [],  # Mobile doesn't hit DB directly
}


def _route_of(operation_name: str) -> str:
    """``"POST /api/pos/transaction"`` → ``"/api/pos/transaction"``.

    Datadog builds the APM resource name from ``http.request.method`` +
    ``http.route``; without a route every resource collapses to ``POST``/``GET``.
    """
    return operation_name.split(" ", 1)[-1] if " " in operation_name else operation_name


def _child_window(cursor_ns: int, parent_end_ns: int, desired_ms: float) -> tuple:
    """Start/end for a child span starting at ``cursor_ns`` that wants
    ``desired_ms`` but must finish inside its parent (capped at 80% of the
    time the parent has left, so siblings still fit)."""
    remaining = max(0, parent_end_ns - cursor_ns)
    duration = min(int(desired_ms * 1_000_000), int(remaining * 0.8))
    return cursor_ns, cursor_ns + duration


class SimulatorEngine:
    """
    Config-driven simulator engine for generating realistic metrics, traces,
    and logs.

    The engine:
    - Loads vertical configs and builds a fleet of devices
    - Tracks device state and applies drift to metrics each tick
    - Emits metrics via OpenTelemetry (global MeterProvider)
    - Generates service traces with per-service TracerProviders
    - Emits structured logs via per-service LoggerProviders (trace-log correlation)
    - Supports plugin-based incident injection
    """

    def __init__(self, config: Dict[str, Any]):
        """
        Initialize the simulator engine.

        Args:
            config: Parsed vertical configuration dictionary.
        """
        self.config = config
        self.vertical_name = config["vertical"]["name"]
        self.env_prefix = config["vertical"]["env_prefix"]
        self.display_name = config["vertical"]["display_name"]
        self._env_topology: Dict[str, List[str]] = config.get("environment_topology", {})
        self._env_scale: Dict[str, float] = config.get("environment_scale", {})

        # Build service catalog first (needed for per-service provider setup)
        self.services: Dict[str, ServiceProfile] = {}
        self._build_services()

        # --- OTel Setup ---
        # host_infra verticals have no Agent, so their virtual hosts get OS /
        # CPU / IP host metadata from OTel resource attributes (host_infra.py).
        host_attributes = None
        if (config.get("host_infra", {}) or {}).get("enabled", False):
            from dd_demo_toolkit.simulator.host_infra import host_resource_attributes
            host_attributes = host_resource_attributes

        # 1. Global MeterProvider for device / IoT metrics
        self.meter_provider, self.meter = setup_global_meter(
            vertical_name=self.vertical_name,
            host_attributes=host_attributes,
        )

        # 2. Per-service TracerProviders + LoggerProviders
        service_dicts = [
            {
                "name": svc.name,
                "host": svc.host,
                "language": svc.language,
                "framework": svc.framework,
            }
            for svc in self.services.values()
        ]
        (
            self.tracers,
            self.service_loggers,
            self.shared_processor,
            self.tracer_providers,
            self.log_providers,
        ) = setup_per_service_providers(
            services=service_dicts,
            display_name=self.display_name,
            vertical_name=self.vertical_name,
            host_attributes=host_attributes,
        )

        # 3. Per-host meters for the host-info CPU fields (cores, MHz). Built
        # from config alone: they need the collector, not the REST API keys.
        self.host_meter_providers: List[Any] = []
        if host_attributes:
            from dd_demo_toolkit.simulator.host_infra import host_metadata_metrics
            hosts = {svc.host for svc in self.services.values()}
            hosts.add(simulator_hostname(self.vertical_name))
            self.host_meter_providers = setup_host_metadata_meters(
                {h: host_attributes(h) for h in sorted(hosts)},
                host_metadata_metrics,
            )

        # Build device fleet
        self.fleet: List[DeviceProfile] = []
        self._build_fleet()

        # OTel instruments (cached)
        self.instruments: Dict[str, Any] = {}
        self._create_instruments()
        self._create_service_instruments()

        # Plugin system
        self.plugins: List[IncidentPlugin] = []
        self.tick_count = 0
        self._shutdown = False

        # Shared incident state — plugins write, other subsystems (e.g. RUM) read
        # Keys are incident names, values are dicts like {"phase": "degraded", "severity": 0.7}
        self.incident_state: Dict[str, Dict[str, Any]] = {}

        # LLM Observability — OTel GenAI spans through the collector.
        # Config-driven per vertical (config.yaml -> llm_observability):
        #   enabled:      default True (back-compat). Set false for verticals
        #                 with no GenAI app in the story so they don't emit
        #                 another vertical's ml_app (e.g. healthcare's
        #                 "ai-care-companion") into the demo org.
        #   ml_app_name:  optional override for the LLM app / ml_app name; if
        #                 unset the submitter auto-selects by vertical_name.
        self.llm_obs = None
        llm_cfg = config.get("llm_observability", {}) or {}
        if llm_cfg.get("enabled", True):
            try:
                from dd_demo_toolkit.simulator.llm_obs import LLMObsSubmitter
                otel_endpoint = os.environ.get(
                    "OTEL_EXPORTER_OTLP_ENDPOINT", "otel-collector:4317"
                )
                self.llm_obs = LLMObsSubmitter(
                    endpoint=otel_endpoint,
                    vertical_name=self.vertical_name,
                    ml_app_name=llm_cfg.get("ml_app_name"),
                )
                logger.info(
                    f"LLM Observability trace generation enabled "
                    f"(OTel GenAI, vertical={self.vertical_name}, "
                    f"ml_app={self.llm_obs.ml_app})"
                )
            except Exception as exc:
                logger.warning(f"LLM Observability init failed: {exc}")
        else:
            logger.info(
                "LLM Observability disabled for vertical '%s' (config)",
                self.vertical_name,
            )

        # RUM — custom metrics through the engine's shared meter. Config-gated
        # per vertical (config.yaml -> rum.enabled, default True). The shared
        # emitter is hospitality-themed, so a vertical whose RUM isn't re-themed
        # yet sets enabled:false to avoid leaking hospitality.rum.* into its org.
        self.rum = None
        rum_cfg = config.get("rum", {}) or {}
        if rum_cfg.get("enabled", True):
            try:
                from dd_demo_toolkit.simulator.rum import RUMSubmitter
                self.rum = RUMSubmitter(meter=self.meter)
                logger.info("RUM simulation enabled (shared OTel meter)")
            except Exception as exc:
                logger.warning(f"RUM simulation init failed: {exc}")
        else:
            logger.info(
                "RUM simulation disabled for vertical '%s' (config)",
                self.vertical_name,
            )

        # Host infra for the virtual service hosts — host tags (team/vertical)
        # and system.* metrics via the REST API, so the Infrastructure List
        # filters and fills them. Config-gated (config.yaml -> host_infra.enabled,
        # default False) so verticals with their own host story are untouched.
        self.host_infra = None
        host_cfg = config.get("host_infra", {}) or {}
        if host_cfg.get("enabled", False) and self.services:
            try:
                from dd_demo_toolkit.simulator.host_infra import ServiceHostEmitter
                from dd_demo_toolkit.utils.dd_api import DatadogAPIClient
                # An unresolved 1Password ref means compose bypassed `op run`.
                for key in ("DD_API_KEY", "DD_APP_KEY"):
                    if os.environ.get(key, "").startswith("op://"):
                        raise ValueError(
                            f"{key} is an unresolved op:// reference; start via "
                            "`make ui` / `make up` so `op run` resolves it"
                        )
                self.host_infra = ServiceHostEmitter(
                    client=DatadogAPIClient(),
                    vertical_name=self.vertical_name,
                    services=self.services,
                    latency_mult=lambda svc: self._service_incident_multipliers(svc)[1],
                    extra_hosts={
                        simulator_hostname(self.vertical_name): f"{self.vertical_name}-simulator"
                    },
                )
                logger.info(
                    "Host infra enabled: %d service hosts", len(self.host_infra.hosts)
                )
            except Exception as exc:
                logger.warning(f"Host infra init failed: {exc}")

    # ------------------------------------------------------------------
    # Fleet & service builders
    # ------------------------------------------------------------------

    def _build_fleet(self) -> None:
        """Build device fleet from config."""
        device_id_counter = 0
        locations_config = self.config.get("locations", {})
        dimensions = locations_config.get("dimensions", [])

        # Devices are placed by INDEPENDENT per-dimension round-robin (see the
        # per-device loop below): each dimension's values cycle by (i % len),
        # so every value of every dimension is represented as the count grows.
        # This gives even marginal coverage across floors/wings/campuses/plants/
        # etc. and avoids the cartesian-walk failure mode where a modest-count
        # device type piles entirely into the first combo of a large product —
        # e.g. once a high-cardinality `campus` dimension makes each floor/wing
        # cell 120 combos wide, a consecutive walk never leaves floor 1 / east.
        dim_values = [
            (d["name"], list(d.get("values", [])))
            for d in dimensions
            if d.get("values")
        ]
        dim_names = {name for name, _ in dim_values}

        # When an environment topology constrains which (region, environment)
        # pairs are valid (e.g. staging exists only in some regions), assign the
        # two together from the allowed-pair list rather than round-robining them
        # independently — so we never emit a disallowed combo, and every allowed
        # pair is still covered as the count grows.
        env_pairs = None
        if self._env_topology and "region" in dim_names and "environment" in dim_names:
            env_pairs = sorted(
                (region, env)
                for env, regions in self._env_topology.items()
                for region in regions
            )

        # Create devices for each category
        device_categories = self.config.get("device_categories", {})

        for category_name, category_config in device_categories.items():
            devices_config = category_config.get("devices", [])
            department_pool = category_config.get("department_pool", [])

            for device_config in devices_config:
                device_type = device_config.get("type")
                manufacturer = device_config.get("manufacturer", "Unknown")
                model = device_config.get("model", "Unknown")
                firmware = device_config.get("firmware", "1.0")
                count = device_config.get("count", 1)
                battery_powered = device_config.get("battery_powered", False)
                # Optional per-type placement override, applied after the
                # round-robin: `dim: value` pins it, `dim: [a, b]` cycles over
                # that subset, `dim: null` drops the dimension (e.g. data-center
                # gear that belongs to no brand).
                location_override = device_config.get("location") or {}
                metrics_config = _normalize_metrics_config(
                    device_config.get("metrics", []),
                    env_prefix=self.env_prefix,
                    device_type=device_type,
                )

                # Parse metrics
                metrics = []
                for metric_def in metrics_config:
                    metric = MetricConfig(
                        name=metric_def.get("name"),
                        type=metric_def.get("type", "gauge"),
                        unit=metric_def.get("unit", ""),
                        range=metric_def.get("range", [0, 100]),
                        drift=metric_def.get("drift", 0.5),
                        description=metric_def.get("description", ""),
                    )
                    metrics.append(metric)

                # Independent per-dimension round-robin: cycling each dimension
                # by (i % len(values)) guarantees every floor/wing/campus/plant/
                # etc. is represented as `count` grows, instead of piling a
                # modest-count type into the first combo of a large product.
                # device_id_counter stays global to ensure unique device IDs.
                for i in range(count):
                    location = {name: vals[i % len(vals)] for name, vals in dim_values}
                    # Respect environment topology: region + environment must be
                    # a valid pair, so assign them together from the allowed set.
                    if env_pairs:
                        region, env = env_pairs[i % len(env_pairs)]
                        location["region"] = region
                        location["environment"] = env

                    for dim, value in location_override.items():
                        if value is None:
                            location.pop(dim, None)
                        elif isinstance(value, list):
                            location[dim] = value[i % len(value)]
                        else:
                            location[dim] = value

                    if department_pool:
                        location["department"] = random.choice(department_pool)

                    device = DeviceProfile(
                        device_id=f"{self.env_prefix}-{category_name}-{device_id_counter}",
                        type=device_type,
                        manufacturer=manufacturer,
                        model=model,
                        firmware=firmware,
                        category=category_name,
                        location=location,
                        battery_powered=battery_powered,
                        metrics=metrics,
                        service=device_config.get("service"),
                    )
                    self.fleet.append(device)
                    device_id_counter += 1

        logger.info(
            f"Built fleet with {len(self.fleet)} devices across "
            f"{len(self.services)} services"
        )

    def _build_services(self) -> None:
        """Build service catalog from config."""
        services_config = self.config.get("services", [])

        for service_config in services_config:
            name = service_config.get("name")
            language = service_config.get("language", "unknown")
            framework = service_config.get("framework", "")
            host = service_config.get("host", f"{name}-host-01")
            tags = service_config.get("tags", {})

            # Parse operations — normalize finance's single-key-dict form
            # and BD's explicit-name form into the same shape first.
            operations = []
            for op_config in _normalize_operations_config(
                service_config.get("operations", [])
            ):
                op = ServiceOperation(
                    name=op_config.get("name"),
                    latency_base_ms=op_config.get("latency_base_ms", 100),
                    latency_p99_ms=op_config.get("latency_p99_ms", 500),
                    error_rate=op_config.get("error_rate", 0.0),
                    description=op_config.get("description", ""),
                )
                operations.append(op)

            # Parse dependencies — normalize finance's bare-string form
            # and BD's dict form into the same shape first.
            dependencies = []
            for dep_config in _normalize_dependencies_config(
                service_config.get("dependencies", [])
            ):
                dep = ServiceDependency(
                    service=dep_config.get("service"),
                    operation=dep_config.get("operation"),
                    probability=dep_config.get("probability", 1.0),
                )
                dependencies.append(dep)

            service = ServiceProfile(
                name=name,
                language=language,
                framework=framework,
                host=host,
                operations=operations,
                dependencies=dependencies,
                tags=tags,
            )
            self.services[name] = service

    # ------------------------------------------------------------------
    # OTel instrument creation
    # ------------------------------------------------------------------

    def _create_instruments(self) -> None:
        """Create OTel instruments for all metrics in device config."""
        device_categories = self.config.get("device_categories", {})

        for category_name, category_config in device_categories.items():
            devices_config = category_config.get("devices", [])

            for device_config in devices_config:
                metrics_config = _normalize_metrics_config(
                    device_config.get("metrics", []),
                    env_prefix=self.env_prefix,
                    device_type=device_config.get("type"),
                )

                for metric_def in metrics_config:
                    metric_name = metric_def.get("name")
                    metric_type = metric_def.get("type", "gauge")
                    unit = metric_def.get("unit", "")
                    description = metric_def.get("description", "")

                    if metric_name in self.instruments:
                        continue  # Already registered

                    if metric_type == "gauge":
                        self.instruments[metric_name] = self.meter.create_gauge(
                            name=metric_name, unit=unit, description=description,
                        )
                    elif metric_type == "counter":
                        self.instruments[metric_name] = self.meter.create_counter(
                            name=metric_name, unit=unit, description=description,
                        )
                    elif metric_type == "histogram":
                        self.instruments[metric_name] = self.meter.create_histogram(
                            name=metric_name, unit=unit, description=description,
                        )
                    logger.info(
                        f"  Registered instrument: {metric_name} ({metric_type})"
                    )

        logger.info(
            f"Created {len(self.instruments)} OTel instruments from device config"
        )

    def _create_service_instruments(self) -> None:
        """Create OTel instruments for application-level service metrics.

        These counters emit ``{env_prefix}.app.requests_total`` and
        ``{env_prefix}.app.errors_total`` so that monitors, dashboards, and
        SLOs that reference those metrics are self-contained.
        """
        prefix = self.env_prefix
        self.instruments[f"{prefix}.app.requests_total"] = self.meter.create_counter(
            name=f"{prefix}.app.requests_total",
            unit="1",
            description="Total application requests per service",
        )
        self.instruments[f"{prefix}.app.errors_total"] = self.meter.create_counter(
            name=f"{prefix}.app.errors_total",
            unit="1",
            description="Total application errors per service",
        )
        self.instruments[f"{prefix}.app.latency_ms"] = self.meter.create_histogram(
            name=f"{prefix}.app.latency_ms",
            unit="ms",
            description="Application request latency",
        )

    # ------------------------------------------------------------------
    # Plugin system
    # ------------------------------------------------------------------

    def register_plugin(self, plugin: IncidentPlugin) -> None:
        """Register an incident plugin."""
        self.plugins.append(plugin)
        logger.info(f"Registered plugin: {plugin.get_incident_name()}")

    # ------------------------------------------------------------------
    # Tick loop
    # ------------------------------------------------------------------

    def tick(self) -> None:
        """
        Perform one simulation tick.

        - Calls registered plugins
        - Updates device metrics with drift and emits via OTel
        - Generates per-service traces with logs
        """
        # Call plugins
        for plugin in self.plugins:
            try:
                plugin.on_tick(self.tick_count, self.fleet, self)
            except Exception as e:
                logger.error(f"Plugin {plugin.get_incident_name()} failed: {e}")

        # Update devices and emit metrics
        for device in self.fleet:
            self._update_device(device)
            self._emit_device_metrics(device)

        # Generate service traces (with logs and cross-service calls)
        for service_name in self.services:
            self._generate_service_trace(service_name)

        # LLM Observability traces (OTel GenAI via collector)
        if self.llm_obs:
            try:
                self.llm_obs.tick()
            except Exception as exc:
                logger.debug(f"LLM Obs tick error: {exc}")

        # RUM sessions (OTel metrics + native Datadog RUM intake)
        if self.rum:
            try:
                self.rum.tick(incident_state=self.incident_state)
            except Exception as exc:
                logger.debug(f"RUM tick error: {exc}")

        # Service-host tags + system metrics (REST API, self-throttled)
        if self.host_infra:
            try:
                self.host_infra.tick()
            except Exception as exc:
                logger.debug(f"Host infra tick error: {exc}")

        self.tick_count += 1

    # ------------------------------------------------------------------
    # Device metric generation
    # ------------------------------------------------------------------

    def _update_device(self, device: DeviceProfile) -> None:
        """Apply drift to device metrics."""
        for metric in device.metrics:
            current = device.state[metric.name]
            drift_amount = random.gauss(0, metric.drift)
            new_value = current + drift_amount
            new_value = max(metric.range[0], min(metric.range[1], new_value))
            device.state[metric.name] = new_value

    def _emit_device_metrics(self, device: DeviceProfile) -> None:
        """Emit device metrics via OTel."""
        env = device.location.get("environment", "")
        scale = self._env_scale.get(env, 1.0)
        for metric in device.metrics:
            value = device.state[metric.name] * scale
            instrument = self.instruments.get(metric.name)
            if instrument is None:
                continue

            attributes = {
                "device_id": device.device_id,
                "device_type": device.type,
                "device_manufacturer": device.manufacturer,
                "device_model": device.model,
                "device_firmware": device.firmware,
                "category": device.category,
                "battery_powered": str(device.battery_powered),
                "vertical": self.vertical_name,
            }
            attributes.update(device.location)
            if device.service:
                attributes["service"] = device.service

            if metric.type == "gauge":
                instrument.set(value, attributes=attributes)
            elif metric.type == "counter":
                instrument.add(max(0, value), attributes=attributes)
            elif metric.type == "histogram":
                instrument.record(value, attributes=attributes)

    # ------------------------------------------------------------------
    # Service trace & log generation (per-service providers)
    # ------------------------------------------------------------------

    def _service_incident_multipliers(self, service_name: str) -> tuple:
        """Error-rate and latency multipliers for a service from any ACTIVE
        incident plugin.

        By default a plugin only mutates *device* metrics; the application
        signals (``{prefix}.app.errors_total`` / ``.latency_ms`` and the trace
        error rate) come from each service's static ``operation.error_rate``.
        To let a cascade also drive the revenue apps it degrades, a plugin
        publishes an optional ``app_impact`` map in its ``incident_state``
        entry::

            engine.incident_state["my_cascade"]["app_impact"] = {
                "frm-pricing-platform": {"error_mult": 8.0, "latency_mult": 2.8},
                ...
            }

        Multipliers from concurrent incidents compose multiplicatively. Returns
        ``(1.0, 1.0)`` when no active incident targets the service — a complete
        no-op for every vertical that doesn't publish ``app_impact``.
        """
        err_mult = 1.0
        lat_mult = 1.0
        for incident in self.incident_state.values():
            impact = (incident or {}).get("app_impact")
            if not isinstance(impact, dict):
                continue
            svc = impact.get(service_name)
            if not isinstance(svc, dict):
                continue
            err_mult *= float(svc.get("error_mult", 1.0))
            lat_mult *= float(svc.get("latency_mult", 1.0))
        return err_mult, lat_mult

    def _request_context(self, service_name: str, incident_caused: bool) -> Dict[str, str]:
        """Per-request location tags (e.g. ``brand``) for one simulated trace.

        Opt-in per vertical via ``config.yaml -> traces.request_dimensions``
        (names of ``locations.dimensions``). Shared platform services serve
        every value of the dimension, so each request picks one at random and
        the trace, its logs and the ``{prefix}.app.*`` metrics carry it. That
        keeps a multi-brand portfolio split by brand in APM instead of one
        blended service. An error an active incident caused on this service
        (``incident_caused``) takes the incident's own value (e.g. its
        ``brand``), so the regression shows on the incident's brand only.
        Returns ``{}`` for verticals that don't opt in.
        """
        dims = getattr(self, "_request_dims", None)
        if dims is None:
            wanted = (self.config.get("traces", {}) or {}).get("request_dimensions", []) or []
            by_name = {
                d.get("name"): list(d.get("values", []))
                for d in (self.config.get("locations", {}) or {}).get("dimensions", [])
            }
            dims = self._request_dims = {n: by_name[n] for n in wanted if by_name.get(n)}
        if not dims:
            return {}
        ctx = {name: random.choice(values) for name, values in dims.items()}
        if incident_caused:
            for incident in self.incident_state.values():
                impact = (incident or {}).get("app_impact")
                if isinstance(impact, dict) and service_name in impact:
                    for name in dims:
                        if incident.get(name) in dims[name]:
                            ctx[name] = incident[name]
        return ctx

    def _generate_service_trace(self, service_name: str) -> None:
        """
        Generate a trace for a service operation using that service's own
        TracerProvider (so the span carries the correct service.name resource).

        Also emits structured logs via the service's LoggingHandler for
        automatic trace-log correlation.
        """
        service = self.services.get(service_name)
        if not service or not service.operations:
            return

        tracer = self.tracers.get(service_name)
        svc_log = self.service_loggers.get(service_name)
        if tracer is None:
            return

        # Pick a random operation
        operation = random.choice(service.operations)

        # Active-incident amplification. A cascade plugin can publish per-service
        # multipliers (see _service_incident_multipliers); default is (1.0, 1.0).
        err_mult, lat_mult = self._service_incident_multipliers(service_name)

        # Decide if this call errors (cap so a service never goes 100% error).
        # A draw between the base and the amplified rate is an error the
        # incident caused, which _request_context pins to the incident's brand.
        draw = random.random()
        should_error = draw < min(0.95, operation.error_rate * err_mult)
        req_ctx = self._request_context(
            service_name, incident_caused=should_error and draw >= operation.error_rate,
        )

        # Calculate latency (p99 distribution simplified)
        if random.random() < 0.01:
            latency_ms = operation.latency_p99_ms
        else:
            latency_ms = max(
                operation.latency_base_ms,
                random.gauss(
                    operation.latency_base_ms,
                    operation.latency_base_ms * 0.1,
                ),
            )
        latency_ms *= lat_mult

        # Correlation / session IDs for log enrichment
        correlation_id = str(uuid.uuid4())
        session_id = str(uuid.uuid4())

        # Base log extra dict (matches original sensing-hospital pattern)
        log_extra = {
            "service.name": service_name,
            "host.name": service.host,
            "env": "demo",
            "vertical": self.vertical_name,
            "demo.display_name": self.display_name,
            "operation.name": operation.name,
            "session.id": session_id,
            "correlation.id": correlation_id,
            **req_ctx,
        }

        http_method = "GET" if operation.name.startswith("GET") else "POST"
        http_status = 500 if should_error else 200
        http_route = _route_of(operation.name)

        # Spans carry the simulated latency as their real duration; without
        # explicit timestamps they'd end in microseconds and APM latency
        # would read ~0ms no matter what the config or a cascade says.
        start_ns = time.time_ns()
        end_ns = start_ns + int(latency_ms * 1_000_000)

        # --- Root span (service's own tracer) ---
        # Kind SERVER is what makes Datadog compute trace.* stats (hits,
        # errors, latency) for the service. An INTERNAL root span is ingested
        # but produces no stats, so the APM service page shows "No data".
        with tracer.start_as_current_span(
            operation.name,
            kind=SpanKind.SERVER,
            start_time=start_ns,
            end_on_exit=False,
            # No "operation.name" attribute: Datadog uses it as the span's
            # operation, which split each service's own requests from the
            # calls into it (http.server.request) on the APM service page.
            attributes={
                "session.id": session_id,
                "correlation.id": correlation_id,
                "http.method": http_method,
                "http.request.method": http_method,
                "http.status_code": http_status,
                "http.response.status_code": http_status,
                "http.route": http_route,
                "http.url": http_route,
                "url.path": http_route,
                "demo.display_name": self.display_name,
                "vertical": self.vertical_name,
                "env": "demo",
                **req_ctx,
            },
        ) as root_span:
            if should_error:
                root_span.set_status(Status(StatusCode.ERROR, "Internal error"))
                if svc_log:
                    svc_log.error(
                        "ERROR %s %s status=%d correlation_id=%s host=%s",
                        http_method, operation.name, http_status,
                        correlation_id[:8], service.host,
                        extra={**log_extra, "http.status_code": http_status, "error": True},
                    )
            else:
                root_span.set_status(Status(StatusCode.OK))
                if svc_log:
                    svc_log.info(
                        "Request received: %s session=%s correlation_id=%s host=%s",
                        operation.name, session_id[:8],
                        correlation_id[:8], service.host,
                        extra={**log_extra, "http.status_code": http_status},
                    )

            # --- Incident-injected transaction logs (inside active span → trace-log correlation) ---
            self._emit_incident_tx_logs(service_name, svc_log, log_extra)

            # --- Emit application-level custom metrics ---
            svc_attrs = {"service_name": service_name, "vertical": self.vertical_name, **req_ctx}
            prefix = self.env_prefix
            req_counter = self.instruments.get(f"{prefix}.app.requests_total")
            if req_counter:
                req_counter.add(1, attributes=svc_attrs)
            if should_error:
                err_counter = self.instruments.get(f"{prefix}.app.errors_total")
                if err_counter:
                    err_counter.add(1, attributes=svc_attrs)
            latency_hist = self.instruments.get(f"{prefix}.app.latency_ms")
            if latency_hist:
                latency_hist.record(latency_ms, attributes=svc_attrs)

            # --- Downstream spans within this service (db, cache) ---
            # Children are laid out sequentially inside the root's window.
            cursor_ns = start_ns + (end_ns - start_ns) // 50
            cursor_ns = self._generate_downstream_spans(
                tracer, svc_log, service, operation, log_extra,
                cursor_ns=cursor_ns, parent_end_ns=end_ns, req_ctx=req_ctx,
            )

            # --- Cross-service dependency calls ---
            for dependency in service.dependencies:
                if random.random() < dependency.probability:
                    cursor_ns = self._generate_cross_service_span(
                        caller_service=service,
                        dependency=dependency,
                        correlation_id=correlation_id,
                        cursor_ns=cursor_ns,
                        parent_end_ns=end_ns,
                        req_ctx=req_ctx,
                    )

            # Completion log
            if svc_log and not should_error:
                svc_log.info(
                    "Request completed: %s latency=%.1fms correlation_id=%s",
                    operation.name, latency_ms, correlation_id[:8],
                    extra={**log_extra, "latency_ms": latency_ms},
                )
        root_span.end(end_time=end_ns)

    def _emit_incident_tx_logs(
        self,
        service_name: str,
        svc_log: Optional[logging.Logger],
        log_extra: Dict[str, Any],
    ) -> None:
        """Emit transaction-level logs written by incident plugins into the active span.

        Plugins write to incident_state[name]["tx_logs"] — a list of dicts:
            service (str)  target service name
            level   (str)  "warning" | "error" | "info"
            message (str)  log message string
            extra   (dict) merged into log_extra
        Being called inside an active OTel span, LoggingHandler injects
        trace_id/span_id automatically, enabling Datadog trace-log correlation.
        """
        if not svc_log:
            return
        for incident_data in self.incident_state.values():
            for tx in incident_data.get("tx_logs", []):
                if tx.get("service") != service_name:
                    continue
                level = tx.get("level", "warning")
                msg = tx.get("message", "")
                extra = {**log_extra, **tx.get("extra", {})}
                getattr(svc_log, level, svc_log.warning)(msg, extra=extra)

    def _generate_downstream_spans(
        self,
        tracer,
        svc_log,
        service: ServiceProfile,
        operation: ServiceOperation,
        log_extra: Dict[str, Any],
        cursor_ns: int,
        parent_end_ns: int,
        req_ctx: Optional[Dict[str, str]] = None,
    ) -> int:
        """
        Generate downstream spans (db.query, cache.get) within the same
        service's tracer.  These show up as children of the root span and
        add realistic depth to traces.

        Spans are CLIENT kind (outbound calls to a datastore) and are laid
        out sequentially from ``cursor_ns`` inside the parent's window.
        Returns the advanced cursor.
        """
        templates = _DOWNSTREAM_TEMPLATES.get(service.language, [])
        for tmpl in templates:
            span_name = tmpl["name"]
            db_system = tmpl["system"]
            lat_min, lat_max = tmpl["latency_ms"]
            downstream_latency = random.uniform(lat_min, lat_max)
            span_start, span_end = _child_window(
                cursor_ns, parent_end_ns, downstream_latency
            )

            with tracer.start_as_current_span(
                span_name,
                kind=SpanKind.CLIENT,
                start_time=span_start,
                end_on_exit=False,
                attributes={
                    "db.system": db_system,
                    "db.operation": span_name.split(".")[1] if "." in span_name else "query",
                    "db.statement": f"SELECT ... /* {operation.name} */",
                    "peer.service": db_system,
                    **(req_ctx or {}),
                },
            ) as span:
                if svc_log:
                    svc_log.debug(
                        "%s %s latency=%.1fms",
                        span_name, db_system, downstream_latency,
                        extra={
                            **log_extra,
                            "db.system": db_system,
                            "db.latency_ms": downstream_latency,
                        },
                    )
            span.end(end_time=span_end)
            cursor_ns = span_end
        return cursor_ns

    def _generate_cross_service_span(
        self,
        caller_service: ServiceProfile,
        dependency: ServiceDependency,
        correlation_id: str,
        cursor_ns: int,
        parent_end_ns: int,
        req_ctx: Optional[Dict[str, str]] = None,
    ) -> int:
        """
        Generate a cross-service call: a CLIENT span on the caller's tracer
        wrapping a SERVER span on the TARGET service's tracer.

        This is the critical pattern for Datadog APM Service Map:
        the inbound span is created with the target service's TracerProvider,
        so it carries the target's service.name resource.  Because it shares
        the same trace_id (via OTel context propagation), Datadog draws an
        edge from caller → target on the Service Map.  The SERVER kind on the
        inbound span is what gives the target its own trace.* stats for the
        called operation. Returns the advanced cursor.
        """
        target_tracer = self.tracers.get(dependency.service)
        target_log = self.service_loggers.get(dependency.service)
        target_service = self.services.get(dependency.service)
        caller_tracer = self.tracers.get(caller_service.name)

        if target_tracer is None or caller_tracer is None:
            return cursor_ns

        target_host = target_service.host if target_service else "unknown"
        http_method = "POST" if "POST" in dependency.operation else "GET"
        http_route = _route_of(dependency.operation)

        # Target-side latency: the called operation's base latency, amplified
        # by any active cascade targeting that service.
        target_op = None
        if target_service:
            target_op = next(
                (op for op in target_service.operations if op.name == dependency.operation),
                None,
            )
        _, target_lat_mult = self._service_incident_multipliers(dependency.service)
        desired_ms = (target_op.latency_base_ms if target_op else 50.0) * target_lat_mult
        client_start, client_end = _child_window(cursor_ns, parent_end_ns, desired_ms)
        # Small network hop on each side of the server span.
        hop_ns = (client_end - client_start) // 50
        server_start, server_end = client_start + hop_ns, client_end - hop_ns

        with caller_tracer.start_as_current_span(
            dependency.operation,
            kind=SpanKind.CLIENT,
            start_time=client_start,
            end_on_exit=False,
            attributes={
                "http.method": http_method,
                "http.request.method": http_method,
                "http.route": http_route,
                "http.url": http_route,
                "url.path": http_route,
                "peer.service": dependency.service,
                "server.address": target_host,
                "demo.display_name": self.display_name,
                "env": "demo",
                **(req_ctx or {}),
            },
        ) as client_span:
            with target_tracer.start_as_current_span(
                dependency.operation,
                kind=SpanKind.SERVER,
                start_time=server_start,
                end_on_exit=False,
                attributes={
                    "http.method": http_method,
                    "http.request.method": http_method,
                    "http.route": http_route,
                    "http.url": http_route,
                    "url.path": http_route,
                    "http.status_code": 200,
                    "http.response.status_code": 200,
                    "demo.display_name": self.display_name,
                    "env": "demo",
                    **(req_ctx or {}),
                },
            ) as server_span:
                if target_log:
                    target_log.info(
                        "Inbound call from %s: %s correlation_id=%s host=%s",
                        caller_service.name, dependency.operation,
                        correlation_id[:8], target_host,
                        extra={
                            "service.name": dependency.service,
                            "host.name": target_host,
                            "env": "demo",
                            "demo.display_name": self.display_name,
                            "peer.service": caller_service.name,
                            "correlation.id": correlation_id,
                            "operation.name": dependency.operation,
                            **(req_ctx or {}),
                        },
                    )

                # Target service may also hit its own DB
                if target_service:
                    templates = _DOWNSTREAM_TEMPLATES.get(target_service.language, [])
                    if templates:
                        tmpl = random.choice(templates)
                        lat_min, lat_max = tmpl["latency_ms"]
                        db_start, db_end = _child_window(
                            server_start + hop_ns, server_end,
                            random.uniform(lat_min, lat_max),
                        )
                        with target_tracer.start_as_current_span(
                            tmpl["name"],
                            kind=SpanKind.CLIENT,
                            start_time=db_start,
                            end_on_exit=False,
                            attributes={
                                "db.system": tmpl["system"],
                                "db.operation": "query",
                                "peer.service": tmpl["system"],
                                **(req_ctx or {}),
                            },
                        ) as db_span:
                            pass  # Span exists for trace depth
                        db_span.end(end_time=db_end)
            server_span.end(end_time=server_end)
        client_span.end(end_time=client_end)
        return client_end

    # ------------------------------------------------------------------
    # Main loop
    # ------------------------------------------------------------------

    def run(self, interval_sec: float = 1.0) -> None:
        """
        Run the main simulator loop.

        Ticks at the specified interval with graceful shutdown on SIGINT.
        """
        def handle_shutdown(signum, frame):
            logger.info("Shutdown signal received, stopping simulator...")
            self._shutdown = True

        signal.signal(signal.SIGINT, handle_shutdown)
        signal.signal(signal.SIGTERM, handle_shutdown)

        logger.info(f"Starting simulator for vertical '{self.display_name}'")
        logger.info(f"Fleet size: {len(self.fleet)} devices, {len(self.services)} services")

        try:
            while not self._shutdown:
                tick_start = time.time()
                try:
                    self.tick()
                except Exception as e:
                    logger.error(f"Tick {self.tick_count} failed: {e}", exc_info=True)

                tick_duration = time.time() - tick_start
                sleep_time = max(0, interval_sec - tick_duration)
                if sleep_time > 0:
                    time.sleep(sleep_time)

                # Log progress periodically
                if self.tick_count % 60 == 0:
                    logger.info(
                        f"Tick {self.tick_count} "
                        f"(elapsed: {self.tick_count * interval_sec:.1f}s)"
                    )

        except KeyboardInterrupt:
            logger.info("Interrupted by user")
        finally:
            self.shutdown()

    def shutdown(self) -> None:
        """Gracefully shutdown the simulator and flush all OTel providers."""
        if self.llm_obs:
            try:
                self.llm_obs.shutdown()
            except Exception:
                pass
        if self.rum:
            try:
                self.rum.shutdown()
            except Exception:
                pass
        for mp in self.host_meter_providers:
            try:
                mp.shutdown()
            except Exception:
                pass
        shutdown_all(
            meter_provider=self.meter_provider,
            shared_processor=self.shared_processor,
            tracer_providers=self.tracer_providers,
            log_providers=self.log_providers,
        )
        logger.info(f"Simulator shutdown. Total ticks: {self.tick_count}")


@contextmanager
def simulator_context(config: Dict[str, Any], interval_sec: float = 1.0):
    """
    Context manager for running a simulator.

    Usage:
        config = load_vertical_config("healthcare")
        with simulator_context(config, interval_sec=1.0) as engine:
            engine.register_plugin(MyPlugin())

    Yields:
        SimulatorEngine instance.
    """
    engine = SimulatorEngine(config)
    try:
        yield engine
    finally:
        engine.shutdown()
