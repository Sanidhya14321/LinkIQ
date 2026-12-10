# CLAUDE.md

LinkIQ: ask PostgreSQL databases in plain English, merge datasets and prepare ML data, with small models on
Superlinked SIE (local `sie-server`). Built for a hackathon sponsored by Superlinked. Public repo:
https://github.com/Sanidhya14321/LinkIQ.

**Work plan:** `docs/FEATURES.md` lists the features to build, in order. Build them one at a time: implement, test,
update the feature's status line in that file, then stop and report before starting the next one.

## Commands

```sh
make setup                      # .venv (app, Python 3.12) and .venv-sie (SIE server)
make sie                        # SIE on 127.0.0.1:8080: encode / score / extract
make sie-gen                    # SIE generation (MLX, Apple Silicon) on 127.0.0.1:8081: Qwen3.5-4B
make dev                        # app on http://127.0.0.1:8300 (state in .linkiq/)
make test                       # unit tests, no DB or SIE
make check-real                 # 34 questions vs SQL ground truth (Chinook + World Bank); must stay 34/34, 0 wrong
LINKIQ_SIE_URL=http://127.0.0.1:9 LINKIQ_SIE_GEN_URL=http://127.0.0.1:9 .venv/bin/python -m scripts.check_real
                                # SIE off: must stay 0 wrong (asking back is fine)
PATH="/opt/homebrew/opt/postgresql@17/bin:$PATH" \
PLAYWRIGHT=/Users/sanidhyavats/Desktop/Vibe-a-thon/ui/.state/browser/node_modules/playwright \
PENGUINS_CSV=/Users/sanidhyavats/Desktop/Vibe-a-thon/.synapseiq/external/penguins/penguins.csv \
node tests/browser.cjs http://127.0.0.1:8300   # 24-check Chrome journey (uses installed Chrome)
```

Local Postgres 17 on 127.0.0.1:55432. The superuser is named `synapseiq` (kept from the earlier project). Readers:
`chinook_reader@…/chinook` and `worldbank_reader@…/worldbank`. Datasets are written to `…/linkiq_datasets`.
Restart the app after Python changes: `pkill -f "uvicorn linkiq.app"`, then `make dev`.

## Architecture (see README.md)

- `linkiq/planner.py`: guard → follow-up → route (SIE encode + rerank) → filters (profiled values + GLiNER) → rules →
  small LLM (tool-call JSON plan). Each step appends to `trace`.
- `linkiq/query.py`: the only place SQL is written. It checks plans (shared tables, personal columns, foreign-key
  joins, fan-out guard) and runs them READ ONLY with a timeout and row cap.
- `linkiq/sie.py`: SIE client. Encode, score and extract take the plain model name in the URL path. Use `safe()` for
  every call so LinkIQ still works when SIE is down. The local chat endpoint has no `response_format`, so plans come
  back as tool-call arguments.
- `linkiq/service.py`: ask, conversations, summaries, semantic search, suggestions, saved tools.
- `linkiq/workspaces.py`: connect, personal-data detection, value profiling, unlock, team.
- `linkiq/datasets.py`: ported from SynapseIQ, adapted through `glue.py`. Keep it shared-compatible.
- `linkiq/mcp_server.py`: MCP over stdio (mcp 2.x: `MCPServer`, not FastMCP), with a read-only personal token.
- `web/`: vanilla JS, no build step. `narrate.js` writes the text answers.

## Rules that must hold

1. **Models never write SQL.** They fill in plans; `query.py` validates them and compiles the SQL.
2. **No wrong answers.** If any part of a question (a filter, comparison or grouping) can't be placed, don't answer
   without it: hand it to the LLM or ask back. A refusal or a clarifying question beats a partial answer.
3. Personal columns are withheld everywhere: select, group, filter, export, search index, MCP.
4. Every SIE call has a fallback. Add a `trace` step saying which model did what and how long it took.
5. After any planner or query change, run `make test` and `make check-real`. Add ground-truth cases for new abilities.
6. Before using an SIE model or output type, check that the server offers it (`GET /v1/models`, or a 1-item probe).
   Don't assume from documentation.
7. SIE telemetry stays off (`DO_NOT_TRACK=1`) and servers bind to 127.0.0.1.
8. Commit and push only when the user asks. End commit messages with
   `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`. The repo is public, so never commit secrets, tokens
   (including in screenshots) or `.linkiq/`.
