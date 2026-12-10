# PRODUCT.md

Product truth for design work (Impeccable `init`). Written from the repository and the README; items marked
*(assumed)* were inferred, not confirmed by the owner.

## What LinkIQ is

A local, governed way to ask a company's data questions in plain English. It connects PostgreSQL databases and the
company's existing systems (MCP servers and REST APIs over HTTPS), answers from them with small models on Superlinked
SIE running on the company's own machine, and shows the evidence for every answer: the SQL or tool call that ran, the
tables used and the personal data it withheld.

## Who uses it

- **Analysts and operations leads** who ask questions all day and need numbers they can trust. *(assumed)*
- **Data owners** who connect sources, decide what is shared, invite the team and review activity.
- **AI clients** (Claude, Cursor) acting for a person, through a read-only token.
- **Hackathon judges**, who need to see the whole product and its evidence in minutes.

Use scene: a laptop in an office during the working day, long sessions, many short questions. *(assumed)*

## What they need from the interface

1. Ask and get an answer they can check, in seconds.
2. Know at a glance what LinkIQ can see, what it withholds and what it will never do.
3. Move between sources (databases, datasets, systems) and the jobs around them (search, saved tools, team) without
   getting lost.
4. Trust it: refusals and clarifying questions are features, not errors.

## Promises the design must keep visible

- Models never write SQL; every answer shows what ran.
- Personal data is withheld or masked everywhere.
- Databases are read-only; system tools that may change data need an owner and a person's confirmation.
- No wrong answers: asking back beats guessing.

## Surfaces

- **Landing (signed out):** Persuade. Explain the offer, prove it with real evidence, let the visitor start.
- **App (signed in):** Operate. A working product of the "ask your data" category; precision and restraint.

## Constraints

- Vanilla JS, no build step, served by the FastAPI app. Self-hosted fonts and icons (no third-party requests).
- Must keep working without SIE (keyword routing) and say so.
- Existing end-to-end tests drive the UI by element ids; keep them stable.
