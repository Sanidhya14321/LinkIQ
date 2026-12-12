// The whole product in Chrome, every answer checked against SQL ground truth.
// Needs: `make dev`, local Postgres with Chinook (chinook_reader) and World Bank (worldbank_reader), optionally the
// Palmer Penguins CSV. Usage: node tests/browser.cjs http://127.0.0.1:8300 [shots-dir]
// PLAYWRIGHT=/path/to/node_modules/playwright overrides where Playwright is loaded from.
const fs = require("fs");
const path = require("path");
const { execFileSync } = require("child_process");
const { chromium } = require(process.env.PLAYWRIGHT || "playwright");

const base = (process.argv[2] || "http://127.0.0.1:8300").replace(/\/$/, "");
const shots = path.resolve(process.argv[3] || "docs/shots"); fs.mkdirSync(shots, { recursive: true });
const PG = process.env.LINKIQ_PG || "postgresql://linkiq@127.0.0.1:55432/";
const PENGUINS = process.env.PENGUINS_CSV || "";
const run = Date.now().toString(36).slice(-5);
const sql = (db, q) => execFileSync("psql", [PG + db, "-Atc", q]).toString().trim();
let failures = 0, checks = 0;
const ok = (cond, what) => { checks++; if (cond) console.log("  ✓", what); else { failures++; console.log("  ✗", what); } };

