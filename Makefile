# LinkIQ: ask your databases with small models on Superlinked SIE.
PY      ?= .venv/bin/python
PORT    ?= 8300
STATE   ?= .linkiq
PG      ?= postgresql://linkiq@127.0.0.1:55432
# Optional, git-ignored: LINKIQ_SIE_API_KEY=... uses Superlinked SIE Cloud instead of local `make sie` / `make sie-gen`.
-include .env
export LINKIQ_SIE_API_KEY LINKIQ_WAHA_KEY LINKIQ_WAHA_HMAC LINKIQ_WAHA_ALLOW
export DO_NOT_TRACK := 1
export SIE_TELEMETRY_DISABLED := 1

.PHONY: up down waha waha-bridge tour demo travel-data check-alliance check-orchestrator check-integration setup sie sie-gen dev test lint check-real check-heldout check-search check-mcp check-privacy check-labels check-systems check-cloud check-mcp-tools check-real-world demo-system shots ux-scan mcp clean

setup:            ## Python 3.12 venvs for the app (locked versions, uv.lock) and for the SIE server
	uv sync -q --extra dev
	uv venv -q --python 3.12 .venv-sie && uv pip install -q --python .venv-sie/bin/python "sie-server[local]"

sie:              ## SIE: embeddings, rerank, GLiNER, GLiClass on 127.0.0.1:8080
	.venv-sie/bin/sie-server serve --host 127.0.0.1 -p 8080

sie-gen:          ## SIE generation (Apple Silicon, MLX) on 127.0.0.1:8081
	uvx --with "mlx-lm>=0.30.7" --from sie-server sie-server serve -b sglang --host 127.0.0.1 -p 8081

up:               ## Apple containers: Postgres 17 (linkiq-pg) + the app (linkiq-app) on 127.0.0.1:$(PORT), SIE Cloud from .env
	container system start >/dev/null
	container start linkiq-pg 2>/dev/null || container run -d --name linkiq-pg -p 127.0.0.1:55432:5432 -e POSTGRES_USER=linkiq \
	  -e POSTGRES_HOST_AUTH_METHOD=trust -e PGDATA=/var/lib/postgresql/data/pg -v linkiq-pgdata:/var/lib/postgresql/data postgres:17
	container build -t linkiq:local -f Containerfile .
	-container stop linkiq-app 2>/dev/null; container delete linkiq-app 2>/dev/null
	container run -d --name linkiq-app -p 127.0.0.1:$(PORT):8300 --env-file .env -v "$(CURDIR)/$(STATE):/state" \
	  -e PG_HOST=$$(container inspect linkiq-pg | python3 -c 'import json,sys;print(json.load(sys.stdin)[0]["status"]["networks"][0]["ipv4Address"].split("/")[0])') \
	  -e LINKIQ_DATASETS_URL=$(PG)/linkiq_datasets -e LINKIQ_SYSTEMS_PRIVATE=1 linkiq:local

down:             ## stop the Apple containers (Postgres data stays in the linkiq-pgdata volume)
	-container stop linkiq-app linkiq-pg

dev:              ## the app on :$(PORT) (datasets in $(PG)/linkiq_datasets; systems on localhost allowed for local dev)
	LINKIQ_STATE=$(STATE) LINKIQ_DATASETS_URL=$(PG)/linkiq_datasets LINKIQ_SYSTEMS_PRIVATE=1 $(PY) -m uvicorn linkiq.app:app --host 127.0.0.1 --port $(PORT)

check-alliance:   ## F25: three orgs on Wayfare's Stays + Flights, sharing agreements on every path (needs make dev)
	$(PY) -m scripts.check_alliance

travel-data:      ## Wayfare's real public data: Postgres flights + stays (read-only logins) and the files in .data/travel/files
	$(PY) -m scripts.travel_data

demo:             ## the demo account (demo@linkiq.local / linkiq-demo): System 1, every source and feature proven (needs travel-data, dev)
	$(PY) -m scripts.demo

tour:             ## one pinned conversation in the demo account that walks through every feature, live (needs dev + demo)
	$(PY) -m scripts.tour

check-integration:  ## F23/F24: live HTTPS + plain-HTTP services through every feature (needs make dev with LINKIQ_SYSTEMS_HTTP_HOSTS=httpbin.org)
	$(PY) -m scripts.check_integration

check-orchestrator: ## F26: questions across sources (Stays + Flights + live ECB rates) vs SQL and the API (needs make dev)
	$(PY) -m scripts.check_orchestrator

