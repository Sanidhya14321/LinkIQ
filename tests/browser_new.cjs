// The screens added in F23-F28, driven in Chrome the way people click them, every answer checked against ground truth.
// Two people in two browser contexts (plus a colleague invited by link): organizations and alliances (F25), questions
// across sources (F26), the Quality page (F27), files, links, SQLite and GraphQL (F28), snapshots and exports (F23/F24).
// On every new page: no console errors, labelled forms you can use from the keyboard, light and dark themes (axe-core).
//
// Needs: the app (`make dev`, best with LINKIQ_SELFTEST_QUESTIONS=8), local Postgres with Northwind (northwind_reader) and
// World Bank (worldbank_reader), internet for countries.trevorblades.com and raw.githubusercontent.com.
// Usage: node tests/browser_new.cjs http://127.0.0.1:8300 [shots-dir]
//   PLAYWRIGHT=/path/to/node_modules/playwright   AXE_CORE=/path/to/axe-core/axe.min.js (optional: theme scans)
//   CHINOOK_SQLITE=/path/to/chinook.sqlite (default .data/chinook.sqlite, from `make real-data`)
//   ONLY=f28,f23,f26,f27,f25 runs some journeys only.
const fs = require("fs");
const path = require("path");
const { execFileSync } = require("child_process");
const { chromium } = require(process.env.PLAYWRIGHT || "playwright");

const base = (process.argv[2] || "http://127.0.0.1:8300").replace(/\/$/, "");
const shots = path.resolve(process.argv[3] || "docs/shots"); fs.mkdirSync(shots, { recursive: true });
const PG = process.env.LINKIQ_PG || "postgresql://linkiq@127.0.0.1:55432/";
const NW = "postgresql://northwind_reader@127.0.0.1:55432/northwind", WB = "postgresql://worldbank_reader@127.0.0.1:55432/worldbank";
const SQLITE = process.env.CHINOOK_SQLITE || path.resolve(".data/chinook.sqlite");
const FIX = path.join(__dirname, "fixtures");
const AXE = process.env.AXE_CORE && fs.existsSync(process.env.AXE_CORE) ? fs.readFileSync(process.env.AXE_CORE, "utf8") : null;
const ONLY = new Set((process.env.ONLY || "f28,f23,f26,f27,f25").split(","));
const run = Date.now().toString(36).slice(-5);
const sql = (db, q) => execFileSync("psql", [PG + db, "-Atc", q]).toString().trim();
const num = s => s.replace(/,/g, "");
let failures = 0, checks = 0; const summary = {};
let section = "";
const ok = (cond, what) => { checks++; summary[section] = summary[section] || [0, 0]; summary[section][1]++;
  if (cond) { summary[section][0]++; console.log("  ✓", what); } else { failures++; console.log("  ✗", what); } };

// ---------------------------------------------------------------- one person in one browser context
async function person(browser, name) {
  const ctx = await browser.newContext({ viewport: { width: 1360, height: 900 }, acceptDownloads: true });
  const page = await ctx.newPage();
  const p = { ctx, page, name, email: `${name.split(" ")[0].toLowerCase()}.${run}@example.com`, errors: [] };
  watch(p, page);
  return p;
}
function watch(p, page) {
  page.on("pageerror", e => p.errors.push(`${p.name}: ${e.message}`));
  page.on("console", m => m.type() === "error" && !/Failed to load resource/.test(m.text()) && p.errors.push(`${p.name}: ${m.text()}`));
  page.on("dialog", d => d.accept());  // native confirm() for tools that change data; none expected here
}
async function signup(p, page = p.page) {
  await page.goto(base + "/#signup");
  await page.fill("#n", p.name); await page.fill("#e", p.email); await page.fill("#p", "local-demo-pass");
  await page.click("#auth button"); await page.waitForSelector("#newconn");
}
const go = async (page, view) => { await page.click(`[data-view="${view}"]`); await page.waitForTimeout(700); };
const toastText = page => page.locator("#toast").innerText();
async function pickWs(page, re) {
  const v = await page.$$eval("#ws option", (os, src) => (os.find(o => new RegExp(src).test(o.textContent)) || {}).value, re.source || re);
  if (!v) throw new Error(`no workspace matches ${re}`);
  await page.selectOption("#ws", v); await page.waitForTimeout(900);
}
const lastAnswer = page => page.locator(".thread .a").last();
async function ask(page, q) {
  await page.fill("#qi", q); await page.click("#askf button[type=submit]");
  await page.waitForFunction(() => !document.querySelector(".thread .a:last-child .spin, .thread .a.pending, .thread .pending"), null, { timeout: 300000 });
  return lastAnswer(page).innerText();
}
async function answerRows(page) {  // the last answer's table, all pages, as [{col: text}]
  return lastAnswer(page).evaluate(a => {
    const t = a.querySelector("table"); if (!t) return [];
    const cols = [...t.querySelectorAll("thead th")].map(th => th.textContent.replace(/[↕↑↓]/g, "").trim().toLowerCase());
    return [...t.querySelectorAll("tbody tr")].map(tr => Object.fromEntries([...tr.children].map((td, i) => [cols[i], td.textContent.trim()])));
  });
}
async function newConversation(page) { await go(page, "ask"); await page.click("[data-newconv]"); await page.waitForSelector("#qi"); }
async function setEverywhere(page, on) {
  const box = page.locator("#every"); if (!(await box.count())) return false;
  if ((await box.isChecked()) !== on) { await box.click(); await page.waitForTimeout(300); }
  return true;
}
async function download(page, click) {
  const [d] = await Promise.all([page.waitForEvent("download", { timeout: 120000 }), click()]);
  return { name: d.suggestedFilename(), text: fs.readFileSync(await d.path(), "utf8") };
}

