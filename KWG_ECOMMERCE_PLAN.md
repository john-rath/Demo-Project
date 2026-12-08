# KnitWell Group (KWG) — Retail "Art of the Possible" Demo Plan

Status: **v1 scaffold built** (`dd-demo-toolkit/verticals/retail/`, see §7). Stack details still unverified. Onsite is **12/8, 11am–4pm at the KWG office (Fort Myers)**; the
"Art of the Possible in Retail" slot is **45 min**. Criteria source: the "onsite prep KWG" Google Slides deck.

> Correction: KWG = **KnitWell Group**, not Kilwins (an earlier assumption). Nothing here relates to Kilwins.

## 1. Who they are (public sources; treat as company-reported)

- Holding company formed in 2023 by Sycamore Partners, one operating company over eight women's fashion brands:
  **Ann Taylor, LOFT, Talbots, Chico's, White House Black Market, Soma, Lane Bryant, Haven Well Within**
  (Chico's, WHBM, Soma joined Jan 2024; Lane Bryant and Haven Well Within later).
- Scale (company-reported): ~$6B sales, ~3,000 stores, ~45k associates, 20M+ loyalty customers.
- Fort Myers, FL campus runs product and customer-facing functions for Chico's, Soma and WHBM (matches the dinner in Ft. Myers).
- Channels: stores (POS), e-commerce, some wholesale. July 2026: chose **ESW** for cross-border e-commerce
  (pricing, payments, duties, fraud, logistics), live in ~7 weeks.
- One third-party profile claims Salesforce Commerce Cloud + Workday. **Unverified — confirm with Sam & Lakshmi.**

Sources: knitwellgroup.com, Wikipedia (KnitWell Group), Retail TouchPoints, PR Newswire (ESW announcement).

## 2. What the deck says they care about

| Deck theme | Implication for the demo |
|---|---|
| 2027 priorities: AI rollout (quality, cost, governance) & data strategy; **tooling and brand consolidation**; cloud cost; enabling non-technical users | One platform across 8 brands; business-user dashboards, not just engineer views |
| Cyber 5 highlights / peak readiness | Peak-season story: load, checkout health, per-brand impact |
| BitsAI ($2k credits), MTTD/MTTR, closing the remediation loop | Show detect → investigate → remediate with Bits AI |
| AI metrics: cost, time to market, conversion impact, same volume/marketing → better or worse output | LLM recs tied to revenue/conversion, with experiment comparison |
| Demo asks: LLM product recommendations (evals, experimentation), AI Gateway (cost & governance), Data Observability | Three AI/data assets (below) |
| Security: Code Security, App & API Protection, Infra/Cloud Posture, AI Guard (prompt injection) | Security signals on the same services as the journey |
| Art of the possible: E2E RUM + analytics (POS, web/mobile, SDLC, DO, AO), feature flags & experimentation | Journey + SDLC assets |
| Teams: FE/BE eng, analytics, POS, product | Persona-based dashboards |
| Onsite goals: Agent Observability + AI Gateway PoV kickoff, Data Observability deep dive, E2E use cases | Leave behind PoV criteria draft |

## 3. Proposed centralized platform (modeled as a toolkit vertical)

Built as the `retail` vertical, `env_prefix: retail` (generic, so other multi-brand retailers can reuse it).
Brands are values of a `brand` location dimension; channel is `device_type` (`web_storefront` / `mobile_app` /
`pos_store_cluster`), so no new tag keys.

1. **Unified Retail Journey** — browse → PDP → cart → checkout → payment → fulfillment, per brand and channel
   (web, mobile app, store POS). RUM + Synthetics + APM, with business KPIs (conversion, AOV, cart abandonment).
2. **Store/POS health** — POS transaction success, payment gateway latency, store-level outages next to digital,
   so peak-day questions ("online or in-store?") answer in one view.
3. **Cyber 5 command center** — per-brand orders/min, checkout errors, inventory/OMS lag, third-party (payments, ESW, tax) dependency health.
4. **AI product recommendations** — LLM Observability traces, eval scores (relevance/hallucination), cost per rec,
   conversion lift vs control; experiment view.
5. **AI Gateway** — spend by brand/team/model, rate limits, policy blocks, AI Guard prompt-injection findings.
6. **Data observability** — freshness/volume/quality on the catalog, pricing, inventory and customer tables feeding recs and analytics.
7. **SDLC** — deploy markers, feature flags/experiments with guardrail metrics, DORA by brand.
8. **Security** — Code Security / ASM-API Protection / posture findings mapped to checkout and rec services.
9. **Persona dashboards** — FE eng, BE eng, analytics, POS ops, product/merchandising.

Narrative to validate: *one incident, many lenses* — e.g. a bad deploy or flag change on one brand's checkout during
peak surfaces in RUM, traces and the flag, is root-caused by Bits AI, and is rolled back; not a scripted linear walkthrough
(user prefers standalone assets, see memory).

## 4. Build approach (existing infra only)

- New vertical dir under `dd-demo-toolkit/verticals/`, modeled on `hospitality` / `waste_management` configs; reuse simulator and
  `make ui` flow. No bespoke Docker stacks.
- Follow STYLE_GUIDE: no `p95:`/`p99:` on gauges (avoid percentile metrics generally), no new tag keys, round values at source.
- Validate with `dd-demo validate --vertical <name>` (0 errors) and add a hermetic test if engine code changes.

## 5. Open questions (for Sam & Lakshmi / discovery)

1. Actual stack: commerce platform (SFCC?), POS vendor, mobile apps, cloud(s), feature-flag tool, data warehouse?
2. Which brands are on the shared platform vs still separate (consolidation scope)?
3. What is live for LLM recs today (model/provider, gateway) vs planned?
4. Who attends: analytics, POS, product — names and what each wants to see.
5. Cyber 5 results: any incidents we can reference for the story?
6. Current Datadog footprint by brand (RUM, APM, LLM Obs, Security) to avoid demoing what they already have.

## 6. Next steps

1. Confirm stack/brands (above), then pick 3–4 headline assets for the 45-minute slot.
2. ~~Scaffold the vertical~~ done (v1, §7).
3. Draft Agent Observability / AI Gateway PoV success criteria as the onsite leave-behind.

## 7. What's built (v2, deployed to the Art of the Possible tenant 2026-12-02)

Direction from the user: treat the open discovery questions as optional and show the ideal end state, even past the
2027–28 scope. Everything is live in the **Art of the Possible Demo** org (keys: 1Password `Employee/Datadog`).
`dd-demo validate --vertical retail` shows 0 errors, the full test suite passes, and the redeploy created 41
resources with 0 errors.

| Layer | What's there |
|---|---|
| Executive | **KnitWell Portfolio — Brand Command Center**: one row per brand (revenue, checkout success, conversion, stores, AI lift, AI/cloud spend, feed freshness), live alerts, Cyber 5 readiness. |
| Retail journey | **Omnichannel Journey** dashboard; a **real RUM-instrumented storefront** for all 8 brands (Session Replay, funnel, feature-flag evaluations, errors, rage clicks) driven by Playwright shoppers. |
| AI | `product-recommender` LLM Obs traces; **real LLM Obs Experiments** (3 models × 2 prompt versions, retail evaluators); AI Recommendations & Gateway dashboard. |
| Security | **Security in the AI Era** dashboard: card testing, bots, credential stuffing, edge blocking, AI Guard. |
| Data / SDLC / cost | Data, Delivery & Cloud Cost dashboard; feed freshness is part of the AI story. |
| Live incidents | LOFT flag → checkout; Talbots stale feed → out-of-stock AI recs; Chico's card-testing attack. Each has monitors, and the first two have RCA notebooks. |
| Close the loop | 3 workflows (flag rollback, recommender fallback, block card testing). The act steps are no-ops until a connection is bound. |
| Stores + data centers (built 2026-12-03; NDM devices, dashboard and monitors deployed to the tenant 2026-12-03, simulator aggregates pending a merge into the live branch) | ~95 real **NDM** devices (`retail-network` profile, on by default): one sample store per brand (FortiGate 60F, FortiSwitch, 2x Aruba AP-515, Cradlepoint LTE, APC UPS, Zebra printer) plus Fort Myers DC1 and the Columbus DR colo DC2 (ASR, Palo Alto, FortiGate SD-WAN hubs, Nexus fabric, F5, NetApp, ESXi, Infoblox, ClearPass, UPS/PDU/CRAC), with LLDP topology. The simulator adds estate-wide aggregates for POS lanes, PIN pads, handhelds, RFID, SD-WAN and Wi-Fi, plus DC platforms (vSphere, Xstore Office, backups, DCIM). New **Stores & Data Centers** dashboard and 5 monitors. The vendor stack is assumed; confirm it in discovery. |

Incidents run on demand: `DD_DEMO_INCIDENT_MODE=manual`, then `http://localhost:8810/_demo` or
`make incident NAME=express-pay|stale-inventory|card-testing`. They start within 15s and shopper traffic shifts
toward the affected brand.

Known gaps:
- Workflow "act" steps and Slack notifications need connections bound in the UI before they run.
- ~~No real Feature Flags~~ fixed: `express-pay-v2` is a native Datadog Feature Flag (env `demo`, rule
  `brand ONE_OF loft`). `retail-flag-controller` provisions it and moves the real rollout through the Feature Flags
  API, and the storefront evaluates it with `@datadog/openfeature-browser`, so RUM flag tracking and exposures are
  native. Demo mode (default) moves the real rule 0 → 50% → 0 in about 9 minutes. Optional canary mode
  (`RETAIL_FLAG_MODE=canary`) runs a Datadog CANARY with the native [RUM] Error count guardrail on ABORT.
  Datadog paces that (~12 min window), so pre-run it before a meeting. Rollout, exposures and the
  treatment-vs-control comparison are verified live; the automatic abort itself hasn't been observed yet.
- ~~The storefront backend isn't APM-traced~~ fixed 12/03 (ddtrace, App & API Protection, RUM↔APM linking).
- Built 12/07 (README "Fabric commerce, AI product content and the store POS"): one storefront service per brand;
  KnitWell's real stack (Vercel front end → Fabric cart → Fabric OMS → MongoDB, Fabric PIM); AI-written product
  descriptions per brand with evals, cost, Experiments, AI Guard on supplier pages and a content-drift incident;
  the cloud POS pilot (RUM) vs legacy Xstore lanes with BOPIS; real mobile-web sessions on iOS/Android profiles.
- Still stand-ins: Snowflake (the warehouse is Postgres), fabric and Vercel (look-alike services), the model calls
  (copy is composed; evals, AI Guard verdicts and costs are real). Native Mobile RUM needs Xcode on the demo Mac.
- The EY `llm-experiment` runner starts on every `make up` (no profile gate). Stop it for KnitWell sessions.
