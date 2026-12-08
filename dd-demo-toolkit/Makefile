# dd-demo-toolkit — common docker compose and dev tasks.
#
# SE front door: `make ui` (preflight + launch the web UI — start there).
# Everything else in this file is advanced / power-user / CI tooling.
# Run `make help` to see what's available.
#
# Secret handling: targets that hit Datadog (up / setup / teardown / ui /
# teardown-all) wrap the underlying command in `op run --env-file=.env --`.
# The .env file holds op:// references; the real secrets stay in 1Password
# and are resolved into short-lived process env vars at command time, per
# the corp secret-handling policy. See README § "Handling secrets".

# Use the same compose project name for every call so containers from
# different working directories don't fragment. Defaults to the dir name,
# which is what compose does anyway — being explicit is safer when this
# Makefile is invoked from a parent directory.
COMPOSE_PROJECT_NAME ?= dd-demo-toolkit
export COMPOSE_PROJECT_NAME

# `--remove-orphans` prunes containers from services that have been
# removed/renamed (kills the "setup-run-*" leftover warnings).
COMPOSE := docker compose
UP_FLAGS := --remove-orphans
# `--rm` makes one-shot `compose run` containers self-delete on exit,
# which is what setup / teardown / teardown-all want.
RUN_FLAGS := --rm --remove-orphans

# `op run --env-file=.env --` resolves op:// references in .env into env
# vars for the child process. Plain values in .env pass through unchanged,
# so this also works during the transition period before all keys are
# migrated to 1Password.
#
# Inside `make shell` (DD_SECRETS_SESSION=1) the secrets are already in the
# environment from a single prompt, so OP_RUN only re-reads the non-secret
# .env values and never calls `op` again.
ifeq ($(DD_SECRETS_SESSION),1)
OP_RUN := python3 scripts/secrets_session.py exec --
_CHECK_OP_DEPS :=
else
OP_RUN := op run --env-file=.env --
_CHECK_OP_DEPS := _check-op-live
endif

# Read active sub-vertical from .env (empty if not set).
_SUB_VERTICAL := $(shell grep '^DD_DEMO_SUB_VERTICAL=' .env 2>/dev/null \
                   | cut -d= -f2 | tr -d ' \r')

# Read explicit DBM flag from .env (empty if not set).
_DBM := $(shell grep '^DD_DEMO_DBM=' .env 2>/dev/null | cut -d= -f2 | tr -d ' \r')

# Activate the `dbm` profile when DD_DEMO_DBM=true OR DD_DEMO_SUB_VERTICAL=payment-processor.
# ey and bd are resource-only overlays — no extra profile needed.
_DBM_PROFILE := $(if $(or $(filter true,$(_DBM)),$(filter payment-processor,$(_SUB_VERTICAL))),--profile dbm,)

# Read the mock-app (Sensing Hospital) flag from .env (empty if not set).
_MOCK_FLEET := $(shell grep '^DD_DEMO_MOCK_FLEET=' .env 2>/dev/null | cut -d= -f2 | tr -d ' \r')

# Activate the `mock-app` profile when DD_DEMO_MOCK_FLEET=true. Adds the real
# Datadog Agent + instrumented microservices + edge fleet to the default
# lifecycle so they ride along with `make up`.
_MOCK_PROFILE := $(if $(filter true,$(_MOCK_FLEET)),--profile mock-app,)

# Read the agentic LLM-Obs demo flag from .env (empty if not set).
_AGENTIC := $(shell grep '^DD_DEMO_AGENTIC=' .env 2>/dev/null | cut -d= -f2 | tr -d ' \r')

# Activate the `agentic` profile when DD_DEMO_AGENTIC=true. Adds the agentless
# Ascension Care Companion (multi-step agent traces + evaluations streamed
# straight to Datadog LLM Observability) so it rides along with `make up`/`make ui`.
_AGENTIC_PROFILE := $(if $(filter true,$(_AGENTIC)),--profile agentic,)

# Read the retail storefront flag from .env (empty if not set).
_RETAIL_SF := $(shell grep '^DD_DEMO_RETAIL_STOREFRONT=' .env 2>/dev/null | cut -d= -f2 | tr -d ' \r')