// Every field of a form has a name a screen reader reads; multi-field forms also show it on screen.
async function formLabels(page, sel, { visible = true } = {}) {
  return page.evaluate(([s, vis]) => {
    const root = document.querySelector(s); if (!root) return { missing: ["(form not found: " + s + ")"] };
    const shown = el => { const r = el.getBoundingClientRect(), cs = getComputedStyle(el);
      return r.width > 2 && r.height > 2 && cs.visibility !== "hidden" && !el.closest(".sr-only"); };
    const missing = [];
    for (const f of root.querySelectorAll("input:not([type=hidden]), select, textarea")) {
      if (!f.offsetParent && f.type !== "file") continue;  // a hidden pane
      const labels = [...(f.labels || [])], aria = f.getAttribute("aria-label") || f.getAttribute("aria-labelledby");
      if (!labels.length && !aria) missing.push(`${f.id || f.name || f.type}: no label`);
      else if (vis && !labels.some(shown) && f.type !== "checkbox") missing.push(`${f.id || f.name || f.type}: label not visible`);
    }
    return { missing };
  }, [sel, visible]);
}
// Tab through a form: every stop inside it shows a focus ring (outline or box-shadow).
async function keyboardWalk(page, sel, steps = 12) {
  const first = page.locator(`${sel} input:visible, ${sel} select:visible`).first(); await first.focus();
  const bad = [];
  for (let i = 0; i < steps; i++) {
    const r = await page.evaluate(s => { const a = document.activeElement, cs = getComputedStyle(a);
      return { inside: !!a.closest(s), tag: `${a.tagName.toLowerCase()}${a.id ? "#" + a.id : ""}`,
        ring: (cs.outlineStyle !== "none" && parseFloat(cs.outlineWidth) > 0) || (cs.boxShadow && cs.boxShadow !== "none") }; }, sel);
    if (!r.inside) break;
    if (!r.ring) bad.push(r.tag);
    await page.keyboard.press("Tab");
  }
  return bad;
}
// axe-core (WCAG 2.1 A/AA + best practice) in light and dark.
async function themes(page, name) {
  if (!AXE) return null;
  const out = {};
  for (const t of ["light", "dark"]) {
    await page.emulateMedia({ colorScheme: t }); await page.waitForTimeout(200);
    await page.addScriptTag({ content: AXE });
    out[t] = await page.evaluate(async () => (await axe.run(document, { runOnly: ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "best-practice"] }))
      .violations.map(v => `${v.id} (${v.impact}, ${v.nodes.length}): ${v.nodes.slice(0, 2).map(n => n.target.join(" ")).join(" | ")}`));
  }
  await page.emulateMedia({ colorScheme: "light" });
  const all = [...out.light.map(v => "light " + v), ...out.dark.map(v => "dark " + v)];
  ok(all.length === 0, `${name}: light and dark themes pass axe-core${all.length ? ": " + all.slice(0, 4).join(" ; ") : ""}`);
  return out;
}
async function noErrors(p, where) {
  ok(p.errors.length === 0, `${where}: no console errors${p.errors.length ? ": " + p.errors.slice(0, 3).join(" | ") : ""}`);
  p.errors.length = 0;
}
// Screenshots go in docs/: never with a live invite link or token in them.
async function shot(page, name) {
  await page.evaluate(() => document.querySelectorAll(".codeblock pre").forEach(pre => { if (/liq_(inv|org|ally|pat)_/.test(pre.textContent)) pre.textContent = "(link hidden in screenshots)"; }));
  const secret = await page.evaluate(() => /liq_(inv|org|ally|pat)_[\w-]{6,}/.test(document.body.innerText + [...document.querySelectorAll("input")].map(i => i.value).join(" ")));
  if (secret) { console.log(`   (skipped screenshot ${name}: it shows a link or token)`); return; }
  await page.screenshot({ path: path.join(shots, `${name}.png`) });
}
async function connectDb(page, label, url) {
  await page.click("#newconn"); await page.fill("#cl", label); await page.fill("#cu", url);
  await page.click("#cf button[type=submit]"); await page.waitForSelector(".modal", { state: "detached", timeout: 120000 });
  await page.waitForTimeout(600);
}

