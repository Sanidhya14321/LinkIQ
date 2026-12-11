"""More source kinds (F28), end to end on real public data, against a running LinkIQ.
    make dev ; make check-connectors          (needs local Postgres with Chinook, internet)

  * SQLite: the public Chinook SQLite file (lerocha/chinook-database, fetched by URL) connects as a read-only database;
    every Chinook question of `check_real` is asked and compared with the same ground-truth SQL on the Postgres Chinook.
    It must stay 0 wrong. Personal columns are withheld; search, export, the generated MCP tools and a merged dataset
    (SQLite rows copied into Postgres) work on it.
  * Files: Microsoft's Financial Sample (.xlsx by URL, redirect followed and checked), the vega-datasets cars (JSON array
    by URL and as an upload), and a public Google Sheet (CSV export). Answers are checked against the files themselves.
    A URL import refreshes in place.
  * GraphQL: countries.trevorblades.com, introspected into one read-only tool per query; tool calls and a plain-English
    question are compared with a direct GraphQL request.
  * Refusals: private addresses, non-https, files that aren't what they claim.
Writes eval/connectors.json.
"""
from __future__ import annotations

import base64
import csv
import io
import json
import os
import statistics
import sys
import time
import uuid
from collections import Counter, defaultdict
from pathlib import Path

import httpx
import psycopg

from scripts.check_real import CASES, PG, norm, same

BASE = os.environ.get("LINKIQ_URL", "http://127.0.0.1:8300")
CHINOOK_SQLITE = "https://raw.githubusercontent.com/lerocha/chinook-database/master/ChinookDatabase/DataSources/Chinook_Sqlite.sqlite"
FINANCIAL_XLSX = "https://go.microsoft.com/fwlink/?LinkID=521962"  # Microsoft's Power BI "Financial Sample" workbook
CARS_JSON = "https://raw.githubusercontent.com/vega/vega-datasets/main/data/cars.json"
SHEET = "https://docs.google.com/spreadsheets/d/1BxiMVs0XRA5nFMdKvBdBZjgmUUqptlbs74OgvE2upms/edit#gid=0"  # Google's public "Class Data"
SHEET_CSV = "https://docs.google.com/spreadsheets/d/1BxiMVs0XRA5nFMdKvBdBZjgmUUqptlbs74OgvE2upms/export?format=csv&gid=0"
GRAPHQL = "https://countries.trevorblades.com/"
results: list[dict] = []


def check(name, ok, detail=None):
    results.append({"check": name, "ok": bool(ok), "detail": detail})
    print(("✓" if ok else "✗"), name, "" if ok else json.dumps(detail, default=str)[:600])
    return ok


def api(c, method, path, expect=False, **kw):
    r = c.request(method, path, **kw)
    body = r.json() if "json" in r.headers.get("content-type", "") else r.text
    if expect:
        return r.status_code, body
    if r.status_code >= 400:
        raise RuntimeError(f"{method} {path}: {r.status_code} {str(body)[:400]}")
    return body


def rows_of(answer) -> list[tuple]:
    return [tuple(norm(r[c]) for c in answer["columns"]) for r in answer.get("rows") or []]


def ask(c, ws, q, conv=None):
    return api(c, "POST", f"/api/workspaces/{ws}/ask", json={"question": q, "conversation": conv})


def gql(query, variables=None):
    return httpx.post(GRAPHQL, json={"query": query, "variables": variables or {}}, timeout=30).json()["data"]


