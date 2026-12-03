"""
OpenTelemetry helper for configuring metrics, traces, and logs exporters.

Follows the per-service provider pattern from the original sensing-hospital
demo: each application service gets its own TracerProvider and LoggerProvider
with a Resource that carries service.name, host.name, deployment.environment.name.
This enables:
  - Datadog APM Service Map (each span has the correct service resource)
  - Trace ↔ Log correlation (LoggingHandler auto-injects trace_id/span_id)
  - Host-level views (each service appears on its virtual host)

IoT device metrics use a single global MeterProvider since they represent
infrastructure, not application code.
"""

import logging
import os
import sys
from typing import Any, Callable, Dict, List, Optional, Tuple

from opentelemetry.sdk.resources import Resource
from opentelemetry.semconv.resource import ResourceAttributes

from opentelemetry.metrics import Observation
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.exporter.otlp.proto.grpc.metric_exporter import OTLPMetricExporter

from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter

# Logs SDK — handle both old and new import paths
try:
    from opentelemetry.sdk._logs import LoggerProvider, LoggingHandler
    from opentelemetry.sdk._logs.export import BatchLogRecordProcessor
    from opentelemetry.exporter.otlp.proto.grpc._log_exporter import OTLPLogExporter
except ImportError:
    from opentelemetry.sdk.logs import LoggerProvider, LoggingHandler
    from opentelemetry.sdk.logs.export import BatchLogRecordProcessor
    from opentelemetry.exporter.otlp.proto.grpc.log_exporter import OTLPLogExporter


logger = logging.getLogger(__name__)


def simulator_hostname(vertical_name: str) -> str:
    """
    Host for the simulator's device metrics, e.g. ``retail-simulator``.

    Without a resource host.name the collector stamps its DD_HOSTNAME fallback
    (a fixed WM host), so every vertical's device metrics land on
    ``wm-fleet-simulator``. Underscores are swapped for hyphens because the
    Datadog exporter rejects non-RFC1123 hostnames
    (``waste_management-simulator`` crashes it).
    """
    return f"{vertical_name.replace('_', '-')}-simulator"


def telemetry_export_enabled() -> bool:
    """
    Whether the simulator may export OTLP telemetry (and post LLM evals).

    False under pytest or with ``OTEL_SDK_DISABLED=true``. Tests build real
    ``SimulatorEngine``s, and the default endpoint ``localhost:4317`` is the
    live collector's published port, so before this guard every local test
    run shipped range-midpoint device metrics (flag rollout 50%, feed
    freshness 31 min, on every brand) into the demo org as ``retail-simulator``,
    tripping per-brand monitors and Bits investigations across all brands.
    """
    if os.getenv("OTEL_SDK_DISABLED", "").strip().lower() in ("1", "true", "yes"):
        return False
    return "pytest" not in sys.modules


def otlp_endpoint(endpoint: Optional[str] = None) -> str:
    """Explicit endpoint, else ``OTEL_EXPORTER_OTLP_ENDPOINT``, else localhost.
    An empty env var counts as unset (``os.getenv`` would return ``""``)."""
    return endpoint or os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT") or "localhost:4317"


def setup_global_meter(
    endpoint: Optional[str] = None,
    insecure: bool = True,
    vertical_name: str = "dd-demo-toolkit",
    host_attributes: Optional[Callable[[str], Dict[str, Any]]] = None,
) -> Tuple[MeterProvider, "Meter"]:
    """
    Set up the global MeterProvider for IoT device metrics.

    Device metrics don't carry a service.name resource — they represent
    infrastructure. The resource identifies the simulator itself, including
    its own host (see ``simulator_hostname``). ``host_attributes`` (host ->
    attrs) adds host-metadata attributes for that host (``host_infra`` only).

    Returns:
        Tuple of (meter_provider, meter)
    """
    host = simulator_hostname(vertical_name)
    resource = Resource.create({
        ResourceAttributes.SERVICE_NAME: f"{vertical_name}-simulator",
        ResourceAttributes.SERVICE_VERSION: "1.0.0",
        "deployment.environment.name": "demo",
        "host.name": host,
        "team": f"dd-demo-{vertical_name}",
        **(host_attributes(host) if host_attributes else {}),
    })

    metric_readers = []
    if telemetry_export_enabled():
        metric_exporter = OTLPMetricExporter(endpoint=otlp_endpoint(endpoint), insecure=insecure)
        metric_readers.append(PeriodicExportingMetricReader(
            metric_exporter,
            export_interval_millis=15_000,
        ))
    meter_provider = MeterProvider(resource=resource, metric_readers=metric_readers)
    meter = meter_provider.get_meter("dd-demo-toolkit")

    return meter_provider, meter


