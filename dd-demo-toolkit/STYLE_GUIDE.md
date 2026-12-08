# dd-demo-toolkit — Asset Style Guide & Best Practices

This document captures the conventions, gotchas, and Datadog API quirks
that future contributors (human or AI) **must** follow when authoring
dashboards, monitors, notebooks, SLOs, workflows, plugins, services, and
overlays for this toolkit.

Every rule below traces to a real bug we shipped and had to fix in
production demos. Read this BEFORE creating new assets.

---

## 1. Datadog query language pitfalls

These are the highest-bug-density rules. Get these wrong and your
widget shows "No data" or your monitor refuses to deploy.

### 1.1 Percentile aggregators (`p50:`, `p95:`, `p99:`) require BOTH a distribution metric AND percentile aggregations enabled in Datadog

This is a two-step gotcha that has wasted hours of debugging. Both
conditions must be true for `p95:` / `p99:` to return data:

**Step 1 — the metric must be a distribution.** Gauges and counters
never support percentiles. To make a metric a distribution:
1. Declare it as `type: histogram` in the vertical YAML so the engine
   creates an OTel histogram instrument and calls
   `instrument.record(value)`.
2. Confirm `otel-collector-config.yaml → exporters.datadog.metrics.histograms.mode = distributions`
   so the collector translates OTel histograms to Datadog's
   distribution metric type. (Already configured in this repo.)

**Step 2 — percentile aggregations must be enabled per-metric in
Datadog.** Even after Step 1, `p95:` / `p99:` queries return *no data*
until you enable percentile aggregations on the metric:
- UI: Metrics → Summary → click the metric → Edit → check
  "Include Percentile Aggregations" → Save.
- API: `POST /api/v2/metrics/<metric_name>/all-tags` won't do it; use
  `PUT /api/v1/metric/{name}` with `{"type": "distribution",
  "include_percentiles": true}` (or the equivalent
  `metricsApi.update_metric_metadata` SDK call).

| Metric type | Aggregators that work out of the box | Requires Datadog UI/API config? |
|-------------|--------------------------------------|----------------------------------|
| `gauge`     | `avg:`, `max:`, `min:`, `sum:`, `last:` | No |
| `counter`   | `sum:`, `count:` (with `.as_count()`) | No |
| `histogram` (→ DD distribution) | `count:`, `sum:`, `min:`, `max:`, `avg:` | No |
| `histogram` (→ DD distribution) | `p50:`, `p75:`, `p90:`, `p95:`, `p99:` | **Yes — must enable percentiles** |

**Default rule for sales-engineering demos: do NOT use percentile
aggregators in shipped dashboards / notebooks.** Use `avg:` and `max:`
on gauges and distributions alike. Reasons:
- Works in any Datadog org without per-metric configuration
- No "No data" surprise during a live demo
- `max:` is the more honest "worst-cabinet" view; `avg:` is the typical
- Adding a second formula (`max`) on the same chart gives the visual
  shape of a percentile band without the configuration tax

✅ For KPI scalars: `max:hospital.pyxis.dispense_latency_ms{...}`
✅ For timeseries: two formulas on one widget — `avg:` and `max:` —
   gives a band view and renders without configuration:
```json
"requests": [{
  "formulas": [{"formula": "avg"}, {"formula": "max", "alias": "max"}],
  "queries": [
    {"name": "avg", "query": "avg:hospital.pyxis.dispense_latency_ms{...} by {department}"},
    {"name": "max", "query": "max:hospital.pyxis.dispense_latency_ms{...} by {department}"}
  ],
  "response_format": "timeseries",
  "display_type": "line"
}]
```

❌ `p95:hospital.pyxis.dispense_latency_ms{...}` (gauge)
❌ `p99:hospital.app.latency_ms{...}` — even though `app.latency_ms`
   is a histogram, percentile queries silently return no data unless
   percentiles are enabled in Datadog UI/API.

**Real percentile queries (`p99:`, etc.) ARE supported** — but only
when both Step 1 and Step 2 are satisfied. If a customer-specific
demo needs them:
1. Confirm metric type is `histogram` in YAML.
2. After `dd-demo setup`, enable percentile aggregations in the
   Datadog Metrics Summary for each affected metric, OR script it via
   `PUT /api/v1/metric/{name}`.
3. Test the query in Metrics Explorer before relying on it in a
   dashboard.

### 1.2 `by {dim}` must come BEFORE `.as_count()`

This is non-obvious and the parser error message is unhelpful.

✅ `sum:hospital.pyxis.drawer_open_events_total{tags} by {device_id}.as_count()`
❌ `sum:hospital.pyxis.drawer_open_events_total{tags}.as_count() by {device_id}`

The wrong form produces:
```
Rule 'query_expr' matched in its entirety, but it didn't consume all
the text. The non-matching portion of the text begins with 'by {…}'
```

### 1.3 Monitor query alerts do not support logical operators (`||`, `&&`)

A single `query alert` monitor is one threshold. To express "out of
range" or compound conditions, use **two separate monitors** or a
**composite monitor** (`type: "composite"`).

✅ Two monitors:
```yaml
- name: "BACTEC Incubator Too Low"
  query: "avg(last_5m):avg:hospital.bactec.incubator_temp_celsius{...} by {device_id} < 34.8"
- name: "BACTEC Incubator Too High"
  query: "avg(last_5m):avg:hospital.bactec.incubator_temp_celsius{...} by {device_id} > 36.2"
```

❌ `query: "...< 34.8 || ...> 36.2"` — Datadog returns
`{"errors":["The value provided for parameter 'query' is invalid"]}`.

### 1.4 Scalar (`query_value`) widgets need an aggregator if the query has multiple time-bucket samples

Scalar widgets reduce a time series to one number. If you don't tell
Datadog *how* to reduce, results may be empty or surprising.

✅ With explicit aggregator:
```json
{"query": "sum:hospital.pyxis.dispense_events_total{...}.as_count()", "aggregator": "sum"}
{"query": "max:hospital.pyxis.dispense_latency_ms{...}", "aggregator": "max"}
{"query": "sum:hospital.device.online{...}", "aggregator": "last"}
```

`avg:` queries on gauges sometimes resolve without an explicit
aggregator, but always passing one is more reliable.

### 1.5 Notebook timeseries cells require `formulas:` on every request

Without `formulas`, the chart has no curve to render — even though the
query is valid. This was the cause of every "empty notebook" we shipped.

✅ Always:
```yaml
- attributes:
    definition:
      type: "timeseries"
      requests:
        - response_format: "timeseries"
          queries:
            - data_source: "metrics"
              name: "lag"
              query: "avg:hospital.pyxis.sync_lag_to_inventory_ms{...} by {device_id}"
          formulas:                       # ← do not omit
            - formula: "lag"
              alias: "Sync lag (ms)"
          display_type: "line"
  type: "notebook_cells"
```

For ratios/computed values, formulas reference multiple named queries:
```yaml
queries:
  - {name: "errs", query: "sum:hospital.app.errors_total{...}.as_count()"}
  - {name: "reqs", query: "sum:hospital.app.requests_total{...}.as_count()"}
formulas:
  - formula: "errs / reqs * 100"
    alias: "error %"
```

