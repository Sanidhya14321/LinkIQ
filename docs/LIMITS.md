# How much better can LinkIQ get? Floors, ceilings and what is left

"1000x better" only means something per measure. For each measure that matters, this page gives where LinkIQ is
(measured, with its evidence file), the floor or ceiling no product can pass, and why. Where a gap remains, it says what
would close it.

| Measure | Now (measured) | Best possible | Gap | Why it can't go further |
|---|---|---|---|---|
| Wrong answers | **0** of 71 real questions (39 on Flights + Stays, 32 held out), on SIE Cloud and with SIE off; 0 of 39 in the demo account | 0 | **none** | Can't go below zero. The guarantee is structural: models never write SQL, and every plan is checked and compiled by `query.py` |
| Questions answered (not asked back) | 39/39 and 30/32 held out (two asked back: "accommodate more than 6 guests", "listings without reviews") | 100% | about 3% | Some questions really are ambiguous or need a comparison the plan can't yet place; answering them anyway would trade the "0 wrong" floor for coverage |
| Personal data leaked | 0 (`make check-privacy` 15/15, every path) | 0 | **none** | Can't go below zero |
| Cost per question (SIE Cloud) | about 23 credits = **$0.00023** | about $0.00002 (one embedding plus a guard call) | about 10x | The guard model and the question's embedding are needed on every question. Plan memory already skips the planner for repeats; the rest is GLiNER extraction, which only small models can do this cheaply. A large LLM doing the same work costs about $0.002–0.01, which is 10–40x **more** |
| Time per answer | **3.3 s** median on SIE Cloud; about **0.3 s** with local SIE | about 0.15–0.25 s: one network round trip plus a Postgres query | about 15x on cloud, about 1.5x local | Cloud latency is the network plus serverless warm-up per model (measured: 0.9 s for one bare encode). Guard and routing now run in parallel (F19 path). The rest of the gap is SIE Cloud's per-call overhead, not LinkIQ |
| Sources one question can reach | every database, dataset and system a person can read (F19) | the same | none | It already routes over all of them; asking two sources in **one** answer needs a merged dataset first (F23 snapshot + join) |
| Integrations between features | every source feeds every feature (`eval/integration.json` 21/21: API → saved tool → dataset → ask → export → MCP) | every path | small | Systems can't use row rules (an API has no rows to rule until it's snapshotted; once snapshotted, rules apply) |
| Superlinked SIE use | 24 features across encode, sparse, score, extract (GLiNER, GLiNER2, GLiClass), chat and guard | every primitive the server offers | none on primitives | Hosted GLiNER2 structured output returns 500 (server bug); the LLM fallback answers instead |

## Why "1000x" is not available on the measures that matter

- **Correctness and privacy are already at the floor (0).** No product can be better than zero wrong answers or zero
  leaks, so the improvement factor there is 1x by definition.
- **Cost is within about 10x of the floor** set by the two calls every question needs. A 1000x drop would mean about
  $0.0000002 per question, which is less than one SIE call. The theoretical best is about 10x, and that would mean dropping
  the guard (which removes a safety check) or the router (which removes ask-everything).
- **Latency is within about 15x of a network round trip on the cloud, and about 1.5x locally.** A 1000x improvement would be
  3 ms, which is faster than one Postgres query over TCP.
- **Coverage is 94–100%** of real questions. The most left to gain is about 1.06x, and the rest is ambiguity that should be
  asked back.

So the honest answer: where LinkIQ is measured, the remaining headroom is 1x (correctness, privacy), about 1.06x
(coverage), about 10x (cost) and about 15x (cloud latency). The large gains left are in **reach**: more source
kinds (GraphQL, MySQL, warehouses, files), cross-source answers without a merge step, and scheduled refresh of
snapshots. Those make the product wider, not a multiple better on the numbers above.

## What changed on 2026-12-11 to move toward these limits

- Connections: API results become datasets and team tools (F23). Swagger 2.0 services and plain-HTTP hosts on an
  allowlist (httpbin.org tested live) now work. Array inputs follow OpenAPI `explode` (this fixed the ECB API returning
  1 of 5 currencies). Date-keyed maps become rows (this fixed a 60-day series arriving as 1 row).
- Export: CSV, JSON and Markdown reports per answer, conversation reports, and the MCP `export_answer` tool (F24).
- Correctness: "which date had the lowest usd" was sorted highest first, a wrong answer, so a general rule now sorts
  low-ranking words ascending, and questions with both a high and a low direction go to the LLM. Sums and averages
  below 10 keep 4 decimals (1.0521 no longer becomes 1.05).
- Latency: guard and routing run in parallel for ask-everything.

## What changed on 2026-12-12

- One demo account (Wayfare) on real public data replaces the separate sample databases: 14 sources, 39/39 questions
  and 41/41 checks, stored in the app (Results).
- Cost per demo question: 26 credits on average, with 17 of 39 answers needing no model call at all.
- New held-out set (32 questions, written before the first run): 27/32 at first, 30/32 after general fixes, 0 wrong
  throughout.
