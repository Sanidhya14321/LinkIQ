# DESIGN.md

LinkIQ's visual system. Tokens live in `web/style.css` (`:root`). Read PRODUCT.md first.

## World

**The evidence ledger.** LinkIQ's promise is that every answer can be checked, so the interface is built like a well-kept
ledger: warm archive paper, a deep petrol navigation rail with a petrol-teal accent, figures set in tabular numerals, and a provenance line under
every answer. Personal data is the one thing it never shows, and that absence is drawn on purpose.

**Signature move: redaction.** Wherever LinkIQ withholds or masks personal data, it is shown as a redaction mark, a
solid opaque bar with a small label (as on a redacted document), never as a grey chip or a strikethrough. Withheld
columns on the Data page, masked spans inside answers (`[email]`, `[phone number]`) and the landing page all use the same
mark. It is the only decorative element in the app. The bar always contrasts with the page: ink on paper in the light
theme, paper on ink in the dark theme.

## Modes

- The [public homepage](docs/product-page.md) uses Newsreader and Inter on warm paper with sage accents.
  Its animated sales examples are scoped to the signed-out page in `web/product.css`.
- App: Operate. One family, fixed rem scale, standard controls, density where data lives.

## Themes

Light and dark come from one set of semantic tokens. Every colour token is `light-dark(<light>, <dark>)`, so components
never name a theme and never hold a raw colour.

- **System** (default): follows `prefers-color-scheme`.
- **Light / Dark**: pinned with `<html data-theme="light|dark">`, stored in `localStorage["linkiq:theme"]`.
- `web/theme-init.js` is a blocking script in `<head>` that applies the stored choice before first paint (no flash).
  `web/theme.js` owns the System / Light / Dark switch (in the rail footer and the public footer) and the
  `theme-color` meta. The command palette (⌘K) has "Theme: …" commands.
- Dark is designed, not inverted: surfaces get lighter as they rise (paper 16.5% → surface 20.5% → dialog 24% L),
  the rail sits darker than the page, shadows are deeper but borders carry the edges, state colours are lighter and
  less saturated, and screenshots are dimmed slightly.

## Colour (OKLCH, light / dark)

| Role | Token | Light | Dark |
|---|---|---|---|
| Canvas | `--paper` | `98.3% 0.008 85` (warm archive paper) | `15.5% 0.014 222` (petrol night) |
| Raised surface | `--surface` | `99.8% 0.003 85` | `19.5% 0.016 222` |
| Dialogs, palette | `--raised` | `100% 0 0` | `23% 0.018 222` |
| Sunk / table head | `--sunk` | `96% 0.01 85` | `17.3% 0.015 222` |
| Rail (shell) | `--rail` | `24% 0.038 220` (deep petrol) | `12.5% 0.014 222` |
| Headings, figures | `--ink` | `22% 0.032 222` | `97% 0.007 200` |
| Text | `--text` | `25% 0.024 222` | `91.5% 0.011 205` |
| Secondary text | `--muted` | `45.5% 0.022 222` | `73% 0.017 210` |
| Lines | `--line` / `--line-2` | `89.5%` / `83%` (warm) | `28.5%` / `39%` (petrol) |
| Action | `--accent` / `--on-accent` | `45% 0.095 203`, white label | `77% 0.11 192`, ink label |
| Accent as text | `--accent-text` | `39% 0.085 205` | `81% 0.1 192` |
| Focus ring | `--focus` | `45% 0.095 203` | `79% 0.11 192` |
| Success / warning / error | `--ok` `--warn` `--bad` (+ `-soft`, `-line`, `-text`) | | |
| Redaction mark | `--redact-bg` / `--redact-text` | ink / `93%` | `88%` / `19%` |

Other ink surfaces have their own tokens so each can be tuned per theme: `--code-*` (SQL blocks), `--bubble-*` (your
question), `--toast-*` (inverted in dark), `--scrim`.

Every text pair meets WCAG 4.5:1 in both themes (body text ≥14:1, muted ≥6.5:1, faint ≥5.1:1, white on accent 6.1:1
light and 4.9:1 dark) and the focus ring is ≥3:1 against the canvas. Re-check with a contrast script after changing
a token.

Proportions: 60% neutrals, 30% structure (hairlines), 10% accent. Accent is for primary actions, current selection,
focus and links only. State colours appear only where they carry meaning, always with a word or icon beside them.

## Proportion: golden and silver ratios

Ratios are used where they set a real relationship, not as decoration.

- **Type (φ):** 16px × √φ per step, so every second step is ×φ: 12 / 13 / 14 (UI) / **16** (body) / 20.4 / 25.9 /
  32.9 / 41.9 / 67.8. Page titles 25.9, the empty Ask title 32.9.
