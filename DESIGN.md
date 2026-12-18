# DESIGN.md

LinkIQ's visual system. Tokens live in `web/style.css` (`:root`). Read PRODUCT.md first.

## World

The public page and workspace share warm paper, charcoal ink, sage selections and fine contour lines.
The overview leads with a question field. Use the selected source for activity and label it explicitly.
Keep numbers aligned, show how each answer was obtained and give private values a visible redaction mark.

**Signature move: redaction.** Wherever LinkIQ withholds or masks personal data, it is shown as a redaction mark, a
solid opaque bar with a small label (as on a redacted document), never as a grey chip or a strikethrough. Withheld
columns on the Data page, masked spans inside answers (`[email]`, `[phone number]`) and the landing page all use the same
mark. The bar always contrasts with the page, ink on paper in the light
theme, paper on ink in the dark theme.

## Modes

- The [public homepage](docs/product-page.md) uses Newsreader and Inter on warm paper with sage accents.
  Its animated sales examples are scoped to the signed-out page in `web/product.css`.
- Keep the app task-focused. Use the display face for page titles, Inter for controls and data, and Plex Mono for SQL.

## Themes

Light and dark come from one set of semantic tokens. Every colour token is `light-dark(<light>, <dark>)`, so components
never name a theme and never hold a raw colour.

- **System** (default): follows `prefers-color-scheme`.
- **Light / Dark**: pinned with `<html data-theme="light|dark">`, stored in `localStorage["linkiq:theme"]`.
- `web/theme-init.js` is a blocking script in `<head>` that applies the stored choice before first paint (no flash).
  `web/theme.js` owns the System / Light / Dark switch (in the rail footer and the public footer) and the
  `theme-color` meta. The command palette (⌘K) has "Theme: …" commands.
- Raised surfaces get lighter in dark mode. Use borders and contrast to separate content.

## Colour

| Role | Token | Light | Dark |
|---|---|---|---|
| Canvas | `--page` | `#fafaf7` | `#151715` |
| Sheet | `--sheet` | `#ffffff` | `#1a1d19` |
| Navigation and wells | `--page-wash` | `#f5f5f0` | `#1d211d` |
| Headings and primary controls | `--page-ink` | `#1d201c` | `#f6f5ed` |
| Secondary text | `--page-sub` | `#565b54` | `#bec2b9` |
| Hairlines | `--page-line` | `#dedfd8` | `#363b35` |
| Active text and focus | `--emphasis` | `#455d45` | `#b6caae` |
| Plots | `--plot` | `#446f53` | `#a6cca7` |
| Selection | `--selected` | `#e6ebe2` | `#333e31` |

Use the shared tokens in `web/style.css`. Status colours convey state alongside a label or icon.
Check text contrast at 4.5 to 1 or greater in both themes and check focus against the surrounding surface.

## Proportion: golden and silver ratios

Ratios are used where they set a real relationship, not as decoration.

- **Type (φ):** 16px × √φ per step, so every second step is ×φ: 12 / 13 / 14 (UI) / **16** (body) / 20.4 / 25.9 /
  32.9 / 41.9 / 67.8. Page titles 25.9, the empty Ask title 32.9.
- **Line height (φ):** reading text (answers, landing copy, steps) 1.618; UI 1.5; headings 1.236 (2/φ).
- **Space (φ):** Fibonacci steps `--s-1…--s-8` = 3, 5, 8, 13, 21, 34, 55, 89px; each ≈ the previous × φ.
- The overview puts sources and recent work in a wider column beside activity and setup. Below 991px these sections stack.
- Use 8px corners for controls and 14–16px for panels and dialogs.
- Controls: 28 / 34 / 42px heights (small, default, large). The public homepage and guide use the same heights.

## Type

- Self-host Newsreader for display titles and sage italics. Use Inter for the interface and IBM Plex Mono for code.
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

The shared layout and chart styles live in `web/refine.css`. The dashboard, navigation and responsive adjustments
live in `web/workspace.css`. `web/workspace.js` shares the homepage's sample rows, line plot, motion and theme settings.
The activity view displays daily counts from the same source and scope as Analytics. Hover, focus or tap a day to inspect it.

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
  Label each series. Motion and colour are supplementary. Keep the underlying data available without animation.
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
- **Source**: a database, dataset or system. The top bar shows the page, workspace and selected source; the picker is `#ws`,
  grouped by kind. Every database, dataset and system lives in one **Sources** tab: a list beside the selected
  source's tables or tools (a horizontal strip below 1020px). Datasets has its own page only for building them.
- **Page**: navigation groups are Overview / Ask / Conversations; Sources, Search, Analytics, Quality; Build (Tools,
  Datasets, Knowledge base); Team (Members, Activity, Organization); Platform (Models, Claude & Cursor, Results,
  Guide). Counts in the nav are real (sources in the workspace).

Conversations: the sidebar shows pinned and recent conversations for the current source with relative times and a link
to all; the Conversations page lists the workspace's conversations grouped Pinned / Today / Yesterday / Previous 7 days /
Previous 30 days / Older, with a title filter, a source filter, paging, and pin, rename and delete on every row.

Tools: one page, four tabs. **Saved** tools can be run, edited (name, question, system-tool inputs or the plan, with
`PATCH /api/workspaces/{ws}/tools/{slug}` re-checking the plan exactly as on save; the slug, its MCP name, stays) and
removed. **Suggested** lists plans people got answers from at least three times, saved in one click. **For Claude &
Cursor** lists the tools generated for MCP from tables, saved tools and read-only system tools. **Watches** (F34) lists
your watches on the source (status pill, rule, last value, last run, pause reason, last alert) with pause, resume and
delete; **Watch this** on a saved tool opens the setup dialog.

## Navigation and dialogs

- The page is in the URL (`#/data`): Back and Forward move between pages, and reloads and links open the same page.
  The tab title names the page and workspace. Focus moves to the page heading on navigation; a skip link leads past
  the rail.
- Dialogs trap Tab, close on Esc or the backdrop, are named by their heading, and return focus to what opened them.
- App actions use in-app dialogs (`confirmDialog`, `promptDialog`): rename, delete a conversation, remove a source,
  tool or person, revoke a token. Destructive actions name the thing and use a red button. Running or enabling a
  system tool that may change data still uses the browser's own `confirm()`, which the browser checks accept.
- At 820px and below, Menu opens a full-height drawer. Keep the view mounted so a draft survives closing it. Escape returns focus to Menu.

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

The homepage and workspace share the saved pause setting and respect reduced motion. Contours in the dashboard
respond to pointer movement; on the homepage they stay still. Motion explains a result (a calculation drawing, a
chart filling, a column being redacted); it never decorates (no scroll-linked bars, heading reveals, staggered rows or
icons that wiggle on hover). Navigation, dialogs and progress feedback use brief transitions. Draw plots from their
actual values and keep earlier answers still when a new turn appears. See the [interactive walkthrough](docs/product-page.md#interactive-walkthrough).

## Bans (from Impeccable's craft floor and Anthropic's frontend-design skill)

Gradient text, glow or blob backgrounds, scroll-jacking or scroll-linked effects, pill badges as decoration, glass as decoration, side-stripe borders, emoji as icons, eyebrow labels above headings, all-caps
labels, hero-metric templates, identical icon-heading-text card grids, modals for tasks that don't need protected
focus, raw colours in components, a dark theme that is the light palette inverted.