def setup_per_service_providers(
    services: List[Dict],
    endpoint: Optional[str] = None,
    insecure: bool = True,
    display_name: str = "Demo",
    vertical_name: str = "dd-demo-toolkit",
    host_attributes: Optional[Callable[[str], Dict[str, Any]]] = None,
) -> Tuple[
    Dict[str, "Tracer"],
    Dict[str, logging.Logger],
    "BatchSpanProcessor",
    List[TracerProvider],
    List[LoggerProvider],
]:
    """
    Create per-service TracerProvider and LoggerProvider instances.

    IMPORTANT: All providers share ONE exporter and ONE BatchSpanProcessor.
    Multiple gRPC connections (one per service) cause most connections to
    silently fail — only the last service would appear in APM. A shared
    exporter uses a single gRPC channel and correctly groups spans by
    their TracerProvider resource on export.

    Args:
        services: List of service config dicts, each with 'name', 'host',
                  'language', 'framework' fields.
        endpoint: OTLP gRPC endpoint.
        insecure: Whether to use insecure gRPC.
        display_name: Vertical display name for demo.display_name attribute.
        host_attributes: Optional ``host -> attrs`` merged into each service
                  resource (OS / CPU / IP host metadata, ``host_infra`` only).

    Returns:
        Tuple of:
        - tracers: Dict mapping service name → Tracer
        - service_loggers: Dict mapping service name → Python Logger (with OTel handler)
        - shared_processor: The BatchSpanProcessor (needed for shutdown)
        - tracer_providers: List of all TracerProviders (needed for shutdown)
        - log_providers: List of all LoggerProviders (needed for shutdown)
    """
    exporting = telemetry_export_enabled()
    endpoint = otlp_endpoint(endpoint)

    # Single shared exporter + processor (one gRPC connection).
    # Large queue to handle spans from all services + cross-service calls.
    # Not exporting (tests): providers carry no processor, so spans and logs
    # go nowhere unless a test attaches its own in-memory exporter.
    shared_processor = None
    if exporting:
        shared_exporter = OTLPSpanExporter(endpoint=endpoint, insecure=insecure)
        shared_processor = BatchSpanProcessor(
            shared_exporter,
            max_queue_size=8192,
            max_export_batch_size=512,
            schedule_delay_millis=1000,
        )

    tracers: Dict[str, object] = {}
    service_loggers: Dict[str, logging.Logger] = {}
    tracer_providers: List[TracerProvider] = []
    log_providers: List[LoggerProvider] = []

    for svc in services:
        svc_name = svc["name"]
        svc_host = svc.get("host", f"{svc_name}-host-01")

        # --- TracerProvider with per-service Resource ---
        resource = Resource.create({
            ResourceAttributes.SERVICE_NAME: svc_name,
            ResourceAttributes.SERVICE_VERSION: "1.0.0",
            "deployment.environment.name": "demo",
            "host.name": svc_host,
            "service.language": svc.get("language", "unknown"),
            "service.framework": svc.get("framework", "unknown"),
            "demo.display_name": display_name,
            "team": f"dd-demo-{vertical_name}",
            **(host_attributes(svc_host) if host_attributes else {}),
        })
        tp = TracerProvider(resource=resource)
        if shared_processor:
            tp.add_span_processor(shared_processor)
        tracer_providers.append(tp)
        tracers[svc_name] = tp.get_tracer(svc_name, "1.0.0")

        # --- LoggerProvider with same Resource (for trace-log correlation) ---
        log_provider = LoggerProvider(resource=resource)
        if exporting:
            log_exporter = OTLPLogExporter(endpoint=endpoint, insecure=insecure)
            log_provider.add_log_record_processor(BatchLogRecordProcessor(log_exporter))
        log_providers.append(log_provider)

        # Create a dedicated Python logger per service.
        # The LoggingHandler automatically injects trace_id/span_id from
        # the active span context, enabling Datadog trace ↔ log correlation.
        # Use a sanitized display_name as the logger namespace so logs
        # reflect the active vertical (e.g. "hospitality.service.reservations-portal")
        logger_ns = display_name.lower().replace(" ", "-")
        svc_logger = logging.getLogger(f"{logger_ns}.service.{svc_name}")
        svc_logger.setLevel(logging.DEBUG)
        handler = LoggingHandler(level=logging.DEBUG, logger_provider=log_provider)
        svc_logger.addHandler(handler)
        service_loggers[svc_name] = svc_logger

        logger.info(f"  Tracer + Logger created for service: {svc_name} (host: {svc_host})")

    return tracers, service_loggers, shared_processor, tracer_providers, log_providers


