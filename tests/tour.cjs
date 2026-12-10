// A recorded tour of LinkIQ on public, real data, for judges and new users. Every answer shown is checked.
//   Northwind (github.com/pthom/northwind_psql) in local Postgres   ->  ask, follow-ups, refusals, search, team
//   Adult census income (huggingface.co/datasets/scikit-learn/adult-census-income)  ->  CSV upload, ML preparation
//   Swagger Petstore (petstore3.swagger.io, public OpenAPI)  and  DeepWiki (mcp.deepwiki.com, public MCP)  ->  systems
// Needs `make dev`, `make northwind-db`, internet, Chrome. Writes docs/demo/tour.webm and docs/shots/real/*.png.
//   ADULT_CSV=.data/adult.csv node tests/tour.cjs http://127.0.0.1:8300
const fs = require("fs");
const path = require("path");
const { execFileSync } = require("child_process");
const { chromium } = require(process.env.PLAYWRIGHT || "playwright");

const base = (process.argv[2] || "http://127.0.0.1:8300").replace(/\/$/, "");
const shots = path.resolve("docs/shots/real"); fs.mkdirSync(shots, { recursive: true });
const videoDir = path.resolve("docs/demo/.raw"); fs.mkdirSync(videoDir, { recursive: true });
const PG = process.env.LINKIQ_PG || "postgresql://linkiq@127.0.0.1:55432/";
const ADULT = process.env.ADULT_CSV || ".data/adult.csv";
const run = Date.now().toString(36).slice(-4);
const sql = q => execFileSync("psql", [PG + "northwind", "-Atc", q]).toString().trim();
let failures = 0, checks = 0;
const ok = (cond, what) => { checks++; if (cond) console.log("  ✓", what); else { failures++; console.log("  ✗", what); } };

