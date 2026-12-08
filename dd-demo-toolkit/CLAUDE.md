# CLAUDE.md — dd-demo-toolkit

Project notes, assumptions, and scope boundaries captured by Claude while
working in this repository. Keep this file in sync when the project structure
or conventions change.

---

## 0. ⚠️ Read this before authoring any new asset

**Before** creating, editing, or deploying any dashboard, monitor,
notebook, SLO, workflow, plugin, service, or sub-vertical overlay,
read **[STYLE_GUIDE.md](STYLE_GUIDE.md)** in this directory.

It captures the Datadog query gotchas, tag standards, naming
conventions, layout patterns, and bifurcation rules that have caused
production demo bugs in the past. Following it is not optional —
every rule traces to a real bug.

Quick-reference index for the highest-bug-density rules:

- **§1.1** Percentile aggregators (`p95:`, `p99:`) only work on histogram metrics, not gauges.
- **§1.2** `by {dim}` must come BEFORE `.as_count()`, never after.
- **§1.3** Monitor query alerts do NOT support `||` / `&&`. Split into two monitors.
- **§1.5** Notebook timeseries cells require `formulas:` on every request, or the chart renders empty.
- **§1.7** Workflow descriptions have a 300-character limit.
- **§2** Tag standards: never invent new tag keys. Use existing values under existing keys.
- **§7** Workflows: **before authoring any workflow YAML, read [WORKFLOW_ACTIONS.md](WORKFLOW_ACTIONS.md).** Unknown `actionId` → Datadog 400; the verified-ID catalog and discovery procedure live in that doc.
- **§9.3** New plugins must be 4-axis disjoint from existing plugins (spatial, namespace, incident_domain, temporal).
- **§11** Pre-commit checklist before adding any asset.

When you fix a new class of bug, **add the rule to STYLE_GUIDE.md
before closing the work** — the whole point of the document is that
future contributors don't repeat the same investigation.

---

## 0.5 ⚠️ Secret-handling policy (do not regress)

`.env` in this repo holds **op:// references**, not plain Datadog API/APP
keys. Real secrets live in 1Password and are resolved into short-lived
process env vars by `op run --env-file=.env --`, wired into every
Make target that hits Datadog. See the top-level README §
"Handling secrets" for the user-facing flow.

When editing this project, do **not**:

- write plain `DD_API_KEY=<32-hex>` style values into `.env.template` or
  any committed config — only `op://<vault>/<item>/<field>` references;
- add `env_file: .env` to a docker-compose service that consumes
  `DD_API_KEY` or `DD_APP_KEY` (it'd inject the `op://...` literal into
  the container). Use `environment: - DD_API_KEY=${DD_API_KEY:?...}` so
  the compose shell-env path is taken instead. The shell env is
  populated by `op run` inside the Make targets;
- remove the `check-op` dependency from Make targets that hit Datadog —
  it's the only thing that produces a useful error when `op` is missing
  or the user isn't signed in;
- write a plain secret to `.env` from the UI (`env_manager.py` rejects
  this on purpose — keep that rejection in place).

The UI's `env_manager.SECRET_KEYS` and the docker-compose `:?` failure
messages are the user-facing surface for this policy; if you add a new
toolkit secret, update both.

---

## 0.6 UI-first architecture — `make ui` is the front door (build to this)

The web UI (`make ui`, served by `dd_demo_toolkit_ui/`) is the **single
SE-facing entry point**. A Sales Engineer should be able to do everything —
preflight, configure, validate, deploy, tear down, check status, see product
coverage, browse/scaffold overlays — without leaving the browser, and
`make ui` is the only command they ever need to type.

The `dd-demo` CLI is **not** the SE path. It is (a) the importable engine the
UI calls in-process and (b) the interface for CI and the power-user ~20–30% who
author overlays. Keep that split when extending the toolkit:

- **Build new SE-facing capability UI-first.** Every feature ships a UI surface
  (a `server.py` endpoint + a control in `static/`), not a CLI-only command.
- **Implement CLI subcommands as importable functions** so `server.py` can call
  the same code in-process for fast/read-only work (reuse the `run_in_executor`
  pattern already in `server.py`) instead of shelling out to `dd-demo`. The CLI
  command stays a thin wrapper over the function.
- **`make ui` runs preflight, then launches.** The other ~50 Make targets are
  "advanced / CI" — keep them working, but they are not the documented SE path.
  A new SE-facing action must be reachable *in the UI*, not only as a target.
- The loopback-only bind, `.env` secret masking, and `.gitignore` guard in the
  UI are part of this front door — don't regress them (see §0.5).

When you add a capability and can't yet give it a full UI surface, record the
gap in `GA_ROADMAP.md` (the capability→UI audit) so it's tracked, not forgotten.

---

## 1. Project Scope

`dd-demo-toolkit` is a config-driven Datadog demo framework for Sales
Engineers. Each subdirectory under `verticals/` is a self-contained industry
scenario with:

- `config.yaml` — fleet (devices, metrics, ranges), services, locations
- `services.yaml` — Service Catalog entries
- `monitors.yaml` — alert rules
- `slos.yaml` — service-level objectives
- `dashboards.yaml` + `dashboards/*.json` — YAML-defined dashboards plus
  direct-JSON dashboards
- `notebooks.yaml` — investigation notebooks / RCA narratives
- `workflows.yaml` — self-healing & notification workflows
- `incidents.yaml` — scripted incident entries for the Datadog Incidents app
- `cases.yaml` — case-management entries
- `plugins/*.py` — `IncidentPlugin` subclasses that choreograph simulated
  failures in real time

Verticals are discovered dynamically by the CLI (`dd-demo list`,
`dd-demo setup --vertical <name>`) by scanning `verticals/`. There is **no
central registry** — adding or renaming a directory is sufficient to
register or rename a vertical.

