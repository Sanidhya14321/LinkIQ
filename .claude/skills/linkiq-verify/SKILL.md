---
name: linkiq-verify
description: Pick and run the LinkIQ checks a change needs (unit, ground truth, held-out, feature suites, UI). Use after editing linkiq/ or web/, before committing, or when asked "run the checks" in LinkIQ.
---

# Verify a LinkIQ change

Run the cheapest checks first; stop and fix at the first failure.

1. Always: `make lint` and `make test` (no DB or SIE needed). For `web/` changes also
   `for f in web/*.js tests/product.cjs; do node --check "$f"; done` and `node --test tests/commands.test.mjs`.
2. Pick by the files you changed:

| Changed | Also run (all must stay 0 wrong) |
|---|---|
| `planner.py`, `query.py`, `memory.py`, `extras.py`, `glossary.py`, `adapt.py` | `make check-real`, `make check-heldout`, and both again with SIE off (command in CLAUDE.md) |
| `router.py` / `orchestrator.py` | `make check-real-world` / `make check-orchestrator` |
| `alliance.py`, row rules (`members.scope`) | `make check-alliance` |
| `systems.py`, `places.py`, `corrections.py` | `make check-systems`, `make check-integration` |
| `mcp_server.py`, `mcp_tools.py` | `make check-mcp`, `make check-mcp-tools` |
| `profiling.py`, masking, invites | `make check-privacy` |
| `search.py` | `make check-search` |
| `web/` layout or CSS | `make ux-scan` (1440/1024/390 px) |

3. Live suites need Postgres on 127.0.0.1:55432 and SIE (`make sie`, `make sie-gen`, or `LINKIQ_SIE_API_KEY`).
   Another agent (Kiro) restarts the app on :8300, so run your own app on another port
   (`LINKIQ_URL=http://127.0.0.1:8310`) for long suites.
4. Never edit a held-out question or its SQL to make it pass. Report failures with their output.