# Activate the `retail-storefront` profile when DD_DEMO_RETAIL_STOREFRONT=true.
# Adds the RUM-instrumented KnitWell storefront + Playwright shopper traffic, so
# the retail vertical gets genuine RUM sessions alongside the simulator.
_RETAIL_SF_PROFILE := $(if $(filter true,$(_RETAIL_SF)),--profile retail-storefront,)

# Activate the `retail-network` profile whenever DD_DEMO_VERTICAL=retail, unless
# DD_DEMO_RETAIL_NETWORK=false. Adds the simulated store + data-center network
# (snmpsim + a Datadog Agent polling it into Network Device Monitoring).
_VERTICAL := $(shell grep '^DD_DEMO_VERTICAL=' .env 2>/dev/null | cut -d= -f2 | tr -d ' \r')
_RETAIL_NET := $(shell grep '^DD_DEMO_RETAIL_NETWORK=' .env 2>/dev/null | cut -d= -f2 | tr -d ' \r')
_RETAIL_NET_PROFILE := $(if $(filter retail,$(_VERTICAL)),$(if $(filter false,$(_RETAIL_NET)),,--profile retail-network),)

# Activate the `retail-dataobs` profile whenever DD_DEMO_VERTICAL=retail, unless
# DD_DEMO_RETAIL_DATAOBS=false. Adds the KnitWell Postgres warehouse + the feed
# loader (real tables, OpenLineage jobs into Data Observability). The Agent that
# watches it (datadog-agent-retail) rides the retail-storefront profile.
_RETAIL_DO := $(shell grep '^DD_DEMO_RETAIL_DATAOBS=' .env 2>/dev/null | cut -d= -f2 | tr -d ' \r')
_RETAIL_DO_PROFILE := $(if $(filter retail,$(_VERTICAL)),$(if $(filter false,$(_RETAIL_DO)),,--profile retail-dataobs),)

# Activate the `synthetics` profile (private-location worker) whenever its config
# exists at .secrets/synthetics-pl-config.json, same rule as the UI. For retail,
# `make retail-synthetics-pl` writes it (KnitWell Stores Lab private location),
# so the browser checkout tests can reach the private retail-storefront service.
_SYNTH_PROFILE := $(if $(wildcard .secrets/synthetics-pl-config.json),--profile synthetics,)

# The EY LLM Obs experiment runner (`ey-experiment` profile) runs with every
# vertical except retail, so a KnitWell org shows KnitWell's experiments only.
_EY_PROFILE := $(if $(filter retail,$(_VERTICAL)),,--profile ey-experiment)

# Combined profile flags for the default lifecycle targets.
_LIFECYCLE_PROFILES := $(_DBM_PROFILE) $(_MOCK_PROFILE) $(_AGENTIC_PROFILE) $(_RETAIL_SF_PROFILE) $(_RETAIL_NET_PROFILE) $(_RETAIL_DO_PROFILE) $(_SYNTH_PROFILE) $(_EY_PROFILE)

.PHONY: help check-op migrate-secrets \
        build rebuild up up-d down logs ps \
        setup teardown teardown-all \
        up-data-obs down-data-obs logs-data-obs logs-dbt dbt-run-now \
        up-mock-app down-mock-app build-mock-app logs-mock-app remediate \
        up-traffic down-traffic logs-traffic \
        up-synthetics down-synthetics synthetics-create synthetics-delete \
        retail-synthetics-pl retail-synthetics-create retail-synthetics-run retail-synthetics-delete \
        retail-synthetics-pause-browser retail-synthetics-resume-browser \
        rum-create rum-delete rum-provision ccm-generate ccm-upload \
        logs-payment-processor \
        logs-experiment incident express-pay-rotation \
        clean-orphans clean-all \
        ui ui-install doctor _preflight _ui-docker-refresh test validate-live

help: ## List available targets
	@echo ""
	@echo "  SE front door:  make ui   — preflight + launch the web UI (start here)."
	@echo "  Everything below is advanced / power-user / CI tooling."
	@echo ""
	@awk 'BEGIN {FS = ":.*## "} /^[a-zA-Z_-]+:.*## / { printf "  \033[36m%-18s\033[0m %s\n", $$1, $$2 }' $(MAKEFILE_LIST)

