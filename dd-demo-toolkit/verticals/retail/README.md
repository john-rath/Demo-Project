# Retail vertical: multi-brand omnichannel (flagship: KnitWell Group)

Eight brands (Ann Taylor, LOFT, Talbots, Chico's, White House Black Market,
Soma, Lane Bryant, Haven Well Within) on one platform, across web, mobile app
and store POS, plus the AI recommender, AI gateway, data feeds and edge
security behind them. Account context: [`/KWG_ECOMMERCE_PLAN.md`](../../../KWG_ECOMMERCE_PLAN.md).

## Run it

`.env`: `DD_DEMO_VERTICAL=retail` and `DD_DEMO_RETAIL_STOREFRONT=true`, with
`DD_RUM_APPLICATION_ID` set to the **KnitWell Storefront** RUM app. For a clean
KnitWell org, also set `DD_DEMO_MOCK_FLEET=false` and `DD_DEMO_AGENTIC=false`.
Then use `make ui` (Deploy), or `dd-demo setup --vertical retail` followed by
`make up`. The storefront is at <http://localhost:8810/loft>.

Run `make` targets under 1Password (`op run`): the simulator needs the real
`DD_API_KEY` and `DD_APP_KEY` for LLM Obs evaluations and host metrics.

`make up` also starts the EY `llm-experiment` runner, which is always on. Stop
it with `docker stop dd-demo-llm-experiment` for a KnitWell-only org.

## Fire an incident on demand (testing and live demos)

Nothing waits on a timer. With `DD_DEMO_INCIDENT_MODE=manual` in `.env`
(recommended for demos), incidents only run when you fire them:

- Open **<http://localhost:8810/_demo>**, which shows each incident's live phase
  with a **Trigger now** button, or
- Run `make incident NAME=express-pay` (or `stale-inventory`, `card-testing`).

The incident starts on the next simulator tick (≤15s) and runs about 9 minutes.
`make incident NAME=express-pay BRAND=soma` runs the Express Pay regression on
another brand (no `BRAND` means LOFT).

**Rotating Express Pay regression.** The same root cause (express-pay
authorization timing out in `payment-orchestrator`) also fires on its own, on a
different brand every 20 minutes on the clock (:00, :20, :40): LOFT, Ann Taylor,
WHBM, Soma, Lane Bryant, then around again. Talbots and Chico's are left out
because they own the other two incidents. Each run is one brand only: the real
flag's targeting rule moves to that brand, so the P1 monitor, Bits
investigation, workflow run, RUM and APM all show that brand. `/_demo` shows the
next brand and time. A slot is skipped if another run is still going when it
opens. Pause or resume without a restart with `make express-pay-rotation
STATE=off|on`; set `RETAIL_EXPRESS_PAY_ROTATION=` (empty) in `.env` to turn it
off for good, or `RETAIL_EXPRESS_PAY_INTERVAL_MIN` to change the spacing. Each
run opens a Bits investigation (about 3 an hour), so pause it when the tenant
is left unattended. The rollback is on the incident's timer, as in the LOFT
run.
While it runs, shopper traffic shifts toward the affected brand, so real RUM
sessions show it within a minute or two. `DD_DEMO_INCIDENT_MODE=auto` (the
default) restores the random timers below, for a tenant left running unattended.

## Native Datadog Feature Flags

`express-pay-v2` is a **real flag** in Datadog Feature Flags (environment
`demo`, targeting rule `brand ONE_OF loft`). `retail-flag-controller` provisions
the environment, flag and rule idempotently. The storefront evaluates the flag
with Datadog's OpenFeature provider (`@datadog/openfeature-browser`), so
exposures and RUM flag tracking are native. RUM records the variant
(`@feature_flags.express-pay-v2:on` / `off`), and only `on` shoppers see
Express Pay and fail during the incident.

**Default: demo mode (`RETAIL_FLAG_MODE=scripted`).** Trigger the LOFT
incident and the controller moves the real rule 0 → 50% in about 2 minutes. It
rolls back on schedule, so the whole incident takes about 9 minutes and every
change shows in the flag's history. Use this live.

**Optional: canary with auto-abort (`RETAIL_FLAG_MODE=canary` in `.env`, then
`make up`).** The rule becomes a Datadog **CANARY**: 10% → 25% → 50% (3 minutes
a step, then a pause record), guarded by the native **[RUM] Error count**
metric with **ABORT**. Datadog compares errors per shopper in treatment versus
control and can stop the rollout itself. Datadog paces it, not us: the
evaluation window is about 12 minutes and analysis runs every couple of
minutes, so **pre-run it ~15 minutes before the meeting** and show the result
rather than waiting live. Verified live so far: Datadog runs the rollout,
receives exposures, and computes the comparison (one run: 24 errors across 15
`on` shoppers versus 0 across 9 `off`). The automatic abort itself hasn't been
observed yet. If the canary hasn't decided by the end of the incident, the
controller resets the rule to 0%.

