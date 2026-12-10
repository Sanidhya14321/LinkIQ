# LinkIQ: ask your databases with small models on Superlinked SIE.
PY      ?= .venv/bin/python
PORT    ?= 8300
STATE   ?= .linkiq
PG      ?= postgresql://synapseiq@127.0.0.1:55432
export DO_NOT_TRACK := 1
export SIE_TELEMETRY_DISABLED := 1

.PHONY: setup sie sie-gen dev test check-real check-features check-search check-mcp demo-db browser mcp clean

setup:            ## Python 3.12 venvs for the app and for the SIE server
	uv venv -q --python 3.12 .venv && uv pip install -q --python $(PY) -e ".[dev]"
	uv venv -q --python 3.12 .venv-sie && uv pip install -q --python .venv-sie/bin/python "sie-server[local]"

sie:              ## SIE: embeddings, rerank, GLiNER, GLiClass on 127.0.0.1:8080
	.venv-sie/bin/sie-server serve --host 127.0.0.1 -p 8080

sie-gen:          ## SIE generation (Apple Silicon, MLX) on 127.0.0.1:8081
	uvx --with "mlx-lm>=0.30.7" --from sie-server sie-server serve -b sglang --host 127.0.0.1 -p 8081

dev:              ## the app on :$(PORT) (datasets in $(PG)/linkiq_datasets)
	LINKIQ_STATE=$(STATE) LINKIQ_DATASETS_URL=$(PG)/linkiq_datasets $(PY) -m uvicorn linkiq.app:app --host 127.0.0.1 --port $(PORT)

test:             ## unit tests (no database or SIE needed)
	$(PY) -m pytest -q tests

check-real:       ## answers on Chinook + World Bank vs SQL ground truth (needs local Postgres; SIE optional)
	$(PY) -m scripts.check_real

demo-db:          ## the linkiq_demo tickets database for column types and masking (local Postgres)
	psql $(PG)/postgres -qc "DROP DATABASE IF EXISTS linkiq_demo" -c "CREATE DATABASE linkiq_demo"
	psql $(PG)/linkiq_demo -q -f scripts/demo_db.sql

check-features:   ## one or more end-to-end checks per Superlinked feature (needs make dev + make demo-db)
	$(PY) -m scripts.check_features

check-search:     ## search recall: dense vs sparse vs hybrid
	$(PY) -m scripts.eval_search

check-mcp:        ## the MCP server over stdio with a fresh token
	$(PY) -m scripts.check_mcp

browser:          ## Chrome journey against a running `make dev` (PLAYWRIGHT=path/to/node_modules/playwright if not global)
	node tests/browser.cjs http://127.0.0.1:$(PORT)

mcp:              ## the MCP server over stdio (LINKIQ_TOKEN=liq_pat_...)
	LINKIQ_URL=http://127.0.0.1:$(PORT) $(PY) -m linkiq.mcp_server

clean:
	rm -rf $(STATE) .pytest_cache
