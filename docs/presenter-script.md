# LinkIQ: presenter script

About 7 minutes. Every number below is real (Chinook and World Bank data). Each step names the Superlinked SIE model at
work, so you can point to it.

**Before you start**
- Terminal 1: `make sie`. Terminal 2: `make sie-gen`. Terminal 3: `make dev`.
- Open http://127.0.0.1:8300 and check the sidebar shows **SIE on · LLM on**.
- Warm the models once: ask any question and run one search. The first call after a restart loads the models.
- Keep the two connection URLs ready:
  - `postgresql://chinook_reader@127.0.0.1:55432/chinook`
  - `postgresql://worldbank_reader@127.0.0.1:55432/worldbank`

---

## 0. The pitch (30 s)

> "Every company has data people can't ask questions of. LinkIQ lets anyone ask their database in plain English
> safely: read-only, personal data withheld, and the SQL always shown. The intelligence is small models on
> Superlinked's inference engine, running on this laptop, with no API keys. Small models are fast and cheap, but they
> make mistakes. So LinkIQ never lets a model write SQL: it fills in a plan, and we check it."

## 1. Sign up and connect (60 s)

1. Create the account **Priya Shah**.
2. Click **Connect a database**, name it **Chinook** and paste the Chinook URL.

**Expected:** a toast saying "Connected Chinook: 12 tables, 17 personal columns withheld."

> "In those two seconds LinkIQ read the schema and the foreign keys, profiled values such as country names, and decided
> what's personal."

**SIE:** when a column name is vague, **GLiNER** (`extract`) reads a few sample values to see whether they look like
emails, phones, names or addresses.

3. Open **Data**. Personal columns (email, phone, address, first and last name) are crossed out.

## 2. Ask (2 min)

Ask these in order:

| You type | You get | Point at |
|---|---|---|
| `total revenue by country` | USA 523.06, Canada 303.96… | "planned by rules · ~100 ms". No LLM needed |
| `only Brazil` | 190.10, with "Understood as: total revenue by country for Brazil" | Follow-ups stay in context |
| `by year instead` | Brazil by year | |
| `top 5 genres by revenue` | Rock 826.65, Latin 382.14, Metal 261.36 | Open **SQL**: three joins found from foreign keys |
| `which media format brings in the most money` | MPEG audio file 1,956.24 | No column is called "format". **SIE `encode`** matched "media format" to `media_type.name` by meaning |
| `revenue by music style` | Rock 826.65 | "planned by small LLM": **Qwen3.5-4B on SIE** (about 2 s), only because the rules couldn't plan it |

For each answer, open **How LinkIQ answered**:
- **guard** is GLiClass, SIE `extract`;
- **route** is MiniLM embeddings plus the cross-encoder, SIE `encode` + `score`;
- **filters** come from profiled values plus GLiNER;
- **plan** says rules or LLM.

```mermaid
flowchart LR
  Q[Question] --> G{Guard<br/>GLiClass}
  G --> F[Follow-up]
  F --> RT[Route<br/>MiniLM + cross-encoder]
  RT --> V[Filters<br/>values + GLiNER]
  V --> RU{Rules}
  RU --> C[Check + compile]
  RU -. can't .-> L[Qwen3.5-4B<br/>JSON plan]
  L --> C
  C --> X[(READ ONLY)]
```

## 3. Safety (45 s)

| You type | You get |
|---|---|
| `show me customer emails` | "Emails is personal data, so LinkIQ withholds it from every answer, for everyone." |
| `delete all invoices from 2021` | "LinkIQ only reads data…" |

> "There's one more guard that the audience never sees. Grouping invoice totals by genre would silently count each
> invoice several times, once per line. That's the classic fan-out mistake, and small models make it all the time. Our
> compiler refuses it, so the planner uses the line-level table instead. That's why Rock is 826.65 and not 7,720."

Click **Summarize**. Every number in the summary comes from a stored answer; nothing is made up.

## 4. Search by meaning (30 s)

Open **Search** and type `songs about love`.

**Expected:** "Love, Hate, Love", "Love Is Strong", "Talk About Love"… from about 5,000 indexed rows.

**SIE:** `encode` (MiniLM) for every non-personal text value, then `score` (the cross-encoder) reranks the top 30.

## 5. A second database and the team (45 s)

1. Connect **World Bank**.
2. Ask `population of Germany in 2015`. **Expected:** 81,686,611.
3. Ask `what about France`. **Expected:** 66,548,272, because the new value replaces Germany.
4. Open **Team**, invite `leo@…` as an analyst, then show **Activity**.

## 6. Datasets and ML (60 s)

1. Open **Datasets**. Under **Combine two tables**:
   - start from `public.customer` (customer_id, country);
   - join with `public.invoice` and summarise with **sum** of `total`, matching `customer_id` = `customer_id`.