- **Line height (φ):** reading text (answers, landing copy, steps) 1.618; UI 1.5; headings 1.236 (2/φ).
- **Space (φ):** Fibonacci steps `--s-1…--s-8` = 3, 5, 8, 13, 21, 34, 55, 89px; each ≈ the previous × φ.
- The overview uses a 1.618 to 1 ratio for sources and the checklist (`.grid2.golden`).
- **Shape (√2):** radii 4 / 6 / 8 / 11 / 16px, each about ×√2 (controls 6, surfaces 11, dialogs 16).
- Controls: 28 / 34 / 42px heights (small, default, large).

## Type

- Family: **IBM Plex Sans** (400, 500, 600, 700), self-hosted; **IBM Plex Mono** (400, 500) for SQL, tool calls, ids
  and numbers in evidence lines only.
- Numerals: `font-variant-numeric: tabular-nums` in tables, stats and evidence lines.
- Reading measure: answers 72ch, page descriptions 72ch, landing copy 46–62ch.

## Space and shape

- Depth: one soft shadow for raised surfaces; dialogs one step higher. In dark the shadow colour is deeper and borders
  carry the edge.
- No cards inside cards. Sections inside a page are separated by space and a hairline, not by more boxes; forms inside
  an answer sit in a sunk `.well`.

## Components

Buttons (primary, secondary, ghost, danger; sizes sm/md/lg), inputs, selects, segmented control, theme switch, tabs,
table, status pill, redaction mark, toast, dialog, skeleton, empty state, KPI facts, line chart, horizontal bar chart,
outcome donut and card pager. Every interactive component has hover, focus (2px ring, offset 2px), active, disabled and
loading states, in both themes. Charts are live DOM/SVG, not images: every one has a summary and a data-table fallback.

`web/refine.css` is the composition layer: it consumes the tokens in `style.css`, tightens density and adds the responsive
analytics layouts. It adds no colours or fonts of its own.

## Data conventions

- **Tables** (`tableHtml` in `web/ui.js`): every result table sorts by clicking a header (numbers start biggest-first,
  text A–Z, a third click restores the source order; empty cells always sort last; `aria-sort` on the header). Over 10
  rows it pages on the client (10 / 25 / 50 / 100 per page, "1–25 of 340", first / previous / next / last). Results
  are capped at 1,000 rows by `query.py`, so paging locally is instant and the DOM holds one page.
- **Evidence** (SQL, tool calls, MCP config, invite links) sits in a code block with a copy button.
- **Finding things:** the Data page filters tables and columns as you type and outlines matching columns; Activity
  filters by text and outcome. Counts say "x of y".
- **Times** are relative ("5 min ago") with the exact time on hover and in `<time datetime>`.

## Analytics and visualization

Analytics is a first-class workspace page, not a decorative landing-page metric strip. `GET /api/workspaces/{ws}/analytics`
counts stored turns deterministically (no model calls and no invented numbers). Owners see the whole workspace; analysts
see only their own conversations. The page offers 7 / 14 / 30 / 90-day windows, question and answer volume, outcomes,
response-time trend, cited sources, planner mix, audited activity, CSV export and explicit empty states. The same chart
primitives give Quality a self-test outcome view and Models latency/cost comparisons.