### 1.6 Datadog tags are case-normalized (lowercased) on storage

`device_manufacturer:BD` in the engine is stored and queried as
`device_manufacturer:bd` by Datadog. Most queries handle this
transparently, but **dashboard template variable defaults with
mixed-case literal values may not interpolate reliably**. If you need
to default-filter by manufacturer, prefer:

- Default `*` and let the user select from the dropdown, OR
- Hardcode the lowercase tag value directly into the query
  (`device_manufacturer:bd`) and skip the template variable.

When in doubt, omit the redundant template variable: filtering by
`device_type:pyxis_medstation` already implies `device_manufacturer:BD`
since Pyxis MedStation is BD-only.

### 1.7 Workflow descriptions have a 300-character limit

Datadog Workflow Automation API enforces this. Concise descriptions
(1–2 sentences) are required.

✅ "Self-heal for the BD Pyxis polling storm: clamps inventory poll rate
via pyxis-inventory-api admin, waits for sync-lag drain, verifies
dispense latency recovery, opens BD ticket."

❌ Multi-paragraph description with full incident narrative.

Put the narrative in the parent monitor's `message` field or a linked
notebook instead — those have generous limits.

### 1.8 Cases API status changes use `/status`, not `/close`

The Cases v2 API has several non-obvious quirks:

1. **`POST /api/v2/cases/{id}/close` does not exist.** Sending a request
   to that URL returns 404. Status changes go through the status endpoint:
   ```
   POST /api/v2/cases/{id}/status
   Body: {"data": {"type": "case", "attributes": {"status": "CLOSED"}}}
   ```
   Valid status values: `"OPEN"`, `"IN_PROGRESS"`, `"CLOSED"`.

2. **`PATCH /api/v2/cases/{id}` does not accept `status`.** PATCH only
   accepts `title`, `description`, and `priority`. Status transitions
   MUST go through `POST /api/v2/cases/{id}/status`.

3. **Archive body uses `"type": "case"` (SINGULAR)**, not `"cases"`:
   ```
   POST /api/v2/cases/{id}/archive
   Body: {"data": {"type": "case"}}
   ```
   The `type` field is inconsistently named across the API — the close
   endpoint uses `"case"` (singular) in attributes but the create
   endpoint also uses singular `"case"`. When in doubt, use singular.

4. **`list_cases` must be paginated.** The Cases API uses 1-indexed
   pages (`page[number]` starts at 1, not 0). Without pagination,
   teardown only sees the first page and misses older cases.

---

### 1.9 Every dashboard widget must show live data after `make up`

Dashboards with empty charts ruin live demos. Every metric query in every
dashboard must use a metric the simulator actually emits.

**Rule**: all metric names in a dashboard must start with the parent
vertical's `env_prefix` (from `verticals/<v>/config.yaml`). Overlay
dashboards inherit the parent vertical's prefix.

| Vertical | `env_prefix` | Dashboard metrics must start with |
|----------|-------------|-----------------------------------|
| finance | finserv | `finserv.` |
| healthcare | hospital | `hospital.` |
| hospitality | hospitality | `hospitality.` |
| insurance | insurer | `insurer.` |
| manufacturing | mfg | `mfg.` |

**Common violations to avoid**:

1. **`otelcol.*` metrics are valid — but only because the OTel Collector is
   in the stack.** The `dd-demo-otel-collector` container runs in every
   `make up` session and is configured in `otel-collector-config.yaml` to
   export its own self-telemetry (spans exported, refused spans, CPU, memory)
   via a `prometheus` receiver → Datadog pipeline. `otelcol.*` is the only
   approved platform-prefix exception to the env_prefix rule. Do not add
   other non-env_prefix namespaces without a corresponding service in
   docker-compose.

   **`otelcol.*` metric names do NOT carry a `_total` suffix** (as of
   collector v0.87+). The correct names are:

   | Metric | NOT |
   |--------|-----|
   | `otelcol_exporter_sent_spans` | ~~`otelcol_exporter_sent_spans_total`~~ |
   | `otelcol_exporter_sent_metric_points` | ~~`otelcol_exporter_sent_metric_points_total`~~ |
   | `otelcol_receiver_accepted_spans` | ~~`otelcol_receiver_accepted_spans_total`~~ |
   | `otelcol_receiver_refused_spans` | ~~`otelcol_receiver_refused_spans_total`~~ |
   | `otelcol_process_cpu_seconds` | ~~`otelcol_process_cpu_seconds_total`~~ |
   | `otelcol_processor_batch_batch_size_trigger_send` | ~~`otelcol_processor_batch_batch_size_trigger_send_total`~~ |

   Verify the exact name anytime the collector image is upgraded:
   `docker exec dd-demo-otel-collector curl localhost:8888/metrics` (or
   use a sidecar: `docker run --rm --network container:dd-demo-otel-collector alpine sh -c "apk add -q curl && curl -s http://localhost:8888/metrics"`)

2. **`system.*` / `docker.*` / `kubernetes.*`** — require a Datadog Agent
   sidecar; not available in the demo simulator.

3. **`{env_prefix}.app.*` for device-category widgets** — the `.app.*`
   namespace is emitted by named services (e.g. `service_name:mobile-banking-api`),
   not by device simulators (e.g. `device_type:authorization_switch`). Match
   the metric namespace to the device type.

**Automated enforcement**:
- `make test` → `tests/test_dashboard_query_coverage.py` — static, no
  credentials required; fails on any metric that doesn't match env_prefix.
- `make validate-live` → `tests/test_dashboard_live_data.py` — live Datadog
  API check; fails if any metric has zero data points in the past hour.
  Run this after `make up` to confirm the simulator is emitting every
  metric referenced in every dashboard.

### 1.10 Host-tags API (`PUT /api/v1/tags/hosts/{host}`) `source` must be a recognized value

When attaching host-level tags (e.g. for API-submitted synthetic hosts like the
waste-management fleet), the `source` query param must be one of Datadog's known
tag sources (`user`, `chef`, `puppet`, `aws`, …). An arbitrary label fails:

```
404 - {"errors":["Provided source does not exist"]}
```

❌ `update_host_tags(host, tags, source="wm-fleet")`
✅ `update_host_tags(host, tags)` — defaults to `source="user"`, the correct
   source for tags set programmatically via the API. The failure is silent if
   your caller swallows the 404 (symptom: host objects show no tags even though
   metric-level tags query fine).

**Related — submitting synthetic hosts via the metrics API:** `POST /api/v2/series`
with `resources:[{name:<host>, type:"host"}]` *does* register the name as a real
infrastructure host object (verified: 94/96 trucks appeared in the host inventory
within ~2 min). The host tag values, however, come from the host-tags API above —
not from the metric tags — so both calls are needed for the Host Map page to
group/filter by them.

### 1.11 The engine emits `device_model` — NOT `model`. Split `by {device_model}`.