Canary mechanics learned the hard way:
- The evaluation window is the schedule's timed length. After it, the experiment
  is `READY_FOR_DECISION`, and a fully rolled-out schedule refuses `/stop`.
- Only canary participants get `doLog=true`, and the SDK flushes exposures
  about 20–30 seconds after evaluation. The synthetic shopper keeps those tabs
  open until `/api/v2/exposures` fires.
- Control needs some baseline errors (the 6% recs-widget timeout), or the
  analysis reports `ZERO_VARIANCE` with no p-value.

## Bits AI investigations (automatic on each incident)

Each incident's opening alert is a **P1** monitor: LOFT *Checkout Failure Rate
Elevated*, Talbots *Recommendations Grounded on Out-of-Stock Inventory*, and
Chico's *Card-Testing Attack on Checkout*. When one goes to Alert,
`retail-bits-investigator` starts a Bits investigation on that alert through
Datadog's trigger API (`POST /api/v2/bits-ai/investigations`,
`monitor_alert_trigger`). The investigation attaches to the alert, so it shows
on the monitor's status page and under **Bits AI > Investigations** within
about a minute of the alert. Every monitor carries a `service:` tag, so Bits can
pivot into APM, logs and the Service Catalog.

Why a sidecar and not the Auto-Investigate toggle: Datadog doesn't allow
setting Auto-Investigate through the API or Terraform, and
`dd-demo setup --clean` recreates every monitor, which would wipe a toggle set
by hand. Any other alert can still be investigated by hand with **Investigate
with Bits** on the monitor's status page or alert event. To turn the automatic
trigger off, set `RETAIL_BITS_AUTO_INVESTIGATE=false` in `.env`.

Timing for a live demo: the P1 monitor fires about 2 to 4 minutes after you
trigger the incident, and Bits typically needs a few more minutes to conclude.
Trigger about 10 minutes before you want to walk through the conclusion.

## Infrastructure List (host tags and system metrics)

No Agent runs for retail, so the service hosts (`pos-gw-01`, `payments-01`, and
so on) exist only because spans carry `host.name`. On their own they have no
host tags and no `system.*` metrics, so filtering the Infrastructure List by
`team:dd-demo-retail` showed "No hosts found" and the CPU column was blank.
`host_infra.enabled: true` in `config.yaml` turns on the simulator's
`ServiceHostEmitter`, which:

- tags each host through the API with `team`, `vertical`, `env` and `service`;
- sends `system.cpu.user`, `system.load.1`, `system.mem.pct_usable` and
  `system.disk.in_use` for each host. CPU and load follow the service's
  incident latency, so a degraded service's host runs hot during an incident.

Allow a minute or two after the simulator starts for the tags to appear. This
needs `DD_API_KEY` and `DD_APP_KEY` resolved by `op run`, which is why
`make up` and `make ui` must run under 1Password (see below).

## LLM Observability evaluations

The simulator's custom evaluations (relevance, inventory grounding, invented
SKUs, brand voice) are submitted to Datadog's v2 evaluation intake and attach
to the `product-recommender` traces. Two bugs used to drop them silently, and
both are fixed: the simulator container now gets the real API and app keys (not
the `op://` references from `.env`), and the payload uses the v2 shape. Failed
submissions log at warning level, so `docker logs` on the simulator shows a
regression right away.

## Assets (standalone; pick what fits the conversation)