## -- Secret handling ---------------------------------------------------------

shell: ## ★ Resolve 1Password secrets ONCE (one fingerprint) and open a shell where make never prompts again
	@python3 scripts/secrets_session.py shell

check-op: $(_CHECK_OP_DEPS) ## Verify the 1Password CLI is installed and authenticated (skipped inside `make shell`)
	@:

_check-op-live:
	@command -v op >/dev/null || { \
	    echo ""; \
	    echo "  ✗ The 1Password CLI (\`op\`) is not installed."; \
	    echo "    Install:  brew install --cask 1password-cli"; \
	    echo "    Sign in:  eval \"\$$(op signin)\""; \
	    echo "    Then re-run this make target."; \
	    echo ""; \
	    echo "  Corp policy: secrets live in 1Password, not in .env."; \
	    echo "  See README § 'Handling secrets' for details."; \
	    echo ""; \
	    exit 1; \
	}
	@# Auth probe: `op vault list` works under both the desktop-app
	@# biometric integration AND the `eval "$(op signin)"` session-token
	@# path. `op whoami` is unreliable with biometric integration in op
	@# 2.x — it asks for a default-account context the integration
	@# doesn't populate. `vault list` only succeeds when the session is
	@# actually live, which is what we actually care about.
	@op vault list >/dev/null 2>&1 || { \
	    echo ""; \
	    echo "  ✗ \`op\` is installed but isn't authenticated to a vault."; \
	    echo "    Desktop app users:  open 1Password, unlock it, then re-run."; \
	    echo "    Otherwise:          eval \"\$$(op signin)\" then re-run."; \
	    echo ""; \
	    exit 1; \
	}

migrate-secrets: ## Print step-by-step instructions to migrate a plain .env to 1Password
	@echo ""
	@echo "  Migrating a plain-text .env to 1Password-backed references"
	@echo "  ==========================================================="
	@echo ""
	@echo "  1. Pick a 1Password vault you have write access to (Employee is fine):"
	@echo "       op vault list"
	@echo ""
	@echo "  2. Create a single 1Password item with both keys as fields:"
	@echo "       op item create --category 'API Credential' \\"
	@echo "         --title 'Datadog' --vault Employee \\"
	@echo "         api-key='<paste API key here>' \\"
	@echo "         app-key='<paste APP key here>'"
	@echo ""
	@echo "  3. Update .env to reference the item. Replace the two secret lines"
	@echo "     with these (matching whatever vault/item/field names you used):"
	@echo "       DD_API_KEY=op://Employee/Datadog/api-key"
	@echo "       DD_APP_KEY=op://Employee/Datadog/app-key"
	@echo ""
	@echo "  4. Verify the resolution works:"
	@echo "       op run --env-file=.env -- env | grep DD_API_KEY"
	@echo "     (should print the real key, NOT the op:// literal)"
	@echo ""
	@echo "  5. Revoke the old key in Datadog (https://app.datadoghq.com/organization-settings/api-keys)"
	@echo "     if it was ever copied anywhere outside 1Password — including any backups"
	@echo "     of the old .env, your shell history, or commit drafts."
	@echo ""

## -- Build / lifecycle -------------------------------------------------------

build: ## Build images (uses cache; faster)
	$(COMPOSE) --profile setup --profile teardown --profile teardown-all $(_LIFECYCLE_PROFILES) build

rebuild: ## Build images from scratch (--no-cache; slower, deterministic)
	$(COMPOSE) --profile setup --profile teardown --profile teardown-all $(_LIFECYCLE_PROFILES) build --no-cache

up: check-op ## Start otel-collector + simulator (+ DBM and/or mock-app stacks per .env flags)
	$(OP_RUN) $(COMPOSE) $(_LIFECYCLE_PROFILES) up $(UP_FLAGS)

up-d: check-op ## Same as `up` but detached
	$(OP_RUN) $(COMPOSE) $(_LIFECYCLE_PROFILES) up $(UP_FLAGS) -d

down: ## Stop and remove the long-running services + any orphans
	$(COMPOSE) $(_LIFECYCLE_PROFILES) down --remove-orphans

logs: ## Tail logs from running services
	$(COMPOSE) $(_LIFECYCLE_PROFILES) logs -f

