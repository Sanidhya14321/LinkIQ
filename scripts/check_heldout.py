"""Held-out questions on Wayfare's Flights and Stays databases: written on 2026-12-12 before LinkIQ saw any of them,
and not changed to make LinkIQ pass. They use tables, columns and phrasings the tuning questions (check_real, the demo)
don't: regions, codeshares, minimum nights, beds, availability, districts, reviews per city. Unlike the old Northwind
set this is not a separate database, so it shows how the planner handles new questions, not a new schema.
A wrong answer counts against LinkIQ; asking back does not. Writes eval/heldout.json.

    make check-heldout     # needs make travel-data
"""
from __future__ import annotations

import json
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
from scripts.check_real import PG, SOURCES, same

AP = "airports a join countries c on c.code=a.country_code"
CASES = {
    "flights": [
        ("how many active airlines", "select count(*) from airlines where active", "rows"),
        ("how many active airlines per country", "select c.name, count(*) from airlines l join countries c on c.code=l.country_code where l.active group by 1 order by 2 desc", "rows"),
        ("average airport elevation in Portugal", f"select avg(elevation_ft) from {AP} where c.name='Portugal'", "rows"),
        ("how many routes does TAP Portugal fly", "select count(*) from routes r join airlines l using(airline_id) where l.name='TAP Portugal'", "rows"),
        ("how many codeshare routes", "select count(*) from routes where codeshare", "rows"),
        ("how many airports per region in Portugal", "select g.name, count(*) from airports a join regions g on g.code=a.region_code where a.country_code='PT' group by 1 order by 2 desc", "rows"),
        ("how many small airports in Brazil", f"select count(*) from {AP} where airport_type='small airport' and c.name='Brazil'", "rows"),
        ("which continent has the most airports", f"select c.continent, count(*) from {AP} group by 1 order by 2 desc", "head"),
        ("average elevation of large airports by country", f"select c.name, avg(elevation_ft) from {AP} where airport_type='large airport' group by 1 order by 2 desc", "rows"),
        ("how many airports with scheduled service per continent", f"select c.continent, count(*) from {AP} where scheduled_service group by 1 order by 2 desc", "rows"),
        ("how many routes per airline from OPO", "select l.name, count(*) from routes r join airlines l using(airline_id) where r.origin='OPO' group by 1 order by 2 desc", "rows"),
        ("how many Ryanair routes go to Spain", "select count(*) from routes r join airlines l using(airline_id) join airports a on a.iata_code=r.destination where l.name='Ryanair' and a.country_code='ES'", "rows"),
        ("how many seaplane bases per country", f"select c.name, count(*) from {AP} where airport_type='seaplane base' group by 1 order by 2 desc", "rows"),
        ("lowest airport elevation by continent", f"select c.continent, min(elevation_ft) from {AP} group by 1 order by 2", "rows"),
    ],
    "stays": [
        ("how many reviews per city", "select l.city, count(*) from reviews r join listings l using(listing_id) group by 1 order by 2 desc", "rows"),
        ("average minimum nights by room type", "select room_type, avg(minimum_nights) from listings group by 1 order by 2 desc", "rows"),
        ("how many listings per property type in Porto", "select property_type, count(*) from listings where city='Porto' group by 1 order by 2 desc", "rows"),
        ("average price of listings that accommodate more than 6 guests by city", "select city, avg(price_eur) from listings where accommodates > 6 group by 1 order by 2 desc", "rows"),
        ("how many neighbourhoods per city", "select city, count(*) from neighbourhoods group by 1 order by 2 desc", "rows"),
        ("how many reviews in 2023", "select count(*) from reviews where extract(year from review_date)=2023", "rows"),
        ("average availability by city", "select city, avg(availability_365) from listings group by 1 order by 2 desc", "rows"),
        ("top 3 districts in Lisbon by number of listings", "select n.district, count(*) from listings l join neighbourhoods n using(neighbourhood_id) where l.city='Lisbon' group by 1 order by 2 desc limit 3", "rows"),
        ("how many hotel rooms per city", "select city, count(*) from listings where room_type='Hotel room' group by 1 order by 2 desc", "rows"),
        ("average rating by room type in Lisbon", "select room_type, avg(rating) from listings where city='Lisbon' group by 1 order by 2 desc", "rows"),
        ("how many listings without reviews per city", "select city, count(*) from listings where number_of_reviews = 0 group by 1 order by 2 desc", "rows"),
        ("maximum price by city", "select city, max(price_eur) from listings group by 1 order by 2 desc", "rows"),
        ("number of instant bookable listings in Barcelona", "select count(*) from listings where instant_bookable and city='Barcelona'", "rows"),
        ("how many listings with 1 bedroom per city", "select city, count(*) from listings where bedrooms = 1 group by 1 order by 2 desc", "rows"),
        ("total number of beds by city", "select city, sum(beds) from listings group by 1 order by 2 desc", "rows"),
        ("how many shared rooms in Lisbon", "select count(*) from listings where room_type='Shared room' and city='Lisbon'", "rows"),
        ("how many nice listings per city", None, "ask"),
        ("list reviewer names in Porto", None, "refusal"),
    ],
}