| Asset | Use it to show |
|---|---|
| **KnitWell Portfolio: Brand Command Center** | The executive view: one row per brand with revenue, checkout success, conversion, stores, AI lift, AI and cloud spend, and feed freshness; what's alerting now; Cyber 5 readiness. |
| **Omnichannel Journey** | Every brand × channel: conversion, checkout, POS, fulfillment, with flags/deploys and APM beside the business KPIs. |
| **AI Recommendations & Gateway** | Lift vs control, AI revenue, out-of-stock grounding, the model scorecard, and gateway spend and guardrails. |
| **Security in the AI Era** | Card testing, bots and credential stuffing per brand, edge blocking, payment declines, and AI Guard (prompt injection, PII, policy). |
| **Data, Delivery & Cloud Cost** | Feed freshness, volume and nulls; DORA-style delivery; flag rollouts; cloud cost per brand. |
| **Stores & Data Centers** | Store network and in-store endpoints across ~3,000 stores (LTE failover, SD-WAN, Wi-Fi, POS offline mode, PIN pads, handhelds, RFID) beside real NDM devices from the sample stores and both data centers. |
| Data Observability | The real `knitwell` Postgres warehouse, one schema per brand: catalog, per-brand lineage (`inventory_feed.talbots` → `talbots.inventory_levels` → `ai_recommender.talbots` → `talbots.rec_candidates`), job runs that FAIL during the Talbots stall, and per-brand data quality monitors (see below). |
| Network Device Monitoring | ~95 real NDM devices on native vendor profiles: device pages, interfaces, SD-WAN tunnels, the topology map per store and per DC fabric (see below). |
| Notebooks | **LOFT Web Checkout Regression RCA** (flag → checkout → revenue) and **Talbots AI Recs Regression RCA** (data → AI → revenue). |
| RUM → **KnitWell Storefront** | Real sessions with Session Replay, the view funnel (home → category → product → cart → checkout → confirmation), `express-pay-v2` feature-flag evaluations, errors and rage clicks. |
| LLM Observability | Live traces in `ml_app:product-recommender`, plus **Experiments** in project *KnitWell Product Recommender*: 3 models × 2 prompt versions on relevance, inventory grounding, invented SKUs, brand voice and AI Guard refusal, one run per candidate each hour (`retail-recs-experiment`, service `knitwell-recs-experiment`). |
| Bits AI | An investigation starts automatically on each incident's P1 alert (see above): the root cause, its evidence, and the hypothesis tree. |
| **Store POS Re-platform (Cloud POS pilot vs Xstore) and BOPIS** | The 2027 POS re-platform, measured on real traces: cloud POS tender time and errors at Chico's, Soma and WHBM against the legacy Xstore lanes at the other five brands, orders by channel in Fabric OMS, BOPIS pickups, POS RUM, Xstore offline mode, MongoDB. |
| **AI Product Content (Agent Observability, evals per brand)** | AI-written PDP copy per brand: attribute accuracy against the PIM, compliance, brand voice, cost per description, AI Guard verdicts on supplier pages, shopper feedback from the PDP. |
| Synthetics (private location "KnitWell Stores Lab (demo)") | Per brand: a checkout journey (browser for Ann Taylor, LOFT, Talbots, Chico's; multistep API for the rest) and a checkout API test, plus LOFT express pay. In the store: "Chico's cloud POS sale" rings a sale on the Chico's register (catalog, scan, tender) into Fabric OMS; Soma and WHBM get one once the org's multistep-test quota (5) is raised. All created by Deploy. |
| RUM → **KnitWell Store POS** | Real register sessions on the cloud POS pilot (scan, tender, BOPIS pickup, endless-aisle kiosk) with Session Replay, each linked to its trace down to MongoDB. |
| LLM Observability → `knitwell-content-<brand>` | One app per brand for the product-content agent, plus **Experiments** in project *KnitWell Product Content* (3 models × 2 prompt versions, same evaluators as production). |
| SLOs (351, `slos.yaml`) | One SLO **per brand** (`brand:<slug>` tag, "<Brand>: ..." name, so the SLO list filters by brand) for the front end (RUM error-free views, browser API calls, LCP / INP / CLS / page load, Vercel Functions, API Synthetics), the back end (storefront API and checkout availability and latency), checkout outcomes, AI content evals, the gateway and recommender, stores (POS, lanes, PIN pads, RFID, SD-WAN, NDM tunnel), feeds and OMS; cloud POS and Xstore SLOs for their pilot brands; and "All Brands" / "Shared" SLOs for Fabric, the ten commerce services, the eval set and the data centers. Each count SLO gets a `[Retail] SLO Burn:` burn-rate alert (1h/5m at 14.4x, P3). The brand the express-pay rotation lands on burns visibly. |
| Workflows | Express-pay evidence and notify (the canary guardrail does the rollback), recommender fallback on a stale feed, and card-testing blocking. The "act" steps are no-ops until a connection is bound (see `workflows.yaml`). |

## Fabric commerce, AI product content and the store POS (real services)

All on the `retail-storefront` profile, all `ddtrace-run`, all on the retail Agent.
One trace runs from a shopper's tap to the database:

`<brand>-storefront` (RUM) → `<brand>-storefront-api` → `fabric-cart-api` →
`fabric-oms` → `fabric-mongodb`

- **One service per brand.** Each brand site is its own RUM service
  (`chicos-storefront`) and APM service (`chicos-storefront-api`), and each
  store's registers are their own (`chicos-cloud-pos`, `talbots-xstore-pos`),
  so trace metrics, monitors and the Service Catalog split by brand natively.
  The trace filters rename the shared tracer service per request; App & API
  Protection Remote Configuration still targets the tracer's own service name
  (`knitwell-storefront-api`). Fabric, payments and the AI platform stay shared,
  as KnitWell runs them.
- **Fabric** (`docker/fabric_commerce`, one image, `FABRIC_ROLE`): cart, OMS and
  PIM stand-ins with fabric-style APIs on a real MongoDB 7 (`retail-fabric-mongo`,
  Agent `mongo.d` with Database Monitoring). Web checkout creates a cart and an
  order; ~30% of orders are pick up in store (BOPIS) at the brand's NDM sample
  store. It's a stand-in for fabric, not fabric's code; the storefront plays the
  Vercel front end's API routes.
- **Product-content agent** (`content_agent.py`): writes each product's
  description from its PIM record in the brand's voice, every ~10s. Trace:
  agent → PIM retrieval → style guide → supplier page (AI Guard screens it as
  tool output; ~4% hide instructions) → draft → compliance check → revise if
  tripped → publish to the PIM. Evals (`content_lib.py`, real checks on the
  text): attribute_accuracy, compliance, brand_voice, length_ok; the PDP's
  helpful / not helpful vote becomes `shopper_feedback` on the same trace. Copy
  is composed, not generated by a model (no model key); evals, AI Guard verdicts,
  token costs and traces are real. The PDP shows the copy once the agent has
  written it (about 40 minutes for all 256 products after a fresh MongoDB).
- **Content-drift incident** (`make incident NAME=content-drift`, or `/_demo`):
  Talbots runs prompt v3.3 for 15 minutes. Calls stay 200 and pass the
  guardrail, but attribute accuracy drops; the P1 monitor "[Retail] AI Product
  Copy Inventing Fiber or Care Claims" fires per brand app and Bits investigates.
- **Store POS** (`docker/knitwell_pos`): the cloud POS pilot at
  <http://localhost:8811/pos/chicos> (RUM app *KnitWell Store POS*,
  `DD_POS_RUM_APPLICATION_ID` in `.env`, same client token), the endless-aisle
  kiosk at `/kiosk/<brand>`, and the legacy Xstore lanes (`xstore_lanes.py`, no
  RUM, slower, terminal timeouts, offline mode). `RETAIL_POS_PILOT_BRANDS`
  picks the pilot brands. `retail-cashier-traffic` (Playwright) drives the
  registers. Measured live: cloud tender ~0.8s against ~2.8s per Xstore sale.