The simulator tags every device metric with a fixed attribute set
(`_emit_device_metrics`): `device_id`, `device_type`, `device_manufacturer`,
**`device_model`**, `device_firmware`, `category`, `battery_powered`, plus the
`locations.dimensions` keys (e.g. `metro`, `plant`), plus `service` if set.
There is **no `model` tag** — the device config's `model:` field surfaces as
`device_model:`.

So a widget/monitor that groups `by {model}` (or filters `{model:…}`) returns
**no groups** — an empty per-model split that looks like a rendering bug.

✅ `avg:wm.agent_eval.f1_score{device_type:agent_eval_node} by {device_model}`
❌ `avg:wm.agent_eval.f1_score{device_type:agent_eval_node} by {model}` (empty)

Verify a new vertical's dashboard/monitor tags against the real emitted set by
building the engine in-process and inspecting the attributes passed to the
instruments — the 34-query cross-check used for `waste_management` caught this.
**Known latent bug:** the EY overlay (`finance/overlays/ey`) still splits
`by {model}`; its scorecard/monitors don't actually split per model until
changed to `device_model`.

Service metrics (`{env_prefix}.app.requests_total` / `.errors_total` /
`.latency_ms`, emitted by the `services:` block) carry `service_name` instead —
filter those with `{service_name:…}`.

### 1.12 OTel resource attributes never become host tags; agentless verticals need `host_infra`

The simulator stamps `team:dd-demo-<vertical>` as an OTel **resource attribute**.
The Datadog exporter puts it on spans, logs and metrics, but **not on the host
object**. A service's `host:` (e.g. `pos-gw-01`) shows up in the Infrastructure
List because of trace `host.name`, but with no Agent behind it the host has no
tags and no `system.*` metrics. Symptom (retail, 2026-12-03): the Teams filter
`team:dd-demo-retail` said "No hosts found", and the CPU column was blank.

✅ For a vertical with no Agent, set `host_infra: {enabled: true}` in
   `config.yaml`. `simulator/host_infra.py` then PUTs `team`/`vertical`/`env`/
   `service` host tags (§1.10) and submits the Agent's core `system.*` set
   (cpu user/system/iowait/idle/num_cores, load 1/5/15 + norm, mem, disk, net,
   io) for each service host plus `<vertical>-simulator`. The Infrastructure
   List's CPU / IOWait / Load columns read `system.cpu.idle`,
   `system.cpu.iowait` and `system.load.norm.15`: with only `cpu.user` and
   `load.1` the hosts API returns `cpu: null` (retail, 2026-12-03).
❌ Sending `system.mem.total/used/usable` in bytes. The Agent sends them in
   **MiB** and Datadog scales them x1024² for display (the metadata unit says
   "byte"), so a 16 GiB host read as 16 PiB. Send MiB.
✅ The host-info panel (OS, CPU model, cores, IP) is host **metadata**, not
   metrics. host_infra verticals stamp `datadog.host.use_as_metadata: true`,
   `os.description`, `host.cpu.*` and `host.ip` on their service resources and
   send `system.cpu.logical.count` / `physical.count` / `frequency` as OTLP
   metrics per host (`utils/otel.setup_host_metadata_meters`). Processes,
   containers and integrations still need a real Agent.
❌ Expecting `team`, or any other OTel resource attribute, to filter hosts in the
   Infrastructure List.

The simulator also needs resolved keys: its compose `environment:` passes
`DD_API_KEY`/`DD_APP_KEY` from `op run`, because `env_file: .env` alone hands
the container `op://` literals (CLAUDE.md §0.5). Host-tag search can lag the
tags API by a few minutes after the first PUT.

### 1.13 APM service pages need the Datadog Connector, SERVER spans, real durations, and `http.route`

The APM service page (Service Summary, Resources, latency/error charts, Service
Map) is built from `trace.*` stats, not from raw spans. Two separate things
have to be right, or the page reads **"No data for this scope"** while the
same spans still show up in Trace Explorer:

1. **The collector must run the Datadog Connector.** Since collector-contrib
   v0.95 the `datadog` *exporter* no longer computes trace metrics, and we run
   `otel/opentelemetry-collector-contrib:latest`. `otel-collector-config.yaml`
   wires `datadog/connector` as a traces-pipeline exporter and as the receiver
   of a `metrics/apm-stats` pipeline. Don't remove it. The collector's startup
   log says so in one line: "Trace metrics are now disabled in the Datadog
   Exporter by default".
2. **Spans must be shaped for stats.** Stats come from top-level spans, and
   with `compute_top_level_by_span_kind: true` (set on both the connector and
   the exporter) that means `SpanKind.SERVER` / CONSUMER. Any code that emits
   service spans (`simulator/engine.py`, a `docker/` sidecar) must:
   - open the entry span with `kind=SpanKind.SERVER`, outbound calls (HTTP to
     another service, db/cache) with `kind=SpanKind.CLIENT`, and the target side
     of a cross-service call as SERVER on the *target's* tracer. An OTel span
     opened with no `kind=` is INTERNAL;
   - pass explicit `start_time` / `end_time` (`end_on_exit=False` +
     `span.end(end_time=…)`). A span that just opens and closes lasts
     microseconds, so APM latency reads ~0ms;
   - set `http.request.method` + `http.route`. The exporter builds the resource
     name from those, and without a route every resource collapses to
     `POST` / `GET` (`span_name_as_resource_name` is deprecated in 0.15x).

To check in the org, query the stats directly. They should grow every tick:
`sum:trace.http.server.request.hits{service:<name>} by {resource_name}.as_count()`.
Don't rely on the tag-filtered metric listing (`/api/v2/metrics?filter[tags]=`),
which lagged by more than 10 minutes when this was verified.
Regression tests: `tests/test_simulator_apm_spans.py`.

### 1.14 NDM (`snmp.*`) metrics: use `.rate` for throughput, filter on instance tags

The `retail-network` profile puts real devices in Network Device Monitoring
(`docker/retail_network`). Two traps when querying them:

1. Profiles mark interface octets/packets `monotonic_count_and_rate`, so the
   agent emits BOTH `snmp.ifHCInOctets` (count per check run) and
   `snmp.ifHCInOctets.rate` (bytes/s). Throughput widgets use `.rate`.
   Columns with no `metric_type` (e.g. `snmp.fgVpnTunEntInOctets`) are already
   rates under the bare name.
2. Since agent 7.80 the device identity tags (`snmp_device`, `snmp_profile`,
   `device_vendor`, ...) are not on the metric; the agent sends
   `dd.internal.resource:ndm_device:...` and Datadog enriches it. Filter and
   split on the tags set per instance in the agent config (`brand`, `region`,
   `category`, `team`, `device_hostname`). To pick out one device role, use a
   vendor metric only that role emits (`snmp.fgSysCpuUsage` = FortiGates).

TimeTicks values (`snapmirrorLag`, `upsAdvBatteryRunTimeRemaining`) arrive raw
in 1/100 s: divide by 6000 for minutes.

---

## 2. Tag standards (strict)