Currently shipped verticals: `agribusiness`, `finance`, `healthcare`,
`hospitality` (formerly `hilton`), `insurance`, `manufacturing`, `oilgas`,
`retail` (multi-brand omnichannel; KnitWell Group flagship), `waste_management`.

Discovery is dynamic, so this list is documentation only — but the CI validate
matrix (`.github/workflows/ci.yml`) *is* hardcoded, and a vertical missing from
it is never validated. Update both when adding one.

---

## 2. Conventions

### Metric namespace
Metrics are namespaced by vertical prefix (e.g. `healthcare.*`,
`finance.*`, `hospitality.*`). The prefix is declared in
`config.yaml → vertical.env_prefix` and is used literally in all metric
names across YAML and JSON resources. **Renaming a vertical therefore
requires a coordinated rename of every occurrence of the namespace.**

### Tags
Every resource is tagged with:

- `vertical:<name>` — for cleanup / filtering
- `dd-demo-toolkit:true` — identifies toolkit-managed resources

Incident cascades and narrative chains additionally use
`incident_domain:*` and `signal_chain:*` tags.

### Location dimensions
`config.yaml → locations.dimensions` defines the Cartesian product of
location tags attached to every device (e.g. `property_type`, `region`).
Plugin code indexes devices by these dimensions; renaming location values
also requires matching updates in plugins and dashboard queries.

### Per-request dimensions (2026-12-03)
Shared platform services can carry a location dimension per request:
`config.yaml -> traces.request_dimensions: [brand]` makes every simulated trace
pick a value, stamped on all its spans, logs and `{prefix}.app.*` metrics
(`engine._request_context`). Errors an incident's `app_impact` causes take the
incident's own value (e.g. its `brand`). Retail opts in so APM splits by brand;
other verticals are unchanged. Tests: `tests/test_simulator_request_brand.py`.

### Plugins
- Must subclass `dd_demo_toolkit.simulator.plugins.IncidentPlugin`.
- Are discovered by file-system scan of `verticals/<name>/plugins/*.py`.
- Mutate `device.state[<metric_name>]` each tick; the engine reads those
  values when publishing to OTel.
- **Shared plugins are opt-in (2026-12-03).** `verticals/_shared/plugins/*.py`
  load only for verticals that list them by module stem in
  `config.yaml → shared_plugins:` (default empty). Today only `healthcare`
  opts into `identity_proxy_heap_leak`, which drives the `identity-proxy-jvm`
  container in the `mock-app` compose profile. Before this, every shared
  plugin ran for every vertical (the retail simulator ran the identity-proxy
  leak against a stack it never starts). Overlays inherit the base list.
  Tests: `tests/test_shared_plugins_opt_in.py`.

---

## 3. Hospitality Vertical — Assumptions & Transformation Notes

The `hospitality` vertical was renamed from `hilton` on 2026-04-16. The goal
was to keep the simulation topology and story intact while removing
Hilton-specific branding, so the vertical is reusable for any
hospitality-industry prospect.

### 3.1 Directory rename
`verticals/hilton/` → `verticals/hospitality/`

### 3.2 Metric namespace rename
`hilton.*` → `hospitality.*`
(applied across config, services, monitors, SLOs, workflows, dashboards,
notebooks, plugins, and core simulator modules that emit these metrics).

### 3.3 Env prefix
`config.yaml → vertical.env_prefix: hilton` → `hospitality`
`config.yaml → vertical.name: hilton` → `hospitality`
`config.yaml → vertical.display_name: "Hilton Smart Hotel Demo"` →
`"Smart Hospitality Demo"`

### 3.4 Brand / property-type genericization
The `property_type` location dimension previously carried Hilton brand
names. It now uses tier-based generics, preserving the luxury → select
tiering that drives some dashboard filters:

| Before (Hilton brand) | After (generic tier) |
|-----------------------|----------------------|
| Waldorf Astoria       | Luxury Collection    |
| Conrad                | Premium Resort       |
| Hilton Hotels         | Full Service         |
| DoubleTree            | Upscale Select       |
| Hampton               | Select Service       |
| Hilton Garden Inn     | Extended Stay        |

Snake-case forms used in workflow / notebook / dashboard queries follow:

| Before                | After                |
|-----------------------|----------------------|
| `waldorf_astoria`     | `luxury_collection`  |
| `conrad`              | `premium_resort`     |
| `hilton_hotels`       | `full_service`       |
| `doubletree`          | `upscale_select`     |
| `hampton`             | `select_service`     |
| `hilton_garden_inn`   | `extended_stay`      |

The primary incident target (`Hilton Garden Inn APAC`) is now
`Extended Stay APAC`. The secondary incident target
(`Waldorf Astoria APAC`) is now `Luxury Collection APAC`.

### 3.5 Service / brand-term genericization

| Before                       | After                          |
|------------------------------|--------------------------------|
| `hilton-com` (service)       | `reservations-portal`          |
| "Hilton.com" (display)       | "Reservations Portal"          |
| "Hilton Honors" / "Honors"   | "Guest Loyalty Program" / "Loyalty" |
| `hilton-honors` (id form)    | `guest-loyalty`                |
| `hilton-ai-stay-planner`     | `ai-stay-planner`              |
| `demo.display_name: "Hilton"`| `"Hospitality"`                |
| `hilton.service-now.com`     | `hospitality.service-now.com`  |
| `edge-mgmt.hilton.com`       | `edge-mgmt.hospitality.demo`   |
| `payments.hilton.com`        | `payments.hospitality.demo`    |

All other service names already used generic terms and were unchanged:
`property-engagement-platform`, `connected-room-service`,
`revenue-management-engine`, `servicenow-integration`,
`loyalty-rewards-api`, `guest-wifi-portal`.

### 3.6 Core simulator modules touched

