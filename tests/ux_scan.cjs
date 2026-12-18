// Layout scan on the demo account: every page at desktop, laptop and phone widths, in light and dark. Reports anything
// wider than the window (horizontal overflow), text cut off inside its box, tables wider than their wrapper without a
// scroll container, and pagers that wrap badly; saves one screenshot per page and width.
// Usage: PLAYWRIGHT=/path/to/playwright node tests/ux_scan.cjs http://127.0.0.1:8300 out-dir
const fs = require("fs");
const { chromium } = require(process.env.PLAYWRIGHT || "playwright");
const base = (process.argv[2] || "http://127.0.0.1:8300").replace(/\/$/, ""), out = process.argv[3] || "ux-scan";
const WIDTHS = process.env.UX_WIDTHS ? JSON.parse(process.env.UX_WIDTHS) : [[1440, 900], [1024, 768], [390, 844]];
const PAGES = ["home", "ask", "convs", "search", "data", "analytics", "quality", "tools", "datasets", "team", "activity", "org", "knowledge", "results",
               "approvals", "models", "ai", "guide"];
const THEMES = (process.env.UX_THEMES || "light,dark").split(",");
fs.mkdirSync(out, { recursive: true });
(async () => {
  const b = await chromium.launch({ channel: "chrome" });
  const report = {};
  for (const theme of THEMES) for (const [w, h] of WIDTHS) {
    const ctx = await b.newContext({ viewport: { width: w, height: h } });
    await ctx.addInitScript(t => localStorage.setItem("linkiq:theme", t), theme);
    const p = await ctx.newPage();
    p.on("dialog", d => d.dismiss());
    await p.goto(base + "/#login"); await p.waitForSelector("#auth");
    await p.fill("#e", process.env.DEMO_EMAIL || "demo@linkiq.local"); await p.fill("#p", process.env.DEMO_PASSWORD || "linkiq-demo");
    await p.click("#auth button[type=submit]"); await p.waitForTimeout(2500);
    for (const v of PAGES) {
      await p.goto(`${base}/#/${v}`); await p.waitForTimeout(1800);
      if (v === "ask") {
        if (await p.$("#qi")) { for (const text of ["average price by city", "how many airports per country"]) {
            await p.fill("#qi", text); await p.press("#qi", "Enter");
            await p.waitForTimeout(500);
            await p.waitForFunction(() => !document.querySelector(".thread .a:last-child .spin"), null, { timeout: 120000 }).catch(() => {}); }
          await p.waitForTimeout(600); }
      }
      const found = await p.evaluate(() => {
        const W = document.documentElement.clientWidth, issues = [];
        const name = el => (el.id ? "#" + el.id : "") + (el.className && typeof el.className === "string" ? "." + el.className.trim().split(/\s+/).slice(0, 2).join(".") : "") || el.tagName.toLowerCase();
        const path = el => { const bits = []; for (let e = el; e && e !== document.body && bits.length < 4; e = e.parentElement) bits.unshift(e.tagName.toLowerCase() + (name(e).startsWith(e.tagName.toLowerCase()) ? "" : name(e))); return bits.join(" > "); };
        if (document.documentElement.scrollWidth > W + 1) issues.push({ kind: "page scrolls sideways", by: document.documentElement.scrollWidth - W });
        const scrollable = el => { for (let e = el.parentElement; e; e = e.parentElement) { const s = getComputedStyle(e); if (/(auto|scroll)/.test(s.overflowX)) return true; } return false; };
        for (const el of document.querySelectorAll("body *")) {
          const r = el.getBoundingClientRect(); if (!r.width || !r.height) continue;
          const s = getComputedStyle(el); if (s.position === "fixed" && el.closest(".toast")) continue;
          if (r.right > W + 1 && !scrollable(el) && !el.closest(".sr-only")) issues.push({ kind: "outside the window", el: path(el), right: Math.round(r.right), w: W });
          if (el.closest(".sr-only")) continue;
          if (el.matches("td, th") && el.textContent.trim().length > 4 && r.width < 48 && r.height > 70)
            issues.push({ kind: "column squeezed to a few letters", el: path(el), text: el.textContent.trim().slice(0, 30), w: Math.round(r.width) });
          if (/(auto|scroll)/.test(s.overflowX) && el.scrollWidth > el.clientWidth + 1 && !el.matches(".tablewrap, pre, .codeblock, .codeblock *, .cols, .chips, .seg, .chart-scroll, .srcgroups, .tabs") && !(el.matches(".card.flush") && el.querySelector("table")))
            issues.push({ kind: "scrolls sideways inside", el: path(el), by: el.scrollWidth - el.clientWidth });
          if (el.children.length === 0 && el.scrollWidth > el.clientWidth + 2 && s.overflow !== "visible" && s.textOverflow !== "ellipsis" && !/(auto|scroll)/.test(s.overflowX)
              && el.textContent.trim() && !el.closest(".sr-only")) issues.push({ kind: "text cut off", el: path(el), text: el.textContent.trim().slice(0, 40) });
        }
        // One page-level scroll: anything else that scrolls vertically must be one of the deliberate regions.
        for (const el of document.querySelectorAll("body *")) {
          const s = getComputedStyle(el); if (!/(auto|scroll)/.test(s.overflowY) || el.scrollHeight <= el.clientHeight + 2 || !el.clientHeight) continue;
          if (el.matches("select, .thread, pre, .codeblock, .codeblock *, dialog, dialog *, .side, .side *, .palette, .palette *") ) continue;
          issues.push({ kind: "nested vertical scroll", el: path(el), by: el.scrollHeight - el.clientHeight });
        }
        for (const pg of document.querySelectorAll(".pager")) { const r = pg.getBoundingClientRect(); if (r.height > 90) issues.push({ kind: "pager wraps into many lines", h: Math.round(r.height) }); }
        const seen = new Set();
        return issues.filter(i => { const k = i.kind + (i.el || ""); if (seen.has(k)) return false; seen.add(k); return true; }).slice(0, 25);
      });
      report[`${v}@${w}@${theme}`] = found;
      await p.screenshot({ path: `${out}/${v}-${w}-${theme}.png`, fullPage: w < 500 });
    }
    await ctx.close();
  }
  await b.close();
  fs.writeFileSync(`${out}/report.json`, JSON.stringify(report, null, 1));
  const bad = Object.entries(report).filter(([, v]) => v.length);
  console.log(`${Object.keys(report).length} page views, ${bad.length} with layout issues`);
  for (const [k, v] of bad) console.log(k, JSON.stringify(v).slice(0, 600));
})();