ps: ## Show running containers for this project
	$(COMPOSE) ps

## -- One-shot toolkit actions (profile-gated) --------------------------------

setup: check-op ## Deploy demo resources for $$DD_DEMO_VERTICAL (and overlay if set)
	$(OP_RUN) $(COMPOSE) --profile setup run $(RUN_FLAGS) setup

teardown: check-op ## Tear down resources for $$DD_DEMO_VERTICAL
	$(OP_RUN) $(COMPOSE) --profile teardown run $(RUN_FLAGS) teardown

teardown-all: check-op ## Nuke every dd-demo-toolkit:true resource across all verticals
	$(OP_RUN) $(COMPOSE) --profile teardown-all run $(RUN_FLAGS) teardown-all

## -- Data Streams Monitoring stack (EY AOP demo) -----------------------------

up-data-obs: check-op ## Start the EY DSM stack: kafka + dd-agent + 3 Python workers
	$(OP_RUN) $(COMPOSE) --profile data-obs up $(UP_FLAGS) -d

down-data-obs: ## Stop only the EY DSM stack (leaves otel-collector + simulator running)
	$(COMPOSE) --profile data-obs down --remove-orphans

logs-data-obs: ## Tail logs from the EY DSM workers (producer / pipeline / eval)
	$(COMPOSE) logs -f data-obs-producer data-obs-feature-pipeline data-obs-eval-consumer

logs-dbt: ## Tail logs from the dbt runner (build cycles + datadog-ci upload)
	$(COMPOSE) logs -f data-obs-dbt-runner

## -- WasteManagement fleet-at-scale (synthetic hosts + live fleet map) -------
# One local process animates a fleet of collection trucks: each truck becomes
# a distinct Datadog host (wm.truck.* + system.* tagged host:wm-truck-NNNN) AND
# a live dot on a Leaflet map. No AWS, no per-truck container. See
# docker/waste_management/. Runs in the foreground (Ctrl-C to stop).
_WM_DIR := docker/waste_management
_WM_PY  := ../../.venv-ui/bin/python

wm-fleet: check-op ## Run the fleet: emit truck-hosts to Datadog AND serve the live map on :8088
	$(OP_RUN) sh -c 'cd $(_WM_DIR) && PYTHONUNBUFFERED=1 $(_WM_PY) run.py'

wm-fleet-map: ## Map only — serve the live fleet map on :8088 (no Datadog, no creds needed)
	cd $(_WM_DIR) && PYTHONUNBUFFERED=1 $(_WM_PY) server.py

wm-fleet-dashboard: check-op ## Create the WasteManagement Fleet Operations dashboard (Host Map + KPIs)
	$(OP_RUN) sh -c 'cd $(_WM_DIR) && $(_WM_PY) deploy_dashboard.py create'

wm-fleet-dashboard-delete: check-op ## Delete the WasteManagement Fleet Operations dashboard
	$(OP_RUN) sh -c 'cd $(_WM_DIR) && $(_WM_PY) deploy_dashboard.py delete'

wm-fleet-demo: check-op ## One-shot: (re)start fleet + tunnel detached and embed the live map in the dashboard. Run this before a demo.
	$(OP_RUN) bash $(_WM_DIR)/demo_up.sh

wm-fleet-demo-down: ## Stop the detached fleet demo (fleet + Cloudflare tunnel)
	-pkill -f "\.venv-ui/bin/python run.py" 2>/dev/null || true
	-pkill -f "cloudflared tunnel --url http://localhost:8088" 2>/dev/null || true
	@echo "stopped WM fleet demo (fleet + tunnel)"

## -- MDES Apple Pay provisioning (Mastercard) — synthetic logs + dashboards --
# Recreates two Mastercard Splunk dashboards (operational + troubleshooting) on
# a 100% synthetic MDES log stream. Standalone (not a verticals/ vertical); see
# docker/mc_apple_mdes/. Log stream runs in the foreground (Ctrl-C to stop).
_MC_DIR := docker/mc_apple_mdes
_MC_PY  := ../../.venv-ui/bin/python

mc-apple-dashboards: check-op ## Create the two MDES Apple Pay dashboards (operational + troubleshooting)
	$(OP_RUN) sh -c 'cd $(_MC_DIR) && $(_MC_PY) deploy_dashboards.py create'

