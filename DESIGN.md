# DESIGN.md

LinkIQ's visual system. Tokens live in `web/style.css` (`:root`). Read PRODUCT.md first.

## World

**The evidence ledger.** LinkIQ's promise is that every answer can be checked, so the interface is built like a well-kept
ledger: a calm paper canvas, an ink-dark navigation rail, figures set in tabular numerals, and a provenance line under
every answer. Personal data is the one thing it never shows, and that absence is drawn on purpose.

**Signature move: redaction.** Wherever LinkIQ withholds or masks personal data, it is shown as a redaction mark, a
solid ink bar with a small light label (as on a redacted document), never as a grey chip or a strikethrough. Withheld columns on the Data page, masked spans inside answers
(`[email]`, `[phone number]`) and the landing page all use the same mark. It is the only decorative element in the app.

## Modes

- Landing: Persuade. Display type, one committed composition, real evidence.
- App: Operate. One family, fixed rem scale, standard controls, density where data lives.

## Colour (OKLCH)

| Role | Token | Value |
|---|---|---|
| Canvas | `--paper` | `oklch(98.6% 0.004 95)` |
| Raised surface | `--surface` | `oklch(100% 0 0)` |
| Sunken / table head | `--sunk` | `oklch(96.4% 0.006 95)` |
| Rail (shell) | `--ink` | `oklch(23% 0.028 262)` |
| Text | `--text` | `oklch(24% 0.02 262)` |
| Secondary text | `--muted` | `oklch(47% 0.018 262)` (≥4.5:1 on paper) |
| Lines | `--line` | `oklch(90% 0.008 262)` |
| Action / focus / selection | `--accent` | `oklch(50% 0.17 258)` |
| Success | `--ok` | `oklch(52% 0.13 152)` |
| Warning | `--warn` | `oklch(58% 0.14 68)` |
| Error | `--bad` | `oklch(53% 0.19 27)` |
| Redaction mark | `--redact-bg` | `--ink`, label in `--ink-text` |
| Placeholder | `--placeholder` | `oklch(52% 0.016 262)` (≥4.5:1 on white) |

Accent is for primary actions, current selection, focus and links only. State colours appear only where they carry
meaning, always with a word or icon beside them.

## Type

- Family: **IBM Plex Sans** (400, 500, 600, 700), self-hosted; **IBM Plex Mono** (400, 500) for SQL, tool calls, ids
  and numbers in evidence lines only.
- App scale (fixed rem, ratio about 1.2): 12 / 13 / 14 (UI base) / 16 (body, answers) / 19 / 23 / 28.
- Landing display: 44–64px, weight 600, tracking −0.025em, `text-wrap: balance`.
- Numerals: `font-variant-numeric: tabular-nums` in tables, stats and evidence lines.

## Space and shape

- 4px base: 4, 8, 12, 16, 20, 24, 32, 48, 64.
- Radii: 6px controls, 10px surfaces, 999px only for status dots.
- Depth: one soft shadow for raised surfaces (`0 1px 2px` + `0 8px 24px` at low alpha); dialogs one step higher.
- No cards inside cards. Sections inside a page are separated by space and a hairline, not by more boxes.

## Components

Buttons (primary, secondary, ghost, danger; sizes md/sm), inputs, selects, segmented control, tabs, table, status
pill, redaction mark, toast, dialog (`<dialog>`), skeleton, empty state. Every interactive component has hover, focus
(2px accent ring, offset 2px), active, disabled and loading states.

## Motion

150–200ms ease-out on state changes only. Answer arrival fades and lifts 4px once. `prefers-reduced-motion` turns it
all off.

## Bans (from Impeccable's craft floor)

Gradient text, glass as decoration, side-stripe borders, emoji as icons, eyebrow labels above headings, hero-metric
templates, identical icon-heading-text card grids, modals for tasks that don't need protected focus.