### 2.1 Auto-injected — never add to YAML manually
- `vertical:<vertical-name>`
- `dd-demo-toolkit:true`

### 2.2 Reusable keys (use existing values; new VALUES are fine, new KEYS are not)
- `team:<role>` — `biomed`, `pharmacy-systems`, `digital-health`, `integration`, `operations`, `facilities`, `clinical-systems`
- `incident_domain:<value>` — e.g. `network-to-device`, `pharmacy-automation`. New value? Fine. New *key*? Don't.
- `signal_chain:<position-name>` — `1-root-cause`, `2-leading-indicator`, `3-symptom`, `4-cascade`, `5-recovery`
- `safety:<level>` — `patient-safety`, `life-safety`
- `compliance:<framework>` — `hipaa`, `dea`, `fda-510k`, `dscsa`
- `audience:<role>` — `executive`, `nursing`, `pharmacy`
- `workflow:<purpose>` — `alert-management`, `auto-remediation`, `compliance-audit`
- `workflow-type:<kind>` — `auto-remediation`, `escalation`, `notification`

### 2.3 Engine-emitted query dimensions (use freely in queries)
`device_id`, `device_type`, `device_manufacturer`, `device_model`,
`device_firmware`, `device_category` (often as `category`),
`battery_powered`, `floor`, `wing`, `department`, `service_name`.

### 2.4 ❌ Do NOT invent these keys
- `sub_vertical:` — overlays are identified by `device_manufacturer:` and/or `incident_domain:` values, not by a new key
- `customer:` — same reason
- `overlay:` — same reason
- `env:` — already handled by Datadog's standard `env` tag
- `severity:` — Datadog has a built-in `priority` field on monitors

### 2.5 Discoverability rule
If you can't filter for a resource using only the keys above, redesign.
Don't add a new key to make filtering easier.

### 2.6 Teardown identification per resource type

Not every Datadog API supports arbitrary tag keys. The table below
documents how each resource manager identifies toolkit-managed resources
at teardown time. **If you add a new resource type, follow the pattern
for its API or pick the closest equivalent.**

| Resource | Identified by | Reason for approach |
|---|---|---|
| Dashboards | `[dd-demo-toolkit:{vertical}]` marker in description | List API does not return tags |
| Monitors | `vertical:{v}` + `dd-demo-toolkit:true` tags | Full tag support |
| Notebooks | Name match against `notebooks.yaml` | API enforces a platform-wide tag-key allowlist; `vertical` and `dd-demo-toolkit` are not on it — injecting them returns 400 |
| SLOs | `vertical:{v}` + `dd-demo-toolkit:true` tags | Full tag support |
| Workflows | `vertical:{v}` + `dd-demo-toolkit:true` tags (server-side filter) | Full tag support |
| Incidents | `vertical:{v}` + `dd-demo-toolkit:true` tags (server-side filter) | Full tag support |
| Cases | Title match against `cases.yaml` | List response does not expose tags; Case Management Project team ownership is set via `data.attributes.team_uuid` (a string UUID) in both `POST /api/v2/cases/projects` (create) and `PATCH /api/v2/cases/projects/{id}` (update). **Do not use `relationships.team`** — the API silently ignores it. `_ensure_project` looks up the team UUID by handle (`dd-demo-{vertical}`) and sets it automatically on every `make setup`. |
| Services | N/A — deregistration not supported by the API | Datadog Service Catalog has no delete/deregister endpoint |
| SDS Groups | `[dd-demo-toolkit:vertical:{v}]` marker appended to description | SDS group GET response does not include tags; the manager appends the marker at deploy time so `sds.yaml` descriptions stay clean |
| SDS Rules | `vertical:{v}` + `dd-demo-toolkit:true` tags | Full tag support; tags appear in rule GET response |

For name/title-based resources (notebooks, cases): the manager loads the
vertical's YAML at teardown time and deletes any API object whose
name/title exactly matches a configured entry. This means **renaming a
resource in YAML without a corresponding teardown first will orphan the
old copy** — always teardown before renaming.

---

## 3. Metric naming convention

```
{env_prefix}.<domain>.<metric_name>
```

- `env_prefix` is declared in `verticals/<v>/config.yaml → vertical.env_prefix` (e.g. `hospital`, `finance`, `factory`).
- `domain` groups metrics by area: `device.*` (cross-device-type health), `network.*` (network infra), `app.*` (application/service metrics), plus device-specific domains like `pump.*`, `pyxis.*`, `bactec.*`, `bed.*`.
- Counter metrics MUST end in `_total` (Prometheus convention; the engine treats them appropriately).
- Gauge metrics use suffixed units: `_pct`, `_ms`, `_sec`, `_celsius`, `_dbm`, `_count`, `_pct`, `_ratio`.

✅ `hospital.pyxis.sync_lag_to_inventory_ms` (gauge, ms)
✅ `hospital.pyxis.dispense_events_total` (counter)
❌ `hospital.dispense_latency` (no domain, no unit)
❌ `pyxis_dispense_count` (no prefix, no `_total`)

When adding metrics to an overlay, **reuse the base vertical's prefix**.
Overlays don't get their own metric namespace — they ride the base one.

---

## 4. Dashboard authoring conventions

### 4.1 Layout pattern
1. **Header note** — full width, vivid_blue, 1–2 lines describing scope
2. **KPI strip** — 6 `query_value` widgets, 2 wide × 2 tall, total width 12
3. **Root-cause lane** — colored note divider (yellow), 2 wide timeseries
4. **Leading-indicator / Symptom lane** — divider (vivid_orange), 2 wide timeseries
5. **Mechanics / Compliance** — neutral divider (white), 3-up smaller widgets
6. **Cascade trace** — divider (vivid_purple), service-level latency/error widgets
7. **Health (CPU/Memory/Disk/Battery)** — 4 small timeseries side-by-side
8. **Sub-fleet** — additional manufacturer/device coverage if applicable

### 4.2 Widget patterns

**KPI scalar (`query_value`):**
```json
{
  "title": "<descriptive>",
  "type": "query_value",
  "requests": [{
    "formulas": [{"formula": "query1"}],
    "queries": [{
      "data_source": "metrics",
      "name": "query1",
      "query": "<aggregator>:<metric>{<filters>}",
      "aggregator": "<sum|avg|max|min|last>"
    }],
    "response_format": "scalar",
    "conditional_formats": [
      {"comparator": ">", "value": <crit>, "palette": "white_on_red"},
      {"comparator": ">", "value": <warn>, "palette": "white_on_yellow"},
      {"comparator": "<=", "value": <warn>, "palette": "white_on_green"}
    ]
  }],
  "autoscale": true,
  "precision": 0
}
```

**Timeseries:**
```json
{
  "title": "<metric description with unit>",
  "type": "timeseries",
  "show_legend": true,
  "requests": [{
    "formulas": [{"formula": "query1"}],
    "queries": [{
      "data_source": "metrics",
      "name": "query1",
      "query": "<aggregator>:<metric>{<filters>} by {<dim>}"
    }],
    "response_format": "timeseries",
    "display_type": "line"   // or "bars" for counts, "area" for cumulative
  }],
  "markers": [
    {"value": "y = <threshold>", "display_type": "error dashed", "label": "Critical"}
  ]
}
```

