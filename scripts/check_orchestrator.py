"""F26: one answer from several sources, on Wayfare's real data and a live public API, checked against ground truth.
    .venv/bin/python -m scripts.check_orchestrator      (needs `make travel-data`, `make dev`, internet)

Sources, all real: Flights and Stays (Postgres) and the European Central Bank's exchange rates (Frankfurter, OpenAPI
over HTTPS). Ground truth comes from SQL on the same databases and from calling the API directly. Questions that can't
be answered without guessing (no target currency, a source currency that contradicts the column) must ask back. A wrong
answer fails the run. Writes eval/orchestrator.json with every case, its steps and its Superlinked SIE cost.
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
FL = "postgresql://flights_reader@127.0.0.1:55432/flights"
ST = "postgresql://stays_reader@127.0.0.1:55432/stays"
ECB = "https://api.frankfurter.dev/v1"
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
def convert_truth(query, frm, to, db=ST, date="latest"):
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


def keyed_truth(db, query):
    return {str(k): v for k, v in sql(db, query)}


def check_keyed(out, truth):
    """Rows keyed by their first column, with a count column matching the truth exactly."""
    cols = out.get("columns") or []
    key = cols[0] if cols else None
    cnt = next((c for c in cols[1:] if isinstance((out.get("rows") or [{}])[0].get(c), int)), None)
    got = {str(r[key]): r[cnt] for r in out.get("rows") or []} if key and cnt else {}
    return got == truth, {"got": got, "truth": truth, "columns": cols}


def main() -> int:
    c = httpx.Client(base_url=BASE, timeout=900)
    c.post("/api/signup", json={"name": "Orchestrator", "email": f"o{uuid.uuid4().hex[:6]}@example.com", "password": "orchestrate-pass"}).raise_for_status()
    fl = c.post("/api/workspaces", json={"label": "Flights", "url": FL}).json()["id"]
    st = c.post("/api/workspaces", json={"label": "Stays", "url": ST}).json()["id"]
    ecb = c.post("/api/systems", json={"label": "ECB exchange rates", "kind": "openapi", "url": f"{ECB}/openapi.json"}).json()["id"]
    print(f"sources: Flights {fl}, Stays {st}, ECB {ecb}\n")

    avg_city = "select city, avg(price_eur) from listings group by 1"
    avg_room = "select room_type, avg(price_eur) from listings group by 1"
    review = sql(ST, "select review_id, review_date from reviews where review_date = '2024-03-15' order by review_id limit 1")[0]
    cases = [
        {"q": "Stays average price by city converted from EUR to USD at the latest ECB rate", "expect": "answer",
         "truth": lambda: convert_truth(avg_city, "EUR", "USD"), "to": "USD"},
        {"q": "Stays maximum price by room type converted from EUR to GBP at the latest ECB rate", "expect": "answer",
         "truth": lambda: convert_truth("select room_type, max(price_eur) from listings group by 1", "EUR", "GBP"), "to": "GBP"},
        {"q": "Stays total price by city converted from EUR to CHF at the latest ECB rate", "expect": "answer",
         "truth": lambda: convert_truth("select city, sum(price_eur) from listings group by 1", "EUR", "CHF"), "to": "CHF"},
        {"q": "Stays average price by room type converted from EUR to JPY using the latest ECB exchange rate", "expect": "answer",
         "truth": lambda: convert_truth(avg_room, "EUR", "JPY"), "to": "JPY"},
        {"q": "number of Flights routes per destination for the Stays cities' airport codes", "expect": "answer",
         "keyed": lambda: keyed_truth(FL, "select destination, count(*) from routes where destination in ('LIS','OPO','BCN') group by 1")},
        {"q": "number of Flights airports per country for the Stays cities' country codes", "expect": "answer",
         "keyed": lambda: keyed_truth(FL, "select country_code, count(*) from airports where country_code in ('PT','ES') group by 1")},
        # must ask back: the target currency isn't said, or the source currency contradicts the column (price_eur)
        {"q": "Stays average price by city converted at the ECB rate", "expect": "clarify"},
        {"q": "Stays average price by city converted from USD to EUR at the latest ECB rate", "expect": "clarify"},
        {"q": "Stays host names next to the Flights airports", "expect": "refusal"},
        # sources the question doesn't name ------------------------------------------------------------------------
        {"q": "average price by city converted from EUR to dollars at the latest rate", "expect": "answer", "group": "unnamed",
         "truth": lambda: convert_truth(avg_city, "EUR", "USD"), "to": "USD"},
        # a step that waits for another (`after`): the rate on a date read from Stays ---------------------------------
        {"q": f"Stays average price by city converted to US dollars at the ECB rate on the review date of review {review[0]}",
         "expect": "answer", "group": "after", "truth": lambda: convert_truth(avg_city, "EUR", "USD", ST, str(review[1])), "to": "USD"},
        # currency phrasings ---------------------------------------------------------------------------------------
        {"q": "Stays average price by city EUR→USD at the latest ECB rate", "expect": "answer", "group": "currency",
         "truth": lambda: convert_truth(avg_city, "EUR", "USD"), "to": "USD"},
        {"q": "Stays average price by city in US dollars at the latest ECB rate", "expect": "answer", "group": "currency",
         "truth": lambda: convert_truth(avg_city, "EUR", "USD"), "to": "USD"},
        {"q": "Stays average price by room type in pounds at the latest ECB rate", "expect": "answer", "group": "currency",
         "truth": lambda: convert_truth(avg_room, "EUR", "GBP"), "to": "GBP"},
        {"q": "Stays average price by city in Swiss francs at the latest ECB rate", "expect": "answer", "group": "currency",
         "truth": lambda: convert_truth(avg_city, "EUR", "CHF"), "to": "CHF"},
        {"q": "Stays average price by city in pesos at the latest ECB rate", "expect": "clarify", "group": "currency"},
        # follow-ups on a cross-source answer (each continues the conversation above it) --------------------------------
        {"q": "Stays average price by city converted from EUR to USD at the latest ECB rate", "expect": "answer",
         "group": "follow-up", "truth": lambda: convert_truth(avg_city, "EUR", "USD"), "to": "USD"},
        {"q": "only Porto", "follow": True, "expect": "answer", "group": "follow-up",
         "truth": lambda: convert_truth(avg_city + " having city = 'Porto'", "EUR", "USD"), "to": "USD"},
        {"q": "in pounds instead", "follow": True, "expect": "answer", "group": "follow-up",
         "truth": lambda: convert_truth(avg_city + " having city = 'Porto'", "EUR", "GBP"), "to": "GBP"},
        {"q": "by room type instead", "follow": True, "expect": "answer", "group": "follow-up",
         "truth": lambda: convert_truth("select room_type, avg(price_eur) from listings where city = 'Porto' group by 1", "EUR", "GBP"), "to": "GBP"},
        {"q": "in pesos instead", "follow": True, "expect": "clarify", "group": "follow-up"},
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
        if "truth" in case:
            truth, k = case["truth"]()
            ok, detail = check_convert(out, truth, case["to"])
            detail["rate"] = k
        else:
            ok, detail = check_keyed(out, case["keyed"]())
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

    # row rules apply inside every step: a Porto-only analyst on Stays ------------------------------------------------
    a = httpx.Client(base_url=BASE, timeout=900)
    email = f"po{uuid.uuid4().hex[:6]}@example.com"
    a.post("/api/signup", json={"name": "Porto analyst", "email": email, "password": "orchestrate-pass"}).raise_for_status()
    inv = c.post(f"/api/workspaces/{st}/members", json={"email": email, "role": "analyst"}).json()
    a.post("/api/invites/accept", json={"code": inv["code"]}).raise_for_status()
    a.post("/api/systems", json={"label": "ECB exchange rates", "kind": "openapi", "url": f"{ECB}/openapi.json"}).raise_for_status()
    c.put(f"/api/workspaces/{st}/members/{email}/scope", json={"rules": [{"table": "public.cities", "column": "city", "values": ["Porto"]}]})
    out = a.post("/api/ask", json={"question": "Stays average price by city converted from EUR to USD at the latest ECB rate"}).json()
    names = {r.get("city") for r in out.get("rows", [])}
    checks.append({"check": "row rules apply in every step (a Porto-only analyst sees Porto only)",
                   "ok": out.get("kind") in ("answer", "clarify") and (out.get("kind") == "clarify" or names == {"Porto"}),
                   "detail": {"kind": out.get("kind"), "cities": sorted(map(str, names)), "message": out.get("message")}})

    # a single-source question is still routed to one source, unchanged ------------------------------------------------
    out = c.post("/api/ask", json={"question": "how many listings with more than 4 bedrooms"}).json()
    n = sql(ST, "select count(*) from listings where bedrooms > 4")[0][0]
    checks.append({"check": "a one-source question still goes to one source",
                   "ok": not out.get("steps") and (out.get("routed") or {}).get("workspace") == st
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
    return 0 if wrong == 0 and all(ch["ok"] for ch in checks) and right >= 14 else 1


async def mcp_check(c) -> dict:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    token = c.post("/api/tokens", json={"label": "orchestrator check"}).json()["token"]
    params = StdioServerParameters(command=sys.executable, args=["-m", "linkiq.mcp_server"],
                                   env={**os.environ, "LINKIQ_URL": BASE, "LINKIQ_TOKEN": token})
    async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
        await s.initialize()
        res = await s.call_tool("ask_anything", {"question": "Stays average price by room type converted from EUR to JPY using the latest ECB exchange rate"})
        data = getattr(res, "structured_content", None) or json.loads(res.content[0].text)
        data = data.get("result", data)
    return {"check": "MCP ask_anything answers across sources and lists the steps", "ok": not res.is_error
            and data.get("kind") == "answer" and len(data.get("steps") or []) == 2 and data.get("combine", {}).get("op") == "convert",
            "detail": {k: data.get(k) for k in ("kind", "message", "combine")}}


if __name__ == "__main__":
    sys.exit(main())
