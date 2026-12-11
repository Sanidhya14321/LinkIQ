"""F27 end to end: LinkIQ adapts to each source. Runs the whole service in-process with a throwaway state folder.

1. Self-test on Chinook, World Bank and Northwind: questions generated from each schema, asked through the real
   planner, rows compared with the constructed plan's rows. Scores (right / asked back / wrong) and SIE cost.
2. No wrong pair is stored: every stored self-test example is re-run, both plans, and must give the same rows; no
   question whose rows differed is anywhere in plan memory.
3. A glossary term changes and fixes an answer: questions that use a team's own word ("long tracks", "active
   products") are wrong or asked back before the owner defines it, and match hand-written SQL after.
4. Learning from use: a clarification choice and a thumbs-up are recorded with who taught them; a reused phrasing
   is recorded; the owner removes an item.
5. Held-out Northwind (scripts/check_northwind.py cases): accuracy on a fresh workspace vs a self-tested one. It must
   not drop, and the self-tested one must have 0 wrong answers.
Writes eval/adapt.json.

    make check-adapt     # needs local Postgres (chinook_reader, worldbank_reader, northwind_reader); SIE optional
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path

import psycopg

from linkiq.adapt import same_rows
from linkiq.auth import Auth
from linkiq.query import compile_plan, run
from linkiq.service import Service
from linkiq.sie import FEATURE, SIE, SPENT
from linkiq.store import Store
from linkiq.workspaces import Workspaces
from scripts.check_northwind import CASES as NW_A
from scripts.check_northwind import CASES_B as NW_B
from scripts.check_northwind import NORTHWIND
from scripts.check_real import CHINOOK, PG, WORLDBANK, same

SOURCES = {"chinook": ("Chinook", CHINOOK), "worldbank": ("World Bank", WORLDBANK), "northwind": ("Northwind", NORTHWIND)}

# (source, question, the owner's glossary entry, ground-truth SQL): words a team uses that no column is named after
GLOSSARY_CASES = [
    ("chinook", "how many long tracks per genre",
     {"term": "long track", "kind": "filter", "note": "Over five minutes.",
      "definition": {"table": "track", "column": "milliseconds", "op": ">", "value": 300000}},
     "select g.name, count(*) from track t join genre g using(genre_id) where milliseconds > 300000 group by 1 order by 2 desc"),
    ("northwind", "how many active products per category",
     {"term": "active", "kind": "filter", "note": "Still sold.",
      "definition": {"table": "products", "column": "discontinued", "op": "=", "value": 0}},
     "select c.category_name, count(*) from products p join categories c using(category_id) where discontinued = 0 group by 1 order by 2 desc"),
]


def truth(db: str, sql: str) -> list[tuple]:
    with psycopg.connect(PG + db) as conn:
        return conn.execute(sql).fetchall()


def northwind_pass(svc: Service, who, ws: str) -> dict:
    results, conv = [], None
    for question, sql, how in [*NW_A, *NW_B]:
        follow = question.startswith("+ ")
        answer = svc.ask(who, ws, question[2:] if follow else question, conv if follow else None)
        conv = answer["conversation"]
        ok, note = same(answer, truth("northwind", sql) if sql else [], how)
        results.append({"question": question, "ok": ok, "kind": answer.get("kind"), "planner": answer.get("planner"), "note": note})
    wrong = [r["question"] for r in results if not r["ok"] and r["kind"] == "answer"]
    return {"passed": sum(r["ok"] for r in results), "total": len(results), "wrong": wrong,
            "asked": [r["question"] for r in results if not r["ok"] and r["kind"] != "answer"],
            "by_planner": {p: sum(1 for r in results if r["planner"] == p and r["ok"]) for p in {r["planner"] for r in results}},
            "results": results}


def main() -> int:
    state = Path(tempfile.mkdtemp(prefix="linkiq-adapt-"))
    store = Store(state / "linkiq.db")
    sie = SIE()
    auth = Auth(store)
    wss = Workspaces(store, state, sie)
    svc = Service(store, wss, sie)
    who = auth.who(auth.signup("Checker", "checker@example.com", "check-adapt-data"))
    ids = {k: wss.connect(who, label, url)["id"] for k, (label, url) in SOURCES.items()}
    who = auth.who(auth.login("checker@example.com", "check-adapt-data"))
    print(f"SIE {'on (' + ('cloud' if sie.cloud else 'local') + ')' if sie.ready() else 'OFF'} · LLM {'on' if sie.gen_ready() else 'off'}\n")
    out: dict = {"sie": {"up": sie.ready(), "cloud": sie.cloud, "llm": sie.gen_ready()}, "selftest": {}, "checks": []}
    failures = []

    def check(name: str, ok: bool, detail="") -> None:
        out["checks"].append({"check": name, "ok": bool(ok), "detail": detail})
        print(f"  {'✓' if ok else '✗'} {name}{'  ' + str(detail) if detail else ''}")
        if not ok:
            failures.append(name)

    # 1. self-test per source ---------------------------------------------------------------------------------------------
    print("1. self-test per source")
    for key, ws in ids.items():
        FEATURE.set("self-test (background)")
        spent = [0.0, 0]
        SPENT.set(spent)
        rep = svc.selftest.run(ws)
        s = rep["score"]
        out["selftest"][key] = {"score": s, "stored": rep["stored"], "seconds": rep["seconds"], "cost": rep["cost"],
                                "glossary_terms": rep["glossary_terms"],
                                "paraphrases": sum(1 for r in rep["results"] if r["kind"] == "paraphrase"),
                                "wrong": [{"question": r["question"], "note": r.get("note"), "kind": r["kind"]}
                                          for r in rep["results"] if r["outcome"] == "wrong"],
                                "asked": [r["question"] for r in rep["results"] if r["outcome"] == "asked"]}
        print(f"  {SOURCES[key][0]:<11} {s['right']}/{s['total']} right · {s['asked']} asked back · {s['wrong']} wrong · "
              f"{s['error']} errors · stored {rep['stored']} · {rep['seconds']} s · {rep['cost']['calls']} SIE calls, "
              f"{rep['cost']['credits']} credits")
        for r in rep["results"]:
            if r["outcome"] in ("wrong", "error"):
                print(f"      {r['outcome']}: {r['question']}  ({r.get('note')})")
        need = 30 if len(wss.get(ws)["meta"]["shared"]) > 1 else 15  # World Bank is one table: fewer distinct questions
        check(f"{key}: at least {need} questions asked", s["total"] >= need, s["total"])

    # 2. never a stored pair whose rows didn't match ------------------------------------------------------------------------
    print("\n2. stored pairs are all verified")
    for key, ws in ids.items():
        meta, url = wss.get(ws)["meta"], wss.url(ws)
        rep = svc.selftest.report(ws)
        by_q = {r["question"].lower(): r for r in rep["results"]}
        stored = store.all("SELECT question, plan FROM plan_memory WHERE ws=? AND source='selftest'", (ws,))
        bad = []
        for row in stored:
            r = by_q.get(row["question"].lower())
            if not r or r["outcome"] != "right":
                bad.append(row["question"])
                continue
            mine, theirs = run(url, compile_plan(json.loads(row["plan"]), meta)), run(url, compile_plan(r["got"], meta))
            if not same_rows(mine, theirs):
                bad.append(row["question"])
        not_right = {q for q, r in by_q.items() if r["outcome"] != "right"}
        leaked = [r["question"] for r in store.all("SELECT question FROM plan_memory WHERE ws=?", (ws,)) if r["question"].lower() in not_right]
        out["selftest"][key]["stored_checked"] = len(stored)
        check(f"{key}: {len(stored)} stored pairs re-run, rows equal", not bad, bad[:3])
        check(f"{key}: no wrong or asked-back question stored", not leaked, leaked[:3])

    # 3. a glossary term changes and fixes an answer -----------------------------------------------------------------------
    print("\n3. glossary")
    out["glossary"] = []
    for key, question, entry, sql in GLOSSARY_CASES:
        ws = ids[key]
        want = truth(key, sql)
        before = svc.ask(who, ws, question)
        ok_before, note_before = same(before, want, "rows")
        svc.glossary_put(who, ws, {"entry": entry})
        after = svc.ask(who, ws, question)
        ok_after, note_after = same(after, want, "rows")
        out["glossary"].append({"source": key, "question": question, "term": entry["term"],
                                "before": {"kind": before.get("kind"), "planner": before.get("planner"), "ok": ok_before, "note": note_before},
                                "after": {"kind": after.get("kind"), "planner": after.get("planner"), "ok": ok_after, "note": note_after,
                                          "sql": after.get("sql")}})
        check(f"{key}: “{question}” not right before “{entry['term']}” is defined", not ok_before, f"{before.get('kind')}: {note_before}")
        check(f"{key}: “{question}” right after, by the glossary", ok_after and after.get("planner") == "glossary",
              f"{after.get('planner')}: {note_after}")
    seeded = svc.glossary_list(who, ids["northwind"])
    flag = next((e for e in seeded if e["term"] == "discontinued"), None)
    check("northwind: the yes/no column was seeded as an active term", flag and flag["active"] and flag["source"] == "auto",
          flag and flag["meaning"])
    try:
        svc.glossary_put(who, ids["chinook"], {"entry": {"term": "contact", "kind": "dimension",
                                                         "definition": {"table": "customer", "column": "email"}}})
        refused = False
    except Exception as exc:  # noqa: BLE001
        refused = getattr(exc, "code", "") == "personal_data"
    check("a term on a personal column is refused", refused)

    # 4. learning from use ------------------------------------------------------------------------------------------------
    print("\n4. learning from use")
    ws = ids["chinook"]
    plan = {"table": "invoice", "metrics": [{"op": "sum", "column": "total"}], "group_by": ["billing_country"], "filters": [], "limit": 100}
    svc.ask(who, ws, "money per billing place", choice=plan)
    svc.feedback(who, ws, "what each billing country paid", plan, True)
    again = svc.ask(who, ws, "what each billing country paid")
    items = {r["question"]: r for r in svc.learned(who, ws)}
    check("a clarification choice is learned, with who chose it", items.get("money per billing place", {}).get("source") == "choice"
          and items["money per billing place"]["learned_by"] == "Checker")
    check("a helpful answer is learned", items.get("what each billing country paid", {}).get("source") == "helpful")
    check("reusing it is recorded", again.get("planner") == "memory" and items["what each billing country paid"]["reused"] >= 1,
          again.get("planner"))
    svc.forget_learned(who, ws, items["money per billing place"]["id"])
    check("the owner removes a learned item", "money per billing place" not in {r["question"] for r in svc.learned(who, ws)})

    # 5. held-out Northwind: fresh workspace vs self-tested one ------------------------------------------------------------
    print("\n5. held-out Northwind")
    FEATURE.set("check: northwind")
    fresh_ws = wss.connect(who, "Northwind fresh", NORTHWIND)["id"]
    who = auth.who(auth.login("checker@example.com", "check-adapt-data"))
    fresh = northwind_pass(svc, who, fresh_ws)
    tested = northwind_pass(svc, who, ids["northwind"])
    out["northwind"] = {"fresh": fresh, "self_tested": tested,
                        "committed_baseline": json.loads(Path("eval/northwind.json").read_text())["summary"]
                        if Path("eval/northwind.json").exists() else None}
    print(f"  fresh workspace     {fresh['passed']}/{fresh['total']} · {len(fresh['wrong'])} wrong · asked back {fresh['asked']}")
    print(f"  after the self-test {tested['passed']}/{tested['total']} · {len(tested['wrong'])} wrong · asked back {tested['asked']}")
    check("northwind accuracy does not drop after the self-test", tested["passed"] >= fresh["passed"],
          f"{fresh['passed']} -> {tested['passed']}")
    check("northwind: 0 wrong after the self-test", not tested["wrong"], tested["wrong"])

    costs = sie.costs()
    out["cost"] = {"total": {k: costs[k] for k in ("mode", "calls", "credits", "usd")},
                   "self_test": costs.get("by_feature", {}).get("self-test (background)")}
    out["summary"] = {"checks": len(out["checks"]), "passed": sum(c["ok"] for c in out["checks"]), "failed": failures,
                      "when": time.strftime("%Y-%m-%d %H:%M")}
    print(f"\n{out['summary']['passed']}/{out['summary']['checks']} checks · self-test cost {out['cost']['self_test']}")
    Path("eval").mkdir(exist_ok=True)
    Path("eval/adapt.json").write_text(json.dumps(out, indent=2, default=str))
    return 0 if not failures else 1


if __name__ == "__main__":
    os.environ.setdefault("LINKIQ_SELFTEST", "1")
    sys.exit(main())
