"""F26: one answer from several sources, on real data and a live public API, checked against ground truth.
    .venv/bin/python -m scripts.check_orchestrator      (needs `make dev`, Postgres with World Bank + Northwind, internet)

Sources, all real: World Bank population (Postgres), Northwind (Postgres) and the European Central Bank's exchange
rates (Frankfurter, OpenAPI over HTTPS). Ground truth comes from SQL on the same databases and from calling the API
directly; the mapping of country names between the two databases ("USA" -> "United States") is written out here by
hand. Questions that can't be answered without guessing (no source currency, no year) must ask back. A wrong answer
fails the run. Writes eval/orchestrator.json with every case, its steps and its Superlinked SIE cost.
"""
import asyncio
import csv
import io
import json
import os
import sys
import time
import uuid
from pathlib import Path

import httpx
import psycopg

BASE = os.environ.get("LINKIQ_URL", "http://127.0.0.1:8300")
WB = "postgresql://worldbank_reader@127.0.0.1:55432/worldbank"
NW = "postgresql://northwind_reader@127.0.0.1:55432/northwind"
TK = "postgresql://linkiq_reader@127.0.0.1:55432/linkiq_demo"  # make demo-db
ECB = "https://api.frankfurter.dev/v1"
NAMES = {"USA": "United States", "UK": "United Kingdom", "Venezuela": "Venezuela, RB"}  # Northwind -> World Bank
results: list[dict] = []


def sql(url, q, *args):
    with psycopg.connect(url) as db:
        return db.execute(q, args).fetchall()


def rate(frm, to, date="latest"):
    return httpx.get(f"{ECB}/{date}", params={"base": frm, "symbols": to}, timeout=30).json()["rates"][to]


def r2(v):
    v = float(v)
    return round(v, 4 if abs(v) < 10 else 2)


def record(case, out, status, detail=None, r=None):
    results.append({"question": case["q"], "expect": case["expect"], "status": status, "kind": out.get("kind"),
                    "message": out.get("message"), "detail": detail,
                    "steps": [{k: s.get(k) for k in ("id", "label", "question", "sql", "call", "rows", "model", "ms")}
                              for s in out.get("steps") or []],
                    "combine": out.get("combine"), "ms": out.get("ms"),
                    "credits": float(r.headers.get("x-linkiq-sie-credits", 0)) if r is not None else None,
                    "sie_calls": int(r.headers.get("x-linkiq-sie-calls", 0)) if r is not None else None,
                    "trace": [{k: t.get(k) for k in ("step", "how", "result", "ms")} for t in out.get("trace") or []]})
    mark = {"right": "✓", "asked": "?", "wrong": "✗"}[status]
    print(mark, case["q"], "" if status == "right" else f"-> {out.get('kind')}: {(out.get('message') or json.dumps(detail, default=str))[:300]}")


# --- ground truth --------------------------------------------------------------------------------------------------------
def convert_truth(query, frm, to, db=NW, date="latest"):
    """{key: converted value} from SQL and the live rate: the same rounding as an answer (2 decimals, then converted)."""
    k = rate(frm, to, date)
    return {str(key): round(r2(v) * k, 2) for key, v in sql(db, query)}, k


def check_convert(out, truth, to):
    col = next((c for c in out.get("columns") or [] if c.endswith(f"_{to.lower()}")), None)
    if not col:
        return False, {"columns": out.get("columns")}
    key = out["columns"][0]
    got = {str(r[key]): r[col] for r in out["rows"]}
    bad = {k: (got.get(k), v) for k, v in truth.items() if got.get(k) is None or abs(got[k] - v) > max(0.011, abs(v) * 1e-9)}
    return not bad and len(got) == len(truth), {"mismatch": dict(list(bad.items())[:5]), "rows": len(got), "truth_rows": len(truth)}


def population_truth(year, countries):
    names = [NAMES.get(c, c) for c in countries]
    return {n: int(p) for n, p in sql(WB, "select country_name, population from population where year=%s and country_name = any(%s)",
                                      year, names)}