def sqlite_part(c) -> dict:
    print("\nSQLite: Chinook file vs the Postgres Chinook ground truth")
    db = api(c, "POST", "/api/sqlite", json={"label": "Chinook file", "url": CHINOOK_SQLITE})
    ws = db["id"]
    check("connect the public Chinook SQLite file by URL (11 tables)", db["tables"] == 11, db)
    withheld = db["withheld"]
    check("personal columns withheld (customer email, phone, address; employee birth date)",
          {"email", "phone", "address"} <= set(withheld.get("main.customer", [])) and "birth_date" in withheld.get("main.employee", [])
          and "invoice_date" not in withheld.get("main.invoice", []), withheld)  # dates kept as text must still read as dates
    info = api(c, "GET", f"/api/workspaces/{ws}")
    check("foreign keys read from the file (invoice_line -> track -> genre ...)", len(info["fks"]) >= 10, info["fks"])
    out, conv, tally = [], None, Counter()
    for question, truth_sql, how in CASES["chinook"]:
        follow = question.startswith("+ ")
        q = question[2:] if follow else question
        started = time.perf_counter()
        answer = ask(c, ws, q, conv if follow else None)
        ms = round((time.perf_counter() - started) * 1000)
        conv = answer.get("conversation")
        truth = []
        if truth_sql:
            with psycopg.connect(PG + "chinook") as conn:
                truth = conn.execute(truth_sql).fetchall()
        ok, note = same(answer, truth, how)
        kind = "correct" if ok else ("wrong" if answer.get("kind") == "answer" or (how == "refusal" and answer.get("kind") == "answer")
                                     else "asked back")
        tally[kind] += 1
        out.append({"question": question, "ok": ok, "outcome": kind, "kind": answer.get("kind"), "planner": answer.get("planner"),
                    "ms": ms, "note": note, "sql": answer.get("sql")})
        print(f"    {'✓' if ok else '·' if kind == 'asked back' else '✗'} {question:<62} {answer.get('planner') or '':<6} {ms:>5} ms {'' if ok else note}")
    check(f"Chinook questions on the SQLite file: {tally['correct']}/{len(out)} correct, {tally['asked back']} asked back, 0 wrong",
          tally["wrong"] == 0 and tally["correct"] >= len(out) - 3, dict(tally))
    sql = next((r["sql"] for r in out if r["sql"]), "")
    check("the SQL shown is SQLite (the file's own table names, strftime for years)",
          '"InvoiceLine"' in " ".join(r["sql"] or "" for r in out) and "strftime" in " ".join(r["sql"] or "" for r in out), sql[:200])

    exp = c.get(f"/api/workspaces/{ws}/export", params={"table": "main.customer"})
    head = next(csv.reader(io.StringIO(exp.text)))
    check("export a table of the SQLite file as CSV (personal columns left out)",
          exp.status_code == 200 and "country" in head and "email" not in head and exp.text.count("\n") == 60, head)
    hits = {}
    for _ in range(90):
        r = c.get(f"/api/workspaces/{ws}/search", params={"q": "AC/DC", "mode": "hybrid"})
        hits = r.json() if r.status_code == 200 else {}
        if hits.get("hits"):
            break
        time.sleep(2)
    check("search the SQLite file (hybrid index built from its rows)",
          any("AC/DC" in h.get("text", "") for h in hits.get("hits", [])), {k: hits.get(k) for k in ("indexed", "note")})
    return {"workspace": ws, "questions": out, "tally": dict(tally)}