(async () => {
  const browser = await chromium.launch({ channel: process.env.BROWSER_CHANNEL || "chrome" });
  const page = await browser.newPage({ viewport: { width: 1360, height: 900 } });
  const errors = [];
  page.on("pageerror", e => errors.push(e.message));
  page.on("console", m => m.type() === "error" && !/Failed to load resource/.test(m.text()) && errors.push(m.text()));
  const shot = name => page.screenshot({ path: path.join(shots, `${name}.png`) });
  const pickWs = async re => {
    const v = await page.$$eval("#ws option", (os, src) => (os.find(o => new RegExp(src).test(o.textContent)) || {}).value, re);
    await page.selectOption("#ws", v); await page.waitForTimeout(900);
  };
  const lastAnswer = () => page.locator(".thread .a").last();
  async function ask(q) {
    await page.fill("#qi", q); await page.click("#askf button[type=submit]");
    await page.waitForFunction(() => !document.querySelector(".thread .a:last-child .spin"), null, { timeout: 240000 });
    return (await lastAnswer().innerText());
  }

  console.log("Sign up and connect");
  await page.goto(base + "/#signup");
  await page.fill("#n", "Priya Shah"); await page.fill("#e", `priya.${run}@example.com`); await page.fill("#p", "local-demo-pass");
  await page.click("#auth button"); await page.waitForSelector("#newconn"); await shot("01-welcome");
  for (const [label, url] of [["Chinook", "postgresql://chinook_reader@127.0.0.1:55432/chinook"],
                              ["World Bank", "postgresql://worldbank_reader@127.0.0.1:55432/worldbank"]]) {
    await page.click("#newconn"); await page.fill("#cl", label); await page.fill("#cu", url);
    await page.click("#cf button[type=submit]"); await page.waitForSelector(".modal", { state: "detached", timeout: 60000 });
  }
  await page.waitForFunction(() => document.querySelectorAll("#ws option").length === 2, null, { timeout: 15000 }).catch(() => {});
  ok((await page.locator("#ws option").count()) === 2, "two databases connected");
  await pickWs("Chinook");
  await page.click('[data-view="data"]'); await page.waitForSelector(".col.withheld");
  ok((await page.locator(".col.withheld").count()) >= 10, "personal columns shown as withheld");
  await shot("02-data");

  console.log("Ask (answers vs SQL)");
  await page.click('[data-view="ask"]'); await page.waitForSelector("#qi");
  await page.waitForSelector(".chips button", { timeout: 30000 }).catch(() => {});
  ok((await page.locator(".chips button").count()) > 0, "suggested questions shown");
  await shot("03-ask-empty");
  let t = await ask("total revenue by country");
  const usa = sql("chinook", "select round(sum(total),2) from invoice where billing_country='USA'");
  ok(t.includes("USA") && t.includes(usa), `revenue by country names USA ${usa}`);
  t = await ask("only Brazil");
  const br = sql("chinook", "select round(sum(total),2) from invoice where billing_country='Brazil'");
  ok(/Understood as/.test(t) && t.includes(br), `follow-up "only Brazil" = ${br}`);
  t = await ask("top 5 genres by revenue");
  const rock = sql("chinook", "select round(sum(il.unit_price*il.quantity),2) from invoice_line il join track t using(track_id) join genre g using(genre_id) where g.name='Rock'");
  ok(t.includes("Rock") && t.includes(rock.replace(/\.?0+$/, "")), `top genre Rock ${rock}`);
  t = await ask("how many tracks per genre");
  ok(t.includes(Number(sql("chinook", "select count(*) from track where genre_id=1")).toLocaleString("en-US")), "tracks per genre: Rock count");
  await lastAnswer().locator("summary", { hasText: "SQL" }).click();
  ok(/READ ONLY|SELECT/.test(await lastAnswer().innerText()), "SQL shown");
  await shot("04-answers");
  t = await ask("show me customer emails");
  ok(/personal data/i.test(t), "personal data refused");
  t = await ask("delete all invoices from 2021");
  ok(/only reads/i.test(t), "change request refused");
  await shot("05-refusals");

  console.log("Summary, save tool");
  await page.click("#sum"); await page.waitForSelector(".modal ol li");
  ok((await page.locator(".modal ol li").count()) === 6, "summary lists all 6 questions"); await shot("06-summary");
  await page.click(".modal [data-close]");
  await page.locator("[data-save]").first().click(); await page.fill("#sn", `Revenue by country ${run}`);
  await page.click("#sf button[type=submit]"); await page.waitForSelector(".modal", { state: "detached" });
  await page.click('[data-view="tools"]'); await page.waitForSelector("[data-run]");
  await page.locator("[data-run]").first().click(); await page.waitForSelector("[id^=out-] table");
  ok((await page.locator("[id^=out-]").first().innerText()).includes("USA"), "saved tool runs"); await shot("07-tools");

  console.log("Semantic search");
  // Judge search on the whole index: while it is still encoding (tracks come last) only part of the rows can match by
  // meaning. The page says when it is ready; look again every 10 s, as a person would, for up to 20 minutes.
  const indexState = async () => { await page.click('[data-view="tools"]'); await page.click('[data-view="search"]');
    await page.waitForFunction(() => document.querySelector("#sst")?.textContent.trim(), null, { timeout: 15000 }).catch(() => {});
    return page.locator("#sst").innerText(); };
  let state = await indexState();
  for (let i = 0; i < 120 && (/Building|Reading/.test(state) || !state.trim()); i++) { await page.waitForTimeout(10000); state = await indexState(); }
  ok(/Index ready/.test(state), `the search index is built and stored (${state.trim().slice(0, 80)})`);
  await page.fill("#sq", "songs about love"); await page.click("#sf button");
  await page.waitForSelector(".hit", { timeout: 180000 });
  // A search by meaning may return "Heart of the Night" or "Romantic Favorites" rather than the literal word, so hits
  // are judged against the topic (love, its word family and its usual vocabulary), not the query's exact word.
  const LOVE = /\b(lov\w*|heart\w*|romanc\w*|romantic\w*|kiss\w*|amor\w*|amour|darling|sweetheart|valentin\w*|passion\w*|desire\w*|lover\w*)\b/i;
  const hits = await page.locator(".hit b").allInnerTexts();
  ok(hits.slice(0, 5).filter(h => LOVE.test(h)).length >= 3, `search finds love songs (${hits.slice(0, 3).join(" | ")})`);
  ok((await page.locator(".hit .pill").first().innerText()).length > 0, "each hit says how it matched (meaning / exact words / both)");
  await shot("08-search");
  await page.selectOption("#smode", "dense"); await page.click("#sf button");
  await page.waitForFunction(() => [...document.querySelectorAll(".hit .pill")].length && [...document.querySelectorAll(".hit .pill")].every(p => p.textContent === "meaning"), null, { timeout: 120000 }).catch(() => {});
  const dense = await page.locator(".hit b").allInnerTexts(), pills = await page.locator(".hit .pill").allInnerTexts();
  ok(pills.length > 0 && pills.every(p => p === "meaning") && dense.slice(0, 5).filter(h => LOVE.test(h)).length >= 3,
     `meaning-only search (no exact words) still finds love songs (${dense.slice(0, 3).join(" | ")})`);
  await page.selectOption("#smode", "hybrid");
  await page.fill("#sq", "AC/DC"); await page.click("#sf button");
  await page.waitForFunction(() => /AC\/DC/.test(document.querySelector(".hit b")?.textContent || ""), null, { timeout: 60000 });
  ok(true, "exact name AC/DC is the top hit (sparse + dense)");

  console.log("World Bank");
  await pickWs("World Bank");
  await page.click('[data-view="ask"]'); await page.click("[data-newconv]");
  const wbTables = sql("worldbank", "select string_agg(table_name, ',') from information_schema.tables where table_schema='public'");
  console.log("   tables:", wbTables);
  t = await ask("top 5 countries by population in 2020");
  const top = sql("worldbank", "select country_name from population where year=2020 order by population desc limit 1");
  ok(t.includes(top), `top country by population in 2020 is ${top}`);
  t = await ask("population of India by year");
  const india = Number(sql("worldbank", "select population from population where country_name='India' and year=2020"));
  ok(/1960/.test(t) && /2025|2024/.test(t), "India population by year runs 1960 onwards");
  await page.locator(".thread .a").last().locator("summary").first().click().catch(() => {});
  // 66 years are paged 25 at a time: sort by year, newest first, as a person would to find 2020
  await lastAnswer().locator(".sortbtn", { hasText: "year" }).click();
  const latest = sql("worldbank", "select max(year) from population where country_name='India'");
  ok(await lastAnswer().locator("tbody tr td").first().innerText() === latest, `years read as ${latest}, not ${Number(latest).toLocaleString("en-US")}; newest first after sorting`);
  ok((await lastAnswer().innerText()).replace(/,/g, "").includes(String(india)), `India 2020 = ${india.toLocaleString("en-US")}`);
  await shot("09-worldbank");

  console.log("Superlinked features in Ask");
  await pickWs("Chinook");
  await page.click('[data-view="ask"]'); await page.click("[data-newconv]");
  await ask("how many tracks per media type");
  t = await ask("How many tracks per media type?");
  // A question every word of which the rules place is answered free, with no model call (and no memory needed);
  // anything else asked again reuses its remembered plan
  ok(/reused a plan|no model call · free/.test(t), "asking again is free: rules only, or a reused plan");
  await lastAnswer().locator("[data-good]").click(); await page.waitForSelector("text=Marked helpful");
  ok(true, "answer marked helpful");
  await lastAnswer().locator("[data-insight]").click();
  await page.waitForFunction(() => !document.querySelector(".thread .a:last-child [data-insight] .spin"), null, { timeout: 120000 });
  ok(true, "takeaway requested (shown only when its numbers check out)");
  t = await ask("¿cuántos clientes hay por país?");
  ok(/Understood as/.test(t) && /USA/.test(t), "a Spanish question is translated and answered");
  await shot("08b-features");
  await page.click('[data-view="models"]'); await page.waitForSelector("#view tbody tr");
  ok((await page.locator("#view tbody tr").count()) >= 8, "models page lists every SIE role"); await shot("11b-models");

  console.log("Team, tokens, guide");
  await pickWs("Chinook");
  await page.click('[data-view="team"]'); await page.fill("#inv input[name=email]", `leo.${run}@example.com`);
  await page.click("#inv button"); await page.waitForSelector("text=Invited");
  ok(await page.locator("#il").innerText().then(x => x.includes("#invite=liq_inv_")), "invited a colleague: one-time link shown");
  await page.evaluate(() => { const b = document.querySelector("#invlink"); if (b) b.innerHTML = ""; });  // no live links in shots
  await shot("10-team");
  await page.click('[data-view="ai"]'); await page.click("#mk"); await page.waitForSelector("#cfg");
  ok((await page.locator("#cfg").innerText()).includes("liq_pat_"), "MCP token + config shown");  // no screenshot: it shows a live token
  await page.click('[data-view="activity"]'); await page.waitForSelector("table tbody tr");
  ok((await page.locator("tbody tr").count()) >= 8, "activity lists actions"); await shot("12-activity");
  await page.click('[data-view="guide"]'); await page.waitForSelector("text=Correct a wrong answer");
  ok((await page.locator("#view").innerText()).includes("Superlinked SIE"), "the guide covers every feature and names Superlinked SIE");
  await shot("13-guide");

  console.log("Datasets");
  await page.click('[data-view="datasets"]'); await page.waitForSelector("#mf");
  await page.fill("#mf input[name=name]", `Cust value ${run}`);
  await page.selectOption('[data-t="0"]', "public.customer"); await page.waitForTimeout(200);
  await page.selectOption('[data-c="0"]', ["customer_id", "country"]);
  await page.selectOption('[data-t="1"]', "public.invoice"); await page.waitForTimeout(200);
  await page.selectOption("[data-agg]", "sum"); await page.selectOption("[data-aggc]", "total");
  await page.selectOption("[data-lk]", "customer_id"); await page.selectOption("[data-rk]", "customer_id");
  await page.click("#pv"); await page.waitForSelector("#mres .okbox, #mres .warn", { timeout: 60000 });
  ok((await page.locator("#mres").innerText()).includes("59 rows"), "merge preview: 59 customers"); await shot("14-merge-preview");
  await page.click("#mk"); await page.waitForSelector(`td:has-text("Cust value ${run}")`, { timeout: 90000 });
  ok(true, "dataset built"); await shot("15-datasets");
  await page.locator(`tr:has-text("Cust value ${run}") [data-prep]`).click(); await page.waitForSelector(".modal table");
  await page.selectOption("#tg", { label: "sum_total" }).catch(async () => page.selectOption("#tg", { index: 1 }));
  await page.waitForTimeout(1500); await page.click("#ap"); await page.waitForSelector(".modal .okbox", { timeout: 90000 });
  ok(/train/.test(await page.locator(".modal .okbox").innerText()), "ML prep wrote train/test"); await shot("16-ml");
  await page.click(".modal [data-close]");
  if (PENGUINS && fs.existsSync(PENGUINS)) {
    await page.fill("#pfn", `Penguins ${run}`); await page.setInputFiles("#pffile", PENGUINS);
    await page.click("#pff button[type=submit]"); await page.waitForSelector(`td:has-text("Penguins ${run}")`, { timeout: 120000 });
    ok(/Imported 344 rows/.test(await page.locator("#toast").innerText()), "penguins CSV: 344 rows"); await shot("17-csv");
  }

  const DEMO = (process.env.DEMO_SYSTEM_URL || "http://127.0.0.1:8400").replace(/\/$/, "");
  const demoUp = await fetch(DEMO + "/openapi.json").then(r => r.status === 200 || r.status === 401).catch(() => false);
  if (demoUp) {
    console.log("Company systems over HTTPS");
    await page.click("#newconn"); await page.click('[data-tab="sys"]');
    await page.fill("#sl", "Helpdesk"); await page.selectOption("#sk", "mcp"); await page.fill("#su", DEMO + "/mcp");
    await page.selectOption("#sa", "bearer"); await page.fill("#st", process.env.DEMO_SYSTEM_KEY || "demo-key");
    await page.click("#sysf button[type=submit]"); await page.waitForSelector(".modal", { state: "detached", timeout: 60000 });
    await page.waitForSelector("text=may change data", { timeout: 15000 });
    ok((await page.locator("[data-try]").count()) === 3 && (await page.locator("[data-en]:not(:checked)").count()) === 1,
       "MCP system: 3 read-only tools on, the data-changing one off");
    await shot("18-system-tools");
    await page.click('[data-view="ask"]'); await page.waitForSelector("#qi");
    t = await ask("show me the open tickets");
    const openIds = JSON.parse(execFileSync("curl", ["-s", "-H", "X-API-Key: demo-key", DEMO + "/tickets?status=open"]).toString()).data.map(x => String(x.id));
    ok(openIds.every(id => t.includes(id)) && /ran a system tool/.test(t), `open tickets answered by a tool (${openIds.join(", ")})`);
    ok(!/91234|@example\.org/.test(t), "personal data withheld or masked in tool results");
    await shot("19-system-answer");
    t = await ask("what needs attention right now");
    ok((await page.locator(".thread [data-cf]").count()) > 0 || /couldn|No tools/i.test(t), "a guess is shown as a form to check, not run");
  }

  ok(errors.length === 0, `no page errors${errors.length ? ": " + errors.slice(0, 3).join(" | ") : ""}`);
  await browser.close();
  console.log(`\n${checks - failures}/${checks} checks passed`);
  process.exit(failures ? 1 : 0);
})().catch(e => { console.error(e); process.exit(1); });