mc-apple-dashboards-delete: check-op ## Delete the two MDES Apple Pay dashboards
	$(OP_RUN) sh -c 'cd $(_MC_DIR) && $(_MC_PY) deploy_dashboards.py delete'

mc-apple-logs: check-op ## Run the live synthetic MDES log stream -> Datadog (foreground)
	$(OP_RUN) sh -c 'cd $(_MC_DIR) && PYTHONUNBUFFERED=1 $(_MC_PY) run.py'

mc-apple-demo: check-op ## One-shot: deploy dashboards + start the log stream detached. Run before a demo.
	$(OP_RUN) bash $(_MC_DIR)/demo_up.sh

mc-apple-demo-down: ## Stop the detached MDES log stream
	-pkill -f "run.py --tag mc-apple-mdes" 2>/dev/null || true
	@echo "stopped MDES Apple Pay log stream"

## -- Sensing Hospital mock app (real Datadog Agent) --------------------------

up-mock-app: check-op ## Start the Sensing Hospital mock app: dd-agent + microservices + edge fleet
	$(OP_RUN) $(COMPOSE) --profile mock-app up $(UP_FLAGS) -d

down-mock-app: ## Stop only the Sensing Hospital mock app
	$(COMPOSE) --profile mock-app down --remove-orphans

build-mock-app: ## Build the Sensing Hospital mock-app images
	$(COMPOSE) --profile mock-app build

logs-mock-app: ## Tail logs from the mock-app microservices + edge fleet + identity-proxy
	$(COMPOSE) logs -f care-portal care-summary-api ai-care-companion rtls-location-service care-experience-platform care-event-router care-event-consumer room-sensing-gateway patient-context-service clinical-alerts-service notification-service edge-device-fleet remediation-controller identity-proxy-jvm

up-traffic: check-op ## Start just the RUM traffic generator (mock-app must be running)
	$(OP_RUN) $(COMPOSE) --profile mock-app up $(UP_FLAGS) -d rum-traffic-generator

down-traffic: ## Stop just the RUM traffic generator (leaves the rest of mock-app running)
	$(COMPOSE) stop rum-traffic-generator

logs-traffic: ## Tail the RUM traffic generator
	$(COMPOSE) logs -f rum-traffic-generator

remediate: ## Manually fire the on-prem remediation (clamp rtls poll rate) against the running mock app
	$(COMPOSE) exec remediation-controller python -c "import requests; print(requests.post('http://localhost:8080/remediate', json={'target':'on-prem'}).json())"

## -- Synthetics (drives RUM traffic via a private location) ------------------

up-synthetics: check-op ## Start the Synthetics private-location worker (needs .secrets/synthetics-pl-config.json)
	$(OP_RUN) $(COMPOSE) --profile synthetics up $(UP_FLAGS) -d synthetics-private-location

down-synthetics: ## Stop the Synthetics private-location worker
	$(COMPOSE) --profile synthetics down --remove-orphans

synthetics-create: check-op ## Create the Sensing Hospital synthetic tests (browser + API) on the private location
	$(OP_RUN) $(COMPOSE) --profile mock-app run --rm --no-deps \
	  -e DD_API_KEY -e DD_APP_KEY -e DD_SITE -e DD_SYNTHETICS_PRIVATE_LOCATION_ID \
	  care-portal python synthetics/manage_synthetics.py create

synthetics-delete: check-op ## Delete the Sensing Hospital synthetic tests
	$(OP_RUN) $(COMPOSE) --profile mock-app run --rm --no-deps \
	  -e DD_API_KEY -e DD_APP_KEY -e DD_SITE \
	  care-portal python synthetics/manage_synthetics.py delete