- **Mobile**: 35% of shopper sessions use Playwright's iPhone and Pixel
  profiles, so RUM records real iOS and Android mobile-web sessions. Native
  Mobile RUM (iOS SDK, crash reporting) needs Xcode on the demo machine, which
  isn't installed; mobile-web is what's real today.
- **Tenant config not in code**: the APM retention filter "[Retail] KnitWell
  storefronts, Fabric, POS and AI content traces" indexes these services at
  100% (the dashboards' span widgets need it).

## Real App & API Protection blocking (Chico's card testing)

The AAP in-app WAF custom rule **"KnitWell: block card-testing botnet on
checkout"** (id `f73e6546-3c44-4eb9-b465-58f4723942a1`, created 2026-12-07,
tenant-only like the retention filter) matches `http.client_ip` in the bot's
eight /16 ranges on `/api/checkout`, scoped to service `knitwell-storefront-api`
(the tracer's own name: Remote Configuration targets it, not the per-brand
rename) in env `demo`. It sits in **monitoring**. `retail-aap-controller`
(`docker/knitwell_storefront/aap_controller.py`) switches it to **blocking** for
the incident's `blocked` phase and back afterwards; Remote Configuration takes
it to the tracer, so the bot's requests come back 403 with `@appsec.blocked:true`
and the rule's history shows each switch. Shoppers come from compose-network
IPs and never match. If the rule is deleted, the controller waits and says so.
The workflow's own "act" step is still a no-op (unverified action ID); the
controller stands in for it.

## Closing the loop, Code Security, card data, On-Call (2026-12-07)

All verified live in AOP. Tenant-only objects (not in code) are marked *tenant*.

