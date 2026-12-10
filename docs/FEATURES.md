# LinkIQ feature plan: getting the most out of Superlinked SIE

Build these **one at a time, in order**. For each one: check that the SIE capability exists on the local server, build
it with a fallback, add tests (and ground-truth cases if it affects answers), run `make test` and `make check-real`,
set its **Status** line, then stop and report.

Status values: `todo`, `in progress`, `done (date, evidence)`, `skipped (why)`.

## What SIE offers, and what LinkIQ uses today

| SIE capability | Endpoint / SDK | Used today | Planned |
|---|---|---|---|
| Dense embeddings | `encode`, `output_types=["dense"]` | routing, value and column matching, search | F1, F3, F4, F6, F9, F11, F13 |
| Query vs document encoding | `encode(..., is_query=True)` | no | F1 |
| Sparse (lexical) embeddings | `encode`, `output_types=["sparse"]` (if the model offers it) | no | F2 |
| Multi-vector (late interaction) | `encode`, `output_types=["multivector"]` (if the model offers it) | no | F2 (optional) |
| Cross-encoder rerank | `score` | tables, search, suggestions | F2, F6, F9, F10 |
| Entities | `extract` (GLiNER) | filters, personal data in values | F5, F7 |
| Zero-shot classification | `extract` (GLiClass) | intent guard | F5, F8 |
| Relations / structured output | `extract` with `output_schema` / relations | no | F5 |
| Generation | `generate` / `chat_completions` | — | F12 |
| Tool calling | `chat_completions(tools=…)` | JSON plans | F11 (better prompts) |
| OpenAI-compatible APIs | `/v1/embeddings`, `/v1/rerank` | no | F14 |
| Model catalogue | `/v1/models` (capabilities) | no | F14 |
| Multilingual models | GLiNER multi (already), a multilingual embedding model | no | F13 |

---

## Tier 1: faster and more accurate answers

### F1. Asymmetric encoding: questions as queries, tables and rows as documents
**Status:** todo
- **SIE:** `encode(is_query=True)` for questions; document mode for table cards, column descriptions and rows.
- **Why:** retrieval models score better when the question is encoded as a query. It's a one-line change per call site
  and it improves routing, search and column matching.
- **Build:** add an `is_query` parameter to `SIE.encode` and pass it in `planner.route`, `_semantic_dim`,
  `filters` and `service.search`. Check that the model honours it; if it changes nothing, document that and keep the flag.
- **Prove:** routing top-1 accuracy on the `check_real` questions before and after (log it); search hits for 5 queries.

### F2. Hybrid search: dense + sparse, fused, then reranked
**Status:** todo
- **SIE:** `encode` dense, plus sparse (a SPLADE-type model, if `/v1/models` lists one), then `score`.
- **Why:** dense vectors miss exact names and codes ("AC/DC", "ISO 3166"); sparse vectors miss meaning. Reciprocal-rank
  fusion of both, then the cross-encoder, is the strongest standard search recipe.
- **Build:** in `service._search_index`, store sparse vectors (a dict of term weights) next to dense ones. In `search`,
  fuse the top 50 of each by RRF, then rerank the top 30. Show "matched by: meaning / exact words / both" on each hit.
  Without a sparse model, fall back to a small in-memory BM25.
- **Prove:** add a search-eval file of 15 queries with expected rows (half exact-name, half descriptive); report recall@5
  for dense only, sparse only and hybrid.

### F3. Persistent, incremental vector index
**Status:** todo
- **SIE:** `encode` in batches.
- **Why:** today the search index is rebuilt in memory after every restart (about 2–4 s per workspace). Store vectors
  once and only encode new or changed rows.
- **Build:** add a `vectors` table in SQLite (workspace, table, row key, model, float16 blob, text hash). Build in a
  background thread after connect or unlock and show progress in the UI. Re-encode only rows whose text hash changed.
  Load into numpy on first search.
- **Prove:** search after a restart answers in under 200 ms; record the build time for Chinook (5,259 rows).

### F4. Semantic plan cache
**Status:** todo
- **SIE:** `encode` (query mode).
- **Why:** teams ask the same thing in many wordings. If a new question is nearly identical (cosine ≥ 0.95) to an earlier
  successful question in the same workspace, with the same extracted filter values, reuse that plan. This skips routing,
  rules and the LLM.
- **Build:** add a cache table (workspace, question vector, plan, schema hash). Invalidate on unlock, refresh or remove.
  The trace shows "plan reused from '…' (0.97)". Never reuse across workspaces, or when the filter values differ
  ("revenue in Brazil" vs "revenue in Peru").