# KnitWell (retail) Synthetics. Stdlib-only script, run in the storefront image
# (it has CA certs, unlike some Homebrew Pythons). The private location is found
# by name, so no PL ID is needed in .env. Every test is per brand (brand:<slug>).
# AOP allows 5 browser tests, so by default 4 brands get a browser journey and the
# other 4 an API journey; once the quota is raised, switch every brand to browser:
#   make retail-synthetics-create SYNTH_BROWSER_BRANDS=all
SYNTH_BROWSER_BRANDS ?=
_RETAIL_SYNTH := $(OP_RUN) $(COMPOSE) --profile retail-storefront run --rm --no-deps \
	  -e DD_API_KEY -e DD_APP_KEY -e DD_SITE -e DD_RUM_APPLICATION_ID \
	  -e RETAIL_SYNTHETICS_BROWSER_BRANDS=$(SYNTH_BROWSER_BRANDS) \
	  -e RETAIL_SYNTHETICS_PL_CONFIG=/secrets/synthetics-pl-config.json \
	  -v ./docker/knitwell_storefront/synthetics:/synthetics:ro -v ./.secrets:/secrets \
	  retail-storefront python /synthetics/manage_synthetics.py

retail-synthetics-pl: check-op ## Create the KnitWell Stores Lab private location + write .secrets/synthetics-pl-config.json
	@mkdir -p .secrets
	$(_RETAIL_SYNTH) private-location

retail-synthetics-create: check-op ## Create/update the per-brand KnitWell checkout synthetics (SYNTH_BROWSER_BRANDS=all once quota allows)
	$(_RETAIL_SYNTH) create

retail-synthetics-run: check-op ## Run every KnitWell synthetic test now (e.g. right after firing an incident)
	$(_RETAIL_SYNTH) run

retail-synthetics-pause-browser: check-op ## Pause the KnitWell browser tests (worker host can't run Chrome)
	$(_RETAIL_SYNTH) pause-browser

retail-synthetics-resume-browser: check-op ## Resume the KnitWell browser tests
	$(_RETAIL_SYNTH) resume-browser

retail-synthetics-delete: check-op ## Delete the KnitWell synthetic tests (keeps the private location)
	$(_RETAIL_SYNTH) delete

## -- RUM application (browser frontend) --------------------------------------

rum-create: check-op ## Create the RUM browser application; prints applicationId + clientToken to set
	$(OP_RUN) $(COMPOSE) --profile mock-app run --rm --no-deps \
	  -e DD_API_KEY -e DD_APP_KEY -e DD_SITE -e RUM_APP_NAME \
	  care-portal python manage_rum.py create

rum-delete: check-op ## Delete the RUM browser application
	$(OP_RUN) $(COMPOSE) --profile mock-app run --rm --no-deps \
	  -e DD_API_KEY -e DD_APP_KEY -e DD_SITE -e RUM_APP_NAME \
	  care-portal python manage_rum.py delete

rum-provision: check-op ## Turnkey RUM (if 'rum' selected): create app, store token in 1Password, write .env op:// refs. Auto-run by `make ui`.
	$(OP_RUN) ./.venv-ui/bin/python -m dd_demo_toolkit_ui.provision_rum

## -- Cloud Cost Management (mock FOCUS billing) ------------------------------

ccm-generate: ## Generate mock AdventHealth FOCUS billing CSV (docker/sensing_hospital/ccm/focus_costs.csv)
	./.venv-ui/bin/python docker/sensing_hospital/ccm/mock_billing.py generate

ccm-upload: check-op ## Best-effort upload of the mock FOCUS costs to Datadog CCM Custom Costs
	$(OP_RUN) ./.venv-ui/bin/python docker/sensing_hospital/ccm/mock_billing.py upload

dbt-run-now: check-op ## Trigger an immediate dbt build (no need to wait for the loop interval)
	$(OP_RUN) $(COMPOSE) exec data-obs-dbt-runner bash -c 'cd /dbt_project && dbt build 2>&1 | tail -30'

## -- Database Monitoring stack (DBM demo — any vertical) --------------------

logs-payment-processor: ## Tail logs from the authorization DB worker
	$(COMPOSE) logs -f authorization-db-worker

## -- LLM Obs Experiments (continuous, runs alongside simulator) --------------

logs-experiment: ## Tail logs from the continuous EY LLM Obs experiment runner
	$(COMPOSE) logs -f llm-experiment

