# DESIGN.md

LinkIQ's visual system. Tokens live in `web/style.css` (`:root`). Read PRODUCT.md first.

## World

**The evidence ledger.** LinkIQ's promise is that every answer can be checked, so the interface is built like a well-kept
ledger: a calm paper canvas, an ink-dark navigation rail, figures set in tabular numerals, and a provenance line under
every answer. Personal data is the one thing it never shows, and that absence is drawn on purpose.

**Signature move: redaction.** Wherever LinkIQ withholds or masks personal data, it is shown as a redaction mark, a
solid opaque bar with a small label (as on a redacted document), never as a grey chip or a strikethrough. Withheld
columns on the Data page, masked spans inside answers (`[email]`, `[phone number]`) and the landing page all use the same
mark. It is the only decorative element in the app. The bar always contrasts with the page: ink on paper in the light
theme, paper on ink in the dark theme.

## Modes

- Landing: Persuade. Display type, one committed composition, real evidence.
- App: Operate. One family, fixed rem scale, standard controls, density where data lives.

## Themes

Light and dark come from one set of semantic tokens. Every colour token is `light-dark(<light>, <dark>)`, so components
never name a theme and never hold a raw colour.

- **System** (default): follows `prefers-color-scheme`.
- **Light / Dark**: pinned with `<html data-theme="light|dark">`, stored in `localStorage["linkiq:theme"]`.
- `web/theme-init.js` is a blocking script in `<head>` that applies the stored choice before first paint (no flash).
  `web/theme.js` owns the System / Light / Dark switch (in the rail footer and the landing header) and the
  `theme-color` meta. The command palette (⌘K) has "Theme: …" commands.
- Dark is designed, not inverted: surfaces get lighter as they rise (paper 16.5% → surface 20.5% → dialog 24% L),
  the rail sits darker than the page, shadows are deeper but borders carry the edges, state colours are lighter and
  less saturated, and screenshots are dimmed slightly.

## Colour (OKLCH, light / dark)

| Role | Token | Light | Dark |
|---|---|---|---|
| Canvas | `--paper` | `98.6% 0.004 95` | `16.5% 0.012 262` |
| Raised surface | `--surface` | `100% 0 0` | `20.5% 0.014 262` |
| Dialogs, palette | `--raised` | `100% 0 0` | `24% 0.016 262` |
| Sunk / table head | `--sunk` | `96.4% 0.006 95` | `18% 0.013 262` |
| Rail (shell) | `--rail` | `23% 0.028 262` | `13.5% 0.012 262` |
| Headings, figures | `--ink` | `23% 0.028 262` | `97% 0.005 262` |
| Text | `--text` | `24% 0.02 262` | `92% 0.008 262` |
| Secondary text | `--muted` | `47% 0.018 262` | `72% 0.015 262` |
| Lines | `--line` / `--line-2` | `90%` / `84%` | `29%` / `40%` |
| Action | `--accent` (white label) | `50% 0.17 258` | `55% 0.17 258` |
| Accent as text | `--accent-text` | `42% 0.15 258` | `79% 0.1 258` |
| Focus ring | `--focus` | `50% 0.17 258` | `72% 0.13 258` |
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
  32.9 / 41.9 / 67.8. Page titles 25.9, the empty Ask title 32.9, the landing display clamps 41.9 to 67.8.
- **Line height (φ):** reading text (answers, landing copy, steps) 1.618; UI 1.5; headings 1.236 (2/φ).
- **Space (φ):** Fibonacci steps `--s-1…--s-8` = 3, 5, 8, 13, 21, 34, 55, 89px; each ≈ the previous × φ.
- **Layout (φ):** Overview's sources : checklist and the landing hero's copy : sign-up are 1.618 : 1 (`.grid2.golden`,
  `.hero`).
- **Layout (silver):** the landing evidence section's argument : specimen is 1 : √2 (`.two.silver`); ledger rows'
  heading : text is 1 : 2.414 (δs = 1 + √2).
- **Shape (√2):** radii 4 / 6 / 8 / 11 / 16px, each about ×√2 (controls 6, surfaces 11, dialogs and the sign-up card 16).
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
table, status pill, redaction mark, toast, dialog, skeleton, empty state. Every interactive component has hover, focus
(2px ring, offset 2px), active, disabled and loading states, in both themes.

## Motion

150–200ms ease-out on state changes only. Answer arrival fades and lifts 4px once. `prefers-reduced-motion` turns it
all off. Switching theme is instant.

## Bans (from Impeccable's craft floor and Anthropic's frontend-design skill)

Gradient text, glass as decoration, side-stripe borders, emoji as icons, eyebrow labels above headings, all-caps
labels, hero-metric templates, identical icon-heading-text card grids, modals for tasks that don't need protected
focus, raw colours in components, a dark theme that is the light palette inverted.
