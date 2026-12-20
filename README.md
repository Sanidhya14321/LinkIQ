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
"average price by city"  →  Barcelona has the highest average price at 253.41, followed by Lisbon (194.58) and Porto (152.55).
                             public.listings · public.neighbourhoods · public.cities · planned by rules · no model call · free
```

## For judges: see it in two minutes

One demo account holds a whole company. **System 1** connects many free, real public sources that link to each other:
databases, files, a Hugging Face dataset, live APIs and public MCP servers. LinkIQ finds the links from the values
themselves and draws them on the **Connections** page:

| Area | Source in LinkIQ | Real data |
|---|---|---|
| Flights | PostgreSQL: airports, airlines, 65,282 routes | [OurAirports](https://ourairports.com/data/) + [OpenFlights](https://openflights.org/data) |
| Stays | PostgreSQL: 55,807 listings in Lisbon, Porto and Barcelona, 60,000 reviews | [Inside Airbnb](https://insideairbnb.com/get-the-data/) |
| Data lake | Parquet (1.39 million Porto listing-nights), Excel (tourism indicators), JSON (traveller policies), CSV by URL (country codes) | Inside Airbnb calendar, [World Bank](https://data.worldbank.org/) tourism indicators |
| Hugging Face | HF airports, a CSV by link (IATA codes link to Flights, ISO countries to Country codes) | [AWeirdDev/airports](https://huggingface.co/datasets/AWeirdDev/airports) |
| Policies | Traveller policies answered with access-controlled GraphRAG and citations (**Policies** page) | System 1's policy file |
| Code docs | DeepWiki, a public remote MCP server (its tools stay off until an owner reviews them) | [DeepWiki](https://deepwiki.com) |
| Partner | Meseta Airports' runway file (SQLite), shared as totals only through an alliance | OurAirports runways |
| Live services | ECB exchange rates (REST), Open-Meteo weather (REST), Countries (GraphQL), Wikivoyage travel guides (REST) | the live public APIs |

`make demo` signs in as Dana Reyes (`demo@linkiq.local` / `linkiq-demo`), proves every feature on these sources and
**stores every result in the app**: open **Results** to show the run, question by question, with how each was checked
(SQL on the same databases, the files, or the live APIs).

| | | |
|---|---|---|
| ![overview](docs/shots/01-overview.png) Every source, one account | ![flights](docs/shots/02-flights-ask-and-choices.png) Answers with no model call; three readings offered, not guessed | ![follow-up](docs/shots/03-stays-follow-up.png) Follow-ups |
| ![refusals](docs/shots/04-refusal-and-asking-back.png) Personal data refused, unclear words asked back | ![connections](docs/shots/10-knowledge.png) Source map: how sources link | ![cross](docs/shots/09-cross-source.png) Stays prices × the live ECB rate |
| ![policies](docs/shots/07-policies.png) Policy answers with citations | ![results](docs/shots/11-results.png) Results stored in the app | ![phone](docs/shots/18-phone-results.png) Works on a phone |

Every result in one place (SIE Cloud unless noted):

| Check | Result | File |
|---|---|---|
| The demo account, every product and feature | **39 / 39 questions right, 0 wrong, 41 / 41 checks**; 17 answers with no model call; 1,022 credits ($0.01) for the whole run | `eval/demo.json`, Results page |
| Flights + Stays, 39 questions vs SQL | **39 / 39, 0 wrong** (SIE off: 38 / 39, 0 wrong, 1 asked back) | `eval/real_data.json` |
| Held-out, 32 questions written before the first run | **30 / 32, 0 wrong**, 2 asked back (first run: 27 / 32, 0 wrong; SIE off: 26 / 32, 0 wrong) | `eval/heldout.json` |
| Cross-source questions (Stays + Flights + live ECB) | 19 / 21 right, **0 wrong**, 2 asked back; 4 / 4 checks | `eval/orchestrator.json` |
| Alliances: three companies, sharing agreements | 69 / 69 | `eval/alliance.json` |
| Ask everything, row rules, guard, costs | 21 / 21 | `eval/real_world.json` |
| Company systems (MCP + REST) end to end | 26 / 26 | `eval/systems.json` |
| Services into every feature (HTTPS + plain HTTP) | 21 / 21 | `eval/integration.json` |
| Privacy, invites, concurrency, ML fitting | 15 / 15 | `eval/privacy.json` |
| MCP: fixed tools / generated tools | 5 / 5 · 15 / 15 | `eval/mcp_tools.json` |
| Layout: 16 pages at 1440, 1024 and 390 px | 48 page views, 0 issues | `make ux-scan` |
| Unit tests (no database, SIE or network) | 321 | `make test`, run in CI |

## Design

The landing page and the app were redesigned and reviewed with [Impeccable](https://impeccable.style)'s design
guidance and its deterministic detector. The product brief is [PRODUCT.md](PRODUCT.md) and the visual system is
[DESIGN.md](DESIGN.md).

- **Public homepage.** Visitors can select a sample question, explore weekly sales and compare
  the answer with its SQL and source rows. Trace the West total back to two orders, compare online
  and retail revenue, or see how a team view can withhold personal details. The signed-out examples
  run in the browser. Open `/#signup`
  or `/#login` to start a session. New users can bring those eight sales rows into a workspace with
  **Use sample data**. The app then answers questions through its normal database connection.
