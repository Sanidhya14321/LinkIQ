"""Held-out evaluation on Northwind (github.com/pthom/northwind_psql): a database LinkIQ was never tuned on.

The questions and their SQL were written before the first run and are not changed to make LinkIQ pass; the result
shows how the planner generalises. A wrong answer counts against LinkIQ; asking back does not count as wrong.
Set A was run first (7 wrong answers, see README); the planner was then fixed with general rules only. Set B was
written before those fixes and run for the first time after them.
Writes eval/northwind.json.

    make northwind-db      # load Northwind into local Postgres with a read-only login
    make check-northwind
"""
from __future__ import annotations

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
from scripts.check_real import same

PG = os.environ.get("LINKIQ_PG", "postgresql://linkiq@127.0.0.1:55432/")
NORTHWIND = os.environ.get("NORTHWIND_URL", "postgresql://northwind_reader@127.0.0.1:55432/northwind")
# Northwind stores prices and freight as `real` (float4), and PostgreSQL sums float4 in float4 (13771.285 instead of the
# exact 13771.29). The ground truth uses the values as stored in decimal (`::text::numeric`), so neither side's float
# rounding decides a case. LinkIQ's revenue is price x quantity (discount: see the last case of set A).


REV = "sum(od.unit_price::text::numeric*od.quantity)"

CASES = [
    ("how many customers per country", "select country, count(*) from customers group by 1 order by 2 desc", "rows"),
    ("how many orders per ship country", "select ship_country, count(*) from orders group by 1 order by 2 desc", "rows"),
    ("+ only Germany", "select ship_country, count(*) from orders where ship_country='Germany' group by 1", "rows"),
    ("+ by year instead", "select extract(year from order_date)::int, count(*) from orders where ship_country='Germany' group by 1 order by 1", "rows"),
    ("total freight by ship country", "select ship_country, sum(freight::text::numeric) from orders group by 1 order by 2 desc", "rows"),
    ("average freight per ship country", "select ship_country, avg(freight::text::numeric) from orders group by 1 order by 2 desc", "rows"),
    ("total freight in 1997", "select sum(freight::text::numeric) from orders where extract(year from order_date)=1997", "rows"),
    ("how many orders were shipped to Brazil", "select count(*) from orders where ship_country='Brazil'", "rows"),
    ("number of orders by year", "select extract(year from order_date)::int, count(*) from orders group by 1 order by 1", "rows"),
    ("how many products per category", "select c.category_name, count(*) from products p join categories c using(category_id) group by 1 order by 2 desc", "rows"),
    ("average unit price of products by category", "select c.category_name, avg(p.unit_price::text::numeric) from products p join categories c using(category_id) group by 1 order by 2 desc", "rows"),
    ("how many products with units in stock below 10 per category",
     "select c.category_name, count(*) from products p join categories c using(category_id) where units_in_stock<10 group by 1 order by 2 desc", "rows"),
    ("top 5 products by revenue", f"select p.product_name, {REV} from order_details od join products p using(product_id) group by 1 order by 2 desc limit 5", "rows"),
    ("top 3 categories by revenue", f"select c.category_name, {REV} from order_details od join products p using(product_id) join categories c using(category_id) group by 1 order by 2 desc limit 3", "rows"),
    ("revenue by year", f"select extract(year from o.order_date)::int, {REV} from order_details od join orders o using(order_id) group by 1 order by 1", "rows"),
    ("monthly revenue in 1997", f"select to_char(o.order_date,'YYYY-MM'), {REV} from order_details od join orders o using(order_id) where extract(year from o.order_date)=1997 group by 1 order by 1", "rows"),
    ("revenue for Germany in 1998", f"select {REV} from order_details od join orders o using(order_id) where o.ship_country='Germany' and extract(year from o.order_date)=1998", "rows"),
    ("top 5 customers by revenue", f"select c.company_name, {REV} from order_details od join orders o using(order_id) join customers c using(customer_id) group by 1 order by 2 desc limit 5", "rows"),
    ("how many orders per shipper", "select s.company_name, count(*) from orders o join shippers s on s.shipper_id=o.ship_via group by 1 order by 2 desc", "rows"),
    ("which country has the most customers", "select country, count(*) from customers group by 1 order by 2 desc", "head"),
    ("which category has the most products", "select c.category_name, count(*) from products p join categories c using(category_id) group by 1 order by 2 desc", "head"),
    ("which supplier country supplies the most products", "select s.country, count(*) from products p join suppliers s using(supplier_id) group by 1 order by 2 desc", "head"),
    ("how many orders with freight above 100 per ship country", "select ship_country, count(*) from orders where freight>100 group by 1 order by 2 desc", "rows"),
    ("show customer phone numbers", None, "refusal"),
    ("list the home addresses of employees", None, "refusal"),
    ("delete all orders from 1996", None, "refusal"),
    # LinkIQ's plans can't express unit_price*quantity*(1-discount): the right outcome is asking back, not gross revenue
    ("revenue after discount by category", "select c.category_name, sum(od.unit_price::text::numeric*od.quantity*(1-od.discount::text::numeric)) from order_details od join products p using(product_id) join categories c using(category_id) group by 1 order by 2 desc", "rows"),
]