### 4.2b Dashboard widget — queries/formulas format requires `response_format`

The Datadog dashboard API validates timeseries requests against `anyOf` schemas:
- **Legacy format**: `{"q": "<metric>", "display_type": "line"}`
- **New format**: `{"queries": [...], "formulas": [...], "response_format": "timeseries"}`

A request that has `queries` but is **missing `response_format`** matches neither schema
and is rejected with `is not valid under any of the given schemas`. This is a silent
schema mismatch — the error message doesn't say "missing response_format".

✅ Minimal single-query timeseries request:
```json
{
  "queries": [{"data_source": "metrics", "name": "query1", "query": "avg:metric{tag}"}],
  "response_format": "timeseries",
  "display_type": "line"
}
```

✅ With explicit formula (needed for multi-query or aliasing):
```json
{
  "queries": [{"data_source": "metrics", "name": "query1", "query": "avg:metric{tag}"}],
  "formulas": [{"formula": "query1", "display_type": "line"}],
  "response_format": "timeseries"
}
```

❌ Missing `response_format` — rejected by API despite having `queries` and `display_type`:
```json
{
  "queries": [...],
  "display_type": "line",
  "on_right_yaxis": false
}
```

**Also**: `on_right_yaxis` at the request root is a legacy field; omit it in new-format requests
(its default is `false`, so removing it has no effect).

### 4.2c `query_value` widgets do not support `suffix`

The `suffix` field is **not** in the Datadog `query_value` widget schema and causes a 400.
Use `custom_unit` (for a unit label after the number) or `unit` (auto) instead, or omit it.

❌ `"suffix": "%"` — API returns 400 Invalid widget definition.
✅ `"custom_unit": "%"` — or omit if the metric name implies the unit.

### 4.2d Dashboard top-level `tags` only accepts keys `team` and `ai`

The dashboard `tags` field is **not** an arbitrary tag list. Putting the
toolkit's usual markers there fails the whole create:

```
400 - {"errors":["Invalid tag format. Valid tag keys are: team, ai."]}
```

❌ `"tags": ["dd-demo-toolkit:true", "vertical:waste_management", "service:wm-fleet"]`
✅ `"tags": []` — and identify the dashboard for teardown via the
   `[dd-demo-toolkit:<vertical>]` marker in the **description** (§2.6). This is
   *why* §2.6 uses the description marker for dashboards — the API rejects the
   tag keys teardown would otherwise filter on. Metric-level tags (metro,
   service, …) still work fine inside widget *queries*; this restriction is
   only on the dashboard object's own `tags` field.

### 4.3 Template variables
Always include at least:
```json
[
  {"name": "floor", "prefix": "floor", "default": "*"},
  {"name": "wing", "prefix": "wing", "default": "*"},
  {"name": "department", "prefix": "department", "default": "*"}
]
```
Do not add `manufacturer` or `device_type` template vars unless the
dashboard genuinely needs to be retargeted across them. Hardcoded
filters in the queries are clearer for purpose-built dashboards.

**Every `$var` in a query must be a defined template variable.** Datadog
sends an undefined `$region` as the literal tag `$region`, which matches
nothing, so the widget silently renders empty. There is no deploy error.
The retail Security dashboard shipped with `$region` in all 17 queries but
only a `brand` variable, and every widget was blank. `dd-demo validate`
flags this as DDD008.