incident: ## Fire an incident NOW, e.g. `make incident NAME=express-pay [BRAND=soma]` (retail: express-pay | stale-inventory | card-testing | content-drift | vercel-region)
	@test -n "$(NAME)" || { echo "usage: make incident NAME=<trigger-key> [BRAND=<brand slug>]"; exit 2; }
	docker exec dd-demo-simulator sh -c 'printf "%s" "$(BRAND)" > /cascade-state/trigger-$(NAME)'
	@echo "Triggered '$(NAME)'$(if $(BRAND), on $(BRAND),) — starts on the next simulator tick (≤15s)."

express-pay-rotation: ## Pause or resume the rotating express-pay incident: `make express-pay-rotation STATE=off|on` (no restart)
	@case "$(STATE)" in \
	  off) docker exec dd-demo-simulator touch /cascade-state/express-pay-rotation-off && echo "Express-pay rotation paused." ;; \
	  on) docker exec dd-demo-simulator rm -f /cascade-state/express-pay-rotation-off && echo "Express-pay rotation resumed (next slot on the clock)." ;; \
	  *) echo "usage: make express-pay-rotation STATE=off|on"; exit 2 ;; \
	esac

## -- Cleanup -----------------------------------------------------------------

clean-orphans: ## Remove exited orphan containers from this project
	@# `compose down --remove-orphans` would also stop running services;
	@# this surgical variant only deletes the exited orphans we don't want.
	@orphans=$$(docker ps -a \
	    --filter "label=com.docker.compose.project=$(COMPOSE_PROJECT_NAME)" \
	    --filter "status=exited" \
	    --format '{{.Names}}'); \
	if [ -z "$$orphans" ]; then \
	    echo "no orphans to remove"; \
	else \
	    echo "removing orphans:"; printf '  %s\n' $$orphans; \
	    echo "$$orphans" | xargs docker rm; \
	fi

clean-all: ## Stop everything for this project, remove containers + orphans
	$(COMPOSE) $(_DBM_PROFILE) down --remove-orphans --volumes

## -- Local UI (Phase 1, runs on the SE's laptop, not in Docker) --------------

ui-install: ## Create .venv-ui (Python 3.13) and install editable + UI extras
	@command -v python3.13 >/dev/null || \
	    { echo "python3.13 not found. brew install python@3.13"; exit 1; }
	python3.13 -m venv .venv-ui
	./.venv-ui/bin/pip install --quiet --upgrade pip
	./.venv-ui/bin/pip install -e '.[dev,ui]'

doctor: ## Preflight the front door (op, docker, port, .env, vertical, credentials, assets)
	@./.venv-ui/bin/python -m dd_demo_toolkit_ui.doctor

_preflight:  # internal: preflight gate for `make ui` — hard-stops only on blocking issues (e.g. op not signed in). Docker is optional/non-blocking.
	@./.venv-ui/bin/python -m dd_demo_toolkit_ui.doctor --quick

_ui-docker-refresh:  # internal: Docker is OPTIONAL. If it's up, refresh images so the simulator/Deploy tabs are ready; if not, launch the UI in local mode.
	@# Build only, never `down`: a running demo stack keeps running and the UI
	@# adopts it (Simulator shows Running; Stop/Start recreate it from the fresh
	@# images). Taking the stack down here silently killed a live demo.
	@if docker info >/dev/null 2>&1; then \
	    echo "  Docker detected — refreshing images for the simulator/Deploy tabs (running containers keep running)…"; \
	    $(COMPOSE) --profile setup --profile teardown --profile teardown-all $(_LIFECYCLE_PROFILES) build || true; \
	else \
	    echo "  Docker not running — launching the UI in local mode."; \
	    echo "  (Configure / Validate / Deploy assets work without Docker; start Docker or Colima only for the local simulator.)"; \
	fi

ui: check-op _preflight _ui-docker-refresh rum-provision ## ★ SE front door — preflight, (optional) Docker image refresh, provision RUM, then launch the web UI. http://127.0.0.1:8765
	$(OP_RUN) ./.venv-ui/bin/dd-demo-ui

test: ## Run the unit + static analysis test suite (no secrets needed)
	./.venv-ui/bin/pytest tests/ --no-cov -q -m "not integration"

validate-live: check-op ## Run LIVE Datadog data checks (requires make up first). For local asset linting use `dd-demo validate`.
	$(OP_RUN) ./.venv-ui/bin/pytest tests/ -m integration -v --no-cov