check-real-world: ## F19-F22: Flights + Stays + public APIs, ask everything, row rules, guardrails, costs (needs make dev)
	$(PY) -m scripts.check_real_world

check-mcp-tools:  ## F18: MCP tools generated per person, over stdio (needs make dev + make demo-system)
	$(PY) -m scripts.check_mcp_tools

check-cloud:      ## with LINKIQ_SIE_API_KEY set: which LinkIQ models SIE Cloud offers, one tiny call per role
	$(PY) -m scripts.check_cloud

test:             ## unit tests (no database, SIE or network needed)
	$(PY) -m pytest -q tests

lint:             ## ruff (pyflakes + import order + bugbear subset; see pyproject.toml)
	$(PY) -m ruff check linkiq scripts tests

check-real:       ## answers on Wayfare's Flights + Stays vs SQL ground truth (needs make travel-data; SIE optional)
	$(PY) -m scripts.check_real

check-heldout:    ## held-out questions on Flights + Stays, written before the first run (eval/heldout.json)
	$(PY) -m scripts.check_heldout

check-search:     ## search recall: dense vs sparse vs hybrid
	$(PY) -m scripts.eval_search

check-mcp:        ## the MCP server over stdio with a fresh token
	$(PY) -m scripts.check_mcp

check-privacy:    ## masking (Wayfare Support's ticket export), invites, concurrency, train-only ML fitting, search keys (needs make dev)
	$(PY) -m scripts.check_privacy

check-labels:     ## F40: label a ticket CSV's text column, then ask about the labels (needs make dev + SIE)
	$(PY) -m scripts.check_labels

waha:             ## F47: WAHA (WhatsApp Web gateway) in a container on 127.0.0.1:3100; scan its QR at /dashboard
	@test -n "$(LINKIQ_WAHA_KEY)" -a -n "$(LINKIQ_WAHA_HMAC)" || { echo "set LINKIQ_WAHA_KEY and LINKIQ_WAHA_HMAC in .env"; exit 1; }
	$(or $(shell command -v docker),container) run -d --name linkiq-waha -p 127.0.0.1:3100:3000 -v "$(CURDIR)/.waha:/app/.sessions" \
	  -e WAHA_API_KEY="$(LINKIQ_WAHA_KEY)" -e WAHA_BASE_URL=http://127.0.0.1:3100 -e WAHA_DASHBOARD_USERNAME=linkiq -e WAHA_DASHBOARD_PASSWORD="$(LINKIQ_WAHA_KEY)" \
	  -e WHATSAPP_HOOK_URL=http://$(or $(LINKIQ_WAHA_BRIDGE),192.168.64.1:8301)/api/waha/webhook -e WHATSAPP_HOOK_EVENTS=message,session.status \
	  -e WHATSAPP_HOOK_HMAC_KEY="$(LINKIQ_WAHA_HMAC)" -e WHATSAPP_DEFAULT_ENGINE=$(or $(LINKIQ_WAHA_ENGINE),GOWS) devlikeapro/waha:arm

waha-bridge:      ## F47: forwards only WAHA's signed webhook from the container network to the app (app stays on 127.0.0.1)
	$(PY) -m scripts.waha_bridge

demo-system:      ## Wayfare Support on :8400, as an MCP server (/mcp) and a REST API (/openapi.json); key: demo-key
	$(PY) -m scripts.demo_system

check-systems:    ## company systems over HTTPS end to end (needs make dev + make demo-system); writes eval/systems.json
	$(PY) -m scripts.check_systems

shots:            ## screenshots of the demo account into docs/shots (needs make dev + make demo; PLAYWRIGHT=path if not global)
	node tests/shots.cjs http://127.0.0.1:$(PORT) docs/shots

ux-scan:          ## every page at 1440/1024/390 px: nothing outside the window, no squeezed columns (needs make demo)
	node tests/ux_scan.cjs http://127.0.0.1:$(PORT) .ux-scan

mcp:              ## the MCP server over stdio (LINKIQ_TOKEN=liq_pat_...)
	LINKIQ_URL=http://127.0.0.1:$(PORT) $(PY) -m linkiq.mcp_server

clean:
	rm -rf $(STATE) .pytest_cache

check-policies:  ## F46: GraphRAG over the traveller policies: hit@5, faithfulness, refusals, 0 wrong
	$(PY) -m scripts.check_policies