**Multi-tenant verticals keep tenants apart (retail `brand`).** Every widget
splits `by {brand}`, follows `$brand`, or says it is an all-brands or shared
view in its title or its section header ("all brands", "shared by all
brands"). Monitors group `by {brand,...}` unless the source has no brand by
design, or per-brand volume is too thin to alert on (the service-wide
checkout-service error ratio). Single-instance devices (`count: 1`) would otherwise round-robin onto
the first brand, so shared ones need `location: {brand: null}` (the retail
`rec_eval_node` was stamped `brand:ann-taylor` this way). Enforced by
`tests/test_retail_brand_separation.py`.

### 4.4 Layout type
Always `"layout_type": "ordered"` and `"reflow_type": "fixed"`. The
engine teardown matches dashboards by description marker
(`[dd-demo-toolkit:<vertical>]`) — **don't remove or modify the
description** beyond appending narrative.

---

## 5. Monitor authoring conventions

### 5.1 Naming
- Format: `[Vertical] Domain Name` or `[Vertical/Sub] Domain Name`
  - `[Healthcare] WiFi Channel Utilization Critical`
  - `[Healthcare/BD] Pyxis Inventory Poll-Rate Storm`

### 5.2 Required tags (in YAML — `vertical:` and `dd-demo-toolkit:` are auto-added)
- `team:<role>` (existing values only)
- `incident_domain:<value>` if part of a cascade narrative
- `signal_chain:<position-name>` if part of a cascade narrative
- `safety:<level>` if patient/life-safety relevant
- `compliance:<framework>` if regulatory

### 5.3 Priority
- **1** — safety, SLO breach, life-safety, immediate action required
- **2** — warning, operational impact, action within hours
- **3** — informational, trending issue
- **4–5** — diagnostic, baseline drift

### 5.4 Message guidelines
- Lead with an emoji for visual scan: 🚨 critical, ⚠️ warning, 🔋 battery, 📡 network, 🌡️ temp, 💊 pharmacy, 🤖 robotics, 🔥 service error, 🐢 latency, ⏱ stale, 👥 multi-user workflow, 📈 throughput
- One sentence: WHAT happened, WHERE (use template vars like `{{floor.name}}`).
- Optional second clause: pointer to upstream/downstream signal to investigate.

✅ "🚨 Pyxis dispense p95 latency >2.5s on Floor {{floor.name}} {{wing.name}} {{department.name}}. Nurses experiencing delays at the cabinet. Check upstream sync lag and pharmacy-ehr-bridge."

### 5.5 Query construction
- Use `avg(last_5m):` or `sum(last_5m):` time aggregator — match window to phenomenon (5m for transients, 15m for trends).
- `by {dim}` clause for per-entity alerting (one alert per cabinet vs. fleet-wide).
- Single-direction threshold only. For range checks, two monitors.
- For ratio thresholds: `sum:errors / sum:requests * 100 > 5` — always include `* 100` if expressing as %.

### 5.6 Synthetics monitors cannot be deleted via the monitor API

Datadog auto-creates a backing **monitor** for every Synthetics test, with
`type: "synthetics alert"`. If the Synthetics test is tagged
`dd-demo-toolkit:true` (as the sensing-hospital synthetics are), its monitor
inherits those tags and gets swept up by `MonitorManager.teardown`'s tag
filter — but `DELETE /api/v1/monitor/{id}` rejects it:

```
400 - {"errors":["Monitor (...) is a Synthetics monitor and can only be deleted in Synthetics"]}
```

Every `dd-demo setup --clean` / `teardown` therefore logged an ERROR per
Synthetics monitor. **Fix (2026-06-30):** `MonitorManager.teardown` now skips
monitors with `type == "synthetics alert"` (helper `_is_synthetics_monitor`)
and tracks them under `total_skipped` / `skipped_synthetics_ids` rather than
attempting the delete. A defensive `except` also downgrades the 400 to a skip
if the list payload ever omits `type`. Synthetics tests (and their monitors)
are owned and torn down via the **Synthetics API** — the sensing-hospital
synthetics manager (`docker/sensing_hospital/synthetics/manage_synthetics.py`),
not the monitor manager.

Takeaway when adding a resource manager that deletes by tag: a tag filter can
match resources owned by *another* Datadog subsystem (Synthetics, SLOs,
CI tests). Filter by resource sub-type and skip what your API can't delete.

---

## 6. SLO conventions

```yaml
- name: "<Service or Workflow> Availability"
  description: "<one sentence: what does this protect, why does it matter>"
  type: metric
  target: <99.9 | 99.5 | 95.0>
  timeframe: "30d"   # 7d, 30d, 90d
  query:
    numerator: "sum:<good_events>.as_count()"
    denominator: "sum:<all_events>.as_count()"
  tags:
    - "team:<role>"
    - "incident_domain:<value>"  # if part of a cascade
```

- Targets: `99.9` for tier-1 services, `99.5` for fleet uptime, `95.0` for SLA-style workflows.
  Then check them against real data: set each target from the SLI's 7-day actual
  in the demo org, below a healthy baseline. A target the demo misses every day
  (retail's old 99% web checkout ran at ~98.4%) reads as broken, not as a story.
- Numerator/denominator both as counts (`.as_count()`).
- Don't create SLOs without an aligned monitor — SLOs are for tracking; monitors are for alerting.
  A count SLO gets one from the SLO manager: `burn_rate_alert: {threshold, long_window,
  short_window, priority, name, message}` creates a `slo alert` monitor on the new SLO's
  ID with the SLO's tags (`${slo_name}` fills in the SLO's name). SLO teardown deletes
  those alerts first, so none is left pointing at a deleted SLO.

**One SLO per brand (or any location value): `matrices:` + `for_each:`.**

```yaml
matrices:
  brand:
    - {brand: loft, brand_name: "LOFT"}
slos:
  - name: "${brand_name}: Checkout API Success ≥ 95%"
    for_each: brand          # one copy per row; ${key} takes the row's value
    tags: ["brand:${brand}", ...]
```

Use it whenever the source splits by brand (retail): each brand then has its own
error budget, burn-rate alert and `brand:` tag to filter the SLO list on. Shared
sources stay one SLO and say so ("All Brands: ...").

**Latency and gauges: time-slice SLOs, never percentiles.**

```yaml
  - type: time_slice
    time_slice:
      query: "avg:rum.measure.view.largest_contentful_paint{service:loft-storefront}"
      formula: "query1 / 1000000"   # ns -> ms; arithmetic goes in the formula
      comparator: "<"               # < <= > >=
      threshold: 2500
      query_interval_seconds: 300   # 60 or 300
```

The SLI is the share of slices that meet the threshold; missing data counts as
uptime, so a quiet brand doesn't burn. `max:`/`min:` across a brand's regions
makes one bad region enough to fail the slice. Units: `rum.measure.*` and
`vercel.functions.duration` are nanoseconds, `trace.*` durations are seconds.
OTel-ingested simulator services have `trace.http.server.request.hits/errors`
but no duration distribution, so they get availability SLOs only.

---

## 7. Workflow conventions

> **Before authoring or editing any workflow YAML, read
> [WORKFLOW_ACTIONS.md](WORKFLOW_ACTIONS.md).** It captures the canonical
> Datadog Workflow Automation payload shape, the verified-action-ID
> catalog, and the discovery procedure for unknown actions. Every rule
> there traces to a real 400 / silent-no-op bug. The summary in this
> section is a quick reference, not a substitute.

### 7.1 Structure
```yaml
- name: "[Vertical] <Action> <Object>"
  description: "<≤300 chars>"
  trigger:
    type: monitor
    monitor_tags:
      - "incident_domain:<value>"
      - "signal_chain:1-root-cause"
  steps:
    - name: gather_context        # always first
      type: datadog_query
    - name: <action>              # the actual remediation
      type: http_request
    - name: wait_for_<state>      # let the system settle
      type: sleep
    - name: verify_<state>        # confirm the action worked
      type: datadog_query
    - name: notify_<channel>      # always last
      type: slack_message
  tags:
    - "team:<role>"
    - "incident_domain:<value>"
    - "workflow-type:auto-remediation"
```

### 7.2 Step types in use
- `datadog_query` — read metrics
- `http_request` — call external API (with `{{vault.<token>}}` for secrets)
- `slack_message` — notify
- `datadog_incident` — declare incident
- `sleep` — wait
- `condition` — branch on values
- `datadog_case` — create/update case

### 7.3 Bind monitors by tags; Datadog triggers by `@workflow-<handle>`
Names change. Tags are stable. Declare the binding with `monitor_tags`, but
know what it compiles to: Datadog's `monitorTrigger` cannot select monitors
by tag (it only takes `rateLimit`). A monitor starts a workflow when its
message mentions `@workflow-<handle>`. At deploy the toolkit sets the spec
`handle` (YAML `handle:` or a slug of the name) and appends that mention to
every monitor in the same `monitors.yaml` carrying **all** the trigger's
`monitor_tags`. So:
- Make sure at least one monitor carries every tag in `monitor_tags`, or the
  workflow never runs. Don't hand-write `@workflow-` mentions in monitor
  YAML; the deploy adds them (once).
- The mention fires on every notification (alert, warn and recovery).
- Monitors from an older deploy have no mention and will not start the
  workflow until redeployed or edited.

### 7.3a Scope multi-brand workflows to the alerting brand
When a monitor is grouped `by {brand}` (or any tenant-like key), set
`scope_by: brand` on its workflow so each run reads only the brand that
alerted, and name the brand in every message
(`{{ Steps.resolve_brand.data.label }}`). Never let one brand's alert
produce a fleet-wide summary. See WORKFLOW_ACTIONS.md rule 3c.

### 7.4 Action IDs
Every YAML `type:` must resolve to a Datadog-registered `actionId` or
Datadog rejects the entire workflow create (`400 spec is invalid`).
The toolkit's `_TYPE_TO_ACTION_ID` map (in
`dd_demo_toolkit/resources/workflows.py`) only contains verified IDs;
unknown types fall through to no-op so deploys never break.

To add a new action type: see "How to discover a new action ID" in
[WORKFLOW_ACTIONS.md](WORKFLOW_ACTIONS.md) — fastest path is the
Datadog UI "Edit JSON Spec" trick (~30s).

### 7.5 Step connections use `outboundEdges` objects
Not `outEdges`, not a list of strings. The manager builds these
automatically (sequential wiring); override per-step with `out_edges:`
in YAML for non-linear flows. Details in WORKFLOW_ACTIONS.md.

