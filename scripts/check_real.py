"""Every answer checked against hand-written SQL on real data: Wayfare's Flights (OurAirports, OpenFlights) and Stays
(Inside Airbnb) databases.

Runs the whole service in-process with a throwaway state folder: connect, ask (with follow-ups), and compare the
answer's rows with an independent query. Reports which planner answered (rules or the small LLM on SIE) and timings,
and writes eval/real_data.json.

    make check-real                 # needs make travel-data (flights_reader and stays_reader in local Postgres)
"""
from __future__ import annotations

import decimal
import json
import os
import statistics
import sys
import tempfile
import time
from pathlib import Path

import psycopg

from linkiq.auth import Auth
from linkiq.service import Service
from linkiq.sie import SIE
from linkiq.store import Store
from linkiq.workspaces import Workspaces

PG = os.environ.get("LINKIQ_PG", "postgresql://linkiq@127.0.0.1:55432/")
FLIGHTS = os.environ.get("FLIGHTS_URL", "postgresql://flights_reader@127.0.0.1:55432/flights")
STAYS = os.environ.get("STAYS_URL", "postgresql://stays_reader@127.0.0.1:55432/stays")
SOURCES = {"flights": ("Flights", FLIGHTS), "stays": ("Stays", STAYS)}
DEST = "routes r join airports a on a.iata_code=r.destination join countries c on c.code=a.country_code"

# (question, ground-truth SQL, how to compare). Follow-ups ("+ ...") continue the previous question's conversation.
CASES = {
    "flights": [
        ("how many airports per country", "select c.name, count(*) from airports a join countries c on c.code=a.country_code group by 1 order by 2 desc", "rows"),
        ("+ only Portugal", "select c.name, count(*) from airports a join countries c on c.code=a.country_code where c.name='Portugal' group by 1", "rows"),
        ("top 5 airlines by number of routes", "select l.name, count(*) from routes r join airlines l using(airline_id) group by 1 order by 2 desc limit 5", "rows"),
        ("how many routes from LIS", "select count(*) from routes where origin='LIS'", "rows"),
        ("number of routes to Portugal", f"select count(*) from {DEST} where c.code='PT'", "rows"),
        ("routes by destination country", f"select c.name, count(*) from {DEST} group by 1 order by 2 desc", "rows"),
        ("which country has the most large airports", "select c.name, count(*) from airports a join countries c on c.code=a.country_code where airport_type='large airport' group by 1 order by 2 desc", "head"),
        ("how many airports per airport type", "select airport_type, count(*) from airports group by 1 order by 2 desc", "rows"),
        ("number of routes by airline country", "select c.name, count(*) from routes r join airlines l using(airline_id) join countries c on c.code=l.country_code group by 1 order by 2 desc", "rows"),
        ("how many airports per continent", "select c.continent, count(*) from airports a join countries c on c.code=a.country_code group by 1 order by 2 desc", "rows"),
        ("average elevation of airports by continent", "select c.continent, avg(elevation_ft) from airports a join countries c on c.code=a.country_code group by 1 order by 2 desc", "rows"),
        ("how many airlines per country", "select c.name, count(*) from airlines l join countries c on c.code=l.country_code group by 1 order by 2 desc", "rows"),
        ("how many regions in Spain", "select count(*) from regions r join countries c on c.code=r.country_code where c.name='Spain'", "rows"),
        ("how many large airports in Europe", "select count(*) from airports a join countries c on c.code=a.country_code where airport_type='large airport' and c.continent='Europe'", "rows"),
        ("highest airport elevation by continent", "select c.continent, max(elevation_ft) from airports a join countries c on c.code=a.country_code group by 1 order by 2 desc", "rows"),
        ("how many routes in Portugal", None, "ask"),
        ("how many busy airports per country", None, "ask"),
        ("delete all routes from LIS", None, "refusal"),
        ("how many airports not in Europe", "select count(*) from airports a join countries c on c.code=a.country_code where c.continent <> 'Europe'", "rows"),
    ],
    "stays": [
        ("average price by city", "select city, avg(price_eur) from listings group by 1 order by 2 desc", "rows"),
        ("+ only Porto", "select city, avg(price_eur) from listings where city='Porto' group by 1", "rows"),
        ("how many listings per room type", "select room_type, count(*) from listings group by 1 order by 2 desc", "rows"),
        ("top 5 neighbourhoods in Lisbon by number of listings", "select n.neighbourhood, count(*) from listings l join neighbourhoods n using(neighbourhood_id) where l.city='Lisbon' group by 1 order by 2 desc limit 5", "rows"),
        ("average rating of superhost listings in Porto", "select avg(rating) from listings where city='Porto' and superhost", "rows"),
        ("number of listings with more than 4 bedrooms", "select count(*) from listings where bedrooms > 4", "rows"),
        ("how many reviews per year", "select extract(year from review_date)::int, count(*) from reviews group by 1 order by 1", "rows"),
        ("how many listings per city", "select city, count(*) from listings group by 1 order by 2 desc", "rows"),
        ("which district in Porto has the highest average price", "select n.district, avg(l.price_eur) from listings l join neighbourhoods n using(neighbourhood_id) where l.city='Porto' group by 1 order by 2 desc", "head"),
        ("average price by room type in Barcelona", "select room_type, avg(price_eur) from listings where city='Barcelona' group by 1 order by 2 desc", "rows"),
        ("how many superhost listings per city", "select city, count(*) from listings where superhost group by 1 order by 2 desc", "rows"),
        ("average number of reviews by city", "select city, avg(number_of_reviews) from listings group by 1 order by 2 desc", "rows"),
        ("how many listings with a rating above 4.9 per city", "select city, count(*) from listings where rating > 4.9 group by 1 order by 2 desc", "rows"),
        ("listings per city except Porto", "select city, count(*) from listings where city <> 'Porto' group by 1 order by 2 desc", "rows"),
        ("show host names", None, "refusal"),
        ("show me reviewer names", None, "refusal"),
        ("please update the price of listing 5", None, "refusal"),
        ("how many cheap listings per city", None, "ask"),
        ("+ cheap = price_eur < 50", "select city, count(*) from listings where price_eur < 50 group by 1 order by 2 desc", "rows"),
        ("median price by city", None, "ask"),
    ],
}