- **Workflows act with native Datadog actions** (no connections needed):
  - *Stale feed* → **Feature Flags `enableFeatureFlag`** turns on the real flag
    `recs-curated-fallback` (*tenant*; rule `brand ONE_OF [talbots]`, provisioned
    by `retail-recs-fallback` / `recs_fallback.py`). Talbots shoppers' browsers
    evaluate it and "Complete the look" becomes curated in-stock best-sellers
    (`/api/recs?mode=curated`, span tag `recs.mode`, RUM action
    `recommendations_shown` with `mode`). When the incident is back to normal
    the sidecar disables the flag. Then a **Case Management** work item opens.
  - *Card testing* → the real AAP rule blocks (above), and the workflow opens a
    **KnitWell security case** (`KNITWELL-n`, project *KnitWell*, *tenant*) with
    the attack evidence.
  - *Express pay* → evidence summary only (it rotates every 20 minutes on its
    own, so no case per run).
  - No Slack: the tenant has no Slack workspace, and Datadog's *Create event*
    action needs a connection, so both fail the run. Case Management, Feature
    Flags and metric queries don't.
- **Code Security** (runtime): `DD_APPSEC_SCA_ENABLED` + `DD_IAST_ENABLED` on the
  storefront, Fabric, POS and content agent. IAST findings land per brand
  service (Weak Randomness on every `<brand>-storefront-api`) plus one
  deliberate, harmless **Weak Hash** in `fabric-oms` (`create_order`, the MD5
  BOPIS pickup code) as the code-level example. Library (SCA) findings report
  on Datadog's own schedule.
- **Sensitive Data Scanner** (*tenant* group "KnitWell: card and customer data",
  Visa/Mastercard/Amex/Discover + email standard rules): the storefront logs the
  full card number on every guest-card authorization (JSON logs, one service per
  brand, trace-correlated): the classic mistake. In Logs it arrives as
  `5178************`. The numbers are Luhn-valid test numbers from the bot's
  stolen-list BINs, never real cards.
- **Product Analytics** is on (retention MAX, *tenant*) for both KnitWell RUM
  apps: funnels and journeys over storefront and register sessions.
- **On-Call** (*tenant*): team `dd-demo-retail` has schedule "KnitWell Retail:
  checkout and storefront", escalation policy "KnitWell Retail: default
  escalation" and routing. Only "[Retail] AI Product Copy Inventing Fiber or Care
  Claims" pages (`@oncall-dd-demo-retail`), because it fires only on demand
  (content-drift); the express-pay rotation would page all night.
- **AAP signals carry the brand** now: their service is `chicos-storefront-api`.
- Not possible here: LLM Observability topic discovery (needs a customer LLM
  integration account), Cloud Security / CCM (no cloud account), AI Gateway
  (limited availability), native mobile.

## Store and data-center network (Network Device Monitoring)

On by default for the retail vertical (`retail-network` compose profile;
`DD_DEMO_RETAIL_NETWORK=false` turns it off). `retail-netsim` runs snmpsim with
one generated walk per device, each on its own IP, and `datadog-agent-netsim`
polls them, so devices show in **Network Device Monitoring** with the agent's
native profile, real interfaces, and LLDP neighbors for the topology map.

| Where | Devices (Datadog profile) |
|---|---|
| One sample store per brand (8) | FortiGate 60F SD-WAN edge + PCI segmentation (`fortinet-fortigate`, tunnels to both DC hubs), FortiSwitch 124F-FPOE (`fortinet-fortiswitch`, ports for POS lanes, PIN pads, APs, NVR, printer), 2x Aruba AP-515 (`aruba-access-point`), Cradlepoint CBR450 LTE failover (`cradlepoint`), APC Smart-UPS 1500 (`apc_ups`), Zebra ZD621 label printer for BOPIS (`zebra-printer`) |
| DC1, Fort Myers campus (primary, `region:east`) | 2x ASR 1001-X (DIA, DCI to DC2, AWS Direct Connect, BGP), 2x PA-5220 (perimeter + PCI CDE zone, GlobalProtect), 2x FortiGate 1800F SD-WAN hubs (internet and LTE overlays), Nexus 9508 spines + 4x Nexus 9396PX leaves, 2x F5 i5800 (Xstore Office, OMS, RMS, EDI, ADFS, Citrix, vendor SFTP), NetApp AFF A400 (SnapMirror to DR), 4x ESXi 8 on PowerEdge R760, Infoblox IB-1425, ClearPass, 2x APC Symmetra PX UPS, 2x APC AP8861 PDUs, Liebert DS CRAC |
| DC2, Columbus colo (DR, `region:central`) | ASR 1001-X, 2x PA-3220, FortiGate 1800F hub, 2x Nexus 9396PX collapsed core, F5 i5800 (standby), NetApp AFF A250 (SnapMirror target), 2x ESXi, Infoblox IB-1415, 2x APC PDUs |

