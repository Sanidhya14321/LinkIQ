# LinkIQ: ask your databases with small models on Superlinked SIE.
PY      ?= .venv/bin/python
PORT    ?= 8300
STATE   ?= .linkiq
PG      ?= postgresql://linkiq@127.0.0.1:55432
# Optional, git-ignored: LINKIQ_SIE_API_KEY=... uses Superlinked SIE Cloud instead of local `make sie` / `make sie-gen`.
-include .env
export LINKIQ_SIE_API_KEY
export DO_NOT_TRACK := 1
export SIE_TELEMETRY_DISABLED := 1

.PHONY: demo check-adapt check-alliance check-connectors check-orchestrator check-integration setup sie sie-gen dev test lint check-real check-features check-search check-mcp check-privacy check-systems check-northwind check-cloud check-mcp-tools check-real-world demo-db demo-system real-data northwind-db tour browser mcp clean

setup:            ## Python 3.12 venvs for the app (locked versions, uv.lock) and for the SIE server
	uv sync -q --extra dev
	uv venv -q --python 3.12 .venv-sie && uv pip install -q --python .venv-sie/bin/python "sie-server[local]"

sie:              ## SIE: embeddings, rerank, GLiNER, GLiClass on 127.0.0.1:8080
	.venv-sie/bin/sie-server serve --host 127.0.0.1 -p 8080

sie-gen:          ## SIE generation (Apple Silicon, MLX) on 127.0.0.1:8081
	uvx --with "mlx-lm>=0.30.7" --from sie-server sie-server serve -b sglang --host 127.0.0.1 -p 8081

dev:              ## the app on :$(PORT) (datasets in $(PG)/linkiq_datasets; systems on localhost allowed for local dev)
	LINKIQ_STATE=$(STATE) LINKIQ_DATASETS_URL=$(PG)/linkiq_datasets LINKIQ_SYSTEMS_PRIVATE=1 $(PY) -m uvicorn linkiq.app:app --host 127.0.0.1 --port $(PORT)

check-alliance:   ## F25: three orgs on real data (Chinook + Northwind), sharing agreements on every path (needs make dev)
	$(PY) -m scripts.check_alliance

demo:             ## the demo account (demo@linkiq.local / linkiq-demo): real public data and live services, every feature proven (needs make dev)
	$(PY) -m scripts.demo

check-integration:  ## F23/F24: live HTTPS + plain-HTTP services through every feature (needs make dev with LINKIQ_SYSTEMS_HTTP_HOSTS=httpbin.org)
	$(PY) -m scripts.check_integration

check-orchestrator: ## F26: questions across sources (World Bank + Northwind + live ECB rates) vs SQL and the API (needs make dev)
	$(PY) -m scripts.check_orchestrator

check-connectors: ## F28: SQLite file vs Postgres Chinook, xlsx/JSON/Google Sheets by URL, GraphQL (needs make dev, internet); eval/connectors.json
	$(PY) -m scripts.check_connectors

check-real-world: ## F19-F22: real databases + public APIs, ask everything, row rules, guardrails, costs (needs make dev)
	$(PY) -m scripts.check_real_world

check-mcp-tools:  ## F18: MCP tools generated per person, over stdio (needs make dev + make demo-system)
	$(PY) -m scripts.check_mcp_tools

check-adapt:      ## F27: self-test on Chinook, World Bank, Northwind; glossary fixes; held-out Northwind after (eval/adapt.json)
	$(PY) -m scripts.check_adapt

check-cloud:      ## with LINKIQ_SIE_API_KEY set: which LinkIQ models SIE Cloud offers, one tiny call per role
	$(PY) -m scripts.check_cloud

test:             ## unit tests (no database, SIE or network needed)
	$(PY) -m pytest -q tests

lint:             ## ruff (pyflakes + import order + bugbear subset; see pyproject.toml)
	$(PY) -m ruff check linkiq scripts tests