def check_population(out, truth):
    cols = out.get("columns") or []
    name = next((c for c in cols if c == "country_name"), None)
    num = next((c for c in cols if "population" in c), None)
    if not name or not num:
        return False, {"columns": cols}
    got = {r[name]: r[num] for r in out["rows"]}
    ok = set(got) == set(truth) and all(abs(float(got[k]) - truth[k]) < 0.5 for k in truth)
    return ok, {"got": len(got), "truth": len(truth), "diff": sorted(set(got) ^ set(truth))[:6]}


def main() -> int:
    c = httpx.Client(base_url=BASE, timeout=900)
    c.post("/api/signup", json={"name": "Orchestrator", "email": f"o{uuid.uuid4().hex[:6]}@example.com", "password": "orchestrate-pass"}).raise_for_status()
    wb = c.post("/api/workspaces", json={"label": "World Bank", "url": WB}).json()["id"]
    nw = c.post("/api/workspaces", json={"label": "Northwind", "url": NW}).json()["id"]
    ecb = c.post("/api/systems", json={"label": "ECB exchange rates", "kind": "openapi", "url": f"{ECB}/openapi.json"}).json()["id"]
    tk = c.post("/api/workspaces", json={"label": "Tickets", "url": TK}).json()["id"]  # amt_usd: the currency is in the name
    print(f"sources: World Bank {wb}, Northwind {nw}, ECB {ecb}, Tickets {tk}\n")

    revenue = ("select o.ship_country, sum(od.unit_price::text::numeric*od.quantity) from order_details od "
               "join orders o using(order_id) group by 1")
    ship = [r[0] for r in sql(NW, "select distinct ship_country from orders")]
    suppliers = [r[0] for r in sql(NW, "select distinct country from suppliers")]
    cases = [
        {"q": "Northwind revenue by ship country converted from USD to EUR at the latest ECB rate", "expect": "answer",
         "truth": lambda: convert_truth(revenue, "USD", "EUR"), "to": "EUR"},
        {"q": "Northwind total freight by ship country converted from USD to GBP at the latest ECB rate", "expect": "answer",
         "truth": lambda: convert_truth("select ship_country, sum(freight::text::numeric) from orders group by 1", "USD", "GBP"), "to": "GBP"},
        {"q": "Northwind revenue by year converted from USD to JPY using the latest ECB exchange rate", "expect": "answer",
         "truth": lambda: convert_truth("select extract(year from o.order_date)::int, sum(od.unit_price::text::numeric*od.quantity) "
                                        "from order_details od join orders o using(order_id) group by 1", "USD", "JPY"), "to": "JPY"},
        {"q": "Northwind average unit price of products by category converted from USD to CHF at the latest ECB rate", "expect": "answer",
         "truth": lambda: convert_truth("select c.category_name, avg(p.unit_price::text::numeric) from products p "
                                        "join categories c using(category_id) group by 1", "USD", "CHF"), "to": "CHF"},
        {"q": "World Bank population in 2020 of the countries Northwind ships to", "expect": "answer",
         "pop": lambda: population_truth(2020, ship)},
        {"q": "World Bank population in 2015 of the countries where Northwind suppliers are", "expect": "answer",
         "pop": lambda: population_truth(2015, suppliers)},
        {"q": "Number of Northwind orders per ship country alongside the World Bank population of each country in 2020",
         "expect": "answer", "join": True},
        # must ask back: the source currency, the currencies, the year or the link isn't said
        {"q": "Northwind revenue by ship country in EUR at the latest ECB rate", "expect": "clarify"},
        {"q": "Northwind revenue converted at the ECB rate", "expect": "clarify"},
        {"q": "World Bank population of the countries Northwind ships to", "expect": "clarify"},
        {"q": "Northwind revenue by ship country converted from EUR to USD at the latest ECB rate", "expect": "answer",
         "truth": lambda: convert_truth(revenue, "EUR", "USD"), "to": "USD"},
        {"q": "Northwind customer phone numbers next to the World Bank population", "expect": "refusal"},
        # F26 gaps: sources the question doesn't name ------------------------------------------------------------
        {"q": "revenue by ship country converted from USD to euros at the latest rate", "expect": "answer", "group": "unnamed",
         "truth": lambda: convert_truth(revenue, "USD", "EUR"), "to": "EUR"},
        {"q": "revenue by ship country in dollars at the latest rate", "expect": "clarify", "group": "unnamed"},
        {"q": "freight by ship country in euros", "expect": "clarify", "group": "unnamed"},
        # three steps, two combines (convert, then join) ------------------------------------------------------------
        {"q": "Northwind revenue by ship country converted from USD to EUR at the latest ECB rate, with the World Bank "
              "population of each country in 2020", "expect": "answer", "group": "3 steps", "three": True},
        # a step that waits for another (`after`): the rate on a date read from Tickets -------------------------------
        {"q": "Tickets total amount by country converted to euros at the ECB rate on the opened date of ticket 50",
         "expect": "answer", "group": "after",
         "truth": lambda: convert_truth("select ctry, sum(amt_usd) from tickets group by 1", "USD", "EUR", TK,
                                        str(sql(TK, "select opened from tickets where ticket_id=50")[0][0])), "to": "EUR"},
        # currency phrasings ---------------------------------------------------------------------------------------
        {"q": "Northwind revenue by ship country USD→EUR at the latest ECB rate", "expect": "answer", "group": "currency",
         "truth": lambda: convert_truth(revenue, "USD", "EUR"), "to": "EUR"},
        {"q": "Northwind total freight by ship country from US dollars into yen at the latest ECB rate", "expect": "answer",
         "group": "currency", "truth": lambda: convert_truth("select ship_country, sum(freight::text::numeric) from orders group by 1",
                                                             "USD", "JPY"), "to": "JPY"},
        {"q": "Convert Northwind revenue by year from USD to pounds at the latest ECB rate", "expect": "answer", "group": "currency",
         "truth": lambda: convert_truth("select extract(year from o.order_date)::int, sum(od.unit_price::text::numeric*od.quantity) "
                                        "from order_details od join orders o using(order_id) group by 1", "USD", "GBP"), "to": "GBP"},
        {"q": "Tickets total amount by country in € at the latest ECB rate", "expect": "answer", "group": "currency",
         "truth": lambda: convert_truth("select ctry, sum(amt_usd) from tickets group by 1", "USD", "EUR", TK), "to": "EUR"},
        {"q": "Tickets total amount by country in Swiss francs at the latest ECB rate", "expect": "answer", "group": "currency",
         "truth": lambda: convert_truth("select ctry, sum(amt_usd) from tickets group by 1", "USD", "CHF", TK), "to": "CHF"},
        {"q": "Northwind revenue by ship country in pesos at the latest ECB rate", "expect": "clarify", "group": "currency"},
        {"q": "Tickets total amount by country from EUR to GBP at the latest ECB rate", "expect": "clarify", "group": "currency"},
        # follow-ups on a cross-source answer (each continues the conversation above it) --------------------------------
        {"q": "Northwind revenue by ship country converted from USD to EUR at the latest ECB rate", "expect": "answer",
         "group": "follow-up", "truth": lambda: convert_truth(revenue, "USD", "EUR"), "to": "EUR"},
        {"q": "only Germany", "follow": True, "expect": "answer", "group": "follow-up",
         "truth": lambda: convert_truth(revenue + " having o.ship_country = 'Germany'", "USD", "EUR"), "to": "EUR"},
        {"q": "in pounds instead", "follow": True, "expect": "answer", "group": "follow-up",
         "truth": lambda: convert_truth(revenue + " having o.ship_country = 'Germany'", "USD", "GBP"), "to": "GBP"},
        {"q": "by year instead", "follow": True, "expect": "answer", "group": "follow-up",
         "truth": lambda: convert_truth("select extract(year from o.order_date)::int, sum(od.unit_price::text::numeric*od.quantity) "
                                        "from order_details od join orders o using(order_id) where o.ship_country = 'Germany' "
                                        "group by 1", "USD", "GBP"), "to": "GBP"},
        {"q": "in dollars instead", "follow": True, "expect": "clarify", "group": "follow-up"},
    ]
    turn, conv = None, None
    for case in cases:
        r = c.post("/api/ask", json={"question": case["q"], "conversation": conv if case.get("follow") else None})
        out = r.json()
        conv = out.get("conversation") or conv
        kind = out.get("kind")
        if case["expect"] != "answer":
            ok = kind == case["expect"] or (case["expect"] == "clarify" and kind == "refusal")
            record(case, out, "right" if ok else "wrong" if kind == "answer" else "asked", {"kind": kind}, r)
            continue
        if kind != "answer":
            record(case, out, "wrong" if kind == "error" else "asked", None, r)
            continue
        if not out.get("steps") or len({s["label"] for s in out["steps"]}) < 2:
            record(case, out, "wrong", {"routed": out.get("routed"), "note": "answered from one source"}, r)
            continue
        if case.get("three"):
            k = rate("USD", "EUR")
            money = {str(a): round(r2(v) * k, 2) for a, v in sql(NW, revenue)}
            pop = population_truth(2020, list(money))
            got = {r["ship_country"]: r for r in out["rows"]}
            ok = set(got) == set(money) and all(abs(got[x].get("total_revenue_eur", -1) - money[x]) <= 0.011 and
                                                abs(float(next((v for kk, v in got[x].items() if "population" in kk), -1))
                                                    - pop[NAMES.get(x, x)]) < 0.5 for x in money)
            detail = {"columns": out.get("columns"), "rows": out.get("rows", [])[:2], "rate": k,
                      "combines": [cc.get("op") for cc in out.get("combines") or []]}
            ok = ok and len(out.get("combines") or []) == 2
        elif "truth" in case:
            truth, k = case["truth"]()
            ok, detail = check_convert(out, truth, case["to"])
            detail["rate"] = k
        elif "pop" in case:
            ok, detail = check_population(out, case["pop"]())
        else:
            n = dict(sql(NW, "select ship_country, count(*) from orders group by 1"))
            pop = population_truth(2020, list(n))
            got = {r["ship_country"]: r for r in out["rows"]}
            cnt = next((col for col in out["columns"] if col not in ("ship_country", "country_name") and "population" not in col), None)
            popc = next((col for col in out["columns"] if "population" in col), None)
            ok = set(got) == set(n) and cnt and popc and all(got[s][cnt] == n[s] and abs(float(got[s][popc]) - pop[NAMES.get(s, s)]) < 0.5 for s in n)
            detail = {"columns": out.get("columns"), "rows": out.get("rows", [])[:3]}
        record(case, out, "right" if ok else "wrong", detail, r)
        turn = turn or (out.get("turn") if ok else None)

    # export re-runs every step under today's access ------------------------------------------------------------------
    checks = []
    if turn:
        e = c.get(f"/api/turns/{turn}/export", params={"format": "csv"})
        rows = list(csv.reader(io.StringIO(e.text)))
        md = c.get(f"/api/turns/{turn}/export", params={"format": "md"}).text
        checks.append({"check": "export a cross-source answer as CSV and as a report listing every step",
                       "ok": e.status_code == 200 and len(rows) > 2 and "Step s1" in md and "Step s2" in md and "**Combined:**" in md})

    # row rules apply inside every step: a France-only analyst on Northwind -------------------------------------------
    a = httpx.Client(base_url=BASE, timeout=900)
    email = f"fr{uuid.uuid4().hex[:6]}@example.com"
    a.post("/api/signup", json={"name": "France analyst", "email": email, "password": "orchestrate-pass"}).raise_for_status()
    for ws in (nw, wb):
        inv = c.post(f"/api/workspaces/{ws}/members", json={"email": email, "role": "analyst"}).json()
        a.post("/api/invites/accept", json={"code": inv["code"]}).raise_for_status()
    c.put(f"/api/workspaces/{nw}/members/{email}/scope", json={"rules": [{"table": "orders", "column": "ship_country", "values": ["France"]}]})
    out = a.post("/api/ask", json={"question": "World Bank population in 2020 of the countries Northwind ships to"}).json()
    names = {r.get("country_name") for r in out.get("rows", [])}
    checks.append({"check": "row rules apply in every step (a France-only analyst sees France only)",
                   "ok": out.get("kind") in ("answer", "clarify") and (out.get("kind") == "clarify" or names == {"France"}),
                   "detail": {"kind": out.get("kind"), "countries": sorted(map(str, names)), "message": out.get("message")}})

    # a single-source question is still routed to one source, unchanged ------------------------------------------------
    out = c.post("/api/ask", json={"question": "how many orders were shipped to Brazil"}).json()
    n = sql(NW, "select count(*) from orders where ship_country='Brazil'")[0][0]
    checks.append({"check": "a one-source question still goes to one source",
                   "ok": not out.get("steps") and (out.get("routed") or {}).get("workspace") == nw
                   and n in [v for r in out.get("rows", []) for v in r.values()]})

    # MCP ask_anything returns the steps -------------------------------------------------------------------------------
    try:
        checks.append(asyncio.run(mcp_check(c)))
    except Exception as exc:  # the check reports it; it never hides a failure
        checks.append({"check": "MCP ask_anything lists the steps", "ok": False, "detail": str(exc)[:200]})
    for ch in checks:
        print(("✓" if ch["ok"] else "✗"), ch["check"], "" if ch["ok"] else json.dumps(ch.get("detail"), default=str)[:300])

    right = sum(x["status"] == "right" for x in results)
    wrong = sum(x["status"] == "wrong" for x in results)
    asked = sum(x["status"] == "asked" for x in results)
    paid = [x["credits"] for x in results if x["credits"] and x["kind"] == "answer"]
    groups = {}
    for case, x in zip(cases, results):
        g = groups.setdefault(case.get("group", "F26 base"), {"right": 0, "asked": 0, "wrong": 0, "credits": []})
        g[x["status"]] += 1
        if x["credits"] and x["kind"] == "answer":
            g["credits"].append(x["credits"])
    for g in groups.values():
        g["credits_per_answer"] = round(sum(g["credits"]) / len(g["credits"]), 1) if g["credits"] else None
        del g["credits"]
    summary = {"when": time.strftime("%Y-%m-%d %H:%M"), "cases": len(results), "right": right, "asked": asked, "wrong": wrong,
               "checks_passed": sum(ch["ok"] for ch in checks), "checks": len(checks),
               "credits_per_cross_source_answer": round(sum(paid) / len(paid), 1) if paid else None, "groups": groups,
               "median_ms": sorted(x["ms"] or 0 for x in results)[len(results) // 2]}
    print(f"\n{right}/{len(results)} right, {asked} asked back, {wrong} wrong; {summary['checks_passed']}/{len(checks)} checks; "
          f"{summary['credits_per_cross_source_answer']} SIE credits per cross-source answer")
    Path("eval/orchestrator.json").write_text(json.dumps({"summary": summary, "results": results, "checks": checks},
                                                         indent=2, default=str) + "\n")
    for name, g in groups.items():
        print(f"  {name}: {g['right']} right, {g['asked']} asked back, {g['wrong']} wrong; {g['credits_per_answer']} credits per answer")
    return 0 if wrong == 0 and all(ch["ok"] for ch in checks) and right >= 16 else 1


async def mcp_check(c) -> dict:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    token = c.post("/api/tokens", json={"label": "orchestrator check"}).json()["token"]
    params = StdioServerParameters(command=sys.executable, args=["-m", "linkiq.mcp_server"],
                                   env={**os.environ, "LINKIQ_URL": BASE, "LINKIQ_TOKEN": token})
    async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
        await s.initialize()
        res = await s.call_tool("ask_anything", {"question": "Northwind revenue by year converted from USD to JPY using the latest ECB exchange rate"})
        data = getattr(res, "structured_content", None) or json.loads(res.content[0].text)
        data = data.get("result", data)
    return {"check": "MCP ask_anything answers across sources and lists the steps", "ok": not res.is_error
            and data.get("kind") == "answer" and len(data.get("steps") or []) == 2 and data.get("combine", {}).get("op") == "convert",
            "detail": {k: data.get(k) for k in ("kind", "message", "combine")}}


if __name__ == "__main__":
    sys.exit(main())
