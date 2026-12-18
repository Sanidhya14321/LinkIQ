---
name: linkiq-feature
description: Add a new LinkIQ feature the way the repo expects (FEATURES.md entry, implement, prove, status line). Use when starting any new capability in LinkIQ.
---

# Add a LinkIQ feature

1. Add the next `F<n>` entry to `docs/FEATURES.md` in its existing format with **Status:** `in progress`.
2. Implement it inside the existing module that owns the area (see CLAUDE.md "Architecture"). Schema changes go in a new
   numbered entry of `store.MIGRATIONS`; never edit an old one. Handlers in `app.py` stay plain `def`.
3. Hold the rules: models never write SQL (plans go through `query.compile_plan` with `who.scopes`); personal columns
   withheld and masked columns masked on every path out; every SIE call through `sie.safe()` with a `trace` step;
   ask back rather than answer partially.
4. Prove it: unit tests in `tests/`, plus `scripts/demo.py` (Wayfare account) or a check suite for live behaviour.
5. Run the `linkiq-verify` skill, then set the status to `done (<date>, <evidence>)`.
