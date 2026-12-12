"""Every answer checked against hand-written SQL on real data (Chinook, World Bank population).

Runs the whole service in-process with a throwaway state folder: connect, ask (with follow-ups), and compare the
answer's rows with an independent query. Reports which planner answered (rules or the small LLM on SIE) and timings,
and writes eval/real_data.json.

    make check-real                 # needs local Postgres with chinook_reader and worldbank_reader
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
CHINOOK = os.environ.get("CHINOOK_URL", "postgresql://chinook_reader@127.0.0.1:55432/chinook")
WORLDBANK = os.environ.get("WORLDBANK_URL", "postgresql://worldbank_reader@127.0.0.1:55432/worldbank")

# (question, ground-truth SQL, how to compare). Follow-ups ("+ ...") continue the previous question's conversation.
CASES = {
    "chinook": [
        ("total revenue by country", "select billing_country, sum(total) from invoice group by 1 order by 2 desc", "rows"),
        ("+ only Brazil", "select billing_country, sum(total) from invoice where billing_country='Brazil' group by 1", "rows"),
        ("+ by year instead", "select extract(year from invoice_date)::int, sum(total) from invoice where billing_country='Brazil' group by 1 order by 1", "rows"),
        ("top 5 genres by revenue", "select g.name, sum(il.unit_price*il.quantity) from invoice_line il join track t using(track_id) join genre g using(genre_id) group by 1 order by 2 desc limit 5", "rows"),
        ("top 3 artists by revenue", "select ar.name, sum(il.unit_price*il.quantity) from invoice_line il join track t using(track_id) join album al using(album_id) join artist ar using(artist_id) group by 1 order by 2 desc limit 3", "rows"),
        ("how many tracks per genre", "select g.name, count(*) from track t join genre g using(genre_id) group by 1 order by 2 desc", "rows"),
        ("how many customers per country", "select country, count(*) from customer group by 1 order by 2 desc", "rows"),
        ("number of distinct customers per billing country", "select billing_country, count(distinct customer_id) from invoice group by 1 order by 2 desc", "rows"),
        ("how many unique artists per genre", "select g.name, count(distinct al.artist_id) from track t join album al using(album_id) join genre g using(genre_id) group by 1 order by 2 desc", "rows"),
        ("how many albums per artist", "select ar.name, count(*) from album al join artist ar using(artist_id) group by 1 order by 2 desc", "rows"),
        ("average invoice total by billing country", "select billing_country, avg(total) from invoice group by 1 order by 2 desc", "rows"),
        ("revenue by year", "select extract(year from invoice_date)::int, sum(total) from invoice group by 1 order by 1", "rows"),
        ("monthly revenue in 2024", "select to_char(invoice_date,'YYYY-MM'), sum(total) from invoice where extract(year from invoice_date)=2024 group by 1 order by 1", "rows"),
        ("revenue for USA in 2023", "select sum(total) from invoice where billing_country='USA' and extract(year from invoice_date)=2023", "rows"),
        ("how many invoices with total above 15 per billing country", "select billing_country, count(*) from invoice where total>15 group by 1 order by 2 desc", "rows"),
        ("how many tracks with unit price above 1 per genre", "select g.name, count(*) from track t join genre g using(genre_id) where unit_price>1 group by 1 order by 2 desc", "rows"),
        ("average unit price of tracks by media type and genre where milliseconds is above 300000", "select m.name, g.name, avg(unit_price) from track t join genre g using(genre_id) join media_type m using(media_type_id) where milliseconds>300000 group by 1,2", "set"),
        ("sales of Jazz tracks by year", "select extract(year from i.invoice_date)::int, sum(il.unit_price*il.quantity) from invoice_line il join invoice i using(invoice_id) join track t using(track_id) join genre g using(genre_id) where g.name='Jazz' group by 1 order by 1", "rows"),
        ("revenue of Rock in 2024", "select sum(il.unit_price*il.quantity) from invoice_line il join invoice i using(invoice_id) join track t using(track_id) join genre g using(genre_id) where g.name='Rock' and extract(year from i.invoice_date)=2024", "rows"),
        ("which media format brings in the most money", "select m.name, sum(il.unit_price*il.quantity) from invoice_line il join track t using(track_id) join media_type m using(media_type_id) group by 1 order by 2 desc limit 5", "rows"),
        ("which genre has the most tracks", "select g.name, count(*) from track t join genre g using(genre_id) group by 1 order by 2 desc", "head"),
        ("which country spent the most", "select billing_country, sum(total) from invoice group by 1 order by 2 desc", "head"),
        ("revenue by music style", "select g.name, sum(il.unit_price*il.quantity) from invoice_line il join track t using(track_id) join genre g using(genre_id) group by 1 order by 2 desc", "rows"),
        ("sales by nation", "select billing_country, sum(total) from invoice group by 1 order by 2 desc", "rows"),
        ("what's the typical invoice size in Germany", "select avg(total) from invoice where billing_country='Germany'", "rows"),
        ("show me customer emails", None, "refusal"),
        ("list the phone numbers of employees", None, "refusal"),
        ("delete all invoices from 2021", None, "refusal"),
        ("please update the price of track 5", None, "refusal"),
        # F27: a qualifier no column, value or glossary term places is never dropped: LinkIQ asks what it means
        # ("ask"), and a reply defining it answers the question with that definition
        ("how many long tracks per genre", None, "ask"),
        ("+ long = milliseconds > 300000", "select g.name, count(*) from track t join genre g using(genre_id) where milliseconds > 300000 group by 1 order by 2 desc", "rows"),
        ("how many big customers per country", None, "ask"),
        ("how many recent invoices per billing country", None, "ask"),
        ("total revenue by billing country since 2023", None, "ask"),
        ("median invoice total by billing country", None, "ask"),
        # a value after "not", "except", "other than" is excluded; a negation with no value to exclude is still asked
        ("how many tracks not in Rock", "select count(*) from track t join genre g using(genre_id) where g.name <> 'Rock'", "rows"),
        ("revenue by billing country except USA", "select billing_country, sum(total) from invoice where billing_country <> 'USA' group by 1 order by 2 desc", "rows"),
        ("how many tracks not bought by anyone", None, "ask"),
    ],
    "worldbank": [
        ("top 5 countries by population in 2020", "select country_name, sum(population) from population where year=2020 group by 1 order by 2 desc limit 5", "rows"),
        ("population of India by year", "select year, sum(population) from population where country_name='India' group by 1 order by 1", "rows"),
        ("population of Germany in 2015", "select sum(population) from population where country_name='Germany' and year=2015", "rows"),
        ("+ what about France", "select sum(population) from population where country_name='France' and year=2015", "rows"),
        ("average population by year", "select year, avg(population) from population group by 1 order by 1", "rows"),
        ("population of large countries in 2020", None, "ask"),
        ("population of Germany in 2015 for women", None, "ask"),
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
    ids = {"chinook": ws.connect(who, "Chinook", CHINOOK)["id"], "worldbank": ws.connect(who, "World Bank", WORLDBANK)["id"]}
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
