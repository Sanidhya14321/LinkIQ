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
| **Connect** | Paste a read-only `postgresql://` URL. LinkIQ reads the schema and foreign keys and withholds personal columns, recognising them by name and by what their values look like (GLiNER). It profiles short text columns so that "Brazil" finds `billing_country`, and stores the URL encrypted. |
| **Ask** | Plain English, follow-ups ("only Brazil", "by year instead", "top 5"), conversations, summaries, answers as text or tables, CSV download. |
| **Search** | Find rows by meaning ("songs about love") with MiniLM embeddings over every non-personal text column, reranked by a cross-encoder. |
| **Datasets** | Combine tables, even across databases; upload a CSV; prepare for ML with an explained recipe (impute, clip, scale, one-hot, date parts, train/test split) and a matching Python recipe. |
| **Team** | Owners and analysts per workspace. Invites, activity log, and tables added later can be shared with one click. |
| **Saved tools** | Turn any answer into a fixed, checked query the team can rerun. |
| **Claude / Cursor** | An MCP server with six tools (`workspaces`, `describe`, `ask`, `search`, `saved_tools`, `run_saved_tool`). It uses a personal, read-only token, so the AI sees exactly what you see. |

## How a question is answered

The cheapest step runs first, and most questions never reach the LLM. **The model never writes SQL.** It fills in a
plan, which LinkIQ checks against your schema; LinkIQ then writes the SQL itself.

```mermaid
flowchart LR
  Q[Question] --> G{Guard}
  G -- change data / personal data --> R[Refuse, explain]
  G --> F[Follow-up expansion]
  F --> RT[Route: SIE encode + rerank]
  RT --> V[Filters: profiled values + GLiNER]
  V --> RU{Rules}
  RU -- plan --> C[Check + compile]
  RU -- can't --> L[Small LLM on SIE: JSON plan]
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
| Plan | `chat` · Qwen3.5-4B (tool calling) | Only when the rules can't plan; sees only the shortlisted tables |
| Search | `encode` + `score` | Semantic search over rows |
| Suggestions | `score` | Rerank questions known to work against what you just asked |
| Connect | `extract` · GLiNER | Spot personal data hiding behind vague column names |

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
| With SIE (rules 25, small LLM 5) | **34 / 34** | 0 | 0 | 122 ms |
| SIE switched off (rules only) | 29 / 34 | **0** | 5 | 38 ms |

Without SIE, LinkIQ never guesses. It asks back instead. Results are in `eval/real_data.json` and
`eval/real_data_no_sie.json`. The browser journey (`make browser`) runs 24 checks, also against SQL.

## Run it

Needs Python 3.12, [uv](https://docs.astral.sh/uv/) and a PostgreSQL server. Apple Silicon or Linux.

```sh
make setup        # .venv (app) and .venv-sie (SIE server)
make sie          # terminal 1: SIE on 127.0.0.1:8080 (models download on first use)
make sie-gen      # terminal 2: SIE generation for the small LLM on 127.0.0.1:8081 (Apple Silicon, MLX)
make dev          # terminal 3: LinkIQ on http://127.0.0.1:8300
```

SIE telemetry is off (`DO_NOT_TRACK=1`). Both SIE servers bind to localhost. LinkIQ works without SIE too; it says so,
and uses keyword routing and rules only.

| Variable | Default | |
|---|---|---|
| `LINKIQ_STATE` | `.linkiq` | SQLite store and the URL encryption key |
| `LINKIQ_DATASETS_URL` | (off) | A Postgres URL LinkIQ may write to, to enable Datasets (`make dev` sets one) |
| `LINKIQ_SIE_URL` / `LINKIQ_SIE_GEN_URL` | `:8080` / `:8081` | SIE servers |
| `LINKIQ_LLM` | `Qwen/Qwen3.5-4B` | Any SIE generation model with tool calling |

### Claude / Cursor

In the app, open **Use in Claude / Cursor** and create a token, then add this:

```json
{"mcpServers": {"linkiq": {"command": "/path/to/LinkIQ/.venv/bin/python", "args": ["-m", "linkiq.mcp_server"],
  "env": {"LINKIQ_URL": "http://127.0.0.1:8300", "LINKIQ_TOKEN": "liq_pat_…"}}}}
```

## Tests

```sh
make test         # 34 unit tests: compiler guarantees, planner rules, follow-ups, accounts (no DB, no SIE)
make check-real   # 34 questions vs SQL ground truth on real data
make browser      # 24-check Chrome journey (sign up → connect → ask → search → team → MCP → datasets → ML)
```

## Layout

```
linkiq/
  app.py          HTTP API + web app (FastAPI, one process)
  service.py      ask, conversations, summaries, semantic search, suggestions, saved tools
  planner.py      guard → follow-up → route → filters → rules → small LLM
  query.py        plan → checked SQL (the only place SQL is written), read-only execution
  sie.py          Superlinked SIE client: encode, score, extract, chat; health + fallbacks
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
| Runtime code | 16,545 lines in 64 modules | 3,920 lines in 13 modules |
| Processes | backend, curator, chat UI, plus one generated MCP server per database | one app, plus the SIE servers |
| Virtual environments | 4 | 1 (+1 for SIE) |
| Models | hosted LLM APIs (Gemini/Groq keys) | small local models, no API keys |
| Typical answer | an LLM call per question | rules in about 0.1 s; LLM only when needed (about 2 s) |

It drops the Curator, protected-view release, jobs and the Teams/Power BI/ServiceNow integrations. It adds semantic
search, semantic column matching, personal-data detection from values, and reranked suggestions.