- **The evidence ledger.** Every answer ends in an evidence line: tables read (they open on the Data page), which
  step planned it, the time it took, and what was withheld.
- **One signature move: redaction marks.** Withheld columns and masked spans (`[email]`, `[phone number]`) are drawn
  as ink redaction bars, the same mark on the Data page, inside answers and in tool results.
- **Connected.** The Overview lists every source with Ask and Data actions, a first-run checklist, and recent
  conversations. Sources in an answer open their table; search hits open their table; saved tools open in Ask; tables
  have "Ask about it". <kbd>⌘K</kbd>/<kbd>Ctrl K</kbd> jumps to any page, source or conversation, and <kbd>/</kbd>
  focuses the question box.
- **Self-hosted assets.** Newsreader, Inter, IBM Plex Sans and Mono, Lucide icons and the integration marks ship with the site.
- **Browser checks.** Run `node tests/product.cjs` against a disposable local instance on port 8356 with
  Playwright and Chrome installed. The test covers layout, source selection, the sample answers,
  account creation, login, logout, sample import and a real query. Rebuild both sample files from the
  same example rows with `python scripts/build_sample.py` on Python 3.11 or newer.

## What it does

| | |
|---|---|
| **Systems** | Connect the tools your company already runs: a remote **MCP server** (Streamable HTTP) or a **REST API** with an OpenAPI 3 spec, with a bearer token, API-key header or basic auth (stored encrypted). Ask in plain English: SIE ranks the tools, the small LLM picks one and fills its inputs, and LinkIQ runs it only if the inputs fit the tool's schema and every value comes from your question. Otherwise it shows the filled-in form. Results are tables with personal columns withheld and emails/phones in text masked. See [Company systems](#company-systems-over-https). |
| **More sources** | Upload a CSV, Excel (.xlsx) or JSON file, or paste a public file URL or a Google Sheet share link: each becomes a dataset table (refreshable from its link). Connect a **SQLite** database file (read-only, same plans compiled for SQLite) or a **GraphQL** service (one read-only tool per query; mutations need an owner and a confirmation). See [F28](docs/FEATURES.md). |
| **Connect** | Paste a read-only `postgresql://` URL. LinkIQ reads the schema and foreign keys and withholds personal columns, recognising them by name and by what their values look like (GLiNER PII). Emails and phone numbers *inside* free text are masked rather than the whole column being hidden. Columns are typed by meaning (GLiClass), so "revenue by country" finds `amt_usd` and `ctry`. The URL is stored encrypted. |
| **Ask** | Plain English, follow-ups ("only Brazil", "by year instead", "top 5"), conversations, summaries, answers as text or tables, CSV download. |
| **Search** | Find rows by meaning ("quiet flat with a view of the river") *and* by exact words ("LPPT", "seaplane base"). Dense and sparse SIE vectors are fused, then reranked by a cross-encoder. The index is stored and updated incrementally, and each hit says how it matched. |
| **Learns** | Plans that worked are reused by meaning (same values only), and answers you mark helpful become worked examples for the small LLM. |
| **Any language** | Ask in Spanish, Hindi and other languages: Qwen translates, and the multilingual embedder checks the wording against your question. |
| **Datasets** | Combine tables, even across databases, with join suggestions matched by meaning; upload a CSV; prepare for ML with an explained recipe (impute, clip, scale, one-hot, date parts, **text → SIE embedding features**, train/test split) and a matching Python recipe. |
| **Team** | Owners and analysts per workspace. Invites, activity log, "what people ask" grouped by meaning, and tables added later can be shared with one click. |
| **Models** | Every Superlinked SIE model LinkIQ uses, with its role, p50/p95 latency and a warm-up button. |
| **Saved tools** | Turn any answer into a fixed, checked query the team can rerun. |
| **Claude / Cursor** | An MCP server with eleven tools (`workspaces`, `describe`, `ask`, `search`, `find_columns`, `match_values`, `suggest_questions`, `saved_tools`, `run_saved_tool`, `system_tools`, `call_system_tool`). It uses a personal, read-only token, so the AI sees exactly what you see and can run only read-only system tools. **Plus tools generated for you**: one per shared table (`stays_listings`: columns, filters, limit), one per saved question and one per read-only system tool, rebuilt when you connect, unlock or save something. |

