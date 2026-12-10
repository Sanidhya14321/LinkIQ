# LinkIQ

Ask your PostgreSQL databases questions in plain English, merge them into datasets, and prepare data for machine
learning. The intelligence is a set of **small models on [Superlinked SIE](https://superlinked.com/)**, running on your own
machine. LinkIQ only reads your data. It withholds personal columns from everyone, and every answer shows the SQL that ran.

```
"top 5 genres by revenue"  →  Rock has the highest total revenue at 826.65, followed by Latin (382.14) and Metal (261.36)…
                               public.invoice_line · public.track · public.genre · planned by rules · 371 ms · SQL ▸
```

## What it does

| | |
|---|---|
| **Connect** | Paste a read-only `postgresql://` URL. LinkIQ reads the schema and foreign keys and withholds personal columns, recognising them by name and by what their values look like (GLiNER PII). Emails and phone numbers *inside* free text are masked rather than the whole column being hidden. Columns are typed by meaning (GLiClass), so "revenue by country" finds `amt_usd` and `ctry`. The URL is stored encrypted. |
| **Ask** | Plain English, follow-ups ("only Brazil", "by year instead", "top 5"), conversations, summaries, answers as text or tables, CSV download. |
| **Search** | Find rows by meaning ("songs about love") *and* by exact words ("AC/DC", "Op. 27"). Dense and sparse SIE vectors are fused, then reranked by a cross-encoder. The index is stored and updated incrementally, and each hit says how it matched. |
| **Learns** | Plans that worked are reused by meaning (same values only), and answers you mark helpful become worked examples for the small LLM. |
| **Any language** | Ask in Spanish, Hindi and other languages: Qwen translates, and the multilingual embedder checks the wording against your question. |
| **Datasets** | Combine tables, even across databases, with join suggestions matched by meaning; upload a CSV; prepare for ML with an explained recipe (impute, clip, scale, one-hot, date parts, **text → SIE embedding features**, train/test split) and a matching Python recipe. |
| **Team** | Owners and analysts per workspace. Invites, activity log, "what people ask" grouped by meaning, and tables added later can be shared with one click. |
| **Models** | Every Superlinked SIE model LinkIQ uses, with its role, p50/p95 latency and a warm-up button. |
| **Saved tools** | Turn any answer into a fixed, checked query the team can rerun. |
| **Claude / Cursor** | An MCP server with nine tools (`workspaces`, `describe`, `ask`, `search`, `find_columns`, `match_values`, `suggest_questions`, `saved_tools`, `run_saved_tool`). It uses a personal, read-only token, so the AI sees exactly what you see. |

## All 16 Superlinked SIE features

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
| F16 | MCP semantic tools for Claude / Cursor (`find_columns`, `match_values`, `suggest_questions`; 9 tools) | `encode` + `score` | `make check-mcp` 5/5 over stdio |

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
| With Superlinked SIE (rules 26, small LLM 3) | **33 / 34** | **0** | 1 | 232 ms |
| Superlinked SIE switched off (rules only) | 29 / 34 | **0** | 5 | 42 ms |

The with-SIE run is 33/34. The column-type and slots features made the rules stricter, and "revenue by music style" now
asks back rather than reaching a wrong plan. The median includes models paging back in on a 24 GB laptop that runs about
ten SIE models; warm SIE calls take 9 to 40 ms (see the Models page).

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
`eval/real_data_no_sie.json`. The browser journey (`make browser`) runs 30 checks, also against SQL. Each
Superlinked feature's status and evidence is in [docs/FEATURES.md](docs/FEATURES.md).

## Run it

Needs Python 3.12, [uv](https://docs.astral.sh/uv/) and a PostgreSQL server. Apple Silicon or Linux.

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
| `LINKIQ_SIE_URL` / `LINKIQ_SIE_GEN_URL` | `:8080` / `:8081` | Superlinked SIE servers |
| `LINKIQ_LLM` | `Qwen/Qwen3.5-4B` | Any Superlinked SIE generation model with tool calling |

### Claude / Cursor

In the app, open **Use in Claude / Cursor** and create a token, then add this:

```json
{"mcpServers": {"linkiq": {"command": "/path/to/LinkIQ/.venv/bin/python", "args": ["-m", "linkiq.mcp_server"],
  "env": {"LINKIQ_URL": "http://127.0.0.1:8300", "LINKIQ_TOKEN": "liq_pat_…"}}}}
```

## Tests

```sh
make test           # 40 unit tests: compiler guarantees, planner rules, follow-ups, memory, masking (no DB, no Superlinked SIE)
make check-real     # 34 questions vs SQL ground truth on real data
make demo-db        # the linkiq_demo tickets database (odd column names, notes with emails/phones)
make check-features # 35 end-to-end checks, one or more per Superlinked feature (needs make dev + make demo-db)
make check-search   # search recall: dense vs sparse vs hybrid
make check-mcp      # drives the MCP server over stdio with a fresh token
make browser        # 30-check Chrome journey (sign up → connect → ask → search → features → team → MCP → datasets → ML)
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
  workspaces.py   connect, personal-data detection, profiling, unlock, team
  auth.py         accounts (scrypt), sessions, read-only personal tokens
  datasets.py     merge / CSV / ML prep (shared with SynapseIQ), glue.py adapts it
  followup.py     follow-up expansion
  mcp_server.py   MCP over stdio for Claude / Cursor
  store.py        one SQLite file
web/              vanilla JS single-page app, no build step
```

## Compared with SynapseIQ

LinkIQ is a from-scratch rebuild of SynapseIQ's core on Superlinked's small models:

| | SynapseIQ | LinkIQ |
|---|---|---|
| Runtime code | 16,545 lines in 64 modules | 4,281 lines in 16 modules |
| Processes | backend, curator, chat UI, plus one generated MCP server per database | one app, plus the Superlinked SIE servers |
| Virtual environments | 4 | 1 (+1 for Superlinked SIE) |
| Models | hosted LLM APIs (Gemini/Groq keys) | small local models on Superlinked SIE, no API keys |
| Typical answer | an LLM call per question | rules in about 0.1 s; LLM only when needed (about 2 s) |

It drops the Curator, protected-view release, jobs and the Teams/Power BI/ServiceNow integrations. It adds all 16
Superlinked SIE features listed [above](#all-16-superlinked-sie-features) (F1–F16).
