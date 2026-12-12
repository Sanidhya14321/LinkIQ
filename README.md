# LinkIQ

One platform for every backend your company runs. Connect the services and endpoints of many teams and partner
companies (REST APIs with an OpenAPI description, MCP servers, GraphQL APIs) alongside databases, spreadsheets and files,
and ask any of them, or all of them together, in plain English. LinkIQ picks the endpoint, fills its inputs only from the
question, combines results across sources, and lets people say "wrong, because …" to get a tested, versioned fix. It also
merges sources into datasets and prepares data for machine learning. The intelligence is a set of
**small models on [Superlinked SIE](https://superlinked.com/)**: on SIE Cloud with an API key (nothing to download), or
on your own machine. LinkIQ only reads your
databases. On connected systems it switches on read-only tools only; a tool that changes data needs an owner to enable it
and a person to confirm every call. Personal data is withheld from everyone, and every answer shows the SQL or the tool
call that ran.

```
"top 5 genres by revenue"  →  Rock has the highest total revenue at 826.65, followed by Latin (382.14) and Metal (261.36)…
                               public.invoice_line · public.track · public.genre · planned by rules · 371 ms · SQL ▸
```

## For judges: see it in two minutes

![LinkIQ tour on real data](docs/demo/tour.gif)

**[▶ Watch the full 4-minute tour (MP4)](docs/demo/tour.mp4)**: recorded by `make tour`, with every answer on screen checked
against SQL or against the system's own data while it plays.

The tour runs on public data that LinkIQ was **not** built on:

| Data | Source | What it shows |
|---|---|---|
| Northwind (14 tables, 2,155 order lines) | [github.com/pthom/northwind_psql](https://github.com/pthom/northwind_psql) | connect, 17 personal columns withheld, answers, follow-ups, refusals, asking back, search |
| Adult census income (32,561 rows) | [huggingface.co/datasets/scikit-learn/adult-census-income](https://huggingface.co/datasets/scikit-learn/adult-census-income) | CSV upload, ML preparation with a train-only fit |
| Swagger Petstore (live REST API) | [petstore3.swagger.io](https://petstore3.swagger.io/) (OpenAPI 3) | a company system over HTTPS: 8 read-only operations on, 11 that change data off |
| DeepWiki (live MCP server) | [mcp.deepwiki.com](https://mcp.deepwiki.com/) | a remote MCP server: tools not marked read-only need an owner, and each call needs a person's confirmation |

| | | |
|---|---|---|
| ![withheld](docs/shots/real/01-northwind-withheld.png) Personal columns withheld on connect | ![answer](docs/shots/real/02-top-products.png) Answer + the SQL that ran | ![follow-ups](docs/shots/real/03-follow-ups.png) Follow-ups |
| ![refusals](docs/shots/real/04-refusals-and-asking-back.png) Refusals and asking back | ![search](docs/shots/real/05-search.png) Hybrid search | ![ml](docs/shots/real/06-ml-recipe.png) ML recipe (Hugging Face CSV) |
| ![petstore tools](docs/shots/real/08-petstore-tools.png) REST API tools, read-only on | ![petstore](docs/shots/real/09-petstore-answer.png) Answered by a tool call | ![deepwiki](docs/shots/real/11-deepwiki-confirm.png) MCP tool waits for confirmation |
| ![deepwiki answer](docs/shots/real/12-deepwiki-answer.png) Confirmed MCP call | ![activity](docs/shots/real/14-activity.png) Activity | ![models](docs/shots/real/15-models.png) Models on Superlinked SIE |

Every result in one place:

| Check | Result | File |
|---|---|---|
| Held-out Northwind, 41 questions vs SQL | **39 / 41 correct, 0 wrong**, 2 asked back | `eval/northwind.json` |
| Chinook + World Bank, 34 questions vs SQL | **33 / 34, 0 wrong** (SIE off: 31 / 34, 0 wrong) | `eval/real_data.json` |
| Superlinked feature checks | 35 / 35 | `eval/features.json` |
| Company systems (MCP + REST) end to end | 26 / 26 | `eval/systems.json` |
| Privacy, invites, concurrency, ML fitting | 12 / 12 | `eval/privacy.json` |
| Recorded tour on public data / browser journey | 17 / 17 / 35 / 35 | `make tour` / `make browser` |
| Unit tests (no database, SIE or network) | 67 | `make test`, run in CI |

## Design

The landing page and the app were redesigned and reviewed with [Impeccable](https://impeccable.style)'s design
guidance and its deterministic detector. The product brief is [PRODUCT.md](PRODUCT.md) and the visual system is
[DESIGN.md](DESIGN.md).

- **Two surfaces, two jobs.** The signed-out page persuades: sign-up sits in the hero, and the proof is a real answer
  with its SQL. The signed-in app is for getting work done: a dark navigation rail, standard controls, tabular numerals,
  no decoration that doesn't carry state.
- **The evidence ledger.** Every answer ends in an evidence line: tables read (they open on the Data page), which
  step planned it, the time it took, and what was withheld.
- **One signature move: redaction marks.** Withheld columns and masked spans (`[email]`, `[phone number]`) are drawn
  as ink redaction bars, the same mark on the Data page, inside answers, in tool results and on the landing page.
- **Connected.** The Overview lists every source with Ask and Data actions, a first-run checklist, and recent
  conversations. Sources in an answer open their table; search hits open their table; saved tools open in Ask; tables
  have "Ask about it". <kbd>⌘K</kbd>/<kbd>Ctrl K</kbd> jumps to any page, source or conversation, and <kbd>/</kbd>
  focuses the question box.
- **Self-hosted assets.** IBM Plex Sans and Mono (SIL OFL 1.1) and Lucide icons (ISC) ship in `web/`, so the app makes
  no third-party requests.
- **Checked.** `npx impeccable detect` finds 0 issues on the rendered landing page. On 13 signed-in pages it finds only
  four advisories, all about tables that run edge to edge in their card on purpose. Contrast is WCAG AA throughout.

## What it does

| | |
|---|---|
| **Systems** | Connect the tools your company already runs: a remote **MCP server** (Streamable HTTP) or a **REST API** with an OpenAPI 3 spec, with a bearer token, API-key header or basic auth (stored encrypted). Ask in plain English: SIE ranks the tools, the small LLM picks one and fills its inputs, and LinkIQ runs it only if the inputs fit the tool's schema and every value comes from your question. Otherwise it shows the filled-in form. Results are tables with personal columns withheld and emails/phones in text masked. See [Company systems](#company-systems-over-https). |
| **More sources** | Upload a CSV, Excel (.xlsx) or JSON file, or paste a public file URL or a Google Sheet share link: each becomes a dataset table (refreshable from its link). Connect a **SQLite** database file (read-only, same plans compiled for SQLite) or a **GraphQL** service (one read-only tool per query; mutations need an owner and a confirmation). See [F28](docs/FEATURES.md). |
| **Connect** | Paste a read-only `postgresql://` URL. LinkIQ reads the schema and foreign keys and withholds personal columns, recognising them by name and by what their values look like (GLiNER PII). Emails and phone numbers *inside* free text are masked rather than the whole column being hidden. Columns are typed by meaning (GLiClass), so "revenue by country" finds `amt_usd` and `ctry`. The URL is stored encrypted. |
| **Ask** | Plain English, follow-ups ("only Brazil", "by year instead", "top 5"), conversations, summaries, answers as text or tables, CSV download. |
| **Search** | Find rows by meaning ("songs about love") *and* by exact words ("AC/DC", "Op. 27"). Dense and sparse SIE vectors are fused, then reranked by a cross-encoder. The index is stored and updated incrementally, and each hit says how it matched. |
| **Learns** | Plans that worked are reused by meaning (same values only), and answers you mark helpful become worked examples for the small LLM. |
| **Any language** | Ask in Spanish, Hindi and other languages: Qwen translates, and the multilingual embedder checks the wording against your question. |
| **Datasets** | Combine tables, even across databases, with join suggestions matched by meaning; upload a CSV; prepare for ML with an explained recipe (impute, clip, scale, one-hot, date parts, **text → SIE embedding features**, train/test split) and a matching Python recipe. |
| **Team** | Owners and analysts per workspace. Invites, activity log, "what people ask" grouped by meaning, and tables added later can be shared with one click. |
| **Models** | Every Superlinked SIE model LinkIQ uses, with its role, p50/p95 latency and a warm-up button. |
| **Saved tools** | Turn any answer into a fixed, checked query the team can rerun. |
| **Claude / Cursor** | An MCP server with eleven tools (`workspaces`, `describe`, `ask`, `search`, `find_columns`, `match_values`, `suggest_questions`, `saved_tools`, `run_saved_tool`, `system_tools`, `call_system_tool`). It uses a personal, read-only token, so the AI sees exactly what you see and can run only read-only system tools. **Plus tools generated for you**: one per shared table (`chinook_invoice`: columns, filters, limit), one per saved question and one per read-only system tool, rebuilt when you connect, unlock or save something. |

## Why LinkIQ instead of what you use now

| You use today | What it leaves you with | What LinkIQ does instead |
|---|---|---|
| A BI tool (Power BI, Tableau, Metabase) | Dashboards someone must build first; new questions wait for an analyst | Ask in plain English; every answer shows its SQL, sources and the rows behind it |
| Text-to-SQL with a large LLM | The model writes SQL: plausible but wrong answers, personal data in prompts, per-token cost | Small models fill in a plan; LinkIQ checks and compiles it. **0 wrong** on 34 + 41 real questions; it asks back instead of guessing |
| Warehouse assistants (Genie, Cortex Analyst) | One warehouse, one vendor, your data moved there first | Any PostgreSQL, plus MCP servers and REST APIs where they already are, in one question box |
| A RAG chatbot over documents | Answers "about" the data, not from it; no row-level access | Answers computed from live rows, with row rules per person enforced in the SQL compiler |
| Hand-built MCP servers | One per database, written and maintained by hand | MCP tools generated per person from what they can see, rebuilt when anything changes |

The trade-offs are honest: LinkIQ answers questions a plan can express (measures, groupings, filters, time, top-N,
joins along foreign keys), not arbitrary SQL; it asks back more often than an LLM that always answers; and on SIE Cloud
an answer takes about 2.5 to 5 seconds.

## One assistant over all your data

Connect databases, datasets and company systems once; then ask **every source at once** (Ask → "Ask every source", or
`POST /api/ask`, or the `ask_anything` MCP tool). Superlinked SIE picks the source: a card per source (tables,
columns, sample values, tool descriptions), ranked by dense vectors and the reranker. LinkIQ answers only when both
agree and no other source fits the question's words as well; otherwise it asks which source you mean. Follow-ups stay
with their source.

- **Roles:** owners connect, share, invite and set rules; analysts ask; personal tokens (Claude, Cursor) only read.
- **Row rules per person (region, country, team):** an owner limits an analyst to some rows (e.g. `orders.ship_country
  in France`). The rule is added inside the SQL compiler, so totals, groupings, child tables (order lines of French
  orders) and AI-tool calls all see only those rows. Search and export are off for them, since they can't apply rules.
- **Guardrails:** every question passes rules and then Qwen3Guard (Superlinked SIE Cloud) before anything reads it.
  Prompt injection, jailbreaks and harmful requests are refused and audited; data questions pass (0 false blocks on 34
  real questions).
- **Personal data:** withheld or masked on every path, for every role (unchanged).
- **Combined knowledge:** merge tables across databases into a dataset (join suggestions matched by meaning), and the
  dataset becomes one more source to ask.
- **One answer from several sources (F26):** "Northwind revenue by ship country converted from USD to EUR at the
  latest ECB rate" or "World Bank population in 2020 of the countries Northwind ships to". The small LLM proposes
  steps (a sub-question per database, a read-only tool call per system) and one combine from a fixed set (`convert`,
  `join`, `filter`, `union`); LinkIQ checks every step's words against the question, plans each database step with the
  normal planner under your row rules, grounds every tool input, matches key values across sources ("USA" → "United
  States", shown) and combines the rows in Python. Anything it can't place, ground or match asks back
  (`make check-orchestrator`, `eval/orchestrator.json`).

Proven on real data and real public services by `make check-real-world` (21/21, `eval/real_world.json`): World Bank
and Northwind in Postgres, the European Central Bank's exchange rates (Frankfurter, OpenAPI), the US National Weather
Service (weather.gov, OpenAPI) and DeepWiki (remote MCP). Answers are checked against SQL and against the live APIs.

## What it costs on Superlinked SIE Cloud

Every SIE Cloud response reports the credits it charged; LinkIQ adds them up per feature and per model
(`GET /api/costs`, the Models page, and an `x-linkiq-sie-credits` header on every response). A $20 account starts at
2,000,000 credits, so **one credit is $0.00001**. Measured (`eval/costs.json`, `eval/real_world.json`):

| What | Credits | Cost |
|---|---|---|
| One question, end to end (guard, routing, planning, masking) | about 23 | **$0.00023** (about 4,000 questions per $1) |
| One small-LLM call (Qwen3.5-4B: plan fallback, translation, insight) | about 14 | $0.00014 |
| One guard check (Qwen3Guard-Gen-4B) | about 1.7 | $0.000017 |
| One embedding / rerank / GLiNER / GLiClass call | 1 to 6 | $0.00001 to $0.00006 |
| Connecting a database (profiling, PII, column types) | about 40 | $0.0004 |
| Search index, built once per database (World Bank + Northwind) | 679 | $0.0068 |
| Every check in this README, run on SIE Cloud | about 14,000 | $0.14 |

Locally (`make sie`) the same models cost nothing per call but need the RAM.

## All 28 Superlinked SIE features

Every feature runs on **Superlinked SIE** on your own machine, and each is proven end to end by `make check-features`.
Status and evidence for each one: [docs/FEATURES.md](docs/FEATURES.md).

| # | Feature | Superlinked SIE call · model | Evidence |
|---|---|---|---|
| F1 | Asymmetric encoding: questions as queries, tables and rows as documents | `encode` (`is_query`) · all-MiniLM-L6-v2 | search eval in `eval/search.json` |
| F2 | Hybrid search: dense + sparse, fused by rank, then reranked; each hit says how it matched | `encode` dense + sparse · granite-30m-sparse, `score` · ms-marco cross-encoder | top-1 hybrid 10/11 exact names, 9/10 descriptive |
| F3 | Persistent, incremental vector index in SQLite, built in the background | `encode` | Chinook 5,259 rows: 31 s first build, 0.03 s unchanged rebuild |
| F4 | Semantic plan cache: reuse only with the same values, numbers and operation | `encode` | repeat question 348 ms instead of 7.7 s; "top 3" never gets the "top 5" plan |
| F5 | Structured-extraction planner between the rules and the LLM | `extract` · GLiNER2 (`fastino/gliner2-base-v1`) | "count of tracks, organised according to their genre" now answered per genre |
| F6 | Worked examples retrieved for the small LLM planner | `encode` + `score` | saved tools, chosen readings and 👍 answers become verified examples |
| F7 | Personal data by entity type, masking inside free text | `extract` · GLiNER PII | demo DB: 3 notes masked, 47 stay readable |
| F8 | Column semantic types (zero-shot) | `extract` · GLiClass `gliclass-modern-large-v3.0` | "total revenue by country" → `sum(amt_usd) by ctry` |
| F9 | Join suggestions and semantic joins across databases | `encode` | `billing_country` ↔ `country_name` scores 0.92 |
| F10 | Ranked readings and clarifications instead of guesses | `score` | "in 2023" offers date vs year readings, ranked |
| F11 | Question insights for owners, grouped by meaning | `encode` | Activity page groups |
| F12 | Number-checked takeaway under each answer | `chat` · Qwen3.5-4B | kept only if every number is in the rows |
| F13 | Ask in any language | `chat` + `encode` · granite-97m-multilingual | 10 Spanish/Hindi questions: 9 equal to English, 1 asked back, 0 wrong |
| F14 | Models page: Superlinked SIE roles, p50/p95 latency, warm-up | all | 10 roles, 211 models in the catalogue |
| F15 | ML features from text: SIE embeddings → PCA columns | `encode` | first component separates 1-star from 5-star (0.34 vs -0.34) |
| F16 | MCP semantic tools for Claude / Cursor (`find_columns`, `match_values`, `suggest_questions`; 11 tools) | `encode` + `score` | `make check-mcp` 5/5 over stdio |
| F17 | Company systems over HTTPS: tool routing, argument filling with a grounding check, masking of results | `encode` + `score`, `chat` (tool calling), `extract` · GLiNER PII | `make check-systems` 26/26 (MCP and REST) |
| F18 | MCP tools generated per person: one per table, saved question and read-only system tool; rebuilt on change | `chat` · Qwen3.5-4B (tool descriptions, checked against the columns) | `make check-mcp-tools` 15/15 over stdio |
| F19 | Ask everything: one question routed across every database and system | `encode` + `score` | `make check-real-world`: right source for World Bank, Northwind, ECB, weather.gov; asks back when unclear |
| F20 | Row rules per person (region, country, team), enforced in the SQL compiler | none (no model can reach it) | France-only analyst gets France-only counts, groupings and revenue, equal to SQL |
| F21 | Guardrails on questions: rules, then a guard model | `chat` · Qwen3Guard-Gen-4B | injection and harmful questions refused; 0 false blocks on 34 real questions |
| F22 | Cost per call and per feature, live balance | SIE Cloud usage | `GET /api/costs`, `eval/costs.json` |
| F23 | Every source into every feature: an API result saved as a team tool or a dataset (asked, joined, exported, an MCP tool); Swagger 2.0; plain HTTP by allowlist | `extract` + `encode` on the new table | `make check-integration`: live ECB rates (HTTPS) and httpbin (plain HTTP), answers equal the API |
| F24 | Export any answer (CSV, JSON, Markdown report) or conversation, recomputed under your current access; MCP `export_answer` | none | `make check-integration`, `tests/test_export.py` |
| F25 | Alliances: companies with admins and members, alliances by one-time invite, sharing agreements (tables, columns, row rules, totals only with small groups hidden, expiry) enforced in the SQL compiler; per-company audit and SIE cost | none (compiler); per-org cost | `make check-alliance` 34/34, `eval/alliance.json` |
| F26 | One answer from several sources: a validated plan of steps across databases and services, run in parallel, combined by checked operations (convert, join, filter, union) | `chat` (steps) + `encode` (key matching) | `make check-orchestrator` 12/12, 0 wrong, vs SQL and the live ECB API |
| F27 | Adapts to each source: self-test on connect with an accuracy score, verified examples, business glossary, learning from use | `encode` + `score` + `extract` + `chat` | `make check-adapt` 21/21: Chinook 39/40, World Bank 15/15, Northwind 40/40, 0 wrong |
| F28 | More sources: Excel, JSON and CSV files or links, Google Sheets, GraphQL services, SQLite database files | `extract` + `encode` (profiling, index) | `make check-connectors` 34/34; Chinook SQLite vs Postgres 28/29, 0 wrong |

## How a question is answered

The cheapest step runs first, and most questions never reach the LLM. **The model never writes SQL.** It fills in a
plan, which LinkIQ checks against your schema; LinkIQ then writes the SQL itself.

```mermaid
flowchart LR
  Q[Question] --> G{Guard}
  G -- change data / personal data --> R[Refuse, explain]
  G --> F[Follow-up expansion]
  F --> M{Plan memory}
  M -- same question, same values --> C[Check + compile]
  M --> RT[Route: SIE encode + rerank]
  RT --> V[Filters: profiled values + GLiNER]
  V --> RU{Rules}
  RU -- plan --> C
  RU -- can't --> SL[GLiNER2 slots → rules]
  SL --> C
  SL -- can't --> L[Small LLM on SIE: JSON plan + worked examples]
  L --> C
  C -- fails --> L
  C --> X[(READ ONLY transaction)]
  X --> A[Answer + SQL + sources + trace]
```

| Step | Superlinked SIE | What it does |
|---|---|---|
| Guard | `extract` · GLiClass | Rules catch "delete…" and "emails…"; the classifier catches unusual phrasings |
| Route | `encode` · all-MiniLM-L6-v2, `score` · ms-marco-MiniLM cross-encoder | Shortlist the tables that fit the question |
| Filters | `extract` · GLiNER, `encode` | "United States" → `country = 'USA'`, even when the wording differs |
| Columns | `encode` | "media format" → `media_type.name` when no column has that name |
| Memory | `encode` | Reuse a plan for nearly the same question, but only with the same values, numbers and operation |
| Slots | `extract` · GLiNER2 | Measure / grouping / aggregate from wordy questions, replanned by the rules |
| Plan | `chat` · Qwen3.5-4B (tool calling) | Only when nothing cheaper can plan; sees only the shortlisted tables plus verified examples |
| Language | `chat` + `encode` · granite-97m-multilingual | Translate, then check easily-swapped words against the original |
| Search | `encode` dense + sparse · granite-30m-sparse, `score` | Hybrid search over rows, fused by rank |
| Takeaway | `chat` | One sentence, kept only if every number is in the rows |
| Suggestions | `score` | Rerank questions known to work against what you just asked |
| Connect | `extract` · GLiNER PII, GLiClass large | Withhold or mask personal data from values; type every column |

The compiler (`linkiq/query.py`) enforces these rules for every plan:
- Only shared tables can be used, and personal columns are refused everywhere (select, group, filter).
- Joins follow your foreign keys.
- A sum or count that would multiply rows through a one-to-many join (fan-out) is refused.
- Values are always bound as literals.
- Queries run in `READ ONLY` transactions with a 15-second timeout and a 1,000-row cap.

## Measured on real data

`make check-real` compares answers with hand-written SQL on Chinook (music store, 12 tables) and World Bank population
data (17,000 rows), including follow-ups and refusals.

| | Correct | Wrong | Asked back | Median |
|---|---|---|---|---|
| With Superlinked SIE (rules 27, small LLM 2) | **33 / 34** | **0** | 1 | 205 ms |
| Superlinked SIE switched off (rules only) | 31 / 34 | **0** | 3 | 41 ms |

The with-SIE run is 33/34. The column-type and slots features made the rules stricter, and "revenue by music style" now
asks back rather than reaching a wrong plan. The median includes models paging back in on a 24 GB laptop that runs about
ten SIE models; warm SIE calls take 9 to 40 ms (see the Models page).

### Held-out: Northwind, a database LinkIQ was never tuned on

`make check-northwind` asks 41 questions of [Northwind](https://github.com/pthom/northwind_psql) and compares each
answer with hand-written SQL. Set A (27 questions) was written and run before any change. Its first run was
**17 / 27 correct with 7 wrong answers**. Those wrong answers exposed general bugs, which are now fixed with general
rules rather than Northwind-specific ones:
- Foreign keys were read from `information_schema`, which shows a read-only login no keys at all. They're now read from
  `pg_catalog`.
- `real` (float4) columns lost precision in sums.
- A state code `IN` matched the word "in".
- "which country has the most customers" summed instead of counting.
- A value matched in the wrong table.
- A plan could ignore a column the question named.

Set B (14 questions) was written before those fixes and run for the first time after them.

| Set | Correct | Wrong | Asked back |
|---|---|---|---|
| A (first run, before fixes) | 17 / 27 | 7 | 3 |
| A (after the fixes) | **26 / 27** | **0** | 1 ("revenue after discount": the plan can't express `price × qty × (1 − discount)`) |
| B (first run) | **13 / 14** | **0** | 1 ("discontinued products": a 0/1 flag the rules can't read as a filter) |

The ground truth sums Northwind's `real` columns as stored decimals (`::text::numeric`), so neither side's float
rounding decides a case.

`make check-features` proves each Superlinked feature end to end (35 checks, `eval/features.json`), including:
- hybrid search
- plan reuse
- masking inside notes
- typed columns on a schema with `amt_usd`/`ctry`/`csat`
- ranked choices
- 10 Spanish/Hindi questions (9 equal to the English answer, 1 asked back, 0 wrong)
- join suggestions
- text → ML features
- the new MCP tools

Without Superlinked SIE, LinkIQ never guesses. It asks back instead. Results are in `eval/real_data.json` and
`eval/real_data_no_sie.json`. The browser journey (`make browser`) runs 35 checks, also against SQL. Each
Superlinked feature's status and evidence is in [docs/FEATURES.md](docs/FEATURES.md).

## Company systems over HTTPS

A *system* is a workspace, like a database, backed by tools the company already has:

| | MCP server | REST API |
|---|---|---|
| What you paste | the Streamable HTTP endpoint (`https://…/mcp`) | the OpenAPI 3 spec URL (JSON), plus a base URL if the spec has none |
| Tools | `tools/list` | one tool per operation, path and query parameters plus a JSON body |
| Read-only | tools marked `readOnlyHint` | `GET` and `HEAD` operations |

How a question is answered on a system: SIE encodes and reranks the enabled tools' descriptions, Qwen picks one with
tool calling and fills its inputs, and LinkIQ checks the inputs against the tool's JSON schema. If every value appears in
the question (or is the schema default), the tool runs. If not, you get the filled-in form to check, so a value the model
made up never reaches the system. Without the LLM, LinkIQ offers the closest tool's form.

Rules for systems:
- HTTPS only, no credentials in the URL, redirects never followed, replies capped at 2 MB and 20 s.
- Every request checks the address it calls. Link-local and cloud-metadata addresses are always refused. Private and
  loopback addresses are allowed only with `LINKIQ_SYSTEMS_PRIVATE=1` (LinkIQ running inside the company network;
  `make dev` sets it so the local demo works). Plain http is allowed only for localhost in that mode.
- Credentials are encrypted like database URLs and never returned by the API.
- Tools that may change data start switched off. An owner can enable one after confirming; every call then needs a
  person to confirm it in the web app, and personal tokens (Claude/Cursor) can never run it.
- Columns named like personal data are withheld; emails, phones and similar spans in text are masked (regex + GLiNER PII).
- Every connect, refresh, tool switch and call is in Activity.

Try it locally: `make demo-system` serves an example helpdesk as both an MCP server (`http://127.0.0.1:8400/mcp`,
bearer `demo-key`) and a REST API (`http://127.0.0.1:8400/openapi.json`, header `X-API-Key: demo-key`).

## Run it

Needs Python 3.12, [uv](https://docs.astral.sh/uv/) and a PostgreSQL server.

**With Superlinked SIE Cloud (recommended): nothing to download, no models in your RAM.** Put your Superlinked API
key in a git-ignored `.env` and start LinkIQ. Every model call goes to `https://api.superlinked.com`.

```sh
cp .env.example .env   # then set LINKIQ_SIE_API_KEY=... in .env
make setup             # .venv (app); the local SIE venv is not used in cloud mode
make check-cloud       # which of LinkIQ's models SIE Cloud offers, one tiny call each (writes eval/cloud.json)
make dev               # LinkIQ on http://127.0.0.1:8300
```

Measured on SIE Cloud (`eval/*_cloud.json`): Chinook + World Bank **34/34, 0 wrong** (local: 33/34); held-out
Northwind **39/41, 0 wrong**, as locally. Every role was probed first (`eval/cloud.json`): bge-m3 (dense and
multilingual), SPLADE++ (sparse), Qwen3-Reranker-0.6B, GLiNER multi and GLiNER multi-PII, GLiClass instruct-large,
Qwen3.5-4B. Answers take about 2.5 s (median) instead of about 0.3 s locally, since every model call crosses the
internet. GLiNER2 structured output returns 500 on SIE Cloud today, so that tier hands over to the LLM.

Cold models scale up from zero on the first call (LinkIQ waits up to 90 s, then falls back to rules). If the account
runs out of credits, LinkIQ stops calling, shows `account_error` in `/api/models`, and keeps answering with rules.

**Fully local (offline, Apple Silicon or Linux):**

```sh
make setup        # .venv (app) and .venv-sie (Superlinked SIE server)
make sie          # terminal 1: Superlinked SIE on 127.0.0.1:8080 (models download on first use)
make sie-gen      # terminal 2: Superlinked SIE generation for the small LLM on 127.0.0.1:8081 (Apple Silicon, MLX)
make dev          # terminal 3: LinkIQ on http://127.0.0.1:8300
```

Superlinked SIE telemetry is off (`DO_NOT_TRACK=1`). Both Superlinked SIE servers bind to localhost. LinkIQ works without Superlinked SIE too; it says so,
and uses keyword routing and rules only.

| Variable | Default | |
|---|---|---|
| `LINKIQ_STATE` | `.linkiq` | SQLite store and the URL encryption key |
| `LINKIQ_DATASETS_URL` | (off) | A Postgres URL LinkIQ may write to, to enable Datasets (`make dev` sets one) |
| `LINKIQ_SIE_API_KEY` | (off) | Superlinked SIE Cloud key (or `SIE_API_KEY`). Set: hosted models; the key is sent only to the SIE URL |
| `LINKIQ_SIE_URL` / `LINKIQ_SIE_GEN_URL` | `:8080` / `:8081` (cloud: `https://api.superlinked.com`) | Superlinked SIE servers |
| `LINKIQ_LLM` | `Qwen/Qwen3.5-4B` | Any Superlinked SIE generation model with tool calling |
| `LINKIQ_SYSTEMS_HTTP_HOSTS` | (off) | Comma-separated hosts a company allows over plain `http://` (exact names; private addresses still need `LINKIQ_SYSTEMS_PRIVATE=1`) |
| `LINKIQ_SYSTEMS_PRIVATE` | (off) | `1` lets systems live on private or loopback addresses (inside a company network; `make dev` sets it) |
| `LINKIQ_SIGNUP_LIMIT` | `30` | New accounts per client address per 15 minutes (failed sign-ins: 10 per email and per address) |

### Claude / Cursor

In the app, open **Use in Claude / Cursor** and create a token, then add this:

```json
{"mcpServers": {"linkiq": {"command": "/path/to/LinkIQ/.venv/bin/python", "args": ["-m", "linkiq.mcp_server"],
  "env": {"LINKIQ_URL": "http://127.0.0.1:8300", "LINKIQ_TOKEN": "liq_pat_…"}}}}
```

Besides the fixed tools, the client gets tools generated from what you can see: `<workspace>_<table>` (choose
columns, filter, limit), `<workspace>_<saved tool>` and `<system>_<tool>` for each enabled read-only system tool, with
its own input schema. They are rebuilt from LinkIQ whenever the client lists tools; the server announces
`tools/list_changed`, and `refresh_tools` forces it. Personal columns are never offered and masked columns can't be
filtered on. Plain-`http://` systems are refused except on localhost in development, or for hosts listed in
`LINKIQ_SYSTEMS_HTTP_HOSTS`.

## Tests

```sh
make test           # 100 unit tests: compiler, planner rules, follow-ups, memory, masking, invites, rate limits, migrations,
                    #   systems (URL checks, MCP + OpenAPI with fake servers, grounding) (no DB, no SIE, no network)
make lint           # ruff
make check-real     # 34 questions vs SQL ground truth on real data
make real-data      # download Northwind (GitHub) and Adult census income (Hugging Face) into .data/
make northwind-db   # load Northwind into local Postgres with a read-only login
make check-mcp-tools # generated MCP tools over stdio (needs make dev + make demo-system)
make check-northwind # 41 held-out questions vs SQL on Northwind (eval/northwind.json)
make tour           # the recorded tour on public data: docs/demo/tour.webm + docs/shots/real/ (needs internet)
make demo-db        # the linkiq_demo tickets database (odd column names, notes with emails/phones)
make check-features # 35 end-to-end checks, one or more per Superlinked feature (needs make dev + make demo-db)
make check-search   # search recall: dense vs sparse vs hybrid
make check-mcp      # drives the MCP server over stdio with a fresh token
make check-privacy  # masked values in export/lookups/datasets/store, invites, a slow request vs others, ML fitted on train rows
make demo-system    # the example helpdesk on :8400 (MCP + REST)
make check-systems  # 26 end-to-end checks on systems (needs make dev + make demo-system)
make browser        # 35-check Chrome journey (sign up → connect → ask → search → features → team → MCP → datasets → ML → systems)
```

## Layout

```
linkiq/
  app.py          HTTP API + web app (FastAPI, one process)
  service.py      ask, conversations, summaries, search, suggestions, saved tools, feedback, models
  planner.py      guard → follow-up → memory → route → filters → rules → GLiNER2 slots → small LLM
  memory.py       plan reuse by meaning, verified examples
  search.py       hybrid dense + sparse index, stored in SQLite, incremental
  profiling.py    column types (GLiClass) and personal data inside values (GLiNER PII), masking
  extras.py       join suggestions, question groups, verified takeaway, translation, MCP lookups
  query.py        plan → checked SQL (the only place SQL is written), read-only execution
  sie.py          Superlinked SIE client: encode (dense/sparse), score, extract, structured, chat; health, latency
  workspaces.py   connect, personal-data detection, profiling, unlock, team (one-time invite links)
  systems.py      company systems over HTTPS: MCP + OpenAPI clients, URL checks, tool routing, grounding, masking
  auth.py         accounts (scrypt), sessions, read-only personal tokens
  datasets.py     merge / CSV / ML prep; glue.py connects it to the store and workspaces
  followup.py     follow-up expansion
  mcp_server.py   MCP over stdio for Claude / Cursor (12 fixed tools + generated ones)
  mcp_tools.py    tools generated per person: tables, saved questions, read-only system tools
  store.py        one SQLite file
web/              vanilla JS modules, no build step: app.js (signed-in app), landing.js (signed-out page),
                  ui.js (helpers), icons.js (Lucide), narrate.js (answers in words), style.css (tokens + components)
```

## At a glance

| | LinkIQ |
|---|---|
| Runtime code | about 5,000 lines in 17 modules |
| Processes | one app, plus the Superlinked SIE servers |
| Virtual environments | 1 (+1 for Superlinked SIE) |
| Models | small local models on Superlinked SIE, no API keys |
| Typical answer | rules in about 0.1 s; the small LLM on Superlinked SIE only when needed (about 2 s) |

## Docs

- [PRODUCT.md](PRODUCT.md) and [DESIGN.md](DESIGN.md): who the product is for, and its visual system
- [docs/LIMITS.md](docs/LIMITS.md): how far each measure can still improve, with floors and evidence
- [docs/FEATURES.md](docs/FEATURES.md): the 28 Superlinked SIE features, each with its status and evidence
- [docs/presenter-script.md](docs/presenter-script.md): the demo script with expected results
- `scripts/demo_db.sql`: the demo tickets database; `scripts/eval_search.py`: the search recall eval
- `eval/`: results of every check (`real_data.json`, `real_data_no_sie.json`, `features.json`, `search.json`)

## Licence

[Apache License 2.0](LICENSE). It matches Superlinked SIE's licence, and its explicit patent grant suits a tool that
companies run on their own data.

Bundled assets keep their own licences: IBM Plex fonts under the SIL Open Font License 1.1
(`web/fonts/LICENSE-IBM-Plex-OFL.txt`) and Lucide icons under the ISC licence (`web/icons/LICENSE-lucide.txt`).

Third-party data used in the tour and evals keeps its own terms: Northwind (Microsoft sample database, via
pthom/northwind_psql), Adult census income (UCI, via Hugging Face), Chinook, World Bank population data, and the public
Swagger Petstore and DeepWiki services.