- **Prove:** unit test that the values guard prevents reuse; timing for 10 paraphrases.

### F5. Structured-extraction planner (a middle tier between rules and the LLM)
**Status:** todo
- **SIE:** `extract` with structured output / `output_schema` (GLiNER2-style models, if available), or GLiNER with
  slot labels: "measure", "grouping", "filter value", "time period", "number threshold", "sort direction".
- **Why:** this replaces fragile regexes with a small extraction model that is much cheaper than generation (about
  50 ms vs about 2 s). Slots are mapped to columns with the existing semantic matching. The rules stay as the fast path
  and the LLM as the last resort.
- **Build:** add a `planner.extract_slots()` step after the rules fail and before the LLM. Map slots to columns by
  embeddings and compile; if anything stays unplaced, continue to the LLM (rule 2). Add trace step "slots (SIE extract)".
- **Prove:** the 5 LLM questions in `check_real` should mostly move to the slots tier. Track the count per tier and
  keep 0 wrong.

### F6. Retrieve worked examples for the LLM planner
**Status:** todo
- **SIE:** `encode` + `score`.
- **Why:** small models plan much better with 2–3 nearby solved examples. Saved tools and successful past answers are
  verified examples.
- **Build:** store (question, plan) pairs from saved tools and from answers the user marked helpful (add a thumbs-up
  button). Retrieve the top 3 by encode, rerank with score, and include them in the LLM prompt.
- **Prove:** add 5 harder phrasings to `check_real` that fail without examples and pass with them.

---

## Tier 2: smarter understanding of the data

### F7. Personal data by entity type, and masking inside free text
**Status:** todo
- **SIE:** `extract` (GLiNER) with labels: email, phone number, person, street address, IBAN, credit card, passport,
  IP address, date of birth.
- **Why:** today a column is either withheld or not. Free-text columns (notes, comments) can contain an email in one
  row in a hundred. Mask the entity spans instead of hiding the whole column, and label withheld columns with the kind
  of personal data.
- **Build:** at connect, classify each text column as personal / mixed / clean from samples. For mixed columns, mask
  spans in query results, search text and exports (`[email]`). Show the kinds in Data.
- **Prove:** a seeded test table with emails in 3 of 50 notes; none appear in an answer, search hit, CSV or MCP output.

### F8. Column semantic types (zero-shot)
**Status:** todo
- **SIE:** `extract` (GLiClass) over "column name + 5 sample values" with labels: money, count, identifier, category,
  country, city, date, year, percentage, free text, boolean.
- **Why:** the rules currently guess measures from names (`total`, `amount`). Typed columns make "revenue", "where",
  "per country" and "over time" work on any schema, not just Chinook-like names.
- **Build:** store types in workspace meta at connect. Use them in `rules()` (money columns for revenue words; year
  columns for grain), in suggestions and in the dataset builder. Show the type on hover in Data.
- **Prove:** connect a third database with unusual names (for example a sample with `amt_usd`, `ctry`, `yr`) and
  add 6 ground-truth questions.

### F9. Join suggestions and fuzzy (semantic) joins across databases
**Status:** todo
- **SIE:** `encode` for column names and values, `score` to confirm.
- **Why:** datasets often combine sources that don't share keys ("USA" vs "United States", "Iron Maiden" vs
  "IRON MAIDEN Ltd"). Suggest the join columns, and offer a matching join that maps values by embedding similarity,
  with a review table before building.
- **Build:** in the merge builder, rank candidate column pairs by name similarity × value overlap (exact plus semantic).
  Add a "Match similar values" option that builds a mapping table (value_a, value_b, score); the owner accepts or
  rejects pairs, and the build uses the accepted mapping.
- **Prove:** join Chinook `invoice.billing_country` with World Bank `country_name`: report the match rate before
  (exact) and after (semantic), with every accepted pair listed.

### F10. Better follow-ups and clarifications
**Status:** todo
- **SIE:** `score` (and F5 slots).
- **Why:** when a question is ambiguous ("sales by region": `billing_state` or `country`?), dry-plan each reading and
  let the reranker order the choices, instead of a generic "try naming a measure".
- **Build:** produce 2–4 candidate plans, describe each in words, rerank against the question, and show them as
  clickable choices. Clicking one runs it and remembers the choice for this workspace.
- **Prove:** 5 ambiguous questions now show sensible choices; picking one gives the SQL-verified answer.

---

## Tier 3: more product built on SIE

