# CLAUDE.md

LinkIQ: ask PostgreSQL databases in plain English, merge datasets and prepare ML data, with small models on
Superlinked SIE (local `sie-server`). Built for a hackathon sponsored by Superlinked. Licence: Apache-2.0. Public repo:
https://github.com/Sanidhya14321/LinkIQ.

**Features:** `docs/FEATURES.md` lists the 32 features. All are done, and each has its evidence on its
status line. For new work, add a feature there first, then implement, prove it in `scripts/demo.py` (the Wayfare demo
account) or a check suite, and update its status line.

## Commands

```sh
make setup                      # .venv (app, Python 3.12) and .venv-sie (SIE server)
make check-cloud                # LINKIQ_SIE_API_KEY in .env: hosted SIE Cloud instead of make sie / sie-gen
make sie                        # SIE on 127.0.0.1:8080: encode / score / extract
make sie-gen                    # SIE generation (MLX, Apple Silicon) on 127.0.0.1:8081: Qwen3.5-4B
make dev                        # app on http://127.0.0.1:8300 (state in .linkiq/)
make test                       # unit tests, no DB or SIE
make travel-data                # Wayfare's real public data: Postgres flights + stays, files in .data/travel/files
make waha / waha-bridge         # F47: WhatsApp through WAHA (free, self-hosted; docs/whatsapp-waha.md)
make demo-system                # Wayfare Support on :8400: MCP at /mcp (bearer demo-key), REST at /openapi.json (X-API-Key)
make demo                       # demo account demo@linkiq.local / linkiq-demo (Dana Reyes, Wayfare): every source and
                                # feature proven vs SQL, files and live APIs; eval/demo.json, stored in the app (Results)
make check-real                 # 39 questions vs SQL ground truth on Flights + Stays; must stay 0 wrong
make check-heldout              # 32 held-out questions (written before the first run, never changed); must stay 0 wrong
make check-orchestrator         # F26: cross-source questions (Stays + Flights + live ECB) vs SQL and the API, 0 wrong
make check-alliance             # F25: three companies on Stays + Flights, sharing agreements on every path
make check-real-world           # F19-F22: Flights, Stays, ECB, Open-Meteo, DeepWiki; ask everything, row rules, guard, costs
make check-integration          # F23/F24: ECB (HTTPS) + httpbin (plain HTTP, LINKIQ_SYSTEMS_HTTP_HOSTS=httpbin.org)
make check-mcp-tools            # F18: generated MCP tools over stdio (needs make dev + make demo-system)
make check-privacy              # masking (Wayfare Support's ticket export as CSV), invites, concurrency, train-only ML
make check-systems              # company systems end to end (needs make dev + make demo-system)
make check-search / check-mcp   # search recall per mode on Flights; MCP over stdio with a fresh token
make lint                       # ruff (also runs in CI with the unit tests: .github/workflows/ci.yml)
make shots                      # screenshots of the demo account into docs/shots (needs make demo)
make ux-scan                    # every page at 1440/1024/390 px: nothing outside the window, no squeezed table columns
LINKIQ_SIE_API_KEY= LINKIQ_SIE_URL=http://127.0.0.1:9 LINKIQ_SIE_GEN_URL=http://127.0.0.1:9 .venv/bin/python -m scripts.check_real
                                # SIE off: must stay 0 wrong (asking back is fine); same for scripts.check_heldout
```

Local Postgres 17 on 127.0.0.1:55432. The superuser is named `linkiq`. Readers: `flights_reader@…/flights`
(OurAirports + OpenFlights) and `stays_reader@…/stays` (Inside Airbnb: Lisbon, Porto, Barcelona). Datasets are written to
`…/linkiq_datasets`. The old Chinook, Northwind, World Bank and tickets databases are gone; don't bring them back.
The PostgreSQL `PATH` for `psql`: `/opt/homebrew/opt/postgresql@17/bin`.
Restart the app after Python changes: `pkill -f "uvicorn linkiq.app"`, then `make dev`.

## Architecture (see README.md)

- `linkiq/planner.py`: guard → follow-up → plan memory → route (SIE encode + rerank) → filters (profiled values +
  GLiNER) → rules (using column types) → GLiNER2 slots → small LLM (tool-call JSON plan with verified examples).
  Each step appends to `trace`. Two valid readings return `res.choices` as `{label, plan}`; the UI posts the chosen
  plan back as `choice`.
- `linkiq/memory.py`: plan reuse (cosine ≥ 0.95 plus an exact *signature* of values, numbers and operation words,
  per schema key) and verified examples. Never loosen the signature: it is what keeps reuse from being wrong.