Two modules in `dd_demo_toolkit/simulator/` contained hardcoded Hilton
branding and, although loaded unconditionally by the engine for every
vertical, realistically only make sense in the hospitality demo:

- `simulator/rum.py` — RUM (Real User Monitoring) submitter. Emits
  `hospitality.rum.*` metrics (formerly `hilton.rum.*`), view titles,
  property types, and loyalty tiers. Page titles / flow narratives were
  made brand-neutral.
- `simulator/llm_obs.py` — LLM Observability submitter for the AI stay
  planner. Prompt templates, RAG docs, and span attributes were rewritten
  to drop Hilton-specific property names and phrasing. `ml_app` renamed
  to `ai-stay-planner`.
- `utils/otel.py` — lone docstring comment updated.

### 3.7 Things intentionally NOT changed

- The overall incident topology, phase timing, and narrative (WiFi client
  overload → IoT gateway cascade → guest-experience impact → self-healing
  via Meraki API). Only the location labels and branding changed.
- Other verticals (`finance`, `healthcare`, `insurance`,
  `manufacturing`) — out of scope.
- Dashboard widget layouts, chart types, and formula structures.
- SLO targets, monitor thresholds, and time windows.
- Plugin phase durations and metric drift behaviour.
- The fact that `rum.py` and `llm_obs.py` are loaded globally by the
  engine; they still emit `hospitality.*` metrics for every vertical.
  Fixing that coupling is a broader refactor and was left out.

---

## 4. Cleanup / teardown fix (2026-04-16)

Demo users reported that "many monitors and notebooks survive each run".
Root cause lived in `dd_demo_toolkit/utils/dd_api.py`:

- `list_monitors()` and `list_notebooks()` (and `list_dashboards()`) made a
  single `GET` request and returned only the first page of the Datadog
  API response. The teardown managers filter the returned list client-
  side by the `vertical:<name>` tag, so any resource past page 1 was
  invisible to teardown and survived indefinitely. Every subsequent
  deploy created a new batch, compounding the problem.
- `list_monitors(tag=...)` also incorrectly sent the tag as the `name`
  query parameter (which filters by monitor name, not by tag). The
  correct parameter on `/api/v1/monitor` is `monitor_tags`.

Fix:

- `list_monitors()` now pages via `page` + `page_size=1000` (the max),
  accepts both list-shaped and dict-shaped API responses, and returns
  `{"monitors": [<all pages>]}`.
- `list_notebooks()` now pages via `start` + `count=100` (the max) and
  returns `{"data": [<all pages>], ...}`.
- `list_dashboards()` now pages via `start` + `count=100` and returns
  `{"dashboards": [<all pages>], ...}`.
- `list_monitors(tag=...)` now sends `monitor_tags` (the correct
  parameter). The call-site in `MonitorManager.teardown` doesn't
  currently use `tag`, but the latent bug is now fixed.

All three loops terminate when they receive a short (< page_size) page,
with a defensive extra empty request when the total is an exact
multiple of the page size.

Scope-limits on this fix: `list_workflows`, `list_incidents`, and
`list_cases` also lack pagination but use *server-side* tag filters and
(per the demo scenarios) stay well below the default page. They were
left alone to keep this change focused on the reported symptom. Same
for `list_slos` (default `limit=1000`).

Verification: `/sessions/intelligent-nifty-babbage/verify_pagination.py`
exercises all three endpoints plus `MonitorManager.teardown` and
`NotebookManager.teardown` against fake paged responses — confirming
that 2,500 monitors and 350 notebooks are all deleted (not just the
first page).

---

## 5. `--all-verticals` teardown (2026-04-16)

Follow-up to the pagination fix. Users also need a way to nuke *every*
toolkit-managed resource — not just those tagged for the single vertical
named in the `.env`. Common reason: orphans from a renamed vertical
(e.g. `vertical:hilton` resources that remain after the rename to
`hospitality`) are invisible to `teardown --vertical hospitality`.

New flag:

    dd-demo teardown --all-verticals            # prompt + confirm
    dd-demo teardown --all-verticals --dry-run  # safe preview
    dd-demo teardown --all-verticals --force    # no prompt (CI)

Semantics:

- `--vertical` is now optional; exactly one of `--vertical <name>` or
  `--all-verticals` is required (CLI rejects both / neither with
  exit 2).
- In all-verticals mode, `cmd_teardown` passes `vertical_name=None`
  through to each resource manager.