- **Charts** live in `web/charts.js`: dependency-free inline SVG line charts, CSS horizontal bars and SVG donuts. Every
  chart has a title, a written summary and a real `<table>` under “View data” (or the answer's own result table). A scrollable chart is keyboard focusable.
  Colour repeats the labels in the legend; it never carries meaning alone. There is no Canvas, animation, gradient, CDN,
  third-party request or chart runtime.
- **Answer charts** are conservative: a date/year series becomes a line chart, and a categorical result with at most 24
  categories becomes a ranked bar chart (at most 10 shown). One-row results, large high-cardinality results and ambiguous
  numeric columns get no chart. The paged result table remains the source of truth.
- **Pagination** is for every long repeated collection: result tables page at 10 / 25 / 50 / 100 rows; table cards, system
  tools and saved tools page at 12 / 24 / 48 per page with the same range and first/previous/next/last conventions.
  Filters reset to the first page and keep all matching cards in the DOM.
- **Containment** is part of the component contract: grid tracks use `minmax(0, …)`, text can break anywhere it needs to,
  tables and wide charts scroll inside their own region, dialogs and tab strips stay within the viewport, and `html` /
  `body` use `overflow-x: clip`. The page itself never scrolls sideways at 320px, 390px, 820px, 1024px or desktop widths.

## Information architecture

Three levels, named the same way everywhere:

- **Workspace**: Personal (sources you own), an organization (sources it owns, `org_sources`), or Shared with you
  (partner sources under a sharing agreement). `/api/me` gives every source a `space`. The switcher sits at the top
  of the sidebar (`#wsp`); the overview, Sources, Conversations and the source picker show only that workspace.
- **Source**: a database, dataset or system. The top bar reads *Workspace › Source ▾ › page*; the picker is `#ws`,
  grouped by kind. Every database, dataset and system lives in one **Sources** tab: a list beside the selected
  source's tables or tools (a horizontal strip below 1020px). Datasets has its own page only for building them.
- **Page**: navigation groups are Overview / Ask / Conversations; Sources, Search, Analytics, Quality; Build (Tools,
  Datasets, Knowledge base); Team (Members, Activity, Organization); Platform (Models, Claude & Cursor, Results,
  Guide). Counts in the nav are real (sources in the workspace).

Conversations: the sidebar shows pinned and recent conversations for the current source with relative times and a link
to all; the Conversations page lists the workspace's conversations grouped Pinned / Today / Yesterday / Previous 7 days /
Previous 30 days / Older, with a title filter, a source filter, paging, and pin, rename and delete on every row.

Tools: one page, three tabs. **Saved** tools can be run, edited (name, question, system-tool inputs or the plan, with
`PATCH /api/workspaces/{ws}/tools/{slug}` re-checking the plan exactly as on save; the slug, its MCP name, stays) and
removed. **Suggested** lists plans people got answers from at least three times, saved in one click. **For Claude &
Cursor** lists the tools generated for MCP from tables, saved tools and read-only system tools.

## Navigation and dialogs

- The page is in the URL (`#/data`): Back and Forward move between pages, and reloads and links open the same page.
  The tab title names the page and workspace. Focus moves to the page heading on navigation; a skip link leads past
  the rail.
- Dialogs trap Tab, close on Esc or the backdrop, are named by their heading, and return focus to what opened them.
- App actions use in-app dialogs (`confirmDialog`, `promptDialog`): rename, delete a conversation, remove a source,
  tool or person, revoke a token. Destructive actions name the thing and use a red button. Running or enabling a
  system tool that may change data still uses the browser's own `confirm()`, which the browser checks accept.
- Below 820px the rail folds into a Menu button.

## UX floor

"Better" is only provable when it is measured, and most of what makes an interface good is bounded: zero
accessibility violations can't improve, a page Back already reaches can't be reached faster. So instead of a
multiplier, LinkIQ keeps a **floor**: every check below must pass. `tests/ux_audit.cjs` measures it in Chrome across
16 screens × 2 themes (32 axe-core scans, WCAG 2.1 A/AA plus best practice).

| Check | Before | Floor (now) |
|---|---|---|
| axe-core violations, serious + critical | 2 | 0 |
| axe-core violations, all impacts | 50 | 0 |
| Text contrast, both themes | ≥ 4.5:1 | ≥ 4.5:1 |
| Back button returns to the previous page | no | yes |
| A link like `#/models` opens that page | no | yes |
| Tab title names the page | no | yes |
| Skip link | no | yes |
| 1,000-row result: rows in the DOM | 1,000 (4,151 nodes) | 25 (137 nodes) |
| 1,000-row result: sortable, paged, says "1–25 of 1,000" | no | yes |
| Dialog keeps Tab inside, is named, returns focus | no | yes |
| Native browser dialogs for rename and delete | 2 | 0 |
| Data page: find a table or column by name | scroll 12 cards | filter, 2 shown for "invoice" |
| Copy the SQL behind an answer | select by hand | one button |
| Phone (390px): height above the page content | 597px | 146px |
| Phone (390px): page scrolls sideways | yes | no |
| Layout scan, 16 views × 3 widths | — | 0 issues in 48 scans |
| Analytics and answer-chart axe scans, both themes | — | 0 violations |

Where a ratio means something it is large (40× fewer table rows in the DOM, 30× fewer nodes, 4× less chrome above
the content on a phone). Elsewhere the right measure is pass/fail, and the floor is that nothing fails.

## Motion

The workspace uses 150–200ms ease-out for state changes. Answer arrival fades and lifts 4px once. `prefers-reduced-motion` turns it
all off. Switching theme is instant. The public page also offers a pause control and plays the calculation
when it comes into view. See [Interactive walkthrough](docs/product-page.md#interactive-walkthrough).

## Bans (from Impeccable's craft floor and Anthropic's frontend-design skill)

Gradient text, glass as decoration, side-stripe borders, emoji as icons, eyebrow labels above headings, all-caps
labels, hero-metric templates, identical icon-heading-text card grids, modals for tasks that don't need protected
focus, raw colours in components, a dark theme that is the light palette inverted.