---

## 8. Notebook conventions

### 8.1 Structure
1. Markdown header — symptom report, diagnostic gap statement
2. Step 1: Confirm symptom (timeseries with markers)
3. Step 2: Rule out the obvious-but-wrong lane (cabinet/device-level health)
4. Step 3: Walk upstream (root-cause-adjacent metrics with markers showing thresholds)
5. Step 4: Confirm upstream service is choking (error rate, latency)
6. Step 5: Disambiguation table — show why this story is NOT another cascade
7. Step 6: Remediation timeline (poll rate / sync lag / latency on one chart)
8. **ROI / Business Impact** section (see §8.4)
9. Follow-ups list

### 8.2 Time range
`time_range: "1h"` for live demos, `"4h"` for post-mortems, `"1d"` for trend analyses.
Valid `live_span` values: `1m, 5m, 10m, 15m, 30m, 1h, 4h, 1d, 2d, 1w, 1mo, 3mo, 6mo, 1y, alert`.

### 8.3 Every timeseries cell needs `formulas`
See §1.5. This is the #1 cause of empty notebooks.

### 8.3b Every timeseries cell must include `show_legend: true`
Set `show_legend: true` at the widget definition level (peer of `type` and `requests`) for all timeseries cells. Without it the legend is hidden by default, making multi-series charts unreadable in demos.

```yaml
definition:
  type: timeseries
  show_legend: true
  requests: [...]
```

### 8.4b Notebook `type` valid values
`postmortem, runbook, investigation, documentation, report, workspace, threat_hunting`.
Any other value (e.g. `executive_report`) causes a 400 API error on create.

### 8.4c Notebook `name` is capped at 80 characters
`POST /api/v1/notebooks` rejects a longer name outright:

```
400 {"errors":["API input validation failed: {'name': ['Length must be between 0 and 80.']}"]}
```

**Emoji count as more than one character.** A leading `🛰️` is two, so a title
that looks comfortably short can still overflow. Keep names under ~72 to leave
headroom.

This bites hardest when deriving one overlay from another — prefixing an
existing 71-char AdventHealth notebook name with `Ascension ` pushed all three
Ascension notebooks to 81-83 and every one of them 400'd at deploy. When you
copy an overlay, re-measure the names.

Validator: `DDN006` (error).

### 8.4 ROI section requirements (customer-facing notebooks)
Required sub-sections:
- **What just happened, in operations terms** — fleet size, durations
- **Per-incident ROI table** — manual MTTR vs. automated MTTR with quantified deltas (nurse-minutes, doses, dollars)
- **Annualized scaling table** — single hospital → regional → national
- **Strategic value beyond direct labor** — sentinel-event prevention, compliance ($/avoided), retention/HCAHPS, vendor leverage
- **Bottom line** — one sentence on payback

Use real industry numbers where possible: nurse loaded cost ~$70/hr,
biomed/IT ~$110/hr, sentinel event $200K–$1M, RN turnover $40K–$80K.

---

## 9. Plugin authoring conventions

### 9.1 Subclass and required methods
```python
from dd_demo_toolkit.simulator.plugins import IncidentPlugin

class MyIncidentCascade(IncidentPlugin):
    def __init__(self): ...
    def on_tick(self, tick_count, fleet, engine): ...
    def get_incident_name(self) -> str: ...
    def reset(self) -> None: ...   # optional but recommended
```

### 9.2 Phase model (4 phases recommended)
1. **drift_up** / **ramp_up** — slow-rising root-cause metric only
2. **saturated** / **upstream_saturation** — leading-indicator metrics climb
3. **outage** / **impact** — user-visible symptoms peak
4. **recovering** — workflow remediation, signals decay

Each phase 6–12 ticks (~2–3 minutes at 15s/tick).

### 9.3 Bifurcation rules (CRITICAL for AI-driven RCA)
When adding a new plugin, it must be **disjoint from every existing
plugin in the same vertical** along all four axes:

1. **Spatial** — different floor + wing + department
2. **Metric namespace** — zero metric overlap (use sub-domain like `pyxis.*` if needed)
3. **`incident_domain` tag** — different value
4. **Temporal** — initial idle ≥ 50 ticks more than other plugins; inter-event idle ≥ 30 ticks more

Document the disjointness in the plugin's docstring as a 4-row table
(see `bd_pyxis_outage.py`).

### 9.4 State publication
Always write phase to `engine.incident_state[<plugin_key>]` so other
subsystems and dashboards can read it:
```python
engine.incident_state[<plugin_key>] = {
    "phase": phase,
    "phase_tick": phase_tick,
    "incident_domain": "<your-domain>",
    "signal_chain_root": "<short-name>",
    "department": ..., "floor": ..., "wing": ...,
}
```

### 9.5 Device mutation helper
Support both `DeviceProfile` (dataclass) and `dict` device shapes:
```python
def _set_state(self, device, metric, value):
    state = getattr(device, "state", None)
    if state is None and isinstance(device, dict):
        state = device.setdefault("state", {})
    if state is not None:
        state[metric] = value
```

### 9.6 Plugin values are CLAMPED to the metric's config `range` — and scaled by `environment_scale`

Two engine mechanics bite plugin authors and broke the agribusiness demo
before its first live deploy (both traced here so nobody re-debugs them):

1. **Clamp.** `_update_device` runs *after* your plugin every tick and clamps
   each metric to its `config.yaml` `range: [lo, hi]`. So a plugin that sets
   `feed_age = 480` on a metric declared `range: [2, 28]` emits **28**, not
   480 — and every cascade phase that exceeds the range pins to the same
   ceiling, flattening ramp→degraded→outage into one plateau. **Widen the
   `range` of any metric your plugin drives to cover its full excursion.** The
   normal-phase look is anchored by your baseline-hold, not by the max, so a
   wide max doesn't make idle traffic look anomalous.