(async () => {
  const browser = await chromium.launch({ channel: process.env.BROWSER_CHANNEL || "chrome" });
  const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 }, recordVideo: { dir: videoDir, size: { width: 1280, height: 800 } } });
  const page = await ctx.newPage();
  const errors = [];
  page.on("pageerror", e => errors.push(e.message));
  page.on("dialog", d => d.accept());  // the tour confirms what a person would confirm
  const pause = ms => page.waitForTimeout(ms);
  const caption = async text => {
    await page.evaluate(t => {
      let el = document.getElementById("tour-caption");
      if (!el) {
        el = document.createElement("div"); el.id = "tour-caption";
        el.style.cssText = "position:fixed;left:50%;bottom:86px;transform:translateX(-50%);z-index:9999;max-width:860px;" +
          "background:rgba(20,24,40,.92);color:#fff;font:15px/1.45 system-ui;padding:10px 16px;border-radius:10px;" +
          "box-shadow:0 6px 24px rgba(0,0,0,.25);pointer-events:none";
        document.body.append(el);
      }
      el.textContent = t; el.style.display = t ? "block" : "none";
    }, text);
    await pause(1400);
  };
  const shot = async name => {
    await page.evaluate(() => { const el = document.getElementById("tour-caption"); if (el) el.style.visibility = "hidden"; });
    await page.screenshot({ path: path.join(shots, `${name}.png`) });
    await page.evaluate(() => { const el = document.getElementById("tour-caption"); if (el) el.style.visibility = "visible"; });
  };
  const pickWs = async re => {
    const v = await page.$$eval("#ws option", (os, src) => (os.find(o => new RegExp(src).test(o.textContent)) || {}).value, re);
    await page.selectOption("#ws", v); await pause(1200);
  };
  const last = () => page.locator(".thread .a").last();
  const settle = () => page.waitForFunction(() => !document.querySelector(".thread .a:last-child .spin"), null, { timeout: 240000 });
  async function ask(q) {
    await page.fill("#qi", ""); await page.type("#qi", q, { delay: 28 });
    await page.click("#askf button[type=submit]"); await settle(); await pause(900);
    return last().innerText();
  }
  const num = v => Number(v).toLocaleString("en-US", { maximumFractionDigits: 2, minimumFractionDigits: 2 });

  console.log("Sign up and connect Northwind (GitHub)");
  await page.goto(base + "/#signup");
  await caption("LinkIQ: ask your databases and your company's systems in plain English, with small local models on Superlinked SIE.");
  await page.type("#n", "Judge Demo", { delay: 20 }); await page.fill("#e", `judge.${run}@example.com`); await page.fill("#p", "judge-demo-pass");
  await page.click("#auth button"); await page.waitForSelector("#newconn");
  await caption("Connect a real database: Northwind, loaded from github.com/pthom/northwind_psql, with a read-only login.");
  await page.click("#newconn"); await page.type("#cl", "Northwind", { delay: 20 });
  await page.type("#cu", "postgresql://northwind_reader@127.0.0.1:55432/northwind", { delay: 8 });
  await page.click("#cf button[type=submit]"); await page.waitForSelector(".modal", { state: "detached", timeout: 120000 });
  await page.click('[data-view="data"]'); await page.waitForSelector(".col.withheld");
  const withheld = await page.locator(".col.withheld").count();
  ok(withheld >= 15, `personal columns withheld on connect (${withheld}: phones, addresses, birth dates…)`);
  await caption(`${withheld} personal columns (phones, addresses, birth dates, names) are withheld for everyone, found by name and by their values.`);
  await page.mouse.wheel(0, 900); await pause(1200); await shot("01-northwind-withheld"); await page.mouse.wheel(0, -900);

  console.log("Ask: answers checked against SQL");
  await page.click('[data-view="ask"]'); await page.waitForSelector("#qi");
  await caption("Ask in plain English. Most questions are planned by rules; the model never writes SQL.");
  let t = await ask("top 5 products by revenue");
  const top = sql("select p.product_name, round(sum(od.unit_price::text::numeric*od.quantity),2) from order_details od join products p using(product_id) group by 1 order by 2 desc limit 1").split("|");
  ok(t.includes(top[0]) && t.includes(num(top[1])), `top product ${top[0]} ${num(top[1])}`);
  await page.locator("summary", { hasText: "SQL that ran" }).last().click(); await pause(1500);
  await caption("Every answer shows the SQL that ran (read-only transaction), the tables used and how it was planned.");
  await shot("02-top-products");
  t = await ask("how many orders per ship country");
  t = await ask("only Germany");
  const de = sql("select count(*) from orders where ship_country='Germany'");
  ok(/Understood as/.test(t) && t.includes(de), `follow-up “only Germany” = ${de} orders`);
  await caption("Follow-ups (“only Germany”, “by year instead”) build on the last answer, and LinkIQ says how it understood them.");
  t = await ask("by year instead");
  const de97 = sql("select count(*) from orders where ship_country='Germany' and extract(year from order_date)=1997");
  ok(t.includes(de97), `Germany orders in 1997 = ${de97}`);
  await shot("03-follow-ups");
  t = await ask("revenue by year");
  const y97 = sql("select round(sum(od.unit_price::text::numeric*od.quantity),2) from order_details od join orders o using(order_id) where extract(year from o.order_date)=1997");
  ok(t.includes(num(y97)), `1997 revenue ${num(y97)}`);
  await caption("Refusals: LinkIQ never changes data and never shows personal data.");
  t = await ask("show customer phone numbers"); ok(/personal data/i.test(t), "personal data refused");
  t = await ask("delete all orders from 1996"); ok(/only reads/i.test(t), "change request refused");
  await caption("When part of a question can't be placed, LinkIQ asks back instead of answering a different question.");
  t = await ask("revenue after discount by category"); ok(/couldn|which/i.test(t), "unsupported calculation asked back, not answered wrong");
  await shot("04-refusals-and-asking-back");

  console.log("Search by meaning and exact words");
  await page.click('[data-view="search"]'); await page.waitForSelector("#sq");
  await caption("Hybrid search over every non-personal text column: dense + sparse SIE vectors, fused, then reranked.");
  for (let i = 0; i < 90; i++) { const s = await page.locator("#sst").innerText(); if (/ready/i.test(s)) break; await pause(1000); await page.click('[data-view="search"]'); await page.waitForSelector("#sq"); }
  await page.type("#sq", "seafood from Scandinavia", { delay: 25 }); await page.click("#sf button[type=submit]");
  await page.waitForSelector(".hit", { timeout: 60000 }); await pause(1500);
  ok((await page.locator(".hit").count()) > 0, "search returns hits with how they matched");
  await shot("05-search");

  console.log("Datasets: CSV from Hugging Face, ML preparation");
  if (fs.existsSync(ADULT)) {
    await page.click('[data-view="datasets"]'); await page.waitForSelector("#uf");
    await caption("Upload a CSV: the Adult census income dataset from Hugging Face (32,561 rows).");
    await page.fill("#uf input[name=name]", `Adult income ${run}`); await page.setInputFiles("#file", ADULT);
    await page.click("#uf button"); await page.waitForSelector("#ures .okbox", { timeout: 180000 });
    ok((await page.locator("#ures").innerText()).includes("32,561"), "Adult census CSV: 32,561 rows");
    await pause(2500); await page.click('[data-view="datasets"]'); await page.locator(`tr:has-text("Adult income ${run}")`).waitFor({ timeout: 60000 });
    await page.locator(`tr:has-text("Adult income ${run}") [data-prep]`).click(); await page.waitForSelector(".modal table", { timeout: 120000 });
    await page.selectOption("#tg", { label: "income" }); await page.waitForSelector(".modal td", { timeout: 120000 }); await pause(2000);
    await caption("Prepare for ML: an explained recipe per column. Statistics are fitted on the train rows only.");
    await shot("06-ml-recipe");
    await page.click("#ap"); await page.waitForSelector(".modal .okbox", { timeout: 240000 }); await pause(1500);
    ok(/train/.test(await page.locator(".modal .okbox").innerText()), "ML prep wrote a train/test table");
    await shot("07-ml-prepared");
    await page.click(".modal [data-close]");
  } else ok(false, `ADULT_CSV not found at ${ADULT} (run make real-data)`);

  console.log("Company systems over HTTPS: Petstore (OpenAPI) and DeepWiki (MCP)");
  await caption("Connect a company's existing tools over HTTPS. Here: the public Swagger Petstore REST API (OpenAPI 3).");
  await page.click("#newconn"); await page.click('[data-tab="sys"]');
  await page.type("#sl", "Petstore", { delay: 20 }); await page.selectOption("#sk", "openapi");
  await page.type("#su", "https://petstore3.swagger.io/api/v3/openapi.json", { delay: 8 }); await page.selectOption("#sa", "none");
  await page.click("#sysf button[type=submit]"); await page.waitForSelector(".modal", { state: "detached", timeout: 60000 });
  await page.waitForSelector("text=may change data", { timeout: 20000 });
  const on = await page.locator("[data-en]:checked").count(), off = await page.locator("[data-en]:not(:checked)").count();
  ok(on >= 5 && off >= 10, `Petstore: ${on} read-only operations on, ${off} that change data off`);
  await caption("Read-only operations (GET) are switched on. Operations that change data stay off until an owner reviews them.");
  await shot("08-petstore-tools");
  await page.click('[data-view="ask"]'); await page.waitForSelector("#qi");
  t = await ask("find pets with status sold");
  ok(/ran a system tool/.test(t) && /sold/.test(t), "Petstore question answered by findPetsByStatus(status=sold)");
  await page.locator("summary", { hasText: "Tool call that ran" }).last().click(); await pause(1200);
  await caption("The small LLM picked the tool and filled status=sold from the question; LinkIQ checked it against the schema first.");
  await shot("09-petstore-answer");

  await caption("Now a public MCP server over Streamable HTTP: DeepWiki (mcp.deepwiki.com).");
  await page.click("#newconn"); await page.click('[data-tab="sys"]');
  await page.type("#sl", "DeepWiki", { delay: 20 }); await page.selectOption("#sk", "mcp");
  await page.type("#su", "https://mcp.deepwiki.com/mcp", { delay: 8 }); await page.selectOption("#sa", "none");
  await page.click("#sysf button[type=submit]"); await page.waitForSelector(".modal", { state: "detached", timeout: 60000 });
  await page.waitForSelector("[data-en]", { timeout: 20000 });
  ok((await page.locator("[data-en]:checked").count()) === 0, "DeepWiki: tools without readOnlyHint start switched off");
  await caption("DeepWiki doesn't mark its tools read-only, so they start off. The owner enables one after confirming.");
  await page.locator(`.card:has-text("read_wiki_structure") [data-en]`).check(); await pause(2000);
  await shot("10-deepwiki-tools");
  await page.click('[data-view="ask"]'); await page.waitForSelector("#qi");
  t = await ask("show the wiki structure of the superlinked/sie repository");
  const form = page.locator(".thread [data-cf]").last();
  ok(await form.count() > 0, "tool that isn't marked read-only: shown as a form to confirm, not run");
  await caption("Tools that may change data never run on their own: LinkIQ shows the filled-in form; a person confirms.");
  await shot("11-deepwiki-confirm");
  await form.locator("button[type=submit]").click(); await settle();
  await page.waitForFunction(() => /ran a system tool/.test(document.querySelector(".thread .a:last-child")?.innerText || ""), null, { timeout: 90000 });
  t = await last().innerText();
  ok(/ran a system tool/.test(t), "confirmed DeepWiki call answered");
  await shot("12-deepwiki-answer");

  console.log("Claude / Cursor, models, activity");
  await page.click('[data-view="ai"]'); await page.waitForSelector("#mk");
  await caption("Claude and Cursor use LinkIQ over MCP (11 tools) with a personal read-only token.");
  await pause(1500); await shot("13-claude-cursor");
  await pickWs("Northwind");
  await page.click('[data-view="activity"]'); await page.waitForSelector("table tbody tr");
  await caption("Owners see everything that happened, and what people ask, grouped by meaning.");
  await pause(1500); await shot("14-activity");
  await page.click('[data-view="models"]'); await page.waitForSelector("text=Models on Superlinked SIE");
  await caption("Every model LinkIQ uses runs locally on Superlinked SIE, with live latency.");
  await pause(1800); await shot("15-models");
  await caption("");

  ok(errors.length === 0, `no page errors${errors.length ? ": " + errors.slice(0, 3).join(" | ") : ""}`);
  const video = await page.video().path();
  await ctx.close(); await browser.close();
  fs.mkdirSync("docs/demo", { recursive: true });
  fs.copyFileSync(video, "docs/demo/tour.webm"); fs.rmSync(videoDir, { recursive: true, force: true });
  console.log(`\n${checks - failures}/${checks} checks passed · video docs/demo/tour.webm`);
  process.exit(failures ? 1 : 0);
})().catch(e => { console.error(e); process.exit(1); });