check-real:       ## answers on Chinook + World Bank vs SQL ground truth (needs local Postgres; SIE optional)
	$(PY) -m scripts.check_real

real-data:        ## download the public datasets used by the tour: Northwind (GitHub) and Adult census (Hugging Face)
	mkdir -p .data
	curl -fsSL -o .data/northwind.sql https://raw.githubusercontent.com/pthom/northwind_psql/master/northwind.sql
	curl -fsSL -o .data/adult.csv https://huggingface.co/datasets/scikit-learn/adult-census-income/resolve/main/adult.csv

northwind-db: real-data  ## Northwind in local Postgres with a read-only login (northwind_reader)
	psql $(PG)/postgres -qc "DROP DATABASE IF EXISTS northwind" -c "CREATE DATABASE northwind"
	psql $(PG)/northwind -q -f .data/northwind.sql > /dev/null
	psql $(PG)/northwind -qc "DO \$$\$$BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='northwind_reader') THEN CREATE ROLE northwind_reader LOGIN; END IF; END\$$\$$" \
	  -c "GRANT CONNECT ON DATABASE northwind TO northwind_reader" -c "GRANT USAGE ON SCHEMA public TO northwind_reader" \
	  -c "GRANT SELECT ON ALL TABLES IN SCHEMA public TO northwind_reader"

check-northwind:  ## held-out eval: 41 questions vs SQL on Northwind, a database LinkIQ was never tuned on (eval/northwind.json)
	$(PY) -m scripts.check_northwind

tour:             ## recorded Chrome tour on the real data (docs/demo/, docs/shots/real/); needs make dev, northwind-db, internet
	ADULT_CSV=.data/adult.csv node tests/tour.cjs http://127.0.0.1:$(PORT)
	ffmpeg -y -loglevel error -i docs/demo/tour.webm -c:v libx264 -preset slow -crf 28 -pix_fmt yuv420p -movflags +faststart docs/demo/tour.mp4
	ffmpeg -y -loglevel error -i docs/demo/tour.webm -vf "setpts=PTS/2,fps=5,scale=860:-1:flags=lanczos,split[a][b];[a]palettegen=max_colors=80[p];[b][p]paletteuse=dither=bayer:bayer_scale=4" docs/demo/tour.gif
	rm docs/demo/tour.webm

demo-db:          ## the linkiq_demo tickets database for column types and masking (local Postgres)
	psql $(PG)/postgres -qc "DROP DATABASE IF EXISTS linkiq_demo" -c "CREATE DATABASE linkiq_demo"
	psql $(PG)/linkiq_demo -q -f scripts/demo_db.sql

check-features:   ## one or more end-to-end checks per Superlinked feature (needs make dev + make demo-db)
	$(PY) -m scripts.check_features

check-search:     ## search recall: dense vs sparse vs hybrid
	$(PY) -m scripts.eval_search

check-mcp:        ## the MCP server over stdio with a fresh token
	$(PY) -m scripts.check_mcp

check-privacy:    ## masking, invites, concurrency, train-only ML fitting, search keys (needs make dev + make demo-db)
	$(PY) -m scripts.check_privacy

demo-system:      ## Acme Helpdesk on :8400, as an MCP server (/mcp) and a REST API (/openapi.json); key: demo-key
	$(PY) -m scripts.demo_system

check-systems:    ## company systems over HTTPS end to end (needs make dev + make demo-system); writes eval/systems.json
	$(PY) -m scripts.check_systems

browser:          ## Chrome journey against a running `make dev` (PLAYWRIGHT=path/to/node_modules/playwright if not global)
	node tests/browser.cjs http://127.0.0.1:$(PORT)

mcp:              ## the MCP server over stdio (LINKIQ_TOKEN=liq_pat_...)
	LINKIQ_URL=http://127.0.0.1:$(PORT) $(PY) -m linkiq.mcp_server

clean:
	rm -rf $(STATE) .pytest_cache
