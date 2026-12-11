# Security review: F25–F28 (commits a607746 and eb2c1d1)

Scope: `git diff 78df271..eb2c1d1`: alliances (`alliance.py`), cross-source answers (`orchestrator.py`), per-source
adaptation (`adapt.py`, `glossary.py`), files, URLs, Google Sheets and SQLite (`connectors.py`, the SQLite dialect in
`query.py`), the `Policy` scope and `HAVING` in `query.py`, export and snapshot endpoints, Swagger 2 / GraphQL / redirects
in `systems.py`, the MCP changes, and the new views in `web/app.js`. Older F19–F22 code was re-checked where these touch it.

Method: read the code, then confirm each suspected issue against a running app (127.0.0.1:8331, fresh state, Chinook on
local Postgres, SIE Cloud, the Acme Helpdesk demo system) or with a concrete test, before fixing it. Every fix has a
regression test in `tests/test_security.py`, and the live ones are also in `scripts/check_privacy.py` and
`scripts/check_alliance.py`.

## Findings

| # | Severity | Finding | Fixed |
|---|----------|---------|-------|
| 1 | High | Unauthenticated memory exhaustion: request bodies were read in full before sign-in | yes |
| 2 | High | Excel decompression bomb: a 400 KB `.xlsx` took 4 GB of memory | yes |
| 3 | Medium | Partners could read the whole glossary (unshared tables, columns and filter values) | yes |
| 4 | Medium | Earlier answers (stored rows) stayed readable and exportable after a share ended or a member was removed | yes |
| 5 | Medium | An analyst of a system could save its rows as a dataset they own, then invite people or share it with an alliance | yes |
| 6 | Medium | Cross-source steps planned on the owner's full schema for partners (trace and messages could name unshared tables and values) | yes |
| 7 | Low | Suggested questions were cached per table list, so a partner got the owner's (naming unshared columns) | yes |
| 8 | Low | Refreshing a SQLite file or URL import shared tables that appeared in the new copy without the owner unlocking them | yes |
| 9 | Low | CSV formula neutralising missed tab and carriage return, and left the header row raw | yes |
| 10 | Low | Number inputs in tool forms put model-filled values into HTML unescaped | yes |
| 11 | Low | MCP `export_answer` put the client's `turn` straight into the URL path | yes |

### 1. Unauthenticated memory exhaustion (High)
- **Path:** every `POST/PUT/PATCH` with a JSON body, e.g. `POST /api/login`. FastAPI reads and parses the body before
  the `who` dependency runs, and F28 made 20–270 MB uploads legitimate, so nothing capped it.
- **Proof:** one anonymous 400 MB `POST /api/login` took the server from 193 MB to 1,806 MB resident (answer: 401).
  A handful in parallel exhausts the machine.
- **Fix:** `app.BodyLimit`, a small ASGI middleware. It refuses a body over its route's limit from `Content-Length` (413),
  and counts chunked bodies as they stream in. The limits are `/api/sqlite`: the SQLite cap ×4/3 (base64);
  `/api/datasets/(file|csv)`: the file cap ×4/3; everything else: 2 MB (`LINKIQ_MAX_BODY_BYTES`).
- **After:** the same request is refused after about 2 MB; resident memory stayed at about 100 MB.
- **Tests:** `test_request_bodies_are_capped_before_sign_in`; check_privacy "an 8 MB body is refused before sign-in (413)".

### 2. Excel decompression bomb (High)
- **Path:** `POST /api/datasets/file` and `POST /api/datasets/url` → `connectors.xlsx_csv` → openpyxl (shared strings
  are loaded into memory).
- **Proof:** a 400 KB workbook whose `sharedStrings.xml` unpacks to 400 MB was read "OK": 5.8 s, 4,150 MB peak memory.
  Scaled to the 20 MB upload limit, that is about 20 GB.
- **Fix:** before openpyxl opens the file, the sizes the zip declares are summed. Over `MAX_XLSX_UNPACKED` (5 × the
  file cap, 100 MB, `LINKIQ_XLSX_MAX_UNPACKED`) returns 413. Python's `zipfile` enforces declared sizes while it reads (a
  lying header ends in "Bad CRC-32", which was checked), so the declared total does bound the work.
- **Test:** `test_xlsx_that_unpacks_too_large_is_refused_before_reading`.