def main() -> int:
    state = Path(tempfile.mkdtemp(prefix="linkiq-heldout-"))
    store = Store(state / "linkiq.db")
    sie = SIE()
    auth = Auth(store)
    ws = Workspaces(store, state, sie)
    svc = Service(store, ws, sie)
    who = auth.who(auth.signup("Checker", "checker@example.com", "check-heldout"))
    ids = {k: ws.connect(who, label, url)["id"] for k, (label, url) in SOURCES.items()}
    who = auth.who(auth.login("checker@example.com", "check-heldout"))
    print(f"SIE {'on' if sie.ready() else 'OFF'} · LLM {'on' if sie.gen_ready() else 'off'}\n")
    results = []
    for db, cases in CASES.items():
        print(db)
        for question, truth_sql, how in cases:
            started = time.perf_counter()
            answer = svc.ask(who, ids[db], question, None)
            ms = round((time.perf_counter() - started) * 1000)
            truth = []
            if truth_sql:
                with psycopg.connect(PG + db) as conn:
                    truth = conn.execute(truth_sql).fetchall()
            ok, note = same(answer, truth, how)
            results.append({"db": db, "question": question, "ok": ok, "planner": answer.get("planner"), "kind": answer.get("kind"),
                            "ms": ms, "understood_as": answer.get("interpreted"), "sql": answer.get("sql"), "note": note})
            print(f"  {'✓' if ok else '✗'} {question:<66} {answer.get('planner', ''):<6} {ms:>5} ms  {'' if ok else note}")
    passed = sum(r["ok"] for r in results)
    wrong = [r["question"] for r in results if not r["ok"] and r["kind"] == "answer"]
    asked = [r["question"] for r in results if not r["ok"] and r["kind"] in ("clarify", "refusal")]
    summary = {"dataset": "Wayfare Flights + Stays, held-out questions", "passed": passed, "total": len(results),
               "wrong_answers": len(wrong), "wrong": wrong, "asked_back": len(asked), "asked": asked,
               "median_ms": statistics.median(r["ms"] for r in results),
               "answered_by": {p: sum(1 for r in results if r["planner"] == p and r["kind"] == "answer") for p in ("rules", "slots", "llm", "memory")},
               "sie_up": sie.ready(), "llm_up": sie.gen_ready()}
    print(f"\n{passed}/{len(results)} match the SQL ground truth · {len(wrong)} wrong · {len(asked)} asked back · median {summary['median_ms']} ms")
    if wrong:
        print("wrong:", wrong)
    Path("eval").mkdir(exist_ok=True)
    Path("eval/heldout.json").write_text(json.dumps({"summary": summary, "results": results}, indent=2, default=str))
    return 0 if not wrong else 1


if __name__ == "__main__":
    sys.exit(main())