### F11. Question insights for owners
**Status:** todo
- **SIE:** `encode` + clustering (numpy k-means), `score` to name clusters from member questions.
- **Why:** owners see what people ask, what fails (asked back or refused), and one-click "save as tool" for popular
  clusters.
- **Build:** add an Insights tab with clusters of the last N questions: size, success rate and an example. "Save as
  tool" uses the cluster's most common successful plan.
- **Prove:** seed 40 questions and check that the clusters are sensible.

### F12. A short, number-checked insight under each answer
**Status:** todo
- **SIE:** `generate` / `chat_completions` (Qwen) on the result rows (at most 20).
- **Why:** one plain sentence of insight, such as "USA is 22% of revenue, more than Canada and France combined", beyond
  the template narration.
- **Build:** generate after the answer is shown (a second request) and verify it: every number in the sentence must
  appear in the rows or be a simple derivation (sum, share, difference) of them. Otherwise drop it. Label it "AI insight".
- **Prove:** 20 answers with a 100% number-verification pass; failures are discarded, never shown.

### F13. Ask in any language
**Status:** todo
- **SIE:** a multilingual embedding model (for example `intfloat/multilingual-e5-small`, if listed) for routing and
  matching; GLiNER multi (already used) for entities.
- **Why:** "ventas por país" and "देश के अनुसार राजस्व" should work. Embeddings carry the meaning across languages.
- **Build:** make the embedding model per-call configurable. Detect non-English questions and route with the
  multilingual model; the rules accept translated keywords for measures and groupings (a small dictionary), else slots
  (F5) or the LLM. Answers stay in English, or are translated by generation if asked.
- **Prove:** 10 ground-truth questions in Spanish and Hindi.

### F14. Model settings and SIE health page
**Status:** todo
- **SIE:** `/v1/models` (capabilities), `/readyz`, OpenAI-compatible `/v1/embeddings` and `/v1/rerank`.
- **Why:** show which models are loaded and what they can do. Let an owner pick a model per job (routing, rerank,
  entities, LLM). Warm models at startup so the first question isn't slow. Show per-step latency charts from traces.
- **Build:** add a Settings → Models page. Warm-up runs in a background thread on start. Store per-call timings in
  SQLite and show p50/p95 per primitive.
- **Prove:** the first question after a restart answers within the normal time; switching the rerank model changes the
  traces.

### F15. ML features from text with SIE
**Status:** todo
- **SIE:** `encode` (text → vector features); `extract` GLiClass (text → category features).
- **Why:** ML prep currently drops free-text columns. Offer "turn into features": PCA-reduced embeddings (8–16
  columns) or zero-shot labels you choose ("complaint / praise / question").
- **Build:** new recipe actions `embed` and `classify` in `datasets.recipe`/`apply_recipe`. Store PCA components in the
  recipe so `python_recipe` can reproduce it (with an SIE call).
- **Prove:** penguins has no text, so use Chinook track names → genre prediction. Report baseline accuracy vs with
  embedding features in a small sklearn check.

### F16. MCP: semantic tools for AI clients
**Status:** todo
- **Why:** Claude and Cursor should be able to use LinkIQ's Superlinked abilities too.
- **Build:** add MCP tools `find_columns(workspace, description)` (semantic column search), `match_values(workspace,
  column, values)` (F9 matching) and `suggest_questions(workspace, context)` (reranked). All stay read-only and respect
  personal-data rules.
- **Prove:** an MCP client test calls each tool.

---

## Order and rough size

| # | Feature | Size | Main SIE primitive |
|---|---|---|---|
| F1 | Asymmetric encoding | S | encode |
| F2 | Hybrid search | M | encode (dense + sparse) + score |
| F3 | Persistent vector index | M | encode |
| F4 | Semantic plan cache | S | encode |
| F5 | Structured-extraction planner | L | extract |
| F6 | Example retrieval for the LLM | M | encode + score + chat |
| F7 | Entity-level PII masking | M | extract (GLiNER) |
| F8 | Column semantic types | M | extract (GLiClass) |
| F9 | Join suggestions + semantic joins | L | encode + score |
| F10 | Ranked clarifications | M | score |
| F11 | Question insights | M | encode + score |
| F12 | Verified AI insight | S | generate |
| F13 | Any-language questions | M | encode (multilingual) + extract |
| F14 | Models and health page | S | /v1/models |
| F15 | Text → ML features | M | encode + extract |
| F16 | Semantic MCP tools | S | all |

For a hackathon demo, the highest-impact order is F1 → F4 → F2 → F5 → F9 → F7 → F12.