# hostmetrics-receiver instruments: counts and memory are non-monotonic sums,
# frequency is a gauge. The Datadog exporter reads these per resource into the
# host-info panel (Cores, Logical Processors, MHz).
_HOST_METADATA_SUMS = {
    "system.cpu.logical.count": "{cpu}",
    "system.cpu.physical.count": "{cpu}",
    "system.memory.limit": "By",
}


def setup_host_metadata_meters(
    hosts: Dict[str, Dict[str, Any]],
    metrics: Callable[[str], Dict[str, float]],
    endpoint: Optional[str] = None,
    insecure: bool = True,
    export_interval_millis: int = 60_000,
) -> List[MeterProvider]:
    """
    One MeterProvider per virtual host for the host-info CPU metrics.

    The panel's Cores / Logical Processors / MHz come from OTLP metrics on a
    resource with that host's ``host.name`` and ``datadog.host.use_as_metadata``,
    so they can't ride the REST ``system.*`` series or the shared device meter.
    All providers share ONE exporter (one gRPC channel, see
    ``setup_per_service_providers``); values are static, so a slow interval.

    Args:
        hosts: ``{host: resource attrs}`` (host.name is added).
        metrics: ``host -> {metric name: value}``.
    """
    exporter = None
    if telemetry_export_enabled():
        exporter = OTLPMetricExporter(endpoint=otlp_endpoint(endpoint), insecure=insecure)
    providers: List[MeterProvider] = []
    for host, attrs in hosts.items():
        resource = Resource.create({
            "deployment.environment.name": "demo",
            **attrs,
            "host.name": host,
        })
        readers = []
        if exporter:
            readers.append(PeriodicExportingMetricReader(
                exporter, export_interval_millis=export_interval_millis,
            ))
        mp = MeterProvider(resource=resource, metric_readers=readers)
        meter = mp.get_meter("dd-demo-toolkit.host")
        for name, value in metrics(host).items():
            cb = (lambda v: lambda _opts: [Observation(v)])(value)
            if name in _HOST_METADATA_SUMS:
                meter.create_observable_up_down_counter(
                    name, callbacks=[cb], unit=_HOST_METADATA_SUMS[name],
                )
            else:
                meter.create_observable_gauge(name, callbacks=[cb], unit="Hz")
        providers.append(mp)
    return providers


def shutdown_all(
    meter_provider: MeterProvider,
    shared_processor: Optional[BatchSpanProcessor],
    tracer_providers: List[TracerProvider],
    log_providers: List[LoggerProvider],
) -> None:
    """Gracefully shut down all OTel providers."""
    meter_provider.force_flush()
    if shared_processor:
        shared_processor.force_flush()
    for tp in tracer_providers:
        tp.force_flush()
    for lp in log_providers:
        lp.force_flush()