(async () => {
  const browser = await chromium.launch({ channel: process.env.BROWSER_CHANNEL || "chrome" });
  const ana = await person(browser, "Ana Ortiz");   // admin of Acme: owns Northwind and World Bank
  const page = ana.page;

  section = "setup";
  console.log("Setup: Ana signs up and connects Northwind and World Bank");
  await signup(ana);
  await connectDb(page, "Northwind", NW);
  await connectDb(page, "World Bank", WB);
  ok((await page.locator("#ws option").count()) === 2, "two databases connected");

  // ------------------------------------------------------------------ F28: files, links, SQLite, GraphQL
  if (ONLY.has("f28")) try {
    section = "F28 import";
    console.log("F28: files, links, SQLite, GraphQL");
    await page.click("#newconn"); await page.click('[data-tab="file"]');
    ok(await page.evaluate(() => document.activeElement?.id === "dfn"), "File tab: focus moves to its first field");
    const fl = await formLabels(page, "#dff");
    ok(fl.missing.length === 0, `file form: every field has a visible label${fl.missing.length ? " (" + fl.missing.join(", ") + ")" : ""}`);
    await themes(page, "connect dialog, File or link");
    await page.fill("#dfn", `Regional sales ${run}`); await page.setInputFiles("#dffile", path.join(FIX, "regional_sales.xlsx"));
    await page.click("#dff button[type=submit]"); await page.waitForSelector(".modal", { state: "detached", timeout: 120000 });
    ok(/Imported 10 rows/.test(await toastText(page)), "Excel file imported: 10 rows");
    ok(/Lineage:.*XLSX/i.test(await page.locator("#view").innerText()), "its Data page shows where it came from");
    await go(page, "ask"); await page.click("[data-newconv]");
    let t = await ask(page, "total revenue by region");
    ok(/North/.test(t) && num(t).includes("880") && num(t).includes("1030"), "Excel: total revenue by region (North 880, South 1,030)");
    section = "F24 export";
    const csv = await download(page, () => lastAnswer(page).locator('[data-exp$=":csv"]').click());
    ok(/region/.test(csv.text.split("\n")[0]) && /North,880/.test(csv.text.replace(/\.0\b/g, "")), `answer exported as CSV (${csv.name})`);
    const js = await download(page, () => lastAnswer(page).locator('[data-exp$=":json"]').click());
    let parsed = null; try { parsed = JSON.parse(js.text); } catch {}
    ok(parsed && Array.isArray(parsed.rows) && parsed.rows.length === 4 && /SELECT/i.test(parsed.sql || ""), "answer exported as JSON: 4 rows and the SQL");
    const md = await download(page, () => lastAnswer(page).locator('[data-exp$=":md"]').click());
    ok(/\|/.test(md.text) && /total revenue by region/i.test(md.text), `answer exported as a report (${md.name})`);
    await ask(page, "how many products per region");
    const conv = await download(page, () => page.click("#cexp"));
    ok(/total revenue by region/i.test(conv.text) && /products per region/i.test(conv.text), "the whole conversation exported as a report");
    section = "F28 import";

    await go(page, "datasets"); await page.waitForSelector("#pff");
    const pl = await formLabels(page, "#pff");
    ok(pl.missing.length === 0, `Datasets import form: every field has a visible label${pl.missing.length ? " (" + pl.missing.join(", ") + ")" : ""}`);
    await page.fill("#pfn", `Planets ${run}`); await page.setInputFiles("#pffile", path.join(FIX, "planets.json"));
    await page.click("#pff button[type=submit]"); await page.waitForSelector(`td:has-text("Planets ${run}")`, { timeout: 120000 });
    ok(/Imported 8 rows/.test(await toastText(page)), "JSON file imported: 8 rows");
    await page.fill("#pfn", `Penguins link ${run}`); await page.fill("#pfu", "https://raw.githubusercontent.com/mwaskom/seaborn-data/master/penguins.csv");
    await page.click("#pff button[type=submit]"); await page.waitForSelector(`td:has-text("Penguins link ${run}")`, { timeout: 180000 });
    ok(/Imported 344 rows/.test(await toastText(page)), "CSV imported from a URL: 344 rows");
    await themes(page, "Datasets page");
    await shot(page, "20-import");

    await pickWs(page, `Planets ${run}`); await newConversation(page);
    t = await ask(page, "total moons by kind");
    ok(/gas giant/.test(t) && num(t).includes("241"), "JSON: total moons by kind (gas giants 241)");
    await pickWs(page, `Penguins link ${run}`); await newConversation(page);
    t = await ask(page, "how many penguins per species");
    ok(/Adelie/.test(t) && t.includes("152"), "CSV link: penguins per species (Adelie 152)");
    await go(page, "data");
    ok(await page.locator("#rfs").count() === 1, "a link import can be refreshed from its Data page");

    if (fs.existsSync(SQLITE)) {
      await page.click("#newconn"); await page.click('[data-tab="lite"]');
      const ll = await formLabels(page, "#qf");
      ok(ll.missing.length === 0, `SQLite form: every field has a visible label${ll.missing.length ? " (" + ll.missing.join(", ") + ")" : ""}`);
      await themes(page, "connect dialog, SQLite file");
      await page.fill("#ql", `Chinook file ${run}`); await page.setInputFiles("#qfile", SQLITE);
      await page.click("#qf button[type=submit]"); await page.waitForSelector(".modal", { state: "detached", timeout: 180000 });
      ok(/Connected Chinook file/.test(await toastText(page)), "SQLite file connected");
      t = await ask(page, "how many tracks per genre");
      const rock = sql("chinook", "select count(*) from track where genre_id=1");
      ok(/Rock/.test(t) && num(t).includes(rock), `SQLite: tracks per genre (Rock ${rock}, as in Postgres Chinook)`);
    } else console.log(`   (no SQLite file at ${SQLITE}: run make real-data)`);

    await page.click("#newconn"); await page.click('[data-tab="sys"]');
    await page.fill("#sl", `Countries ${run}`); await page.selectOption("#sk", "graphql");
    ok((await page.locator("#sul").innerText()) === "GraphQL endpoint URL", "GraphQL type relabels the URL field");
    await page.fill("#su", "https://countries.trevorblades.com/"); await page.selectOption("#sa", "none");
    const sl = await formLabels(page, "#sysf");
    ok(sl.missing.length === 0, `system form: every field has a visible label${sl.missing.length ? " (" + sl.missing.join(", ") + ")" : ""}`);
    await page.click("#sysf button[type=submit]"); await page.waitForSelector(".modal", { state: "detached", timeout: 120000 });
    await page.waitForSelector(".toolcard", { timeout: 30000 });
    ok((await page.locator(".toolcard").count()) >= 3 && /GraphQL service/.test(await page.locator("#view .pagehead").innerText()), "GraphQL service: one tool per query field");
    await go(page, "ask");
    t = await ask(page, "list all continents");
    ok(/Antarctica/.test(t) && /Oceania/.test(t), "GraphQL: list all continents");

    // ---------------------------------------------------------------- F23: a service result saved as a dataset
    section = "F23 snapshot";
    console.log("F23: a service result becomes a dataset");
    await lastAnswer(page).locator("[data-snap]").click(); await page.waitForSelector("#snf");
    await page.fill("#snn", `Continents ${run}`); await page.click("#snf button[type=submit]");
    await page.waitForSelector(".modal", { state: "detached", timeout: 120000 });
    ok(/Saved 7 rows as/.test(await toastText(page)), "the 7 continents saved as a dataset table");
    await page.reload(); await page.waitForSelector("#ws");
    ok(await page.locator("#ws option", { hasText: `Continents ${run}` }).count() === 1, "the snapshot is a source of its own");
    await pickWs(page, `Continents ${run}`); await go(page, "data");
    ok(/snapshot of Countries/.test(await page.locator("#view").innerText()), "its lineage names the service call");
    await newConversation(page);
    t = await ask(page, "how many continents are there");
    ok(/\b7\b/.test(t), "the snapshot answers questions (7 continents)");
    await noErrors(ana, "F28 and F23 pages");
  } catch (e) { ok(false, `F28/F23 journey stopped: ${e.message.split("\n")[0]}`); await shot(page, "zz-f28-failure"); }

  // ------------------------------------------------------------------ F26: one answer from several sources
  if (ONLY.has("f26")) try {
    section = "F26 cross-source";
    console.log("F26: ask everything across sources");
    await pickWs(page, "^Northwind"); await newConversation(page);
    ok(await setEverywhere(page, true), "“Ask every source” is offered with more than one source");
    let t = await ask(page, "World Bank population in 2020 of the countries Northwind ships to");
    const steps = lastAnswer(page).locator("details", { hasText: "Steps (" });
    ok(await steps.count() === 1 && await steps.evaluate(d => d.open), "the answer shows its Steps panel, open");
    const stepText = await steps.innerText();
    ok(/World Bank/.test(stepText) && /Northwind/.test(stepText) && /combine/.test(stepText), "each source's step and the combine are listed");
    const germany = sql("worldbank", "select population from population where country_name='Germany' and year=2020");
    const rows = await answerRows(page);
    const de = rows.find(r => Object.values(r).includes("Germany"));
    ok(de && Object.values(de).some(v => num(v) === germany), `Germany's 2020 population equals SQL (${Number(germany).toLocaleString("en-US")})`);
    ok(/planned across sources/.test(t), "the evidence line says it was planned across sources");
    await shot(page, "21-cross-source");
    await themes(page, "Ask, cross-source answer");
    await page.click("[data-newconv]"); await page.waitForSelector("#qi");  // a fresh conversation: no year to carry over
    t = await ask(page, "World Bank population of the countries Northwind ships to");
    ok(await lastAnswer(page).evaluate(a => a.classList.contains("clarify") || a.classList.contains("refusal")) && !/Steps \(/.test(t),
       "without a year it asks back instead of answering");
    await setEverywhere(page, false);
    await noErrors(ana, "F26 Ask");
  } catch (e) { ok(false, `F26 journey stopped: ${e.message.split("\n")[0]}`); await shot(page, "zz-f26-failure"); }

  // ------------------------------------------------------------------ F27: Quality page
  if (ONLY.has("f27")) try {
    section = "F27 quality";
    console.log("F27: Quality: self-test, glossary, learned");
    await pickWs(page, "^Northwind"); await setEverywhere(page, false);
    await go(page, "quality");
    await page.waitForFunction(() => /answered right|stopped|Not tested/.test(document.querySelector("#qscore")?.innerText || ""), null, { timeout: 600000 });
    let q = await page.locator("#qscore").innerText();
    if (/Not tested/.test(q)) { await page.click("#rerun"); await page.waitForFunction(() => /answered right|stopped/.test(document.querySelector("#qscore")?.innerText || ""), null, { timeout: 600000 }); q = await page.locator("#qscore").innerText(); }
    ok(/\d+%\s*answered right/.test(q) && /wrong/.test(q), `self-test score shows (${q.split("\n").slice(1, 3).join(" ").replace(/\s+/g, " ")})`);
    const auto = await page.locator("tr", { hasText: "discontinued" }).first().innerText().catch(() => "");
    ok(/Found in your columns/.test(auto), "the yes/no column was seeded as a glossary term");
    const gl = await formLabels(page, "#gf");
    ok(gl.missing.length === 0, `glossary form: every field has a visible label${gl.missing.length ? " (" + gl.missing.join(", ") + ")" : ""}`);
    const ring = await keyboardWalk(page, "#gf", 8);
    ok(ring.length === 0, `glossary form: every Tab stop shows a focus ring${ring.length ? " (" + ring.join(", ") + ")" : ""}`);
    await themes(page, "Quality page");

    await newConversation(page);
    const question = "how many active products per category";
    const before = await ask(page, question);
    const truth = Object.fromEntries(sql("northwind", "select c.category_name, count(*) from products p join categories c using(category_id) where discontinued=0 group by 1").split("\n").map(l => l.split("|")));
    await go(page, "quality");
    await page.waitForSelector("#gf");
    await page.fill("#gt", "active"); await page.selectOption("#gk", "filter");
    const colIndex = await page.$$eval("#gc option", os => (os.find(o => o.textContent === "products.discontinued") || {}).value);
    await page.selectOption("#gc", colIndex); await page.selectOption("#go", "="); await page.fill("#gv", "0");
    await page.locator("#gv").press("Enter");  // submit from the keyboard
    await page.waitForSelector("tr:has-text('active') >> text=Owner", { timeout: 30000 });
    ok(true, "the term “active” is added by an owner");
    await shot(page, "22-quality");
    await newConversation(page);
    const after = await ask(page, question);
    const rows = await answerRows(page);
    const meat = rows.find(r => Object.values(r).includes("Meat/Poultry"));
    ok(after !== before && /planned with your glossary/.test(after), "the answer changes: planned with the glossary");
    ok(meat && Object.values(meat).includes(truth["Meat/Poultry"]) && rows.some(r => Object.values(r).includes("Beverages") && Object.values(r).includes(truth.Beverages)), `active products per category equal SQL (Meat/Poultry ${truth["Meat/Poultry"]} of 6, Beverages ${truth.Beverages} of 12)${meat && Object.values(meat).includes(truth["Meat/Poultry"]) ? "" : ": " + JSON.stringify(rows).slice(0, 300) + " " + after.slice(0, 300)}`);
    await lastAnswer(page).locator("[data-good]").click(); await page.waitForSelector("text=Marked helpful");

    await go(page, "quality");
    await page.waitForSelector("[data-lrm]", { timeout: 30000 });
    const n = await page.locator("[data-lrm]").count();
    const target = page.locator("tr", { has: page.locator("[data-lrm]") }).filter({ hasText: question }).first();
    ok(await target.count() === 1, "the helpful answer is listed under Learned here");
    await target.locator("[data-lrm]").click();
    await page.waitForFunction(k => document.querySelectorAll("[data-lrm]").length === k - 1, n, { timeout: 30000 });
    ok(/Forgotten/.test(await toastText(page)), "a learned item is removed");
    await noErrors(ana, "F27 Quality");
  } catch (e) { ok(false, `F27 journey stopped: ${e.message.split("\n")[0]}`); await shot(page, "zz-f27-failure"); }

  // ------------------------------------------------------------------ F25: organizations and alliances
  if (ONLY.has("f25")) try {
    section = "F25 alliance";
    console.log("F25: organization, alliance, sharing agreement, audit, revoke");
    await go(page, "org");
    await page.waitForSelector("#mko");
    const ol = await formLabels(page, "#mko", { visible: false });
    ok(ol.missing.length === 0, "create-organization field is labelled");
    await page.focus("#on"); await page.keyboard.type(`Acme ${run}`); await page.keyboard.press("Enter");  // keyboard only
    await page.waitForSelector("#mka", { timeout: 20000 });
    ok((await page.locator("#view h1").innerText()) === `Acme ${run}`, "organization created from the keyboard; Ana is its admin");

    const carol = { name: "Carol Diaz", email: `carol.${run}@example.com` };
    await page.fill("#oie", carol.email); await page.click("#oinv button[type=submit]");
    await page.waitForSelector("#oilink pre");
    const memberLink = await page.locator("#oilink pre").innerText();
    ok(/#invite=liq_org_/.test(memberLink), "inviting a member shows a one-time link");
    const carolP = await person(browser, carol.name); carolP.email = carol.email;
    await carolP.page.goto(memberLink);            // Carol opens the link, then signs up with that email
    await carolP.page.waitForSelector("#n");
    await carolP.page.fill("#n", carol.name); await carolP.page.fill("#e", carol.email); await carolP.page.fill("#p", "local-demo-pass");
    await carolP.page.click("#auth button"); await carolP.page.waitForSelector("#newconn");
    await carolP.page.waitForTimeout(1200);
    ok(/You joined Acme/.test(await toastText(carolP.page)) && await carolP.page.locator('[data-view="org"].on').count() === 1, "the colleague joins the organization through the link");
    await noErrors(carolP, "Carol");
    await carolP.ctx.close();
    await go(page, "home"); await go(page, "org");
    ok(/Active/.test(await page.locator("tr", { hasText: carol.email }).innerText()), "Carol is an active member");

    await page.fill("#an", `Retail ${run}`); await page.click("#mka button[type=submit]");
    await page.waitForSelector(`h3:has-text("Retail ${run}")`);
    ok(true, "alliance created");
    const ben = await person(browser, "Ben Okafor");
    await signup(ben); await go(ben.page, "org"); await ben.page.waitForSelector("#mko");
    await ben.page.fill("#on", `Beta ${run}`); await ben.page.click("#mko button[type=submit]"); await ben.page.waitForSelector("#mka");
    await page.locator("[data-ainv] input").fill(ben.email); await page.locator("[data-ainv] button").click();
    await page.waitForSelector("[data-alink] pre");
    const allyLink = await page.locator("[data-alink] pre").innerText();
    ok(/#invite=liq_ally_/.test(allyLink), "inviting a company by its admin's email shows a one-time link");
    const benTab = await ben.ctx.newPage(); watch(ben, benTab);
    await benTab.goto(allyLink); await benTab.waitForSelector("#newconn"); await benTab.waitForTimeout(1500);
    ok(/You joined Retail/.test(await toastText(benTab)), "Ben's company joins the alliance through the link");
    await benTab.waitForSelector(`h3:has-text("Retail ${run}")`);
    ok(/Acme/.test(await benTab.locator(".cardpad", { hasText: `Retail ${run}` }).innerText()), "Beta now sees Acme in the alliance");
    await benTab.close();

    // Ana shares Northwind: orders without ship_city, only four countries, totals only, groups of 10+
    await page.reload(); await page.waitForSelector("#mks");
    await page.click("#mks"); await page.waitForSelector("#shf");
    await page.selectOption("#shw", { label: "Northwind" }); await page.waitForSelector("[data-tb]");
    await page.waitForFunction(() => document.querySelectorAll("[data-cl]").length > 10);
    const shl = await formLabels(page, "#shf");
    ok(shl.missing.length === 0, `share form: every field has a visible label${shl.missing.length ? " (" + shl.missing.join(", ") + ")" : ""}`);
    let inside = true;
    for (let i = 0; i < 25; i++) { await page.keyboard.press("Tab"); inside &&= await page.evaluate(() => !!document.activeElement.closest(".modal")); }
    ok(inside, "share dialog keeps keyboard focus inside");
    await themes(page, "share dialog");
    const orders = await page.$$eval("[data-tb]", bs => bs.map(b => b.dataset.tb).find(t => /(^|\.)orders$/.test(t)));
    for (const tb of await page.$$eval("[data-tb]", bs => bs.map(b => b.dataset.tb)))
      if (!/(^|\.)(orders|order_details|products|categories)$/.test(tb)) await page.locator(`[data-tb="${tb}"]`).uncheck();
    await page.locator(`.shtb:has([data-tb="${orders}"]) summary`).click();
    await page.locator(`[data-cl="${orders}|ship_city"]`).uncheck();
    await page.selectOption("#shrc", `${orders}|ship_country`); await page.fill("#shrv", "USA, Germany, Brazil, Norway");
    await page.check("#shag"); await page.fill("#shk", "10");
    await page.click("#shf button[type=submit]"); await page.waitForSelector(".modal", { state: "detached", timeout: 30000 });
    const shareRow = await page.locator("tr", { hasText: "Northwind" }).filter({ has: page.locator("[data-rvk]") }).innerText();
    ok(/orders: only/.test(shareRow) && !/ship_city/.test(shareRow.split("orders: only")[1].split("·")[0]) && /ship_country in USA, Germany, Brazil, Norway/.test(shareRow) && /totals only, groups of 10\+/.test(shareRow),
       "the agreement lists its column limit, row rule and totals-only");
    await shot(page, "23-org");
    await themes(page, "Organization page (admin)");

    // Ben, as the partner
    const bp = ben.page;
    await bp.reload(); await bp.waitForSelector("#ws");
    ok(await bp.locator("#ws option", { hasText: "Northwind" }).count() === 1, "Northwind appears for the partner");
    await go(bp, "org"); await bp.waitForSelector("text=Shared with your organization");
    await themes(bp, "Organization page (partner)");
    await pickWs(bp, "Northwind"); await go(bp, "data");
    const dataText = await bp.locator("#view").innerText();
    ok(/Shared by Acme/.test(dataText) && /Totals and groups only/.test(dataText), "partner's Data page explains the agreement");
    const ordersCols = await bp.locator(`[id="t-${orders}"] .col:not(.withheld)`).allInnerTexts();
    ok(ordersCols.length > 3 && !ordersCols.some(c => /ship_city/.test(c)), "the partner sees only the allowed columns of orders");
    ok(await bp.locator(`[id="t-${orders}"] a.btn`, { hasText: "CSV" }).count() === 0, "whole-table export is off for the partner");
    await go(bp, "ask"); await bp.click("[data-newconv]");
    let t = await ask(bp, "How many orders per ship country");
    const counts = Object.fromEntries(sql("northwind", "select ship_country, count(*) from orders where ship_country in ('USA','Germany','Brazil','Norway') group by 1").split("\n").map(l => l.split("|")));
    // Totals only, groups of 10+: a group under 10 (Norway has 6) would be the overall total minus the groups shown,
    // so LinkIQ refuses the breakdown in plain words; with no such group it answers with the SQL counts
    const hidden = Object.values(counts).map(Number).filter(n => n < 10);
    if (hidden.length) ok(/totals only/i.test(t) && /fewer than 10/.test(t) && !/Brazil/.test(t),
      `orders per ship country: refused, since a group under 10 rows (${hidden.join(", ")}) could be worked out by subtraction`);
    else ok(/USA/.test(t) && /Germany/.test(t) && /Brazil/.test(t) && t.includes(counts.Brazil), `orders per ship country: only the allowed countries, equal to SQL (Brazil ${counts.Brazil})`);
    ok(!/Norway/.test(t) && !/France/.test(t), `small groups are hidden (Norway has ${counts.Norway} orders, under 10) and other countries never appear`);
    t = await ask(bp, "List all products");
    const refusal = await lastAnswer(bp).evaluate(a => a.classList.contains("refusal"));
    ok(refusal && /total|group|list/i.test(t) && !/aggregate_only|403|Error/.test(t), `a listing is refused in plain words (“${t.split("\n").slice(1, 2).join(" ").slice(0, 90)}”)`);
    t = await ask(bp, "Number of orders by ship city");
    ok(!(await answerRows(bp)).some(r => "ship city" in r || "ship_city" in r), "a question about the withheld column returns none of it");
    await shot(bp, "24-partner-ask");
    await noErrors(ben, "partner pages");

    // Ana's audit shows Ben's questions; then she stops sharing
    await go(page, "home"); await go(page, "org");
    await page.waitForSelector("text=Recent queries on your sources");
    const audit = await page.locator(".card", { hasText: "Recent queries on your sources" }).innerText();
    ok(/Ben Okafor/.test(audit) && new RegExp(`Beta ${run}`).test(audit) && /orders per ship country/i.test(audit), "the owner's audit shows the partner's query and organization");
    const byOrg = await page.locator(".card", { hasText: "Who queries your sources" }).innerText();
    ok(new RegExp(`Beta ${run}`).test(byOrg), "queries are counted per organization");
    await page.locator("[data-rvk]").first().click(); await page.waitForSelector("#dlg-ok"); await page.click("#dlg-ok");
    await page.waitForFunction(() => !document.querySelector("[data-rvk]"), null, { timeout: 20000 });
    ok(/revoked/i.test(await page.locator(".card", { hasText: "What you share" }).locator("tr", { hasText: "Northwind" }).innerText()), "the share shows as revoked");
    await bp.reload(); await bp.waitForSelector("#newconn");
    const still = await bp.locator("#ws option", { hasText: "Northwind" }).count();
    let lost = still === 0;
    if (!lost) { await go(bp, "ask"); t = await ask(bp, "How many orders per ship country"); lost = !(await lastAnswer(bp).evaluate(a => a.classList.contains("answer"))) || /access/i.test(t); }
    ok(lost, "after revoking, the partner loses access");
    await noErrors(ana, "Organization pages");
    await noErrors(ben, "partner after revoke");
  } catch (e) { ok(false, `F25 journey stopped: ${e.message.split("\n")[0]}`); await shot(page, "zz-f25-failure"); }

  section = "all";
  await noErrors(ana, "every page");
  await browser.close();
  console.log("\nPer journey:"); for (const [k, [p, n]] of Object.entries(summary)) console.log(`  ${k}: ${p}/${n}`);
  console.log(`\n${checks - failures}/${checks} checks passed`);
  process.exit(failures ? 1 : 0);
})().catch(e => { console.error(e); process.exit(1); });