- `linkiq/search.py`: hybrid index in the SQLite `vectors` table (dense float16 + sparse JSON + text hash). It is
  built in a background thread on connect/unlock, re-encodes only changed rows and is dropped with the workspace.
- `linkiq/profiling.py`: at connect, GLiClass column types (`meta["types"]`) and GLiNER PII from values. A column
  where 60% or more of values are personal is withheld; fewer means it is masked (`meta["mask"]`) and
  `workspaces.mask_values` runs on every path out (answers, listings, search). Names alone never hide a column.
- `linkiq/extras.py`: join suggestions, question groups, verified takeaway (numbers must be in the rows),
  translation (asks back if the output isn't English), and the find_columns/match_values lookups.
- `linkiq/query.py`: the only place SQL is written. It checks plans (shared tables, personal columns, foreign-key
  joins, fan-out guard) and runs them READ ONLY with a timeout and row cap.
- `linkiq/sie.py`: SIE client. With `LINKIQ_SIE_API_KEY` it uses SIE Cloud (`https://api.superlinked.com`, Bearer
  key sent only to that origin, 503/429 retried up to 90 s, same-origin 303 results followed, 401/402/403 set
  `account_error` and stop calls). Never log or commit the key. Encode, score and extract take the plain model name in the URL path. Use `safe()` for
  every call so LinkIQ still works when SIE is down. The local chat endpoint has no `response_format`, so plans come
  back as tool-call arguments.
- `linkiq/service.py`: ask (translation → planner → mask), conversations, summaries, search, suggestions, saved
  tools, feedback, insights, models/warm-up.
- `linkiq/workspaces.py`: connect, personal-data detection, value profiling, unlock, team.
- `linkiq/datasets.py`: the dataset engine, adapted through `glue.py`.
- `linkiq/systems.py`: company systems over HTTPS (workspace kind `system`): a minimal MCP Streamable HTTP client
  and OpenAPI 3 tool discovery, `check_url` before every request, tool routing (encode + rerank), LLM tool choice
  (`sie.chat_tool`), `grounded()` (every argument value must come from the question, else `kind: "confirm"` with the
  form), results tabulated then `protect()`ed (personal columns by name, spans masked). Never loosen grounding or let a
  non-read-only tool run without `confirmed` from a session.
- `linkiq/alliance.py` (F25): orgs, alliances, sharing agreements. A share becomes the partner's scope (`query.Policy`),
  so every path that applies row rules applies the agreement; paths that can't (search, values, table export) refuse.
- `linkiq/connectors.py` (F28): files (CSV/XLSX/JSON), file URLs and Google Sheets become dataset tables via
  `import_csv` (refresh: `replace_csv` + `workspaces.reload`); SQLite files are stored under `<state>/files/` and
  connected as `kind: database` with `meta["engine"] == "sqlite"`. Their SQL lives in `query.py` (`lite_*`, a dialect
  switch inside `compile_plan`); never accept a `sqlite://` URL from a person. GraphQL systems live in `systems.py`.
- `linkiq/router.py` (F19): ask everything. Cards per source, SIE encode + rerank; routes only when both agree with a
  clear lead and no other source covers every word of the question, else asks which source. Never loosen this.
- `linkiq/orchestrator.py` (F26): questions that name two or more sources get a validated DAG of steps (planner per
  database step, `systems.plan` per tool step) and one fixed combine in Python. A step that would be capped is run after
  the others with their keys pushed down as an `IN` filter (`push_keys`). Never loosen `validate()` (sub-question
  words from the question or schema, full coverage) or let a combine drop unmatched keys.
- `linkiq/guard.py` (F21): rules, then the guard model (Qwen3Guard on SIE Cloud) before routing or planning.
- Row rules (F20): `members.scope`, applied only in `query.compile_plan(..., scope)`. Any new path that returns rows
  must go through `compile_plan` with `who.scopes`, or refuse for scoped members (as search, values and export do).
- Costs (F22): `sie.costs()`; the middleware in `app.py` bills each request to a feature (`FEATURES`) and sets
  `x-linkiq-sie-credits`. Background threads set `sie.FEATURE` themselves.
- `linkiq/adapt.py` + `linkiq/glossary.py` (F27): self-test on connect (background, `recall=False`, rows of the
  planner's plan vs a constructed plan; only matching pairs stored as `source='selftest'` verified examples) and a
  per-workspace glossary of validated plan fragments the planner places first (`Planner._with_terms`, `honours`).
  Never store a self-test pair whose rows didn't match; never answer a question naming a term without the term.
- `linkiq/corrections.py` (F29): "wrong, because …" -> one LLM call proposes a fix (tool/inputs/defaults/fields, or a plan),
  checked (read-only, schema, `grounded`/`ungrounded`), tested (changes the result, expected value, recorded `test_cases`),
  applied only by an owner in a session as a versioned `tool["fix"]` or a `source='correction'` plan, rollback-able.
  Never apply a fix whose tests failed, or let a token apply one. `Planner.fast` defers to corrected questions.
- `linkiq/places.py`: fixed place-name <-> code tables (TX = Texas) used by `systems.grounded`.
- `linkiq/knowledge.py` (F30): links between sources (profiled-value containment, no model), place facts (lat/lon of a
  place a question names, from any readable source; disagreement -> none) and notes (shown with answers). Database and
  dataset sources only; never partner or row-scoped ones.
- Role-aware joins (F31): `Schema.choose` raises `ambiguous_join` when a table is reached several ways; plans name the
  key column in `via`; `planner.pick_role` reads "to"/"from"/"destination country". Never pick a path silently.
- Chat commands (F32): `web/commands.js` turns exact commands (open a page, switch source, run a saved tool, lists,
  help) into app actions before `ask()` calls the API. Never let it match loosely: a data question must reach the planner.
- Findings: `POST/GET /api/findings` keep a demo or check run in the app (migration 9; the Results page).
- `linkiq/store.py`: schema changes go in `MIGRATIONS` (numbered, `PRAGMA user_version`); never edit an old one.
- `linkiq/mcp_server.py`: MCP over stdio (mcp 2.x: `MCPServer`, not FastMCP), with a read-only personal token.
  It has 12 fixed tools (`system_tools`, `call_system_tool` for systems, `refresh_tools`) plus tools generated per person
  by `linkiq/mcp_tools.py` (F18: one per shared table, saved question and read-only system tool; served from
  `/api/mcp/manifest`, every call checked server-side by `/api/mcp/tools/{name}/call`). Never generate tools for
  personal columns, filters on masked columns, or system tools that change data. List results arrive as `structured_content` (see `scripts/check_mcp.py`).

## SIE quirks found the hard way

- GLiNER2 `output_schema`: the root is an object; properties must be strings, string enums or arrays of strings.
  It sometimes rejects its own output ("does not match output_schema"), so retry with a leaner schema.
- Encode batches over a few hundred items return 400: batch at 256.
- `gliclass-base-v1.0` is weak at column types (1/10); `gliclass-modern-large-v3.0` gets 7/10. Use types only as a
  fallback for unhelpfully named columns, never to override a plainly named one.
- On this 24 GB laptop about ten models swap; warm calls take 9 to 40 ms. Use `/api/models/warm` before demos.
- SIE Cloud has its own catalogue (55 models; none of the local MiniLM/granite/gliclass-base): `sie.CLOUD_MODELS` maps
  each role to one probed with `make check-cloud`. GLiNER2 `output_schema` returns 500 there (labels work); the slots
  tier falls to the LLM. Plan memory stores the embedding model per row (migration 2) and re-encodes rows from another
  model: never compare vectors across models. Cloud answers take about 2.5 s median; first calls can take 30 s (cold).
- `web/`: vanilla JS, no build step. `narrate.js` writes the text answers.

## Rules that must hold

1. **Models never write SQL.** They fill in plans; `query.py` validates them and compiles the SQL.
2. **No wrong answers.** If any part of a question (a filter, comparison or grouping) can't be placed, don't answer
   without it: hand it to the LLM or ask back. A refusal or a clarifying question beats a partial answer.
3. Personal columns are withheld everywhere: select, group, filter, export, search index, MCP. Masked columns
   (`meta["mask"]`) are never profiled or returned raw: answers, export, value lookups, join suggestions, dataset
   copies and system results all mask them (`workspaces.hidden()`).
4. Every SIE call has a fallback. Add a `trace` step saying which model did what and how long it took.
5. After any planner or query change, run `make test`, `make check-real` and `make check-heldout`. Add ground-truth
   cases for new abilities. Fix planner gaps with general rules, never database-specific ones; never edit a held-out
   question or its SQL to make it pass.
6. Before using an SIE model or output type, check that the server offers it (`GET /v1/models`, or a 1-item probe).
   Don't assume from documentation.
7. Handlers in `app.py` are plain `def` (FastAPI's thread pool): never make a handler `async` while it calls blocking
   code. Invitations activate only via the one-time link accepted by the invited email.
8. SIE telemetry stays off (`DO_NOT_TRACK=1`) and servers bind to 127.0.0.1.
9. Commit and push only when the user asks. End commit messages with
   `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`. The repo is public, so never commit secrets, tokens
   (including in screenshots) or `.linkiq/`.