def files_part(c, chinook_ws) -> dict:
    print("\nFiles: XLSX and JSON by URL and upload, Google Sheets")
    tag = uuid.uuid4().hex[:4]
    # Excel by URL: the redirect from go.microsoft.com is followed hop by hop
    fin = api(c, "POST", "/api/datasets/url", json={"name": f"Financial {tag}", "url": FINANCIAL_XLSX})
    check("Excel (.xlsx) by URL: Microsoft's Financial Sample, 700 rows", fin.get("format") == "xlsx" and fin["dataset"]["rows"] == 700,
          {k: fin.get(k) for k in ("format", "sheet")} | {"rows": fin.get("dataset", {}).get("rows")})
    import openpyxl
    raw = httpx.get(FINANCIAL_XLSX, follow_redirects=True, timeout=60).content
    sheet = openpyxl.load_workbook(io.BytesIO(raw), read_only=True, data_only=True).active
    rows = list(sheet.iter_rows(values_only=True))
    hdr = [str(h).strip() for h in rows[0]]
    profit = defaultdict(float)
    for r in rows[1:]:
        profit[r[hdr.index("Country")]] += float(r[hdr.index("Profit")])
    a = ask(c, fin["workspace"], "total profit by country")
    want = sorted(((k, norm(v)) for k, v in profit.items()), key=lambda x: -x[1])
    check("ask the workbook: total profit by country equals the file", a.get("kind") == "answer" and rows_of(a) == want,
          {"got": rows_of(a)[:3], "want": want[:3], "kind": a.get("kind"), "msg": a.get("message")})

    up = api(c, "POST", "/api/datasets/file", json={"name": f"Financial upload {tag}", "filename": "Financial Sample.xlsx",
                                                    "content": base64.b64encode(raw).decode()})
    check("Excel (.xlsx) upload: same 700 rows and columns", up["dataset"]["rows"] == 700 and up["dataset"]["plan"]["columns"] == fin["dataset"]["plan"]["columns"],
          up["dataset"]["plan"]["columns"])

    # JSON by URL and by upload
    cars = httpx.get(CARS_JSON, timeout=30).json()
    js = api(c, "POST", "/api/datasets/url", json={"name": f"Cars {tag}", "url": CARS_JSON})
    check("JSON array by URL: vega-datasets cars, 406 records", js.get("format") == "json" and js["dataset"]["rows"] == len(cars) == 406, js.get("dataset", {}).get("rows"))
    hp = defaultdict(list)
    for car in cars:
        if car["Horsepower"] is not None:
            hp[car["Origin"]].append(car["Horsepower"])
    want = sorted(((k, norm(statistics.mean(v))) for k, v in hp.items()), key=lambda x: -x[1])
    a = ask(c, js["workspace"], "average horsepower by origin")
    check("ask the JSON: average horsepower by origin equals the file", a.get("kind") == "answer" and rows_of(a) == want,
          {"got": rows_of(a), "want": want, "msg": a.get("message")})
    jup = api(c, "POST", "/api/datasets/file", json={"name": f"Cars upload {tag}", "format": "json", "text": json.dumps(cars)})
    check("JSON upload: same 406 records", jup["dataset"]["rows"] == 406, jup["dataset"]["rows"])
    exp = c.get(f"/api/workspaces/{js['workspace']}/export", params={"table": f"ds_cars_{tag}.cars_{tag}"})
    check("export the JSON dataset as CSV (406 rows)", exp.status_code == 200 and exp.text.strip().count("\n") == 406, exp.text[:120])

    # Google Sheet by share link
    sheet_rows = list(csv.DictReader(io.StringIO(httpx.get(SHEET_CSV, follow_redirects=True, timeout=30).text)))
    gs = api(c, "POST", "/api/datasets/url", json={"name": f"Class data {tag}", "url": SHEET})
    check("Google Sheet by share link (CSV export, redirect checked)", gs["dataset"]["rows"] == len(sheet_rows) and gs["dataset"]["source"]["type"] == "sheet",
          {"rows": gs["dataset"]["rows"], "want": len(sheet_rows)})
    check("the sheet id is not shown in full (it is the sheet's key)", "1BxiMVs0XRA5nFMdKvBdBZjgmUUqptlbs74OgvE2upms" not in json.dumps(gs), gs["dataset"]["source"]["url"])
    by_major = sorted(Counter(r["Major"] for r in sheet_rows).items(), key=lambda x: (-x[1], x[0]))
    a = ask(c, gs["workspace"], "how many students per major")
    got = sorted(rows_of(a), key=lambda x: (-x[1], x[0])) if a.get("kind") == "answer" else []
    check("ask the sheet: students per major equals the sheet", got == [(k, norm(v)) for k, v in by_major],
          {"got": got, "want": by_major, "msg": a.get("message")})
    ref = api(c, "POST", f"/api/workspaces/{gs['workspace']}/refresh")
    check("refresh the sheet in place (same workspace, rows re-read, personal data checked again)",
          sum(ref["rows"].values()) == len(sheet_rows) and ref["workspace"] == gs["workspace"], ref)
    listing = api(c, "GET", "/api/datasets")
    mine = next((d for d in listing["datasets"] if d["workspace"] == gs["workspace"]), {})
    check("dataset listing shows where it came from, never the encrypted URL", (mine.get("source") or {}).get("type") == "sheet"
          and "secret" not in json.dumps(listing), mine.get("source"))

    # SQLite rows into a merged dataset, joined with the workbook by country
    spec = {"name": f"Invoices and profit {tag}", "inputs": [
        {"alias": "a", "workspace": chinook_ws, "table": "main.invoice", "columns": ["invoice_id", "billing_country", "total"]},
        {"alias": "b", "workspace": fin["workspace"], "table": f"ds_financial_{tag}.financial_{tag}",
         "join": {"how": "left", "on": [{"left": "a.billing_country", "right": "country"}]},
         "aggregate": {"group_by": ["country"], "metrics": [{"op": "sum", "column": "profit", "as": "profit"}]}}]}
    merged = api(c, "POST", "/api/datasets", json=spec)
    check("merge SQLite rows with the workbook into a dataset (412 invoices, joined by country)",
          merged.get("dataset", {}).get("rows") == 412, {k: merged.get(k) for k in ("workspace", "label")} | {"rows": merged.get("dataset", {}).get("rows")})

    token = api(c, "POST", "/api/tokens", json={"label": "connectors"})["token"]
    man = httpx.get(f"{BASE}/api/mcp/manifest", headers={"Authorization": f"Bearer {token}"}, timeout=120).json()
    names = [t["name"] for t in man["tools"]]
    check("generated MCP tools cover the SQLite tables and the imported files",
          any("chinook_file" in n and "invoice" in n for n in names) and any("cars" in n for n in names), names[:40])
    return {"financial": fin["workspace"], "cars": js["workspace"], "sheet": gs["workspace"]}