## Why LinkIQ instead of what you use now

| You use today | What it leaves you with | What LinkIQ does instead |
|---|---|---|
| A BI tool (Power BI, Tableau, Metabase) | Dashboards someone must build first; new questions wait for an analyst | Ask in plain English; every answer shows its SQL, sources and the rows behind it |
| Text-to-SQL with a large LLM | The model writes SQL: plausible but wrong answers, personal data in prompts, per-token cost | Small models fill in a plan; LinkIQ checks and compiles it. **0 wrong** on 39 + 32 held-out questions; it asks back instead of guessing |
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
- **Row rules per person (region, country, team):** an owner limits an analyst to some rows (e.g. `cities.city = Porto`).
  The rule is added inside the SQL compiler, so totals, groupings, child tables (listings and reviews in Porto) and
  AI-tool calls all see only those rows. Search and export are off for them, since they can't apply rules.
- **Guardrails:** every question passes rules and then Qwen3Guard (Superlinked SIE Cloud) before anything reads it.
  Prompt injection, jailbreaks and harmful requests are refused and audited; data questions pass (0 false blocks on the
  39 real questions).
- **Personal data:** withheld or masked on every path, for every role (unchanged).
- **Combined knowledge:** merge tables across databases into a dataset (join suggestions matched by meaning), and the
  dataset becomes one more source to ask.