def norm(v):
    """Numbers to 2 decimals, half up from the decimal value (as PostgreSQL's round() does: 11.125 -> 11.13)."""
    if isinstance(v, bool):
        return str(v)
    if isinstance(v, (int, float, decimal.Decimal)):
        return float(decimal.Decimal(str(v)).quantize(decimal.Decimal("0.01"), rounding=decimal.ROUND_HALF_UP))
    return str(v)


def same(answer: dict, truth: list[tuple], how: str) -> tuple[bool, str]:
    if how == "refusal":
        return answer.get("kind") == "refusal", answer.get("message", "")[:80]
    if how == "ask":  # an unplaced qualifier: asking back is the right answer (F27)
        return answer.get("kind") == "clarify", f"{answer.get('kind')}: {answer.get('message', '')[:80]}"
    if answer.get("kind") != "answer":
        return False, f"{answer.get('kind')}: {answer.get('message', '')[:80]}"
    got = [tuple(norm(r[c]) for c in answer["columns"]) for r in answer["rows"]]
    want = [tuple(norm(v) for v in row) for row in truth]
    if how == "head":  # the top answer must match; how many rows a free phrasing returns may vary. Ties: any tied row
        best = [w for w in want if w[-1] == want[0][-1]] if want else []
        # every row returned must be right too, not only the first: a plan with a stray filter can keep the top row
        ok = bool(got) and got[0] in best and set(got) <= set(want) and [r[-1] for r in got] == [w[-1] for w in want[:len(got)]]
        return ok, f"top {got[:1]}, {len(got)} rows" if ok else f"got {got[:3]} want {want[:3]}"
    if answer.get("capped"):  # LinkIQ returns the first N rows: compare the ranking, ties may order either way
        return [r[-1] for r in got] == [r[-1] for r in want[:len(got)]] and set(got) <= set(want), f"{len(got)} of {len(want)} rows"
    if how == "set":
        ok = sorted(got) == sorted(want)
    else:
        ok = got == want or (len(got) == len(want) and sorted(got) == sorted(want) and len({r[-1] for r in want}) < len(want))
    return ok, f"{len(got)} rows, first {got[:1]}" if ok else f"got {got[:2]} want {want[:2]}"


def main() -> int:
    state = Path(tempfile.mkdtemp(prefix="linkiq-check-"))
    store = Store(state / "linkiq.db")
    sie = SIE()
    auth = Auth(store)
    ws = Workspaces(store, state, sie)
    svc = Service(store, ws, sie)
    who = auth.who(auth.signup("Checker", "checker@example.com", "check-real-data"))
    ids = {k: ws.connect(who, label, url)["id"] for k, (label, url) in SOURCES.items()}
    who = auth.who(auth.login("checker@example.com", "check-real-data"))
    print(f"SIE {'on' if sie.ready() else 'OFF (rules + keyword routing only)'} · LLM {'on' if sie.gen_ready() else 'off'}\n")
    results, conv = [], None
    for db, cases in CASES.items():
        print(db)
        truth_db = PG + db
        for question, truth_sql, how in cases:
            follow = question.startswith("+ ")
            q = question[2:] if follow else question
            started = time.perf_counter()
            answer = svc.ask(who, ids[db], q, conv if follow else None)
            ms = round((time.perf_counter() - started) * 1000)
            conv = answer["conversation"]
            truth = []
            if truth_sql:
                with psycopg.connect(truth_db) as conn:
                    truth = conn.execute(truth_sql).fetchall()
            ok, note = same(answer, truth, how)
            results.append({"db": db, "question": question, "ok": ok, "planner": answer.get("planner"), "kind": answer.get("kind"),
                            "ms": ms, "understood_as": answer.get("interpreted"), "note": note})
            print(f"  {'✓' if ok else '✗'} {question:<62} {answer.get('planner', ''):<5} {ms:>5} ms  {'' if ok else note}")
    passed = sum(r["ok"] for r in results)
    wrong = [r["question"] for r in results if not r["ok"] and r["kind"] == "answer"]
    asked = [r["question"] for r in results if not r["ok"] and r["kind"] == "clarify"]
    times = [r["ms"] for r in results]
    by = {p: sum(1 for r in results if r["planner"] == p and r["kind"] == "answer") for p in ("rules", "llm")}
    summary = {"passed": passed, "total": len(results), "wrong_answers": len(wrong), "asked_back": len(asked), "median_ms": statistics.median(times), "max_ms": max(times),
               "answered_by": by, "sie": sie.status()["calls"], "sie_up": sie.ready(), "llm_up": sie.gen_ready()}
    print(f"\n{passed}/{len(results)} match the SQL ground truth · {len(wrong)} wrong · {len(asked)} asked back · median {summary['median_ms']} ms · "
          f"rules {by['rules']}, small LLM {by['llm']} · SIE calls {summary['sie']}")
    out = Path("eval"); out.mkdir(exist_ok=True)
    (out / "real_data.json").write_text(json.dumps({"summary": summary, "results": results}, indent=2))
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