def graphql_part(c) -> dict:
    print("\nGraphQL: countries.trevorblades.com")
    sys_ = api(c, "POST", "/api/systems", json={"label": "Countries", "kind": "graphql", "url": GRAPHQL})
    ws = sys_["id"]
    info = api(c, "GET", f"/api/workspaces/{ws}")
    tools = {t["name"]: t for t in info["tools"]}
    check("introspect: one read-only tool per Query field", {"countries", "country", "continents", "languages"} <= set(tools)
          and all(t["read_only"] and t["enabled"] for t in tools.values()), sorted(tools))
    br = api(c, "POST", f"/api/workspaces/{ws}/system/call", json={"tool": "country", "arguments": {"code": "BR"}})
    truth = gql('{ country(code: "BR") { name capital currency } }')["country"]
    row = br["rows"][0]
    check("call country(code: BR): equal to a direct GraphQL request", {k: row.get(k) for k in truth} == truth, {"row": row, "truth": truth})
    check("personal-looking columns are withheld from GraphQL results (phone)", "phone" in br["withheld_columns"], br["withheld_columns"])
    oc = api(c, "POST", f"/api/workspaces/{ws}/system/call", json={"tool": "countries", "arguments": {"filter": {"continent": {"eq": "OC"}}}})
    truth = gql('{ countries(filter: {continent: {eq: "OC"}}) { code } }')["countries"]
    check("call countries(filter: continent OC): same countries as a direct request",
          sorted(r["code"] for r in oc["rows"]) == sorted(t["code"] for t in truth), {"got": len(oc["rows"]), "want": len(truth)})
    code, bad = api(c, "POST", f"/api/workspaces/{ws}/system/call", expect=True, json={"tool": "countries", "arguments": {"filter": {"planet": "Mars"}}})
    check("inputs that don't fit the schema are refused before any request", code == 422, bad)
    a = api(c, "POST", f"/api/workspaces/{ws}/ask", json={"question": "list all continents"})
    truth = sorted(x["name"] for x in gql("{ continents { name } }")["continents"])
    got = sorted(r.get("name") for r in a.get("rows") or [])
    check("ask in plain English: 'list all continents' runs the continents query (7, equal to GraphQL)",
          a.get("kind") == "answer" and got == truth, {"kind": a.get("kind"), "got": got, "msg": a.get("message")})
    a = api(c, "POST", f"/api/workspaces/{ws}/ask", json={"question": "show the country with code JP"})
    jp = gql('{ country(code: "JP") { name capital } }')["country"]
    ok = (a.get("kind") == "answer" and a["rows"] and a["rows"][0].get("capital") == jp["capital"]) or \
         (a.get("kind") == "confirm" and (a.get("arguments") or {}).get("code") in (None, "JP"))
    check("ask 'show the country with code JP': answered from GraphQL (or the form, never a guess)", ok,
          {"kind": a.get("kind"), "rows": (a.get("rows") or [])[:1], "args": a.get("arguments"), "msg": a.get("message")})
    return {"workspace": ws, "tools": len(tools)}


def refusals_part(c):
    print("\nRefusals")
    for name, path, body, codes in [
        ("a private address is refused", "/api/datasets/url", {"name": "Private", "url": "http://127.0.0.1:5432/x.csv"}, {422}),
        ("plain http to a public host is refused", "/api/datasets/url", {"name": "Plain", "url": "http://example.com/data.csv"}, {422}),
        ("a cloud metadata address is refused", "/api/datasets/url", {"name": "Meta", "url": "http://169.254.169.254/latest/meta-data"}, {422}),
        ("a file that isn't SQLite is refused as a database", "/api/sqlite", {"label": "Not a db", "content": base64.b64encode(b"a,b\n1,2\n").decode()}, {422}),
        ("a SQLite file is not imported as a spreadsheet", "/api/datasets/file",
         {"name": "Wrong kind", "content": base64.b64encode(b"SQLite format 3\x00" + b"\x00" * 600).decode()}, {422}),
        ("a sqlite:// URL is never accepted from a person", "/api/workspaces", {"label": "Sneaky", "url": "sqlite:///etc/passwd"}, {422}),
    ]:
        code, body = api(c, "POST", path, expect=True, json=body)
        check(name, code in codes, {"status": code, "body": body})


def main() -> int:
    c = httpx.Client(base_url=BASE, timeout=900)
    api(c, "POST", "/api/signup", json={"name": "Connectors", "email": f"c{uuid.uuid4().hex[:6]}@example.com", "password": "connectors-pass"})
    started = time.time()
    lite = sqlite_part(c)
    files = files_part(c, lite["workspace"])
    graph = graphql_part(c)
    refusals_part(c)
    out = {"when": time.strftime("%Y-%m-%d %H:%M"), "passed": sum(r["ok"] for r in results), "total": len(results),
           "seconds": round(time.time() - started), "sqlite": {"tally": lite["tally"], "questions": lite["questions"]},
           "files": files, "graphql": graph, "checks": results}
    Path("eval/connectors.json").write_text(json.dumps(out, indent=2, default=str) + "\n")
    print(f"\n{out['passed']}/{out['total']} passed -> eval/connectors.json")
    return 0 if out["passed"] == out["total"] else 1


if __name__ == "__main__":
    sys.exit(main())