### 3. Glossary leaked outside the sharing agreement (Medium)
- **Path:** `GET /api/workspaces/{ws}/glossary` needed only `can_read`, and returned every term with its definition.
- **Proof:** Acme shared only `invoice` (billing_city withheld) and defined "paris sales" = `invoice.billing_city = Paris`.
  Beta (the partner) got that term, plus `invoice_line` terms (a table that wasn't shared).
- **Fix:** for a `Policy` scope, `glossary_list` keeps only terms whose probe plan compiles under the person's agreement
  (`allowed(probe(e), meta, policy)`, the rule saved tools already follow).
- **Tests:** `test_glossary_terms_outside_a_sharing_agreement_stay_hidden`; check_alliance "glossary: a term on an
  unshared column isn't shown to partners".

### 4. Earlier answers outlived access (Medium)
- **Path:** `GET /api/conversations/{cid}`, `/summary` and `/export` checked only that the conversation was yours.
  Stored turns hold up to 200 rows each.
- **Proof:** Beta asked "Total revenue by billing country" (24 rows), then Acme revoked the share. Beta still got the
  conversation with 24 rows, its JSON export and its summary. Only `/api/turns/{turn}/export` refused. The UI tells
  owners "Partners lose access straight away, including exports of earlier answers". The same applied to a removed
  member or a removed workspace.
- **Fix:** `Service.conversation(..., current=True)` now requires `can_read` on the conversation's source. Rename, pin and
  delete still work (`current=False`), so people can tidy their own history.
- **Tests:** `test_conversations_close_when_access_ends`; check_privacy "a removed member can't reread or export
  earlier answers" and "...but can still delete"; check_alliance "expiry: earlier answers ... can't be reread or exported".

### 5. Snapshot let an analyst take ownership of a system's data (Medium)
- **Path:** `POST /api/workspaces/{ws}/system/snapshot` checked only `can_read` (inside `systems.call`).
- **Proof:** Ana (an analyst on the Helpdesk system) saved a tool's rows as dataset `copy_…`. `/api/me` then listed her as
  its **owner**, and she could invite anyone to it (200). As an owner she could also share it with an alliance, although
  systems can't be shared and datasets are otherwise built only from sources you own (`owned(w)`).
- **Fix:** snapshot requires `w.owns(ws)` (checked before anything else). The UI shows "Save as dataset" only to owners.
- **Tests:** `test_only_a_systems_owner_saves_its_rows_as_a_dataset`; the live probe now returns 403 `owner_only`.

### 6. Cross-source steps planned on the full schema for partners (Medium)
- **Path:** `Orchestrator._step` passed `w["meta"]` (the owner's view) to the planner. `compile_plan` still enforced the
  agreement on the SQL, but the planner's trace (route tables, matched filter values) and its clarify and refusal
  messages are returned to the person in `steps[].trace` and `message`. Those can name unshared tables and values from
  unshared columns.
- **Proof:** a spy planner, called through `_step` for a partner whose agreement shares only `invoice`, received every
  table and all profiled values.
- **Fix:** `_step` uses `service.view(who, ws, info)`, as `ask` already did.
- **Test:** `test_cross_source_steps_plan_on_the_partners_view`.

### 7. Suggested questions crossed views (Low)
- **Path:** `Service._candidates` cached on `[ws, shared tables]`. A partner whose agreement withholds columns, but not
  tables, got the owner's cached list.
- **Proof:** Beta's suggestions included "Top 5 billing state by revenue" when billing_state wasn't shared with Beta.
- **Fix:** the cache key includes the view's withheld columns.
- **Test:** `test_suggestions_are_not_shared_between_views_of_one_source`.

### 8. Refresh shared new tables on its own (Low)
- **Path:** `POST /api/workspaces/{ws}/refresh` → `Workspaces.reload` set `shared` to every table in the new copy.
  Members, row rules and alliance agreements that share "every table" reached a table the owner never unlocked.
- **Proof:** `test_refreshing_a_file_does_not_share_tables_that_appeared` (`salaries`, added to the file, was shared
  after reload before the fix).
- **Fix:** `reload` keeps the tables that were shared before. New ones show up in `unlockable`, as for any database.

### 9. CSV formula injection gaps (Low)
- **Path:** `service.rows_csv` (answer export) prefixed `= + - @` but not `\t` or `\r` (OWASP's list), and wrote the
  header raw. Column names can come from an external system's JSON keys.
- **Fix:** both prefixes are added, and the header goes through the same `_cell`. (The dataset table export already
  covered `\t\r`; its header holds database column names.)
- **Test:** `test_csv_exports_neutralise_formulas_in_cells_and_headers`.

### 10. Unescaped number-input value (Low)
- **Path:** `web/app.js` `fieldsHtml`: `value="${v ?? ""}"` for integer and number fields. In a `confirm` turn, `v` is a
  model-filled argument, and the model reads tool descriptions written by the external system (a prompt-injection path
  to HTML).
- **Fix:** `esc(v ?? "")`. The other new views (Organization, Quality, steps, import, lineage) were checked and escape
  every server value.

### 11. MCP `export_answer` path (Low)
- **Path:** `mcp_server.export_answer(turn)` built `…/api/turns/{turn}/export` from client input. It used the person's own
  read-only token, so the impact was a GET to another LinkIQ route.
- **Fix:** `quote(turn, safe="")`.

## Checked and found fine

- **Authorization of new endpoints.** Org, alliance and share management are admin-only and session-only, and act on
  your org's rows only (`update_share` and `revoke` filter by `org`). Partners can't use `owns()` paths, `recipe.py`,
  datasets of others, `/api/datasets/joins`, search, value lookups or table export (`Policy` is always truthy).
  Refresh, glossary edits, learned items, the self-test run and SQLite connect are owner-only or session-only. The
  self-test report hides questions from non-owners. `/api/workspaces/{ws}` strips the encrypted `secret` from `file`
  and lineage, and hides lineage from partners. `/api/datasets` strips `secret` too.
- **IDOR.** Turns and conversations are scoped by `user_id`, shares by `org`, and alliances by membership
  (`_member_of`). `forget_learned` checks the item belongs to the workspace. `remove_org` allows only yourself or the
  alliance's creating org.
- **Invitations.** `liq_org_` and `liq_ally_` codes are 24 random bytes, stored as SHA-256, single use (nulled or
  deleted), bound to the invited email, and an alliance join needs an org admin. One org per person (unique index).
- **Rows leaving through other paths.** `ask`, `run_plan` (saved tools, MCP table tools, insight), `export_turn`
  (re-run under today's scope, DAG steps included), orchestrator steps and the generated MCP tools all go through
  `compile_plan` with `who.scopes`. System tools are never shareable (`SHAREABLE`).
- **SQL and identifiers.** The SQLite dialect renders `psycopg.sql` trees: identifiers come only from the schema and are
  quoted (`_q`), and values are bound as `?`. `HAVING count(*) >= k` uses a literal of a validated integer. A
  `sqlite://` URL is accepted only from LinkIQ's own `Files.store` (never from a person). Files are opened with
  `mode=ro`, `query_only`, `trusted_schema=OFF` and a time limit, and replace and remove stay inside `files/`.
- **SSRF.** Every file URL, Google Sheet, GraphQL and OpenAPI request goes through `Http.request` → `check_url`. Redirects
  are followed by hand, at most 5, each hop checked. Credentials in URLs are refused. Sizes are capped. Only the address
  without its query string is shown, and the full URL is encrypted. GraphQL query text is written by LinkIQ from
  validated names; values travel as variables.
- **Secrets.** Not found in lineage responses, audit details, `/api/me`, exports or `eval/*.json`. The SIE key is sent
  only to its origin.

## Known limits (not changed)

- **DNS rebinding.** `check_url` resolves the host, then httpx resolves it again, so the check is a time-of-check /
  time-of-use one. HTTPS is required for every non-allowlisted host and certificates are verified, so a rebound name
  can't get a valid TLS session with an internal service. The remaining exposure is hosts an admin lists in
  `LINKIQ_SYSTEMS_HTTP_HOSTS`, or `LINKIQ_SYSTEMS_PRIVATE=1`, which allows private addresses anyway. Pinning the checked
  address in a custom httpx transport would close it.
- **Totals-only agreements are k-thresholds, not differential privacy.** Since the F25 follow-up, `HAVING` counts
  distinct base-table rows on one-to-many joins, filters must name values on the agreement's dimensions, and guard
  queries refuse an answer whose filter values, filtered-out remainder or suppressed groups cover 1..k-1 rows (pairwise
  differencing). Combinations of three or more answers over different dimension sets, and partners who already know
  k-1 rows of a group, can still narrow a value; k counts rows, not people. See F25 in `docs/FEATURES.md`.
- **Domain joining trusts the email at sign-up.** LinkIQ doesn't verify email addresses (as for invitations), so a
  registered domain with join policy `auto` admits anyone who signs up with an address there. `pending` (the default)
  keeps an org admin in the loop.
- **Verified examples across views.** Plan memory is keyed by `[shared tables, withheld columns]`. A partner whose
  agreement shares everything has the owner's key, and the LLM path's trace lists up to three nearby verified example
  questions. This was not reproduced live (the rules planner answered first); keying memory by share would close it.
- **Body limits apply per request**, not per user. Rate limiting beyond sign-in is out of scope.