The vendors are an assumption (KWG's POS and network stack is still a discovery
question). Change them in `docker/retail_network/roster.py`, then regenerate the
agent config with `python walkgen.py agent-conf > ../datadog/retail-network/snmp.yaml`
from that folder (`tests/test_retail_network_sim.py` fails if you forget). The
walks are generated at image build time against the profiles inside the agent
image, so every OID a profile polls has a value; curated values (identity,
interfaces, CPU and memory, tunnels, BGP peers, F5 virtual servers, NetApp
volumes, UPS and PDU readings) sit in the roster. Traffic follows each store's
local afternoon peak.

Device tags: `brand` (stores), `region`, `category:store_network` or
`category:corp_datacenter` (the same values as the simulator's fleet
aggregates), `team`, `device_hostname`. On agent 7.80 the device identity tags
(`snmp_device`, `snmp_profile` and so on) reach Datadog through backend
enrichment, not on the metric itself, so dashboards and monitors filter on the
tags above.

Limits: the walks are static apart from counters and gauges drifting on a
diurnal curve, so no incident plays out in NDM yet. NetFlow, SNMP traps and
device config (NCM) are not simulated.

## Warehouse and Data Observability (real tables, real lineage)

On by default for the retail vertical (`retail-dataobs` compose profile;
`DD_DEMO_RETAIL_DATAOBS=false` turns it off). It makes the Talbots incident's
stale table real, and keeps the 8 brands separate end to end.

**Layout: one schema per brand.** `retail-warehouse` is Postgres 16, database
`knitwell`, with one schema per brand: `ann_taylor`, `loft`, `talbots`,
`chicos`, `whbm`, `soma`, `lane_bryant`, `haven_well_within` (the brand slug
with `_` for `-`). Every brand schema has the same five tables: `catalog_items`,
`prices`, `inventory_levels` (sku, size, on_hand, updated_at), `customer_360`
and the recommender output `rec_candidates`. There is no `brand` column to
parse: the schema is the brand. Chosen over one shared schema with a `brand`
column because Data Observability's catalog is a hierarchy (account >
database > schema > table), so each brand becomes its own branch, its own
tables with their own Monitors tab, and its own lineage path. Seeded with
40 SKUs x 5 sizes per brand. The `datadog` user and grants follow the Data
Observability PostgreSQL docs, run once per brand schema
(`docker/retail_warehouse/init/01_knitwell.sql`).

**Jobs: five per brand, 40 in all.** `retail-feed-loader`
(`docker/retail_warehouse/feed_loader.py`) runs, once a minute and per brand,
`catalog_feed.<schema>`, `pricing_feed.<schema>`, `inventory_feed.<schema>`,
`customer_360_feed.<schema>` and `ai_recommender.<schema>` (top 10 in-stock
sizes into `rec_candidates`, with the snapshot's age). Each run sends
OpenLineage START and COMPLETE/FAIL straight to Datadog with dataset namespace
`postgres://retail-warehouse:5432`, names `knitwell.<schema>.<table>`, and a
`brand:<slug>` job tag. So Talbots is its own path:
`inventory_feed.talbots` > `knitwell.talbots.inventory_levels` >
`ai_recommender.talbots` > `knitwell.talbots.rec_candidates`.

**The stall.** While `/cascade-state/retail-recs.json` shows the Talbots
incident is not `normal`, `inventory_feed.talbots` loads nothing and ends in
**FAIL** ("talbots inventory drop not received from the vendor feed (last load
N min ago)"). `talbots.inventory_levels` really goes stale and
`ai_recommender.talbots` keeps ranking sizes off it. The other seven brands'
jobs and tables are untouched.

**Agent.** `datadog-agent-retail` (rides `retail-storefront`): Postgres check
with `dbm: true`, schema collection, `data_observability.enabled` and Remote
Configuration. Host tags stay `vertical:retail team:dd-demo-retail env:demo`;
brand lives on the data: two custom queries emit
`retail.warehouse.inventory_staleness_min` and
`retail.warehouse.rec_snapshot_age_min` tagged `brand:<slug>`. It is also the
APM receiver for the ddtrace storefront (`DD_AGENT_HOST=datadog-agent-retail`,
port 8126 on the compose network).

**Filtering Data Observability to one brand** (Talbots as the example):

- Catalog: PostgreSQL > `retail-warehouse` > `knitwell` > `talbots`, or search
  `schema:talbots`.
- Lineage: search `inventory_feed.talbots` (or open
  `talbots.inventory_levels` and its Lineage tab).
- Jobs: search `*.talbots`, or filter the job tag `brand:talbots`.
- Monitors: `tag:"brand:talbots"` on the Monitors page, or the Monitors tab of
  `talbots.inventory_levels`. The job monitor alerts per job
  (`name:inventory_feed.talbots`).
- Dashboard: the `$brand` template variable on **KnitWell: Data, Delivery &
  Cloud Cost** (warehouse row).

Monitors: Deploy creates the eight brand monitors and the job monitor from
`verticals/retail/extensions.py` (tagged `vertical:retail dd-demo-toolkit:true
team:dd-demo-retail incident_domain:data-quality`, plus `brand:<slug>` on the
brand monitors), and teardown deletes them with the other retail monitors. The
brand monitors are anchored by schema and table name (`name:inventory_levels
AND schema:<schema> AND database:knitwell`), not by catalog entity ID, so they
deploy on a fresh org before the warehouse has run; the Agent receives each
one's SQL once its table is in the catalog (checked 2026-12-08: delivered in
about 80 seconds, then values every 5 minutes). Every `setup --clean` gives
them new IDs, so find them by name:

| Brand | Monitor |
|---|---|
| Ann Taylor | `[KnitWell] Ann Taylor: inventory stale over 5 min` |
| LOFT | `[KnitWell] LOFT: inventory stale over 5 min` |
| Talbots | `[KnitWell] Talbots: inventory stale over 5 min` |
| Chico's | `[KnitWell] Chico's: inventory stale over 5 min` |
| WHBM | `[KnitWell] White House Black Market: inventory stale over 5 min` |
| Soma | `[KnitWell] Soma: inventory stale over 5 min` |
| Lane Bryant | `[KnitWell] Lane Bryant: inventory stale over 5 min` |
| Haven Well Within | `[KnitWell] Haven Well Within: inventory stale over 5 min` |
| all, one group per brand job | `[KnitWell] Inventory feed job failing, by brand (OpenLineage)`: failed runs of `inventory_feed.*` (`data-jobs alert`, `query_dialect: aastra`, jobs found by the catalog search ``search for data_job where `integration:knitwell-feeds AND name:inventory_feed.*` ``). |

The eight brand monitors are `data-quality alert`, custom SQL, anchored on that
brand's own `<schema>.inventory_levels` table (so each shows on that table's
Monitors tab) and tagged `brand:<slug>`: seconds since the newest `updated_at`,
critical > 300 (5 min), warning > 180, every 5 min. That is both the table
freshness check and the per-brand staleness check: Postgres keeps no table
last-modified time, so built-in table freshness has nothing to read. Verified
2026-12-03 with a 9-minute Talbots stall on the test stack: Talbots went to
**Alert**, the other seven stayed OK.

A first cross-brand monitor (one custom SQL over all brands, anchored on the
`knitwell` database entity) was removed: database-anchored monitors are never
delivered to the Agent, so anchor custom SQL on a table.

How Data Observability reaches the warehouse: the monitor's SQL arrives at
`datadog-agent-retail` over Remote Configuration (product `DO_QUERY_ACTIONS`),
the Agent merges it into its Postgres check (`agent configcheck` shows
`Configuration source: do-query-actions` with the monitor IDs) and runs it on
the monitor's schedule.

Real limits, stated plainly:

- **Data Observability for PostgreSQL is in Preview.** It is usable in the AOP
  org today (checked 2026-12-03: queries delivered to the Agent, results
  reported, per-brand monitor groups live). It needs Agent 7.81.0 or later and
  Remote Configuration on the org, the API key and the Agent (all three on).
- The job monitor needs `query_dialect: aastra`. With the `metric` dialect the
  API accepts it but it stays **No Data** whatever the `job_type`, although the
  runs and failures are in Datadog (Jobs page, error spans,
  `data_jobs.completed_duration` with `status:error`). With `aastra`, 8 brand
  groups appear within a couple of minutes. Checked 2026-12-08 with
  `make incident NAME=stale-inventory`: the first Talbots FAIL run landed at
  04:20 and the Talbots group alerted at 04:22, the other seven stayed OK. That
  is the fastest Data Observability signal in the incident, well before the
  staleness monitor.
- The Talbots incident lasts about 9 minutes, Talbots crosses 5 minutes stale
  about 6 minutes in, and the monitors run every 5 minutes, so the alert lands
  late in the incident or just after it (one evaluation, sometimes none).
- Catalog entries for the tables come from the OpenLineage events
  (`source: do-intake`, no columns). Columns are in Database Monitoring
  (schema collection) already. The earlier single `knitwell` schema and its
  un-suffixed jobs (`inventory_feed`, ...) are left over from the first layout
  and go stale; ignore them.

## Vercel front end (the Datadog Vercel integration's data path)

Each brand site is a Vercel project (`<brand>-storefront`, also its RUM service).
Datadog's Vercel integration takes no Agent: Vercel's Log Drain and Trace Drain
send the data. `docker/knitwell_storefront/vercel_drain.py` turns every request
the storefront serves into the Log Drain records Vercel would send (static/ISR
and image assets with `proxy.vercelCache`, Edge Middleware, Function stdout and
`REPORT` lines with the real request span's `traceId`, builds per deployment,
Instant Rollback, Firewall log-mode hits on the card-testing bot) and posts them
to the logs intake with `ddsource=vercel`. Datadog then auto-installs its own
read-only **Vercel** log pipeline (verified 2026-12-08: REPORT parsing, Error
Tracking from Function stack traces, `projectName` as service, `traceId`).

- Edge PoPs: iad1, cle1, sfo1, pdx1, yul1, lhr1 (stable per RUM session);
  Functions run in iad1, cle1, sfo1. APM request spans carry `vercel.region`,
  `vercel.edge_region`, `vercel.deployment_id`, `vercel.project`.
- The retail extension deploys the "KnitWell: Vercel log drain" pipeline (brand
  lookup, durations in the integration's units) and log-based metrics named as
  the integration's: `vercel.requests`, `vercel.functions.invocations`,
  `.duration` (ns), `.execution` (us), `.memorysize`, `.max_memory_used`,
  `.errors`, `vercel.builds.build_count`; plus `retail.vercel.requests.static`,
  `.cache_hit`, `.errors` (5xx), `.client_errors`, `retail.vercel.bandwidth`,
  `retail.vercel.edge.middleware.duration`, `retail.vercel.firewall.matches`.
  Tags: `service` (project), `brand`, `region` (PoP on edge metrics, Function
  region on function metrics), `resource_name` (route), `version` (deployment).
- Dashboards: **KnitWell: Vercel Front End** and **KnitWell: Tap to Pickup, End
  to End** (the deck's tap-to-pickup journey and detect-to-fix loop).
- Incident `vercel-region` (`/_demo` or `make incident NAME=vercel-region`, manual
  only, 15 min): Chico's ships "read promo rules from Edge Config"; reads from
  cle1 take 1.8-3.4s, a Midwest promo pushes Chico's shoppers through cle1, and
  P1 "[Retail] Vercel: Checkout Function Slow in One Region" fires (Bits
  investigates). APM shows the `edge-config.get` span; Instant Rollback ends it.
- Stand-in limits: the drain is built by the storefront, not by Vercel, so the
  `vercel.*` metrics are log-based metrics, not the integration's own pipeline
  output; no `external` source and no Trace Drain (ddtrace sends APM directly).
  `RETAIL_VERCEL_DRAIN=false` turns it off.

## Live incidents (three, disjoint by brand, namespace, domain and time)

Timings apply only in `auto` mode; in `manual` mode each runs only when triggered.

| Plugin | First run | Repeats | What happens |
|---|---|---|---|
| `express_pay_flag_regression.py` | ~1–2 min | every 20–30 min | **LOFT web**: express-pay-v2 flag 0 → 50% → checkout failures ~35% → conversion drops ~3.2% → ~1.4% → rollback. Real LOFT RUM sessions on the flag fail at checkout too. |
| `stale_inventory_recs.py` | ~15–17 min | every 30–40 min | **Talbots**: inventory feed goes 45 min stale → ~38% of AI recs out of stock → lift ~12% → ~1.5%, AI revenue −70% → backfill. CTR barely moves. Real Talbots PDPs show out-of-stock recs. |
| `card_testing_attack.py` | ~31–34 min | every 40–50 min | **Chico's**: card-testing botnet → declines ~28% → App & API Protection blocking rule → declines back to ~4% → attack fades. The block is real: see "Real App & API Protection blocking" below. |

LOFT's app, the stores, and every other brand stay at baseline during each
incident. That isolation is what makes the RCA land.

## Conventions specific to this vertical

- Plugin-owned metrics have drift 0 and a range wide enough for their
  excursion (STYLE_GUIDE §9.6). Each plugin holds every node it owns at
  baseline outside its incident.
- Counters have drift 0 and integer midpoints, so nothing emits fractional orders.
- Model-eval nodes are `count: 1` per model and all sit on the first
  brand/region. Split them `by {device_model}`, never by brand.
- Plugins publish their phase to `/cascade-state/retail-*.json` for the
  storefront (STYLE_GUIDE §9.8).
- The simulator's hospitality RUM metrics emitter stays off. Real RUM comes
  from the storefront.