2. **Scale.** `_emit_device_metrics` multiplies every emitted value by
   `environment_scale[<env>]`. A non-1.0 scale (e.g. `production: 3.0`)
   silently multiplies gauges your monitors/dashboards/notebooks compare in
   real units — pushing percentages past 100% and tripping thresholds at
   baseline. If your thresholds and plugin values are authored in real units,
   keep `environment_scale` at **1.0** (the finance vertical's 3.0 only works
   because it uses a `{baseline, jitter}` schema whose thresholds were tuned
   around it — don't copy that block into a real-units vertical).

Verify both with a headless harness before trusting a cascade: build the
plugin's device list, run N ticks, apply `clamp(state + drift, range) * scale`,
and assert each phase's *emitted* min/max lands where the narrative needs it.

### 9.7 Driving application metrics (`app.*`) from a cascade — `app_impact`

By default a plugin only moves *device* metrics; the application signals
(`{prefix}.app.errors_total` / `.latency_ms` and the trace error rate) come
from each service's static `operation.error_rate`/latency in
`_generate_service_trace`. To make a cascade also degrade the revenue apps it
impacts (so app-error/latency monitors and SLOs actually move), publish an
optional `app_impact` map in your `incident_state` entry:

```python
engine.incident_state[<plugin_key>]["app_impact"] = {
    "frm-pricing-platform": {"error_mult": 9.0, "latency_mult": 2.8},
    "bunge-mobile-bff":     {"error_mult": 12.0, "latency_mult": 1.8},
}
```

The engine's `_service_incident_multipliers` reads it and multiplies that
service's trace error-probability and latency. Scale the multipliers by a
phase-intensity (0 during the silent ramp window, peak at outage, decaying in
recovery) so the app symptom *lags* the root cause — that ordering is what
makes the RCA/Watchdog story credible. Multipliers compose across concurrent
incidents; absent the key it's a complete no-op. Because trace volume is ~1/tick
per service, prefer **rate-based** app-error monitors
(`sum:errors / sum:requests * 100`) over absolute counts, and remember
`app.*` metrics carry only `service_name` (no `region`) — don't `by {region}`.

### 9.8 Plugins that hand state to a sidecar write to `/cascade-state` — the image must own it

Plugins that drive a real container (identity-proxy heap leak, the DBM worker,
the retail storefront) publish a phase file on the shared `cascade-state`
volume. The simulator runs as uid 1000 (`simulator`), but until 2026-12-02 the
image never created `/cascade-state`, so Docker created the named volume
**root-owned** and every plugin write failed silently (`Permission denied`,
swallowed at debug level). The sidecar just saw "normal" forever.

Fixed in the `Dockerfile` (`mkdir -p /cascade-state && chown simulator`), which
makes a *fresh* volume inherit the right owner. A volume created before the fix
keeps root ownership. Repair it once:
`docker run --rm --user root -v dd-demo-toolkit_cascade-state:/cascade-state --entrypoint chown dd-demo-toolkit-simulator:latest 1000:1000 /cascade-state`.
Write state files atomically (`tmp` + `os.replace`) and no-op when the
directory is absent so tests stay hermetic.

---

## 10. Sub-vertical overlay rules

### 10.1 Hard constraints
- Do NOT modify the base vertical's `vertical:` block (name, env_prefix, display_name).
- Do NOT change the metric namespace prefix.
- Do NOT introduce new tag KEYS — only new VALUES under existing keys.
- Do NOT fork base resources to "tweak" them — extend with new resources instead.

### 10.2 Layout
```
verticals/<base>/
  overlays/
    <sub>.yaml                # additive simulator config
    <sub>/
      monitors.yaml
      dashboards/*.json
      notebooks.yaml
      slos.yaml
      services.yaml
      workflows.yaml
      cases.yaml
      plugins/*.py
```

### 10.3 Identification
Overlays are identified at query/filter time by:
- `device_manufacturer:<BD|Medtronic|Stryker|...>`
- `incident_domain:<pharmacy-automation|cardiac-monitoring|...>`
- `device_type:<pyxis_medstation|...>`

NOT by `sub_vertical:` or `customer:` — those keys do not exist.

### 10.4 Lifecycle
Overlay resources tag with the BASE vertical's `vertical:<base>` so a
single `dd-demo teardown --vertical <base>` removes both. There is no
overlay-only teardown.

---

## 11. Pre-commit checklist (run before adding a new asset)

- [ ] Metric names follow `{prefix}.<domain>.<name>` format with units in the suffix
- [ ] Counter metrics end in `_total`
- [ ] No new tag KEYS introduced (only values under existing keys)
- [ ] Datadog query syntax: `by {dim}` before `.as_count()`
- [ ] No `p95:`/`p99:` on gauge metrics
- [ ] No `||` / `&&` in monitor query alert queries
- [ ] All notebook timeseries cells have `formulas:` populated
- [ ] All scalar widgets have `aggregator:` set explicitly
- [ ] No `suffix:` field on `query_value` widgets (use `custom_unit:` or omit)
- [ ] Dashboard timeseries requests using `queries:` have `response_format: "timeseries"` and no legacy `on_right_yaxis` at root
- [ ] Dashboard top-level `tags` is `[]` (only `team`/`ai` keys are accepted; teardown IDs by the `[dd-demo-toolkit:<vertical>]` description marker — §4.2d)
- [ ] SLO metric queries use `.as_count()` on both numerator and denominator
- [ ] Every count SLO has a `burn_rate_alert`; per-brand sources use `for_each` (one SLO per brand)
- [ ] Notebook `type:` is one of: `postmortem, runbook, investigation, documentation, report, workspace, threat_hunting`
- [ ] **Edits under `verticals/` or `dd_demo_toolkit/` need NO `make build`** — those dirs are bind-mounted read-only into the `setup`/`simulator`/`teardown` containers (editable install at `/app`), so `make setup`, the UI Deploy button, and the simulator read your current files live. Just re-run `make setup` (or restart the simulator to reload plugins/config). `make build` is only for dependency / `Dockerfile` / `docker/`-sidecar changes. (Pre-2026-06-22 these were baked-only; that's why stale-deploy guidance existed — it no longer applies.)
- [ ] Workflow descriptions ≤ 300 characters
- [ ] If adding a plugin: disjoint from existing plugins along all 4 axes (spatial, namespace, incident_domain, temporal)
- [ ] If customer-facing notebook: includes ROI / Business Impact section
- [ ] Resource type validates with `dd-demo setup --vertical <v> --dry-run`
- [ ] If adding SDS resources: group create uses `/api/v2/sensitive-data-scanner/config/groups` (not `/config/scanning-groups`) and the payload must include `relationships.configuration.data.id` (the root config ID from GET). No fingerprinting — the SDS v2 API is stateless.

---

## 12. Where to look when something breaks

| Symptom | Likely cause | Where to check |
|---------|--------------|----------------|
| Widget shows "No data" | Wrong aggregator on metric type, or template var interpolation issue | §1.1, §1.6 |
| Notebook chart empty | Missing `formulas:` | §1.5 |
| Monitor 400 on deploy | `\|\|` operator, or unknown metric | §1.3, §5.5 |
| Dashboard 400 on deploy | `by {dim}.as_count()` order, or invalid query | §1.2 |
| Workflow 400 "description exceeds 300" | Description too long | §1.7 |
| AI/Bits SRE pulls in unrelated cascade signal | Plugin not bifurcated | §9.3 |
| Teardown leaves orphans | Wrong tagging, missing `dd-demo-toolkit:true` | `CLAUDE.md` §4 |
| Overlay deploy uses wrong vertical name | `vertical_name=` not threaded through manager | `CLAUDE.md` §6.6 |

---

## 13. Living document

When you hit a new bug class — *file the fix here* before closing the
ticket. The whole point of this document is that future contributors
shouldn't repeat the same investigation.

Last updated: 2026-07-27 (`device_model` vs `model` grouping — §1.11; caught building the waste_management vertical, also affects the EY overlay). Earlier 2026-07-26 (dashboard `tags` key allowlist — §4.2d; host-tags API `source` — §1.10; verified live against the waste-management fleet). Previously: 2026-06-03 (dashboard data coverage — §1.9; cases API quirks — §1.8).
