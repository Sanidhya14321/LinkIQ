# LinkIQ signed-out page

## Direction contract

The visitor should be able to start with a sales question, check the number and open a workspace with the same example rows. Keep the neutral palette, the chart and the controls visually connected.

Use Newsreader for the central promise, with the last phrase in muted green italics. Only the opening heading carries the italic accent; section headings are plain sentences. Inter carries interface copy and Plex Mono carries SQL. The opening is left-aligned on the page grid, and the sample workspace below it shares the same edges. One set of fine contour lines sits at the right edge of the opening and stays still (the workspace dashboard is where contours follow the pointer). The dark theme uses charcoal paper, warm text and a lighter green plot.

Copy makes claims LinkIQ can show: read-only SQL or API calls behind every answer, withheld personal columns, the sample rows. No badges, emoji or vague superlatives.

Place signup and GitHub under the heading. The first screen leads directly into a working example with four questions. Put the question list beside the answer on desktop and above it on phones. Keep the integration selector, guide and theme control accessible farther down the page.

## Interactive walkthrough

- `/#how` follows the West calculation from a question to the matching keyboard and headphones orders. Select a step, replay the paths, or inspect the SQL.
- `/#followups` groups the same rows by product. All orders total $35,640. Online accounts for $22,600 and retail for $13,040.
- `/#privacy` uses invented names and example.com addresses to illustrate withholding two columns. This visual example runs entirely in the browser. Actual access rules apply inside the workspace.
- `/#faq` covers setup, queries, team access and hosting. The closing signup action uses the same dialog as the header.

Controls use the app's heights: 34px in the header and inside examples (Sign up, pause, menu, filters), 42px for page actions and the dialog's submit. Sections are spaced on the φ scale (89px between sections, 55px on phones); copy runs at 52–62ch. The page scrolls natively: no scroll-linked effects, no inner scroll areas (the eight sample rows fit without one), and anchored sections clear the sticky header with `scroll-margin-top`.

The account dialogs are native modal dialogs: the page behind cannot scroll (`html` is the scroller, so the lock sits on `html`), Tab stays inside, Escape or the backdrop closes, and focus returns to the link that opened it. They fit a 390×640 phone without an inner scroll.

The header pause button saves the setting for this browser. The operating system's reduced motion preference takes priority. `web/story.js` reads `matchMedia(...).matches` only at mount and in its change event: Chrome evaluates the query lazily, so a read in the animation loop between an OS change and the next style recalc takes the new value and the change event never fires. Both modes leave the sample questions, manual calculation steps and example controls available.

## Verification

Browser checks cover widths from 320 to 1920 pixels, the account dialogs, mobile navigation, question changes and the Chart, SQL and Data controls. The source rows generate both the homepage data and the optional SQLite sample. The first and last weeks yield $2,340 and $8,500. The West region returns $13,620 in both views. Existing workspaces keep their original files.

The link mark and chart geometry are original vectors. The README lists the integration icon and typeface sources.