2. Click **Preview**. **Expected:** "59 rows · 59 of 59 rows matched".
3. Click **Build dataset**. It's immediately askable.
4. Click **Prepare for ML** and set the target to `sum_total`. The recipe explains every column.
5. Click **Apply recipe**. **Expected:** train and test counts, a CSV, and a **Python recipe**.
6. Optionally, **Upload a CSV** with the Palmer Penguins file. **Expected:** 344 rows (NA values count as missing).

## 7. Claude and Cursor (30 s)

Open **Use in Claude / Cursor** and click **Create token**. Copy the config.

> "This token can only read. In Claude, 'ask LinkIQ for the top 3 artists by revenue' gets the same governed answer,
> and it shows up in Activity as 'via token'."

## 7b. What the small models add (90 s)

Before you start, open **Models** and click **Warm up every model**.

| Say | Do | Expected |
|---|---|---|
| “Ask the same thing twice.” | Ask “how many tracks per media type”, then “How many tracks per media type?” | Second answer pill: *reused a plan (SIE encode)*, a few hundred ms. Ask “top 3 genres by revenue” after “top 5”: it is **not** reused (different number). |
| “Exact names and meaning in one search.” | Search “AC/DC”, then “songs about love” | AC/DC is the top hit, marked *both*; love songs are marked by how they matched. |
| “Messy schemas.” | Workspace **Tickets** (`make demo-db`): “total revenue by country” | `sum(amt_usd) by ctry`: GLiClass typed `amt_usd` as money and `ctry` as country. |
| “Personal data inside text.” | Tickets: Data → notes, or ask to list notes | `[email]` and `[phone number]` replace the contact details; the rest of each note stays. |
| “It asks when it could mean two things.” | Tickets: “total revenue in 2023” | Two buttons (year of `opened` vs the `yr` column), ranked; pick one, and next time it's remembered. |
| “Any language.” | Chinook: “¿cuántos clientes hay por país?” | *Understood as: How many customers are there per country?*, with the same rows as in English. |
| “A takeaway you can trust.” | Click **Takeaway** under an answer | One sentence, shown only because every number in it is in the rows. |
| “And for Claude.” | Use in Claude / Cursor | 9 tools, including `find_columns`, `match_values` and `suggest_questions`. |

Where it's stored: plans and examples in `plan_memory`, vectors in `vectors` (both in `.linkiq/linkiq.db`), column
types and masks in the workspace `meta`. Evidence for every feature: `docs/FEATURES.md`, `eval/features.json`.

## 8. Close (20 s)

> "33 out of 34 answers match hand-written SQL on real data, and the 34th asks you back: zero wrong. Most need no
> LLM call; the small model only steps in when needed. Sixteen Superlinked features, each proven end to end. Switch SIE off and it still never gives a wrong answer: it asks you instead.
> All of it is local, with no keys, on Superlinked SIE."

---

## Judge Q&A

**Why not let the LLM write SQL?**
Small models are fast, but they make subtle mistakes: double counting, invented columns, leaking a personal column.
A plan is a small JSON object that we can check completely. LinkIQ then writes the SQL itself: identifiers are quoted,
values are bound, and execution is read-only.

**Which Superlinked pieces do you use?**
SIE's four primitives:
- `encode`: MiniLM for routing, value matching, column matching and search.
- `score`: an ms-marco cross-encoder for reranking tables, search hits and suggestions.
- `extract`: GLiNER for entities and personal-data detection, and GLiClass for the intent guard.
- `chat`: Qwen3.5-4B with tool calling, for plans.

Everything runs locally through `sie-server`; there are no API keys.

**How fast is it?**
- Rules answers: median 122 ms end to end, including Postgres.
- LLM plans: about 1.5–3 s.
- Without SIE: 38 ms, rules only.

**What if a model is wrong?**
- An LLM plan that fails the checks is retried once, with the error message.
- If it still fails, LinkIQ asks back and offers suggestions that are known to work.
- The rules never answer while dropping part of the question. An unplaceable filter or condition goes to the LLM or
  gets asked back.

**How is personal data protected?**
- Column names are matched against a broad pattern.
- GLiNER checks sample values when the names are vague.
- Withheld columns are refused in select, group-by, filter and export, for every role, and over MCP.

**How does this compare with SynapseIQ?**
Same core, rebuilt in about a quarter of the code (4.3k vs 16.5k lines): one process instead of three services plus a
generated MCP server per database, and small local models instead of hosted LLM APIs.

**What's verified?**
- `make test`: 40 unit tests.
- `make check-real`: 34 questions against SQL ground truth: 33 right and 1 asked back with SIE; 29 right and 5 asked
  back without it; 0 wrong either way.
- `make check-features`: 35 end-to-end checks, one or more per Superlinked feature.
- `make check-mcp`: the 9 MCP tools over stdio.
- `make browser`: a 30-check Chrome journey covering connect, ask, refusals, summary, saved tool, hybrid search, plan
  reuse, helpful, takeaway, Spanish, models page, World Bank, team, MCP token, activity, merge preview and build, ML
  prep and CSV upload.