- **One answer from several sources (F26):** "Stays average price by city converted from EUR to USD at the latest ECB
  rate" or "number of Flights routes per destination for the Stays cities' airport codes" (the keys are pushed into
  the Flights query, so only matching routes are read). The small LLM proposes
  steps (a sub-question per database, a read-only tool call per system) and one combine from a fixed set (`convert`,
  `join`, `filter`, `union`); LinkIQ checks every step's words against the question, plans each database step with the
  normal planner under your row rules, grounds every tool input, matches key values across sources ("USA" → "United
  States", shown) and combines the rows in Python. Anything it can't place, ground or match asks back
  (`make check-orchestrator`, `eval/orchestrator.json`).

- **A knowledge base across sources (F30):** columns in different sources that hold the same values (IATA codes in
  Flights and Stays) are linked from their profiled values with no model call; a place a question names gets its
  coordinates from any source that has them, so "weather forecast for Lisbon" fills the weather tool's latitude and
  longitude from Flights' airports table; notes people write show with every answer on that table.

Proven on real data and real public services by `make check-real-world` (21/21, `eval/real_world.json`): Flights and
Stays in Postgres, the European Central Bank's exchange rates (Frankfurter, OpenAPI), Open-Meteo (OpenAPI) and DeepWiki
(remote MCP). Answers are checked against SQL and against the live APIs.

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
| The whole demo account run (39 questions, 41 checks, corrections included) | 1,022 | $0.0102 |
| Every check in this README, run on SIE Cloud | about 14,000 | $0.14 |

Locally (`make sie`) the same models cost nothing per call but need the RAM.

## All 31 Superlinked SIE features

Every feature runs on **Superlinked SIE** (SIE Cloud or your own machine), and each is proven end to end by `make demo` or a check suite.
Status and evidence for each one: [docs/FEATURES.md](docs/FEATURES.md).

| # | Feature | Superlinked SIE call · model | Evidence |
|---|---|---|---|
| F1 | Asymmetric encoding: questions as queries, tables and rows as documents | `encode` (`is_query`) · all-MiniLM-L6-v2 | search eval in `eval/search.json` |
| F2 | Hybrid search: dense + sparse, fused by rank, then reranked; each hit says how it matched | `encode` dense + sparse · granite-30m-sparse, `score` · ms-marco cross-encoder | top-1 hybrid 10/11 exact names, 9/10 descriptive |
| F3 | Persistent, incremental vector index in SQLite, built in the background | `encode` | Flights 28,123 rows; unchanged rebuild 0.1 s; each distinct text embedded once |
| F4 | Semantic plan cache: reuse only with the same values, numbers and operation | `encode` | repeat question 348 ms instead of 7.7 s; "top 3" never gets the "top 5" plan |
| F5 | Structured-extraction planner between the rules and the LLM | `extract` · GLiNER2 (`fastino/gliner2-base-v1`) | wordy questions rewritten into slots, replanned by the rules (falls to the LLM on SIE Cloud, where structured output returns 500) |
| F6 | Worked examples retrieved for the small LLM planner | `encode` + `score` | saved tools, chosen readings and 👍 answers become verified examples |
| F7 | Personal data by entity type, masking inside free text | `extract` · GLiNER PII | Stays host names withheld; emails and phones inside Wayfare Support's ticket text masked (`make check-privacy`) |
| F8 | Column semantic types (zero-shot) | `extract` · GLiClass | types used only as a fallback for unhelpfully named columns |
| F9 | Join suggestions and semantic joins across databases | `encode` | Stays airport codes ↔ Flights IATA codes; country names matched by meaning |
| F10 | Ranked readings and clarifications instead of guesses | `score` | "in 2023" offers date vs year readings, ranked |
| F11 | Question insights for owners, grouped by meaning | `encode` | Activity page groups |
| F12 | Number-checked takeaway under each answer | `chat` · Qwen3.5-4B | kept only if every number is in the rows |
| F13 | Ask in any language | `chat` + `encode` · granite-97m-multilingual | 10 Spanish/Hindi questions: 9 equal to English, 1 asked back, 0 wrong |
| F14 | Models page: Superlinked SIE roles, p50/p95 latency, warm-up | all | 10 roles, 211 models in the catalogue |
| F15 | ML features from text: SIE embeddings → PCA columns | `encode` | first component separates 1-star from 5-star (0.34 vs -0.34) |
| F16 | MCP semantic tools for Claude / Cursor (`find_columns`, `match_values`, `suggest_questions`; 11 tools) | `encode` + `score` | `make check-mcp` 5/5 over stdio |
| F17 | Company systems over HTTPS: tool routing, argument filling with a grounding check, masking of results | `encode` + `score`, `chat` (tool calling), `extract` · GLiNER PII | `make check-systems` 26/26 (MCP and REST) |
| F18 | MCP tools generated per person: one per table, saved question and read-only system tool; rebuilt on change | `chat` · Qwen3.5-4B (tool descriptions, checked against the columns) | `make check-mcp-tools` 15/15 over stdio |
| F19 | Ask everything: one question routed across every database and system | `encode` + `score` | `make check-real-world` and `make demo`: right source among 14; asks back when two fit |
| F20 | Row rules per person (region, country, team), enforced in the SQL compiler | none (no model can reach it) | a Porto-only analyst gets Porto-only counts and averages, equal to SQL |
| F21 | Guardrails on questions: rules, then a guard model, run alongside routing | `chat` · Qwen3Guard-Gen-4B | injection and harmful questions refused; 0 false blocks on 39 real questions |
| F22 | Cost per call and per feature, live balance | SIE Cloud usage | `GET /api/costs`, `eval/costs.json` |
| F23 | Every source into every feature: an API result saved as a team tool or a dataset (asked, joined, exported, an MCP tool); Swagger 2.0; plain HTTP by allowlist | `extract` + `encode` on the new table | `make check-integration`: live ECB rates (HTTPS) and httpbin (plain HTTP), answers equal the API |
| F24 | Export any answer (CSV, JSON, Markdown report) or conversation, recomputed under your current access; MCP `export_answer` | none | `make check-integration`, `tests/test_export.py` |
| F25 | Alliances: companies with admins and members, alliances by one-time invite, sharing agreements (tables, columns, row rules, totals only with small groups hidden, expiry) enforced in the SQL compiler; per-company audit and SIE cost | none (compiler); per-org cost | `make check-alliance` 69/69, `eval/alliance.json` |
| F26 | One answer from several sources: a validated plan of steps across databases and services, combined by checked operations (convert, join, filter, union), with keys pushed down | `chat` (steps) + `encode` (key matching) | `make check-orchestrator` 19/21 right, 0 wrong, vs SQL and the live ECB API |
| F27 | Adapts to each source: self-test on connect with an accuracy score, verified examples, business glossary, learning from use | `encode` + `score` + `extract` + `chat` | `make demo`: the glossary's "budget listing" (price under 80) applied, equal to SQL |
| F28 | More sources: Excel, JSON, CSV and Parquet files or links, Google Sheets, GraphQL services, SQLite database files | `extract` + `encode` (profiling, index) | `make demo`: Parquet, Excel (two sheets), JSON, CSV by URL and SQLite answers equal to the files |
| F29 | Corrections: "wrong, because …" becomes a tested, versioned fix an owner applies and can roll back | `chat` (one proposal) | `make demo`: a weather correction applied, used with no model call, refused for a token, rolled back |
| F30 | A knowledge base across sources: links from values, place facts, notes | none (links); `encode` | `make demo`: Lisbon's forecast placed from Flights' airports |
| F31 | Tools from usage, role-aware joins, cross-source push-down | none | `make demo`: "routes in Portugal" offers origin / destination / airline |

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

`make check-real` compares answers with hand-written SQL on Wayfare's Flights (airports, airlines, 65,282 routes) and
Stays (55,807 listings, 60,000 reviews), including follow-ups and refusals.

| | Correct | Wrong | Asked back | Median |
|---|---|---|---|---|
| With Superlinked SIE Cloud (rules 27, small LLM 1) | **39 / 39** | **0** | 0 | 963 ms |
| Superlinked SIE switched off (rules only) | 38 / 39 | **0** | 1 | 69 ms |

### Held-out questions

`make check-heldout` asks 32 questions that were written, with their SQL, before LinkIQ first saw them, and are never
edited afterwards. Fixes they exposed were made as general rules (a phrase such as "number of reviews" naming a count
column; counting rows of a table named in the question; motion verbs like "fly" or "go" not read as filters).

| Run | Correct | Wrong | Asked back |
|---|---|---|---|
| First run, before any fix (SIE Cloud) | 27 / 32 | **0** | 5 |
| After the general fixes (SIE Cloud) | **30 / 32** | **0** | 2 ("accommodate more than 6 guests", "listings without reviews") |
| SIE switched off | 26 / 32 | **0** | 6 |

Search recall at 5 on Flights (`make check-search`, `eval/search.json`): exact names 11/11 in every mode (top-1:
dense 10/11, sparse and hybrid 11/11); questions by meaning 6/10 dense, 7/10 sparse, 6/10 hybrid. On this
code-heavy data, sparse matches as well as fusion; hybrid stays the default because it never misses an exact name.

Without Superlinked SIE, LinkIQ never guesses. It asks back instead. Each Superlinked feature's status and evidence is
in [docs/FEATURES.md](docs/FEATURES.md).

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

Measured on SIE Cloud: Flights + Stays **39/39, 0 wrong**; held-out **30/32, 0 wrong**; the demo account 39/39. Every role was probed first (`eval/cloud.json`): bge-m3 (dense and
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
| `OTEL_EXPORTER_OTLP_ENDPOINT` | (off) | F38: send each decision record as OpenTelemetry GenAI spans (OTLP/HTTP JSON, `/v1/traces`). Checked like a system URL unless it is `localhost`/`127.0.0.1`/`::1`; `OTEL_EXPORTER_OTLP_HEADERS` (`k=v,…`) adds headers |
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

### WhatsApp (F33)

**Free and self-hosted (F47):** `make waha` runs WAHA, a WhatsApp Web gateway, in a container on this machine. Scan its QR
code with a spare phone and every feature works from a chat: questions in English, Hindi or Hinglish, follow-ups, charts
and the source map as images, policies, costs and summaries. See [docs/whatsapp-waha.md](docs/whatsapp-waha.md). The
official Cloud API below is for production.

People can ask from WhatsApp and get the same answers as in the app (row rules, personal columns and masking apply;
a linked number is read-only). It is off until all four variables are set:

| Variable | What |
|---|---|
| `LINKIQ_WA_VERIFY_TOKEN` | Any string you choose; type the same into the Meta app's webhook settings |
| `LINKIQ_WA_APP_SECRET` | The Meta app's App Secret (App settings → Basic): checks `X-Hub-Signature-256` on every POST |
| `LINKIQ_WA_TOKEN` | A WhatsApp Cloud API access token (a system user token for production); never logged |
| `LINKIQ_WA_PHONE_ID` | The business phone number id replies are sent from |

In the Meta app (WhatsApp → Configuration), set the callback URL to `https://<your host>/api/whatsapp/webhook`
with your verify token, and subscribe to the `messages` field. Then, in LinkIQ, open **Use in Claude / Cursor**,
create a WhatsApp code and send `link <code>` to the business number within 10 minutes. Ask questions as text; reply
with a number to pick an option; send `unlink` to disconnect. Replies always answer a message you sent, so they fall
inside WhatsApp's 24-hour customer-service window and need no templates.

Voice notes work too (F42): LinkIQ downloads the note from Meta (1 MB cap, Meta's media host only), transcribes it with
SIE (`openai/whisper-large-v3-turbo`, `LINKIQ_SPEECH_MODEL` to change), replies "I heard: …" and then answers it as if
typed. Silence, noise or a transcript it can't read in English gets "please type it"; the audio is never stored.

### Slack (F39)

People can ask from Slack, in a direct message to the LinkIQ app or by @mentioning it in a channel, and get the same
answers as in the app (row rules, personal columns and masking apply; a linked Slack account is read-only). Replies go
in a thread as plain text, with `&`, `<` and `>` escaped so data can't ping `@channel` or post links. It is off until
both variables are set:

| Variable | What |
|---|---|
| `LINKIQ_SLACK_SIGNING_SECRET` | The Slack app's Signing Secret (Basic Information): checks `X-Slack-Signature` on every event and refuses timestamps more than five minutes off |
| `LINKIQ_SLACK_BOT_TOKEN` | The bot token (`xoxb-…`, OAuth & Permissions) replies are posted with; never logged |

In the Slack app (https://api.slack.com/apps): add the bot scopes `app_mentions:read`, `im:history` and `chat:write`;
under App Home allow messages in the Messages tab; under Event Subscriptions set the request URL to
`https://<your host>/api/slack/events` (LinkIQ answers Slack's `url_verification` challenge) and subscribe to the bot
events `app_mention` and `message.im`; install the app to the workspace. Then, in LinkIQ, open **Use in Claude /
Cursor**, create a Slack code and send `link <code>` to the app in a DM within 10 minutes (a code posted in a channel is
voided). Reply with a number to pick an option; send `unlink` to disconnect. A tool call that would change data goes to
the owner's **Approvals** page, and you hear the decision in a DM. Plain DMs and mentions work on every Slack plan;
Slack's agent surfaces (app threads, status, suggested prompts) are not used.

## Oracle deployment

Pull requests run lint, unit tests and a browser journey with disposable data. On the public demo host,
the [Oracle updater](deploy/oracle/README.md) checks for a successful push to `main`, builds that exact
commit and verifies the running release. The deployment workflow checks the public URL after CI passes.
The VM keeps the SIE settings, accounts and database outside each release.

## Tests

```sh
make test               # 321 unit tests (no DB, no SIE, no network)
make lint               # ruff
make travel-data        # Wayfare's real public data into local Postgres and .data/travel/files
make demo-system        # Wayfare Support on :8400 (MCP + REST)
make demo               # the demo account: every product and feature, stored in the app (Results)
make check-real         # 39 questions vs SQL on Flights + Stays
make check-heldout      # 32 held-out questions vs SQL
make check-orchestrator # cross-source questions vs SQL and the live ECB API
make check-alliance     # three companies, sharing agreements on every path
make check-real-world   # ask everything, row rules, guard, costs
make check-systems      # company systems end to end
make check-integration  # services into every feature (LINKIQ_SYSTEMS_HTTP_HOSTS=httpbin.org)
make check-privacy      # masking, invites, concurrency, train-only ML fitting
make check-mcp / check-mcp-tools / check-search
make ux-scan            # every page at 1440/1024/390 px
make shots              # screenshots of the demo account into docs/shots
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
- [docs/FEATURES.md](docs/FEATURES.md): the 31 Superlinked SIE features, each with its status and evidence
- [docs/presenter-script.md](docs/presenter-script.md): the demo script with expected results
- `scripts/demo.py`: the demo account; `scripts/travel_data.py`: where Wayfare's data comes from
- `eval/`: results of every check (`demo.json`, `real_data.json`, `heldout.json`, `orchestrator.json`, …)

## Licence

[Apache License 2.0](LICENSE). It matches Superlinked SIE's licence, and its explicit patent grant suits a tool that
companies run on their own data.

Newsreader, Inter and IBM Plex use the SIL Open Font License 1.1. Their license files ship in `web/fonts/`.
Lucide icons use the ISC licence (`web/icons/LICENSE-lucide.txt`). The PostgreSQL mark comes from
[Devicon 2.16.0](https://github.com/devicons/devicon/tree/v2.16.0/icons/postgresql) under MIT.
The remaining third-party marks use paths from [Simple Icons 15.22.0](https://github.com/simple-icons/simple-icons/tree/15.22.0)
with local fills. The accompanying licenses are in `web/icons/sources/`. Each trademark belongs to its owner.

Third-party data used in the demo and evals keeps its own terms: OurAirports (public domain), OpenFlights (Open
Database License), Inside Airbnb (CC BY 4.0), World Bank indicators (CC BY 4.0), and the public ECB (Frankfurter),
Open-Meteo, Countries GraphQL, Wikivoyage and DeepWiki services.
