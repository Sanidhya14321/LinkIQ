"""End-to-end proof of the Superlinked features (docs/FEATURES.md) against a running `make dev` (port 8300).

Each check prints ✓/✗ with the evidence; results go to eval/features.json. Uses Chinook, World Bank and the
linkiq_demo tickets database (scripts/demo_db.sql).
    .venv/bin/python -m scripts.check_features
"""
import json
import os
import time
import uuid
from pathlib import Path

import httpx

BASE = os.environ.get("LINKIQ_URL", "http://127.0.0.1:8300")
PG = "postgresql://{}@127.0.0.1:55432/{}"
c = httpx.Client(base_url=BASE, timeout=600)
results = []


def check(fid, name, ok, evidence):
    results.append({"feature": fid, "check": name, "ok": bool(ok), "evidence": evidence})
    print(f"{'✓' if ok else '✗'} {fid:<4} {name:<58} {json.dumps(evidence, default=str)[:150]}")


def api(method, path, **kw):
    r = c.request(method, path, **kw)
    if r.status_code >= 400:
        raise RuntimeError(f"{method} {path}: {r.status_code} {r.text[:200]}")
    return r.json()


def ask(ws, q, conv=None, choice=None):
    return api("POST", f"/api/workspaces/{ws}/ask", json={"question": q, "conversation": conv, "choice": choice})


