"""Suite-wide guards that keep tests hermetic (see AGENTS.md)."""

import os

# Tests build real SimulatorEngines, and the live otel-collector publishes
# localhost:4317, so an exporting engine ships fake telemetry into the demo
# org. The engine already refuses to export under pytest
# (utils.otel.telemetry_export_enabled); as a backstop, any other OTLP
# exporter a test creates is pointed at a closed local port instead of the
# collector. (Not OTEL_SDK_DISABLED: that also no-ops the SDK providers that
# tests use with in-memory exporters.)
os.environ["OTEL_EXPORTER_OTLP_ENDPOINT"] = "127.0.0.1:9"