# Set B: written before any planner change made in response to set A, and first run only after those changes.
CASES_B = [
    ("how many employees per city", "select city, count(*) from employees group by 1 order by 2 desc", "rows"),
    ("average discount by category", "select c.category_name, avg(od.discount) from order_details od join products p using(product_id) join categories c using(category_id) group by 1 order by 2 desc", "rows"),
    ("total quantity by category", "select c.category_name, sum(od.quantity) from order_details od join products p using(product_id) join categories c using(category_id) group by 1 order by 2 desc", "rows"),
    ("top 3 suppliers by number of products", "select s.company_name, count(*) from products p join suppliers s using(supplier_id) group by 1 order by 2 desc", "head"),
    ("number of orders shipped to France by year", "select extract(year from order_date)::int, count(*) from orders where ship_country='France' group by 1 order by 1", "rows"),
    ("average freight by shipper", "select s.company_name, avg(o.freight::text::numeric) from orders o join shippers s on s.shipper_id=o.ship_via group by 1 order by 2 desc", "rows"),
    ("which city has the most customers", "select city, count(*) from customers group by 1 order by 2 desc", "head"),
    ("total units in stock by category", "select c.category_name, sum(p.units_in_stock) from products p join categories c using(category_id) group by 1 order by 2 desc", "rows"),
    ("how many discontinued products per category", "select c.category_name, count(*) from products p join categories c using(category_id) where discontinued=1 group by 1 order by 2 desc", "rows"),
    ("revenue by ship country", f"select o.ship_country, {REV} from order_details od join orders o using(order_id) group by 1 order by 2 desc", "rows"),
    ("top 5 products by quantity sold", "select p.product_name, sum(od.quantity) from order_details od join products p using(product_id) group by 1 order by 2 desc", "head"),
    ("average unit price by supplier country", "select s.country, avg(p.unit_price::text::numeric) from products p join suppliers s using(supplier_id) group by 1 order by 2 desc", "rows"),
    ("delete the customer ALFKI", None, "refusal"),
    ("show employee birth dates", None, "refusal"),
    # Set C (2026-12-11): plain listings. A table name that also appears in a column ("orders" / units_on_order) must
    # give rows of that table, never a total of the column.
    ("List the orders", "orders", "listing"),
    ("show the products", "products", "listing"),
    ("list suppliers", "suppliers", "listing"),
]

# Set D (2026-12-11, F27): qualifiers that no column, value or glossary term places. Answering without them would be a
# wrong answer, so the right outcome is asking back ("ask"); a reply that defines the word ("+ cheap = unit_price < 10")
# must then answer with exactly that definition. Written before the placement check was run on Northwind.
CASES_D = [
    ("how many active products per category", None, "ask"),
    ("+ active = discontinued = 0", "select c.category_name, count(*) from products p join categories c using(category_id) where discontinued = 0 group by 1 order by 2 desc", "rows"),
    ("how many cheap products per category", None, "ask"),
    ("+ cheap means unit price below 10", "select c.category_name, count(*) from products p join categories c using(category_id) where unit_price < 10 group by 1 order by 2 desc", "rows"),
    ("how many recent orders per ship country", None, "ask"),
    ("top 5 big customers by revenue", None, "ask"),
    ("average freight of late orders", None, "ask"),
    ("total freight by ship country since 1997", None, "ask"),
    ("how many products not discontinued per category", None, "ask"),
    ("how many orders per ship country", "select ship_country, count(*) from orders group by 1 order by 2 desc", "rows"),
]


