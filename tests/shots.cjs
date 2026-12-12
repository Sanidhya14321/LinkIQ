// Screenshots of the demo account (Wayfare) for the README and docs/shots/: real answers on real data, desktop and phone.
// Usage (needs make dev, make demo-system and a finished `make demo`):
//   PLAYWRIGHT=/path/to/playwright node tests/shots.cjs http://127.0.0.1:8300 docs/shots
const fs = require("fs");
const { chromium } = require(process.env.PLAYWRIGHT || "playwright");
const base = (process.argv[2] || "http://127.0.0.1:8300").replace(/\/$/, ""), out = process.argv[3] || "docs/shots";
fs.mkdirSync(out, { recursive: true });

(async () => {
  const b = await chromium.launch({ channel: "chrome" });
  const shoot = async (p, name, full = false) => { await p.waitForTimeout(500); await p.screenshot({ path: `${out}/${name}.png`, fullPage: full }); console.log("  " + name); };
  const done = p => p.waitForFunction(() => !document.querySelector(".thread .a:last-child .spin"), null, { timeout: 180000 }).catch(() => {});
  const login = async p => {
    await p.goto(base + "/#login"); await p.waitForSelector("#auth");
    await p.fill("#e", "demo@linkiq.local"); await p.fill("#p", "linkiq-demo"); await p.click("#auth button[type=submit]");
    await p.waitForSelector("#ws", { timeout: 30000 });
  };
  const source = async (p, label) => {
    const id = await p.$eval("#ws", (s, l) => [...s.options].find(o => o.textContent.startsWith(l + " "))?.value, label);
    await p.selectOption("#ws", id); await p.waitForTimeout(1200);
  };
  const ask = async (p, q) => { await p.fill("#qi", q); await p.press("#qi", "Enter"); await p.waitForTimeout(400); await done(p); await p.waitForTimeout(500); };
  const fresh = async p => { const n = await p.$("[data-newconv]"); if (n) { await n.click(); await p.waitForTimeout(500); } };

  const ctx = await b.newContext({ viewport: { width: 1440, height: 900 }, deviceScaleFactor: 2, colorScheme: "light" });
  const p = await ctx.newPage(); p.on("dialog", d => d.dismiss());
  await login(p);
  await p.evaluate(() => localStorage.setItem("linkiq:everywhere", "0"));
  await p.goto(base + "/#/home"); await p.waitForTimeout(1500); await shoot(p, "01-overview");

  await source(p, "Flights"); await p.goto(base + "/#/ask"); await p.waitForTimeout(800); await fresh(p);
  await ask(p, "top 5 airlines by number of routes"); await ask(p, "how many routes in Spain"); await shoot(p, "02-flights-ask-and-choices");
  await source(p, "Stays"); await p.goto(base + "/#/ask"); await p.waitForTimeout(800); await fresh(p);
  await ask(p, "average price by city"); await ask(p, "only Porto"); await shoot(p, "03-stays-follow-up");
  await fresh(p); await ask(p, "show host names"); await ask(p, "how many cheap listings per city"); await shoot(p, "04-refusal-and-asking-back");
  await p.goto(base + "/#/data"); await p.waitForTimeout(1500); await shoot(p, "05-data-withheld");
  await p.goto(base + "/#/search"); await p.waitForTimeout(800);
  if (await p.$("#sq")) { await p.fill("#sq", "quiet flat with a view of the river"); await p.press("#sq", "Enter"); await p.waitForTimeout(6000); }
  await shoot(p, "06-search");

  await source(p, "Support desk"); await p.goto(base + "/#/ask"); await p.waitForTimeout(800); await fresh(p);
  await ask(p, "how many open tickets per team"); await ask(p, "close ticket 104"); await shoot(p, "07-support-desk");
  await source(p, "Weather"); await p.goto(base + "/#/ask"); await p.waitForTimeout(800); await fresh(p);
  await ask(p, "weather forecast for Lisbon"); await shoot(p, "08-weather-place-facts");

  await p.goto(base + "/#/ask"); await p.waitForTimeout(800);
  await p.evaluate(() => localStorage.setItem("linkiq:everywhere", "1")); await p.goto(base + "/#/ask"); await p.waitForTimeout(800); await fresh(p);
  await ask(p, "Stays average price by city converted from EUR to USD at the latest ECB exchange rate"); await shoot(p, "09-cross-source");
  await p.evaluate(() => localStorage.setItem("linkiq:everywhere", "0"));

  for (const [v, name] of [["knowledge", "10-knowledge"], ["results", "11-results"], ["datasets", "12-datasets"], ["org", "13-alliance"],
                           ["models", "14-models"], ["activity", "15-activity"]]) {
    await p.goto(`${base}/#/${v}`); await p.waitForTimeout(2000); await shoot(p, name);
  }
  await p.emulateMedia({ colorScheme: "dark" }); await p.goto(base + "/#/results"); await p.waitForTimeout(1500); await shoot(p, "16-results-dark");
  await ctx.close();

  const phone = await b.newContext({ viewport: { width: 390, height: 844 }, deviceScaleFactor: 2, isMobile: true, hasTouch: true });
  const m = await phone.newPage(); m.on("dialog", d => d.dismiss());
  await login(m);
  for (const [v, name] of [["home", "17-phone-overview"], ["results", "18-phone-results"], ["knowledge", "19-phone-knowledge"]]) {
    await m.goto(`${base}/#/${v}`); await m.waitForTimeout(1800); await shoot(m, name);
  }
  await phone.close();
  await b.close();
})();