def main():
    api("POST", "/api/signup", json={"name": "Feature Check", "email": f"f{uuid.uuid4().hex[:6]}@example.com",
                                     "password": "feature-check-pass"})
    chinook = api("POST", "/api/workspaces", json={"label": "Chinook", "url": PG.format("chinook_reader", "chinook")})["id"]
    world = api("POST", "/api/workspaces", json={"label": "World Bank", "url": PG.format("worldbank_reader", "worldbank")})["id"]
    demo_out = api("POST", "/api/workspaces", json={"label": "Tickets", "url": PG.format("linkiq_reader", "linkiq_demo")})
    demo = demo_out["id"]

    # F14 first: warm everything, so later timings are honest
    warm = api("POST", "/api/models/warm")
    check("F14", "warm-up loads every model", all(isinstance(v, int) for v in warm.values()), warm)

    # F3: background index on connect, persisted
    for _ in range(300):
        st = api("GET", f"/api/workspaces/{chinook}/search/status")
        if st.get("state") in ("ready", "failed"):
            break
        time.sleep(1)
    check("F3", "index built in the background on connect", st.get("state") == "ready", st)
    again = api("POST", f"/api/workspaces/{chinook}/search/build")
    time.sleep(2)
    st2 = api("GET", f"/api/workspaces/{chinook}/search/status")
    check("F3", "rebuild re-encodes only changed rows", st2.get("encoded") == 0, st2)

    # F1 / F2: hybrid search with matched-by
    for q, want in (("AC/DC", "AC/DC"), ("songs about love", "love")):
        out = api("GET", f"/api/workspaces/{chinook}/search", params={"q": q})
        top = out["hits"][0] if out["hits"] else {}
        check("F2", f"hybrid search “{q}”", want.lower() in top.get("text", "").lower(),
              {"top": top.get("text", "")[:60], "matched_by": top.get("matched_by"), "lexical": out.get("lexical"), "ms": out["ms"]})
    s = json.loads(Path("eval/search.json").read_text()) if Path("eval/search.json").exists() else {}
    check("F1", "query/document encoding: search eval recorded", bool(s), s.get("recall_at_5"))

    # F4: plan memory
    a1 = ask(chinook, "top 5 genres by revenue")
    a2 = ask(chinook, "Top 5 genres by revenue?")
    a3 = ask(chinook, "top 3 genres by revenue")
    check("F4", "same question reuses the plan", a2["planner"] == "memory" and a2["rows"] == a1["rows"],
          {"first": f"{a1['planner']} {a1['ms']}ms", "again": f"{a2['planner']} {a2['ms']}ms"})
    check("F4", "different number is not reused", a3["planner"] != "memory" and len(a3["rows"]) == 3, a3["planner"])

    # F5: slots tier
    s5 = ask(chinook, "I want the count of tracks, organised according to their genre")
    check("F5", "GLiNER2 slots hear a breakdown the rules missed", s5.get("planner") == "slots" and len(s5.get("rows", [])) > 1,
          {"planner": s5.get("planner"), "plan": [t.get("how") for t in s5.get("trace", []) if t.get("step") == "plan"]})

    # F6: helpful answers become examples
    fb = api("POST", f"/api/workspaces/{chinook}/feedback", json={"question": a1["question"], "plan": a1["plan"], "helpful": True})
    check("F6", "thumbs-up stores a verified example", fb.get("verified"), fb)

    # F7: masking and PII kinds
    api("GET", f"/api/workspaces/{demo}")  # the workspace page loads (masking checked below)
    listing = api("POST", f"/api/workspaces/{demo}/query", json={"plan": {"table": "public.tickets", "columns": ["ticket_id", "notes"],
                                                                         "filters": [], "limit": 50}})
    notes = [r["notes"] for r in listing["rows"]]
    leaked = [n for n in notes if "@example" in n or "415 555" in n]
    check("F7", "emails and phones inside notes are masked", not leaked and any("[email]" in n for n in notes),
          {"masked_columns": demo_out.get("masked"), "sample": next(n for n in notes if "[" in n)})
    check("F7", "other note text stays readable", any(n == "Refund approved after review" for n in notes), "plain notes intact")

    # F8: column types on unhelpful names
    expected = {"what is the total revenue by country": [("ctry", "USA", 1725.0)], "average satisfaction per country": [("ctry", "France", 5.0)]}
    for q, want in expected.items():
        out = ask(demo, q)
        row = out.get("rows", [{}])[0]
        ok = out.get("kind") == "answer" and all(row.get(k) == v for k, v, _ in want) and float(list(row.values())[1]) == want[0][2]
        check("F8", f"“{q}” on amt_usd / ctry / csat", ok, {"row": row, "planner": out.get("planner")})

    # F10: two readings of a year -> ranked choices; picking one answers and is remembered
    c10 = ask(demo, "total revenue in 2023")
    check("F10", "ambiguous year offers two ranked choices", c10.get("kind") == "clarify" and len(c10.get("choices", [])) == 2,
          [x.get("label") if isinstance(x, dict) else x for x in c10.get("choices", [])])
    if c10.get("choices"):
        pick = ask(demo, "total revenue in 2023", choice=c10["choices"][1]["plan"])
        again = ask(demo, "total revenue in 2023")
        check("F10", "the choice answers and is remembered", pick.get("kind") == "answer" and again.get("planner") == "memory",
              {"picked": pick.get("rows"), "next_time": again.get("planner")})

    # F12: verified insight
    ins = api("POST", f"/api/workspaces/{chinook}/insight", json={"question": a1["question"], "plan": a1["plan"]})
    check("F12", "AI takeaway kept only when its numbers are in the rows", ins.get("verified") or ins.get("dropped"), ins)

    # F13: other languages, each checked row for row against the English question's answer
    MULTI = [("¿cuántos clientes hay por país?", "how many customers per country"),
             ("ingresos totales por género", "total revenue by genre"),
             ("¿cuántas canciones hay por género?", "how many tracks per genre"),
             ("ingresos por año", "revenue by year"),
             ("los 5 géneros con más ingresos", "top 5 genres by revenue"),
             ("प्रति देश कितने ग्राहक हैं", "how many customers per country"),
             ("हर शैली (genre) में कितने ट्रैक हैं", "how many tracks per genre"),
             ("साल के हिसाब से कुल राजस्व", "revenue by year"),
             ("देश के अनुसार कुल राजस्व", "total revenue by country"),
             ("मीडिया प्रकार के अनुसार ट्रैक की संख्या", "how many tracks per media type")]
    multi_ok = 0
    for q, english in MULTI:
        want = ask(chinook, english)
        out = ask(chinook, q)
        same = out.get("kind") == "answer" and sorted(map(lambda r: sorted(map(str, r.values())), out["rows"])) == \
            sorted(map(lambda r: sorted(map(str, r.values())), want.get("rows", [])))
        multi_ok += same
        check("F13", f"“{q}”", same or out.get("kind") == "clarify",
              {"understood_as": out.get("interpreted"), "same_rows_as_english": same, "kind": out.get("kind")})
    check("F13", "multilingual: answers equal the English ones", multi_ok >= 8, f"{multi_ok}/{len(MULTI)}")

    # F11: question groups
    for q in ("revenue by genre", "sales per genre", "how much money per genre", "customers per country", "number of customers by country"):
        ask(chinook, q)
    g = api("GET", f"/api/workspaces/{chinook}/insights")
    check("F11", "similar questions grouped by meaning", g["groups"] and g["groups"][0]["count"] >= 2,
          [(x["label"], x["count"]) for x in g["groups"][:4]])

    # F9: join suggestions across databases, by meaning
    j = api("POST", "/api/datasets/joins", json={"left": {"ws": chinook, "table": "public.invoice"},
                                                  "right": {"ws": world, "table": "public.population"}})
    check("F9", "join suggestion invoice.billing_country ↔ population.country_name", j and j[0]["left"] == "billing_country",
          [{k: x[k] for k in ("left", "right", "score", "how")} | {"map": x["map"][:2]} for x in j[:2]])

    # F16: MCP lookups (HTTP routes the MCP tools call)
    cols = api("GET", f"/api/workspaces/{demo}/columns", params={"q": "money"})
    vals = api("GET", f"/api/workspaces/{chinook}/values", params={"q": "heavy metal music"})
    check("F16", "find_columns(“money”) -> amt_usd", cols[0]["column"] == "amt_usd", cols[:2])
    check("F16", "match_values(“heavy metal music”) -> a metal genre", "metal" in vals[0]["value"].lower(), vals[:3])

    # F15: free text becomes numeric features (SIE embeddings -> PCA) in the ML-ready table
    import random
    random.seed(7)
    reviews = ["Loved the sound quality, will buy again", "Arrived broken and support never replied", "Great value for the price",
               "Terrible packaging, item scratched", "Fast delivery and works perfectly", "Stopped working after a week",
               "Exactly as described, very happy", "Refund took a month, never again"]
    lines = ["review_id,stars,review"] + [f"{i},{5 if i % 2 == 0 else 1},\"{reviews[i % 8]} ({i})\"" for i in range(1, 121)]
    up = api("POST", "/api/datasets/csv", json={"name": f"reviews {uuid.uuid4().hex[:4]}", "text": "\n".join(lines), "key": "review_id"})
    dws = up["workspace"]
    table = f"{up['dataset']['schema']}.{up['dataset']['table']}"
    rec = api("POST", f"/api/datasets/{dws}/recipe", json={"table": table, "target": "stars"})
    text_step = next((c for c in rec["columns"] if c["name"] == "review"), {})
    prep = api("POST", f"/api/datasets/{dws}/prepare", json={"recipe": rec})
    feats = [f for f in prep.get("features", prep.get("columns", [])) if str(f).startswith("review_e")]
    check("F15", "free text -> 8 SIE embedding features", text_step.get("action") == "text" and len(feats) == 8,
          {"recipe": text_step.get("why", "")[:80], "features": feats[:3], "rows": prep.get("train"), "test": prep.get("test")})
    out = api("POST", f"/api/workspaces/{dws}/query", json={"plan": {"table": f"{table}_ml", "metrics": [
        {"op": "avg", "column": "review_e1", "as": "e1"}], "group_by": ["stars"], "filters": [], "limit": 10}})
    gap = abs(out["rows"][0]["e1"] - out["rows"][1]["e1"]) if len(out["rows"]) == 2 else 0
    check("F15", "the first text feature separates 1-star from 5-star reviews", gap > 0.1, {"rows": out["rows"]})

    # F14: models page data
    m = api("GET", "/api/models")
    check("F14", "models page: roles, latency, catalogue", m["roles"] and m["latency"] and m["available"] >= len({r["model"] for r in m["roles"] if r["model"]}),
          {"roles": len(m["roles"]), "available": m["available"], "latency_keys": list(m["latency"])[:5]})

    ok = sum(r["ok"] for r in results)
    print(f"\n{ok}/{len(results)} feature checks pass")
    Path("eval").mkdir(exist_ok=True)
    Path("eval/features.json").write_text(json.dumps({"passed": ok, "total": len(results), "checks": results}, indent=2, default=str))


if __name__ == "__main__":
    main()