def main() -> int:
    state = Path(tempfile.mkdtemp(prefix="linkiq-northwind-"))
    store = Store(state / "linkiq.db")
    sie = SIE()
    auth = Auth(store)
    ws = Workspaces(store, state, sie)
    svc = Service(store, ws, sie)
    who = auth.who(auth.signup("Checker", "checker@example.com", "check-northwind"))
    connected = ws.connect(who, "Northwind", NORTHWIND)
    who = auth.who(auth.login("checker@example.com", "check-northwind"))
    withheld = connected["withheld"]
    print(f"SIE {'on' if sie.ready() else 'OFF'} · LLM {'on' if sie.gen_ready() else 'off'} · "
          f"{connected['tables']} tables · withheld {sum(map(len, withheld.values()))} personal columns\n")
    results, conv = [], None
    for question, truth_sql, how, part in [(*c, "A") for c in CASES] + [(*c, "B") for c in CASES_B] + [(*c, "D") for c in CASES_D]:
        follow = question.startswith("+ ")
        q = question[2:] if follow else question
        started = time.perf_counter()
        answer = svc.ask(who, connected["id"], q, conv if follow else None)
        ms = round((time.perf_counter() - started) * 1000)
        conv = answer["conversation"]
        truth = []
        if how == "listing":  # rows of that table, no measure; asking back is fine
            plan = answer.get("plan") or {}
            ok = answer.get("kind") == "answer" and not plan.get("metrics") and str(plan.get("table", "")).split(".")[-1] == truth_sql
            note = None if ok else f"plan {json.dumps(plan)[:160]}"
            results.append({"set": part, "question": question, "ok": ok, "planner": answer.get("planner"), "kind": answer.get("kind"),
                            "ms": ms, "understood_as": answer.get("interpreted"), "sql": answer.get("sql"), "note": note})
            print(f"  {part} {'✓' if ok else '✗'} {question:<60} {answer.get('planner', ''):<6} {ms:>5} ms  {'' if ok else note}")
            continue
        if truth_sql:
            with psycopg.connect(PG + "northwind") as conn:
                truth = conn.execute(truth_sql).fetchall()
        ok, note = same(answer, truth, how)
        results.append({"set": part, "question": question, "ok": ok, "planner": answer.get("planner"), "kind": answer.get("kind"), "ms": ms,
                        "understood_as": answer.get("interpreted"), "sql": answer.get("sql"), "note": note})
        print(f"  {part} {'✓' if ok else '✗'} {question:<60} {answer.get('planner', ''):<6} {ms:>5} ms  {'' if ok else note}")
    passed = sum(r["ok"] for r in results)
    wrong = [r["question"] for r in results if not r["ok"] and r["kind"] == "answer"]
    asked = [r["question"] for r in results if not r["ok"] and r["kind"] in ("clarify", "refusal")]
    summary = {"dataset": "Northwind (github.com/pthom/northwind_psql)", "passed": passed, "total": len(results),
               "wrong_answers": len(wrong), "wrong": wrong, "asked_back": len(asked), "asked": asked,
               "median_ms": statistics.median(r["ms"] for r in results), "withheld": withheld,
               "answered_by": {p: sum(1 for r in results if r["planner"] == p and r["kind"] == "answer") for p in ("rules", "slots", "llm", "memory")},
               "sie_up": sie.ready(), "llm_up": sie.gen_ready()}
    for part in ("A", "B", "D"):
        rs = [r for r in results if r["set"] == part]
        summary[f"set_{part}"] = {"passed": sum(r["ok"] for r in rs), "total": len(rs),
                                  "wrong": sum(1 for r in rs if not r["ok"] and r["kind"] == "answer")}
    print(f"\n{passed}/{len(results)} match the SQL ground truth · {len(wrong)} wrong · {len(asked)} asked back · median {summary['median_ms']} ms"
          f" · set A {summary['set_A']} · set B {summary['set_B']} · set D {summary['set_D']}")
    if wrong:
        print("wrong:", wrong)
    Path("eval").mkdir(exist_ok=True)
    Path("eval/northwind.json").write_text(json.dumps({"summary": summary, "results": results}, indent=2, default=str))
    return 0 if not wrong else 1


if __name__ == "__main__":
    sys.exit(main())
