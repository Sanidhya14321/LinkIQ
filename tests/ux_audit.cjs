// UX floor audit (DESIGN.md, "UX floor"): objective checks that must all pass. Signs up a throwaway user and connects a database (AUDIT_DB_URL, default the Flights reader).
// Usage: AXE_CORE=/path/to/axe-core/axe.min.js PLAYWRIGHT=/path/to/playwright node tests/ux_audit.cjs http://127.0.0.1:8300 [label]
// Run it against an app with a throwaway LINKIQ_STATE; it writes ux-audit-<label>.json in the current folder.
const fs = require("fs");
const { chromium } = require(process.env.PLAYWRIGHT || "playwright");
const AXE = fs.readFileSync(process.env.AXE_CORE || require.resolve("axe-core/axe.min.js"), "utf8");
const base = (process.argv[2] || "http://127.0.0.1:8300").replace(/\/$/, ""), label = process.argv[3] || "run";
const M = {};
const safe = async (k, fn) => { try { M[k] = await fn(); } catch (e) { M[k] = "error: " + e.message.split("\n")[0]; } };
(async () => {
  const b = await chromium.launch({ channel: "chrome" });
  const ctx = await b.newContext({ viewport: { width: 1360, height: 900 } });
  const p = await ctx.newPage();
  // The audit jumps directly between pages in every group.
  await p.addInitScript(() => localStorage.setItem("linkiq:nav:closed","[]"));
  let dialogs = 0; p.on("dialog", d => { dialogs++; d.dismiss(); });
  const axe = async () => { await p.addScriptTag({ content: AXE });
    return p.evaluate(async () => { const r = await axe.run(document, { runOnly: ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "best-practice"] });
      return r.violations.map(v => ({ id: v.id, impact: v.impact, n: v.nodes.length })); }); };
  const axeAll = {};
  const scan = async name => { for (const t of ["light", "dark"]) { await p.emulateMedia({ colorScheme: t }); await p.waitForTimeout(150); axeAll[`${name}/${t}`] = await axe(); } };
  await p.goto(base + "/#signup"); await p.waitForSelector("#auth"); await scan("landing");
  await p.fill("#n", "Audit"); await p.fill("#e", `audit${Date.now()}@example.com`); await p.fill("#p", "local-demo-pass");
  await p.click("#auth button"); await p.waitForSelector("#newconn");
  await p.click("#newconn"); await p.fill("#cl", "Audit DB"); await p.fill("#cu", process.env.AUDIT_DB_URL || "postgresql://flights_reader@127.0.0.1:55432/flights");
  await p.click("#cf button[type=submit]"); await p.waitForSelector("#qi", { timeout: 120000 }); await p.waitForTimeout(500);
  await p.fill("#qi", process.env.AUDIT_Q1 || "top 5 countries by number of airports"); await p.click("#askf button[type=submit]");
  await p.waitForFunction(() => !document.querySelector(".thread .a:last-child .spin"), null, { timeout: 120000 });
  await p.fill("#qi", process.env.AUDIT_Q2 || "how many routes per airline"); await p.click("#askf button[type=submit]");
  await p.waitForFunction(() => !document.querySelector(".thread .a:last-child .spin"), null, { timeout: 120000 });
  await p.waitForTimeout(400); await scan("ask");
  for (const v of ["home", "convs", "data", "analytics", "search", "datasets", "tools", "team", "activity", "quality", "org", "models", "ai", "guide"]) {
    await p.click(`[data-view="${v}"]`); await p.waitForTimeout(900); await scan(v); }
  await p.click("#newconn"); await p.waitForSelector(".modal"); await scan("connect-dialog"); await p.keyboard.press("Escape");

  // navigation conventions
  await safe("back_button_returns_to_previous_page", async () => {
    await p.click('[data-view="data"]'); await p.waitForTimeout(400); await p.click('[data-view="activity"]'); await p.waitForTimeout(400);
    await p.goBack(); await p.waitForTimeout(700);
    return p.evaluate(() => !!document.querySelector('[data-view="data"].on'));
  });
  await safe("deep_link_opens_page", async () => {
    await p.goto(base + "/#/models"); await p.waitForSelector("#newconn"); await p.waitForTimeout(800);
    const a = await p.evaluate(() => !!document.querySelector('[data-view="models"].on'));
    await p.goto(base + "/#/activity"); await p.waitForSelector("#newconn"); await p.waitForTimeout(800);
    return a && await p.evaluate(() => !!document.querySelector('[data-view="activity"].on'));
  });
  await safe("page_title_names_the_page", async () => { await p.click('[data-view="datasets"]'); await p.waitForTimeout(500); return /Datasets/.test(await p.title()); });
  await safe("skip_link", () => p.evaluate(() => !!document.querySelector('a[href="#view"], a.skip')));

  // data handling: a 1,000-row result through the same table helper the answers use
  await safe("table_1000_rows", () => p.evaluate(async () => {
    const ui = await import("/static/ui.js");
    const rows = Array.from({ length: 1000 }, (_, i) => ({ name: "row " + i, total: (i * 37) % 1000, city: i % 7 ? "Paris" : null }));
    const t0 = performance.now(); const host = document.createElement("div"); host.innerHTML = ui.tableHtml(["name", "total", "city"], rows);
    document.body.append(host); const ms = performance.now() - t0;
    const out = { dom_rows: host.querySelectorAll("tbody tr").length, render_ms: Math.round(ms), dom_nodes: host.querySelectorAll("*").length,
      sortable: !!host.querySelector("th [data-sort], th[aria-sort]"), paginated: !!host.querySelector("[data-page]"),
      says_range: /1[–-]\d+ of 1,?000/.test(host.innerText) };
    host.remove(); return out; }));

  // dialogs
  await safe("dialog_focus_trapped", async () => {
    await p.click("#newconn"); await p.waitForSelector(".modal");
    for (let i = 0; i < 30; i++) { await p.keyboard.press("Tab"); if (!(await p.evaluate(() => !!document.activeElement.closest(".modal")))) return false; }
    return true; });
  await safe("dialog_returns_focus", async () => { await p.keyboard.press("Escape"); await p.waitForTimeout(200); return p.evaluate(() => document.activeElement?.id === "newconn"); });
  await safe("dialog_labelled", async () => { await p.click("#newconn"); await p.waitForSelector(".modal");
    const r = await p.evaluate(() => { const d = document.querySelector('[role="dialog"]'); return !!(d && (d.getAttribute("aria-labelledby") || d.getAttribute("aria-label"))); });
    await p.keyboard.press("Escape"); return r; });
  await safe("tabs_aria_selected", async () => { await p.click("#newconn"); await p.waitForSelector(".modal");
    const r = await p.evaluate(() => [...document.querySelectorAll('[role="tab"]')].every(t => t.hasAttribute("aria-selected"))); await p.keyboard.press("Escape"); return r; });
  await safe("native_browser_dialogs_for_rename_and_delete", async () => {
    dialogs = 0; await p.click('[data-view="ask"]'); await p.waitForTimeout(300);
    const conv = p.locator("[data-conv]").first(); if (await conv.count()) { await conv.click(); await p.waitForTimeout(600); }
    await p.click("#ren"); await p.waitForTimeout(300); await p.keyboard.press("Escape");
    await p.click("#del"); await p.waitForTimeout(300); await p.keyboard.press("Escape"); return dialogs; });

  // finding things in the data
  await safe("data_filter", async () => {
    await p.click('[data-view="data"]'); await p.waitForTimeout(600);
    const all = await p.locator(".tablecard").count();
    const f = p.locator('#view input[type="search"]');
    if (!(await f.count())) return { tables: all, filter: false };
    await f.fill("invoice"); await p.waitForTimeout(300);
    return { tables: all, filter: true, shown_for_invoice: await p.locator(".tablecard:visible").count() }; });
  await safe("evidence_copy_sql", async () => { await p.click('[data-view="ask"]'); await p.waitForTimeout(500);
    return p.evaluate(() => !!document.querySelector(".thread [data-copy], .thread .copybtn")); });

  // small screens
  await safe("mobile_390_px_above_content", async () => {
    await p.setViewportSize({ width: 390, height: 844 }); await p.click('[data-view="home"]').catch(() => {}); await p.goto(base + "/#/home"); await p.waitForTimeout(900);
    return p.evaluate(() => ({ px_before_view: Math.round(document.querySelector("#view").getBoundingClientRect().top + scrollY),
      horizontal_overflow: document.documentElement.scrollWidth > innerWidth })); });

  const v = Object.values(axeAll).flat();
  M.axe_serious_critical_nodes = v.filter(x => x.impact === "serious" || x.impact === "critical").reduce((n, x) => n + x.n, 0);
  M.axe_all_nodes = v.reduce((n, x) => n + x.n, 0);
  const byRule = {}; for (const x of v) byRule[`${x.id} (${x.impact})`] = (byRule[`${x.id} (${x.impact})`] || 0) + x.n;
  M.axe_by_rule = byRule; M.axe_pages_scanned = Object.keys(axeAll).length;
  fs.writeFileSync(`ux-audit-${label}.json`, JSON.stringify(M, null, 1)); console.log(JSON.stringify(M, null, 1));
  await b.close();
})().catch(e => { console.error(e); process.exit(1); });