- Each manager branches on `vertical_name is None` and filters by the
  universal toolkit marker rather than the vertical tag:
    - monitors / notebooks / SLOs → `dd-demo-toolkit:true` in tags
    - dashboards → description contains `[dd-demo-toolkit:` (any
      vertical, since dashboards API doesn't return tags)
    - workflows → server-side `list_workflows(tag_filter="dd-demo-toolkit:true")`
    - incidents → `list_incidents(query="teams:dd-demo-* AND state:(active OR stable)")`
      (see §5b; incidents have no tags)
    - cases → client-side filter on `dd-demo-toolkit:true` in the case's
      `attributes.tags`
    - services → still a no-op (Datadog API doesn't support
      deregistration)

Safety: any resource without the `dd-demo-toolkit:true` marker
(or the `[dd-demo-toolkit:` description marker for dashboards) is
never touched — customer-owned monitors / dashboards / etc. are
invisible to the sweep. Confirmed by the verification script.

Verification: `/sessions/intelligent-nifty-babbage/verify_all_verticals.py`
simulates a mixed-ownership Datadog environment (hospitality +
healthcare toolkit resources + a renamed-hilton orphan + an
untagged customer monitor) and confirms the sweep deletes exactly
the toolkit resources (including orphans) and nothing else.

---

## 5b. Incident teardown scoping (2026-12-03)

`list_incidents` used `GET /api/v2/incidents` with a `filter` param that
endpoint ignores (it only pages), so teardown got the first page of **every
incident in the org** and tried to resolve them all. The resolve PATCH sent a
top-level `status` attribute, which the API also ignores. And incidents have
no tags: the create payload's `tags` was dropped, and `tag:` in an incident
search query is a 400.

Fix (`utils/dd_api.py`, `resources/incidents.py`):

- `list_incidents(query)` calls `GET /api/v2/incidents/search?query=...`
  (paged by `page[size]`/`page[offset]`) and unwraps
  `data.attributes.incidents[].data`.
- Toolkit incidents are stamped with `fields.teams = [dd-demo-<vertical>]` on
  create; teardown queries `teams:dd-demo-<vertical> AND state:(active OR
  stable)` (`teams:dd-demo-*` for `--all-verticals`) and **re-checks the team
  and state client-side** before resolving, so a dropped query can never reach
  customer incidents.
- Resolve = `PATCH {data: {id, type: incidents, attributes: {fields: {state:
  {type: dropdown, value: resolved}}}}}`; a failed resolve counts as an error.

Tests: `tests/test_incident_teardown_scope.py`.

---

## 5a. Workflow action IDs & payload shape (2026-05-14)

The Datadog Workflow Automation API rejects any payload whose steps
reference unknown action IDs (`400 spec is invalid`). The toolkit
maintains a verified-ID catalog (`_TYPE_TO_ACTION_ID` in
`dd_demo_toolkit/resources/workflows.py`) and auto-wires steps via the
correct `outboundEdges` object shape rather than the bare-string
`outEdges` array I once shipped.

**Authoritative reference: [WORKFLOW_ACTIONS.md](WORKFLOW_ACTIONS.md).**
Always read it before authoring or editing a `workflows.yaml`. It
captures:

- The canonical Datadog v2 workflow payload shape (per
  <https://docs.datadoghq.com/api/latest/workflow-automation/>)
- The verified-action-ID catalog with sources for each entry
- The discovery procedure for new action IDs (the
  "Edit JSON Spec" UI shortcut, the introspect script)
- Per-step YAML field reference and a copy-paste workflow template
- Common pitfalls (unknown ID → 400; bad edge shape; missing
  `connection_label` for integration-targeting actions)

When adding a new action type, the checklist at the bottom of that
doc is the source of truth.

---

## 6. Sub-vertical overlays (2026-05-06)

A vertical can have customer-specific or sub-segment "overlays" that
add devices, services, dashboards, monitors, notebooks, SLOs,
workflows, cases, and incident plugins on top of the base vertical
*without* forking it. This is how the BD (Becton Dickinson) art-of-
the-possible demo is shipped on top of `healthcare` — it adds a Pyxis
MedStation IoT fleet plus a Pyxis-inventory-sync cascade story to the
existing Smart Hospital demo, while sharing the `hospital.*` metric
namespace and tag standards.

### 6.1 Layout

```
verticals/<vertical>/
  config.yaml               # base
  ...
  overlays/
    <name>.yaml             # additive simulator config (devices, services)
    <name>/
      monitors.yaml
      notebooks.yaml
      slos.yaml
      workflows.yaml
      cases.yaml
      services.yaml         # Service Catalog entries
      dashboards/*.json
      plugins/*.py          # IncidentPlugin subclasses
```

Both the YAML file and the directory are optional; an overlay can be
config-only, resource-only, or both. Overlays are auto-discovered by
`ConfigLoader.list_overlays(vertical)` and surfaced via
`dd-demo list --vertical <vertical>`.

### 6.2 CLI surface

```
dd-demo setup    --vertical healthcare --sub-vertical bd
dd-demo simulate --vertical healthcare --sub-vertical bd
dd-demo teardown --vertical healthcare              # sweeps base + overlay
```

Setup deploys the base vertical first, then layers overlay resources on
top. Teardown is intentionally NOT overlay-scoped — overlays ride on
the base vertical's `vertical:<base>` and `dd-demo-toolkit:true` tags
and are removed alongside the base on teardown. This keeps the
"demo, reset, redemo" loop simple. If a future overlay needs scoped
teardown, prefer adding a customer-specific *value* under an existing
tag dimension (e.g. `incident_domain:pharmacy-automation`) rather than
inventing a new tag key.

### 6.3 Tagging rules (strict)

Overlay resources MUST stay inside the base vertical's existing tag
keyspace:

- `vertical:<base>` and `dd-demo-toolkit:true` are auto-injected by
  the resource managers — do not add them to YAML.
- `team:<role>` — reuse existing roles (biomed, pharmacy-systems,
  digital-health, integration, operations, facilities, ...).
- `incident_domain:<value>` — new *values* are fine (e.g.
  `pharmacy-automation` alongside the existing `network-to-device`),
  but the key stays `incident_domain`.
- `signal_chain:<position-name>` — same.
- Query-side dimensions (`device_type`, `device_manufacturer`,
  `floor`, `wing`, `department`, `service_name`, etc.) are emitted by
  the engine and freely usable in queries.
- Do NOT add overlay-specific tag keys (`sub_vertical:`, `customer:`,
  `overlay:`). The overlay is identified by its `device_manufacturer:`
  value (e.g. `BD`) and `incident_domain:` value, not by a new key.

### 6.4 Config-merge semantics

`ConfigLoader.load_vertical(name, sub_vertical=...)` merges the
overlay YAML onto the base config:

- `device_categories.<cat>.devices` lists are concatenated.
- `services` list is concatenated.
- `locations.dimensions`: overlay-only dimensions are appended; existing
  dimension values stay as-is.
- The `vertical` block (name, env_prefix, display_name) is *never*
  modified — overlays cannot rename the vertical or change the metric
  namespace.

### 6.5 Plugin discovery

`cli._load_overlay_plugins` walks `verticals/<v>/overlays/<sv>/plugins/`
and registers every `IncidentPlugin` subclass. Overlay plugins run
alongside base-vertical plugins; both use `engine.incident_state` to
publish phase info. Overlay plugins must be **disjoint** from base
plugins along *spatial* (location), *namespace* (metric), and
*temporal* (idle/active offset) axes so AI-driven RCA tools (Bits AI
SRE) can isolate one story from the other. The BD Pyxis cascade
follows this — see the docstring in
`verticals/healthcare/overlays/bd/plugins/bd_pyxis_outage.py`.

### 6.6 Resource-manager threading

Each resource manager's `deploy()` accepts an optional `vertical_name=`
kwarg. `ResourceManager.deploy_overlay_selected()` calls each manager
with the overlay's path but explicitly passes the BASE vertical's
name, so overlay-deployed resources are tagged with `vertical:<base>`
(not the overlay directory name). This is what makes overlay
resources show up in the base vertical's status and clean up on its
teardown.

---

## 6a. Fleet location distribution (2026-07-09)

`engine._build_fleet` places each device type's instances by **independent
per-dimension round-robin** — `location = {name: values[i % len(values)] ...}`
for `i` in `0..count-1`. This guarantees every value of every location
dimension is represented as the count grows (e.g. 45 devices across
`floor`(5)×`wing`(4)×`campus`(15) → all 5 floors, all 4 wings, all 15
campuses). `(region, environment)` is the one exception: when
`config.environment_topology` is set, the pair is assigned together from the
allowed-pair list (never round-robined independently), so a disallowed combo
like `staging` in a region without staging is never emitted.

This **replaced** the earlier consecutive cartesian-walk
(`location_counter % len(locations)` over the sorted product). That approach
filled combos in order, so once a high-cardinality dimension existed (the
Ascension overlay's `campus` makes each floor/wing cell 120 combos wide), a
modest-count device type never left the first cell — the whole fleet showed as
`floor:1, wing:east` on the dashboard, and the Floor-3/East cell that the base
`wifi_cascade` plugin targets went empty. Round-robin fixes both and needs no
special handling when new high-cardinality dimensions are added.

Regression tests: `tests/test_fleet_location_distribution.py` (marginal
coverage + topology-pair safety). Adding a location dimension in an overlay is
therefore safe for distribution — see STYLE_GUIDE §2.3 / §10.

**Per-type `location:` override (2026-12-03).** A device entry may pin, subset
or drop dimensions after the round-robin: `location: {brand: null, region:
[east, central]}`. The retail vertical uses it so data-center platforms carry
no `brand`. Plugins that read `device.location[...]` must tolerate a missing
key. Tests: `tests/test_fleet_location_override.py`.

---

## 6a2. Retail network simulation: real NDM devices (2026-12-03)

`docker/retail_network/` simulates ~95 SNMP devices (one sample store per
brand + two data centers) for the `retail-network` compose profile, on by
default when `DD_DEMO_VERTICAL=retail` (Makefile and UI `_profile_args`).
`roster.py` is the single source of truth; `walkgen.py` builds the snmpsim
walks at image build time against the agent image's own SNMP profiles
(multi-stage `COPY --from` the agent), plus the committed
`docker/datadog/retail-network/snmp.yaml` (regenerate after roster edits; a
test fails if it's stale). Each device gets its own IP alias inside the
snmpsim container (`NET_ADMIN`) on the `retail-netsim` network; Docker's
dynamic range is confined to `10.240.250.0/24`. Lessons: snmprec values can't
contain `|`; Colima only shares the home directory into its VM, so bind mounts
from `/tmp` arrive as empty directories (use `docker cp` for scratch tests);
`agent check` needs a running agent (`docker exec`), not `docker run`.

---

## 6a3. Retail warehouse: real Data Observability (2026-12-03)

`retail-dataobs` profile (on for `DD_DEMO_VERTICAL=retail` unless
`DD_DEMO_RETAIL_DATAOBS=false`; Makefile and UI `_profile_args`):
`retail-warehouse` (Postgres db `knitwell`, ONE SCHEMA PER BRAND so each brand is
its own catalog branch and lineage path; jobs are `<job>.<schema>`) + `retail-feed-loader`
(`docker/retail_warehouse/feed_loader.py`), watched by `datadog-agent-retail`
(profile `retail-storefront`; also the APM receiver on 8126). The loader sends
OpenLineage straight to `data-obs-intake.<site>/api/v1/lineage`; OL job spans
land as `operation_name:custom.ol.knitwell_feeds.job` and runs as
`data_jobs.completed_duration{integration:knitwell-feeds,status:error|ok}`.
Lessons: custom SQL data quality monitors that return group columns must set
`monitor_options.group_by_columns` (else 400); Postgres has no table
last-modified time, so table freshness needs custom SQL over `updated_at`; the
monitor SQL reaches the Agent over Remote Config (`DO_QUERY_ACTIONS`) and is
merged into its Postgres check. The `data-jobs alert` for the OL jobs needs
`query_dialect: aastra` with a catalog search (`search for data_job where
\`integration:knitwell-feeds AND name:inventory_feed.*\``); the `metric` dialect
is accepted but stays No Data. Deploy creates it (`extensions.py`). Data
Observability for PostgreSQL is Preview but enabled in AOP. Details and monitor
IDs: `verticals/retail/README.md`. Tests: `tests/test_retail_feed_loader.py`.

## 6a4. Retail Synthetics on a private location (2026-12-03)

`docker/knitwell_storefront/synthetics/manage_synthetics.py` (stdlib only;
`make retail-synthetics-pl|create|run|delete`) manages the "KnitWell Stores Lab
(demo)" private location and the KnitWell checkout tests, idempotently by name.
The `synthetics` profile turns on (Makefile + UI) once
`.secrets/synthetics-pl-config.json` exists. Lessons:
- The worker's config ships `enableDefaultBlockedIpRanges: true`, which blocks
  the storefront's 172.x compose IP; the script writes it as `false`.
- The worker image is amd64-only. Under Colima's **qemu** emulation Chrome
  crashes on launch ("GPU process isn't usable" / `qemu: unknown option
  'type=utility'`), so browser tests fail as "Cannot start browser"; API tests
  work. Browser tests need Rosetta (`colima start --vz-rosetta`) or Docker Desktop.
- Every test is ONE brand (`brand:<slug>`, display name in the test name); never
  a blended pool. Per brand: a checkout journey (browser, or a multistep API test
  for brands without a browser slot) + a checkout API test; LOFT adds express pay.
  Chico's also gets "Chico's cloud POS sale" (multistep API: catalog, scan, tender
  into Fabric OMS, `service:chicos-cloud-pos`), paid by gift card because the
  simulated terminal declines a share of cards. AOP caps multistep API tests at
  5 (402 "Quota reached for multi tests"), and the API journeys use 4, so Soma and
  WHBM get one only once the quota is raised. Synthetic extractedValues on a
  body take no `field` key (an empty one is a 400).
- AOP caps browser tests org-wide (402 "Quota reached for browser tests: 5"), so 4
  brands get browser journeys by default; `make retail-synthetics-create
  SYNTH_BROWSER_BRANDS=all` switches every brand once the quota is raised (it prunes
  the API journeys first). `create` keeps going past a rejected test, exits non-zero.
- Prune/delete only touch tests whose name this script generates, so other
  sessions' `service:knitwell-storefront` tests are safe.
- API JSONPath assertions want `targetValue` as a string (`"true"`, not `true`).
- Unhealthy browser runs are re-queued (up to 5x) and starve a low-concurrency
  worker; pause browser tests while the worker can't start Chrome.

---

## 6a5. Retail Fabric commerce, AI product content and store POS (2026-12-07)

Real services on the `retail-storefront` profile (details: `verticals/retail/README.md`):
`docker/fabric_commerce` (one image, `FABRIC_ROLE` cart|oms|pim, plus
`content_agent.py`) on `retail-fabric-mongo` (Agent `mongo.d`, DBM), and
`docker/knitwell_pos` (cloud POS pilot with RUM app "KnitWell Store POS", Xstore
lanes, Playwright cashier). Lessons:
- **One service per brand** is done in each service's TraceFilter (rename spans
  whose service is the tracer's DD_SERVICE to `<brand>-storefront-api` /
  `<brand>-cloud-pos` / `<brand>-xstore-pos`). Remote Configuration (AAP rules)
  still targets the tracer's own DD_SERVICE. Anything keyed on the old shared
  name breaks silently: the APM retention filter did (now widened, tenant-only).
- **Every compose service with `build:` gets its own image**, so `build
  retail-fabric-cart` does NOT refresh `retail-fabric-pim` or the content agent:
  use `up -d --build <services>` for each one you changed.
- `ml_obs.evaluation.*` carries `ml_app` but no span tags, hence one ml_app per
  brand (`knitwell-content-<brand>`). `ml_obs.span.llm.total.cost` is in
  nanodollars. `trace.<op>` is a distribution: avg latency is
  `avg:trace.<op>{...}`; `trace.<op>.duration / hits` returns 0.
- Low-volume eval monitors alert on a COUNT of failures, not a ratio (2 of 4 is 50%).
- PyMongo returns nested datetimes: serialize recursively (`fabric._clean`).
- Brand separation test (`tests/test_retail_brand_separation.py`) accepts a split
  by a per-brand identity (`by {service}` over `*-cloud-pos`, `by {ml_app}` over
  `knitwell-content-*`, span/RUM `@brand` or `service` facets).
Tests: `tests/test_retail_fabric_content.py`.
- **Workflow actions that need no connection** (verified run-time, AOP
  2026-12-07): `com.datadoghq.dd.casem.createCase`,
  `com.datadoghq.dd.featureflags.enableFeatureFlag`, `dd.metrics.queryMetrics`.
  **Need a connection** (fail the run "a connection is required"):
  `com.datadoghq.dd.events.createEvent`; Slack needs a bound workspace
  (`missing properties: 'teamId'`). There is no native AAP-rule action.
- Sensitive Data Scanner: a rule built on a standard pattern must carry the
  pattern's exact name (400 otherwise).
- A `setup --clean` from ANY worktree recreates every monitor, dashboard and
  workflow with new IDs; tenant-only objects (flags, case project, SDS group,
  On-Call, AAP rule, retention filter) survive it.
- **Watchdog APM alerts need 0.5 req/s per endpoint and 2 weeks of history**
  (hits-only anomalies are ignored). The browser shoppers give each brand's API
  about 0.15 req/s, so Watchdog never watches them. `shopper.py` / `cashier.py`
  carry a browser-free `api_traffic` process (`RETAIL_API_RPS_PER_ENDPOINT`,
  default 0.8; 0 turns it off). Two traps found turning it on (2026-12-08):
  - The uncapped Synthetics worker grew to 4.9 GB of the 8 GB Colima VM (emulated
    Chrome runs retried as "unhealthy" and piled up), the VM thrashed, and every
    service slowed (checkout 0.7s -> 19s, the Agent timing out). It is now capped
    (`DATADOG_WORKER_CONCURRENCY=3`, `mem_limit: 3g`); with that, a stepped load
    test showed no latency change up to 0.8 req/s per endpoint.
  - Trace hits count only the traces the tracer keeps. At the Agent's default
    10 traces/s, priority sampling kept ~40% and 0.6 req/s showed as 0.1-0.25.
    `datadog-agent-retail` sets `DD_APM_TARGET_TPS=100` so every trace is kept.
  Server spans are `trace.fastapi.request` (`trace.http.request` is the httpx
  client side). Tests: `tests/test_retail_api_traffic.py`.

## 6a7. Retail SLOs: per brand, time-slice, burn-rate alerts (2026-12-08)

`verticals/retail/slos.yaml` expands to 351 SLOs: `matrices:` + `for_each:`
(`resources/slos.expand_slos`, used by the manager and the validator) make one SLO
per brand, `type: time_slice` sends `sli_specification.time_slice`, and
`burn_rate_alert:` makes the SLO manager create a `slo alert` monitor on each count
SLO (131) right after the SLO. Syntax and rules: STYLE_GUIDE §6. Lessons:
- SLO teardown deletes the vertical's `slo alert` monitors before the SLOs, so an
  alert can't hold its SLO (or linger, pointing at a deleted one), and
  `GET /api/v1/slo` is now paged (`limit`/`offset`, 1000 per page): one vertical
  is 351 SLOs, so an `--all-verticals` sweep can pass a page.
- Targets come from 7-day actuals in AOP. Browser Synthetics journeys run ~80%
  under Colima's emulated Chrome, so only `check_type:api` runs get an SLO.
- The Vercel integration metrics were only hours old on 2026-12-08: a 7-day
  scalar query on them returns nothing, a timeseries returns the points.
Tests: `tests/test_slo_matrix_and_burn_rate.py`, `tests/test_retail_brand_separation.py`.

## 6b. Dashboard grouping / "favorites" (2026-07-09)

**Datadog has no API to favorite/star a dashboard.** Favorites are a per-user
UI preference; `is_favorite` appears only (read-only) in list responses, and
there is no `favorite` field on `POST`/`PUT /api/v1/dashboard` nor a dedicated
endpoint. So the toolkit cannot auto-star dashboards on deploy.

The supported, shared equivalent is a **manual dashboard list**, auto-managed
by `DashboardManager`:

- On deploy, after creating a vertical's dashboards, they are grouped into a
  list named `dd-demo-toolkit — <vertical>` (`_dashboard_list_name`) via
  `create_dashboard_list` + `add_dashboards_to_list`. The list is reused if it
  already exists (idempotent), created otherwise. Overlays deploy under the
  BASE vertical name (§6.6), so overlay dashboards land in the same
  per-vertical list.
- Item type is derived from the payload: `layout_type: free` →
  `custom_screenboard`, else `custom_timeboard` (all toolkit dashboards are
  ordered → timeboard).
- On teardown, the list is removed too — exact-name match for a single
  vertical, `dd-demo-toolkit`-prefix match for `--all-verticals`. Deleting a
  list never deletes its dashboards.
- Grouping is **non-fatal**: a dashboard-list API failure logs a warning and
  does not count as a deploy error (the dashboards themselves deployed fine).

API client methods live in `utils/dd_api.py`
(`create_dashboard_list` / `list_dashboard_lists` / `add_dashboards_to_list` /
`delete_dashboard_list`). Endpoints: create/list/delete on
`/api/v1/dashboard/lists/manual`, add on
`POST /api/v2/dashboard/lists/manual/{id}/dashboards`. Regression tests:
`tests/test_dashboard_list_grouping.py`.

---

## 7. Working-on-this-project tips

- **Container runtime is Colima, not Docker Desktop.** This machine runs
  [Colima](https://github.com/abillber/colima) as the Docker-API-compatible
  runtime (`docker context: colima`). Docker Desktop is installed but is
  **not** the active context and should not be assumed. All `docker` /
  `docker compose` commands work normally through Colima, but host-port
  publishing behaviour differs (e.g. `localhost:<port>` from the Mac host
  may not reach a container listening on that port — use container-to-
  container networking on the compose network instead). Never switch the
  Docker context to `desktop-linux` or start Docker Desktop without
  asking.
- **DBM demo is now vertical-agnostic.** Set `DD_DEMO_DBM=true` in `.env` to start the three DBM containers (`authorization-db`, `datadog-agent-pp`, `authorization-db-worker`) alongside any vertical's simulator. `make down` stops everything. Setting `DD_DEMO_SUB_VERTICAL=payment-processor` still auto-activates the DBM stack (backward compatible — no `.env` changes needed for existing setups). The cascade plugin writes `/cascade-state/phase.json` (shared volume) each tick; the DB worker reads it to choose normal vs. degraded query patterns. `make build` is required after editing the db-worker (`docker/authorization-db-worker/worker.py`).
- **authorization-db telemetry paths (2026-06-06):** The `authorization-db-worker` emits OTel traces (`service:authorization-db`) to the shared otel-collector, enabling "View traces" from the DBM dashboard widgets and the DBM entity page. `datadog-agent-pp` collects container logs from the worker via Docker Autodiscovery labels (tagged `service:authorization-db`), enabling "View logs". The `authorization-db` Service Catalog entry (`type: db`) is registered on `make setup --sub-vertical payment-processor`, linking the DBM entity to the catalog entity. After editing the worker, always `make build` before `make up`.
- **Live source mounts — `verticals/` + `dd_demo_toolkit/` are NOT baked-only anymore (2026-06-22).**

  The `simulator`, `setup`, `teardown`, and `teardown-all` services bind-mount
  `./dd_demo_toolkit` and `./verticals` read-only into `/app` (see
  docker-compose.yaml). Because the image installs the package editable
  (`pip install -e .`, WORKDIR `/app`), those mounts override the baked copy at
  runtime — so **`make setup`, the UI's Deploy button, and the simulator read
  your CURRENT local files without a rebuild.** This is what makes `make ui` the
  single front door (edit → click Deploy → fresh); do NOT tell an SE to run
  `make build` for a content edit, and do not regress these mounts.

  | What changed | Command |
  |---|---|
  | Any file under `verticals/` (YAML, JSON, plugins) | **no build** — mounted live. `make setup` / UI Deploy; restart the simulator to reload plugins/config |
  | Python under `dd_demo_toolkit/` (engine, resources) | **no build** — mounted live. Re-run `make setup` / restart the simulator |
  | `.env` only (vertical, sub-vertical, API keys) | `make setup` — no build needed |
  | `docker/` images (e.g. `worker.py`), `Dockerfile`, `requirements.txt`, `pyproject.toml` | `make build` (deps/layers changed; not covered by the source mounts) |

  **Default rule: edits to `verticals/` or `dd_demo_toolkit/` need NO build —
  the containers read them live.** Only `make build` when a dependency, the
  Dockerfile, or a `docker/` sidecar image changes.
- After any vertical rename, run a case-insensitive grep for the old name
  across the whole repo — dashboards JSON, YAML, Python plugins, core
  simulator code, and README table rows all need to agree.
- `dd-demo list` is the fastest way to confirm a vertical is discovered
  and parseable. `dd-demo setup --vertical <name> --dry-run` validates
  that all resource YAML/JSON files parse end-to-end.
- The `env_prefix` in `config.yaml` must match the literal metric
  namespace used everywhere else (it is *not* templated at deploy time —
  the prefix was historically inlined into every query string).
- **Datadog Test Optimization + Code Coverage flow from CI** (2026-07-09).
  `pytest` writes `coverage.xml` (Cobertura, via `--cov-report=xml` in
  `pyproject.toml`); the `pytest` job in `.github/workflows/ci.yml` runs
  `pytest --ddtrace` (Test Optimization) and `datadog-ci coverage upload
  coverage.xml` (Code Coverage). Both are **gated on the `DD_API_KEY` GitHub
  Actions secret** and no-op without it, so forks/unconfigured repos still pass.
  Prereqs to see data in Datadog: set the `DD_API_KEY` secret (+ optional
  `DD_SITE` repo variable) and connect the GitHub source-code integration.
  Coverage is intentionally partial (~35%) — the uncovered paths are what the
  Bits AI Dev Agent ("Bits Code") targets to auto-generate tests for.

---

## 6a6. Per-vertical extensions: Deploy rebuilds everything, teardown leaves nothing (2026-12-08)

Assets the YAML/JSON managers can't express live in `verticals/<v>/extensions.py`
(`deploy(api_client, vertical_name, dry_run)` / `teardown(...)`), run by the
generic `extensions` resource type (`resources/extensions.py`), LAST in every
`setup` / `setup --clean` / teardown, and for every vertical with the file in an
`--all-verticals` sweep. Retail uses it for the per-brand Data Observability
freshness monitors, the storefront APM retention filter and the KnitWell
Synthetics tests (the setup/teardown containers mount
`docker/knitwell_storefront/synthetics` read-only for that). Rules learned:

- **Vertical teardown deletes every monitor tagged `vertical:<v>`**, toolkit tag
  or not, so an asset created by hand with that tag is deleted by the next
  Deploy and never recreated. Anything the demo needs must be in a manager or
  an extension.
- Data Observability monitors anchor on a table by NAME (`search for table where
  \`name:<t> AND schema:<s> AND database:<db>\``), never a catalog entity ID: the
  ID only exists after the warehouse has run, and differs per org. Verified: the
  Agent receives the SQL over Remote Config and values flow.
- Extensions are idempotent by name (update in place, never duplicate), so a
  Deploy without `--clean` is safe.
- RUM operations are listed at `GET /api/v2/rum/operations/search` (paged); the
  old bare `GET /api/v2/rum/operations` was a 404, so teardown deleted none.
- `make ui` only builds images; it no longer runs `compose down`, which used to
  stop a live demo stack. The UI adopts running containers.
- A teardown deletes EVERY resource tagged for the vertical, including other
  sessions' new dashboards that aren't in this checkout. Merge their work first.

Tests: `tests/test_retail_extensions.py`, `tests/test_rum_operations.py`.

## 6a5. KnitWell storefront: ddtrace, App & API Protection, LLM Obs (2026-12-03)

`docker/knitwell_storefront/storefront.py` runs under `ddtrace-run` (compose
`retail-storefront` command only; the flag controller and Bits investigator
share the image and run plain) with `DD_APPSEC_ENABLED`, sending to the retail
Agent (`DD_AGENT_HOST=datadog-agent-retail`). Lessons from verifying it live:

- ddtrace takes the AAP client IP from `X-Forwarded-For` only when it is a
  **global** address (TEST-NET / RFC 5737 ranges are ignored), so the
  card-testing bot in `shopper.py` uses hosting-style public ranges.
- AAP's "Excessive payment failures from IP" rule (`def-000-zwj`) needs
  `payment.failure` business-logic events (`track_custom_event` with
  `status: failed`) and fires at >3 per IP in 5 minutes.
- Raw attack payloads with spaces make urllib raise `InvalidURL`; encode them.
- Datadog AI Guard is active in the AOP org: with `DD_AI_GUARD_ENABLED=true`
  plus API and app keys, the assistant's policy step uses the real AI Guard
  SDK; without keys it falls back to a local rule set and says so on the span.
- Tests capture ddtrace spans with a `TraceFilter` that drops every trace and
  patch FastAPI only for the test (`tests/test_storefront_tracing.py`).
- ddtrace sets `_dd.hostname` (DD_TRACE_REPORT_HOSTNAME) only on brand-new root
  spans, so traces continuing a RUM `traceparent` land on the Agent's host; the
  storefront's trace processor stamps their entry span too.
- Brand separation: every span carries the `brand` span tag (slug values).
  Query it as `@brand:<slug>` in APM, AAP traces and Error Tracking; the bare
  `brand:` form matches nothing on spans. LLM Observability uses the `brand:`
  tag. Trace metrics can't split by it (span tags can't be primary tags), and
  AAP signals from OOTB rules don't carry it.
