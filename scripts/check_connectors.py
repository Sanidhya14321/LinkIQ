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
  * DuckDB and Parquet: the same Chinook file copied into DuckDB and exported as 11 Parquet files; every Chinook
    question again (0 wrong), plus several hundred plans run in-process on Postgres, the SQLite file and the DuckDB file
    with identical rows. A new version of the SQLite file (with a view) uploaded in place; the view read as a table.
  * Several Excel sheets: Microsoft's customer feedback workbook (Power BI sample), 4 of its 7 sheets as one dataset.
  * GraphQL more: a field with an argument (Country.name(lang:)), a nested list as rows (continent -> countries), a
    pasted introspection result and a pasted SDL schema.
  * Refusals: private addresses, non-https, files that aren't what they claim.
Writes eval/connectors.json.
"""
from __future__ import annotations

import base64
import csv
import io
import itertools
import json
import os
import sqlite3
import statistics
import sys
import time
import uuid
from collections import Counter, defaultdict
from pathlib import Path

import httpx
import psycopg

from linkiq.query import NUMERIC
from scripts.check_real import CASES, PG, norm, same

BASE = os.environ.get("LINKIQ_URL", "http://127.0.0.1:8300")
CHINOOK_SQLITE = "https://raw.githubusercontent.com/lerocha/chinook-database/master/ChinookDatabase/DataSources/Chinook_Sqlite.sqlite"
FINANCIAL_XLSX = "https://go.microsoft.com/fwlink/?LinkID=521962"  # Microsoft's Power BI "Financial Sample" workbook
CARS_JSON = "https://raw.githubusercontent.com/vega/vega-datasets/main/data/cars.json"
SHEET = "https://docs.google.com/spreadsheets/d/1BxiMVs0XRA5nFMdKvBdBZjgmUUqptlbs74OgvE2upms/edit#gid=0"  # Google's public "Class Data"
SHEET_CSV = "https://docs.google.com/spreadsheets/d/1BxiMVs0XRA5nFMdKvBdBZjgmUUqptlbs74OgvE2upms/export?format=csv&gid=0"
GRAPHQL = "https://countries.trevorblades.com/"
# Microsoft's Power BI blog sample: 7 sheets (customers, tickets, devices and small lookup tables), 7.8 MB
FEEDBACK_XLSX = ("https://raw.githubusercontent.com/microsoft/powerbi-desktop-samples/main/Monthly%20Desktop%20Blog%20Samples/"
                 "2019/customerfeedback.xlsx")
DATA = Path(os.environ.get("LINKIQ_DATA_DIR", ".data"))  # downloads and the files made from them (git-ignored)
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


def chinook_questions(c, ws, what: str) -> tuple[list[dict], Counter]:
    """Every Chinook question of check_real asked of a Chinook copy, compared with the Postgres ground truth."""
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
    check(f"Chinook questions on {what}: {tally['correct']}/{len(out)} correct, {tally['asked back']} asked back, 0 wrong",
          tally["wrong"] == 0 and tally["correct"] >= len(out) - 3, dict(tally))
    return out, tally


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
    out, tally = chinook_questions(c, ws, "the SQLite file")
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


# --- F28 gaps: DuckDB, Parquet, SQLite views and new versions, several Excel sheets, GraphQL arguments and schemas -----
def sqlite_to_duckdb(src: Path, dst: Path) -> None:
    """Copy a SQLite file into a new DuckDB file: same table and column names, types, primary and foreign keys."""
    import duckdb
    lite = sqlite3.connect(src)
    tables = [r[0] for r in lite.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
    info = {t: lite.execute(f'PRAGMA table_info("{t}")').fetchall() for t in tables}
    fks = {t: lite.execute(f'PRAGMA foreign_key_list("{t}")').fetchall() for t in tables}
    order, left = [], list(tables)
    while left:  # referenced tables first
        for t in list(left):
            if all(f[2] in order or f[2] == t for f in fks[t]):
                order.append(t)
                left.remove(t)

    def kind(decl: str) -> str:
        d = decl.upper()
        return ("TIMESTAMP" if "DATE" in d or "TIME" in d else "INTEGER" if "INT" in d else
                d.replace("NUMERIC", "DECIMAL") if d.startswith("NUMERIC") else "DOUBLE" if "REAL" in d or "FLOA" in d else "VARCHAR")
    dst.unlink(missing_ok=True)
    duck = duckdb.connect(str(dst))
    for t in order:
        pk = [c[1] for c in sorted(info[t], key=lambda c: c[5]) if c[5]]
        cons = ([f"PRIMARY KEY ({', '.join(chr(34) + p + chr(34) for p in pk)})"] if pk else []) + \
               [f'FOREIGN KEY ("{f[3]}") REFERENCES "{f[2]}" ("{f[4]}")' for f in fks[t]]
        duck.execute(f'CREATE TABLE "{t}" ({", ".join([f"{chr(34)}{c[1]}{chr(34)} {kind(c[2] or str())}" for c in info[t]] + cons)})')
        rows = lite.execute(f'SELECT * FROM "{t}"').fetchall()
        if rows:
            duck.executemany(f'INSERT INTO "{t}" VALUES ({", ".join("?" * len(info[t]))})', rows)
    duck.execute("CHECKPOINT")
    duck.close()
    lite.close()


def dialect_plans(pg_meta: dict) -> list[tuple[str, dict]]:
    """Several hundred plans over Chinook: every measure, grouping (also through joins), time grain and filter kind."""
    plans = []
    for t in ("invoice", "invoice_line", "track", "customer"):
        cols = {c["name"]: c["type"] for c in pg_meta["tables"][f"public.{t}"]}
        nums = [c for c, k in cols.items() if k in NUMERIC and not c.endswith("_id")][:3]
        texts = [c for c, k in cols.items() if k in ("text", "character varying")][:2]
        dates = [c for c, k in cols.items() if "timestamp" in k or k == "date"][:1]
        joins = {"invoice_line": ["track.name", "genre.name", "invoice.billing_country"], "track": ["genre.name", "album.title"]}.get(t, [])
        ms = [[{"op": op, "column": n}] for n in nums for op in ("sum", "avg", "min", "max", "count_distinct")] + [[{"op": "count", "column": "*"}]]
        gs = [[]] + [[g] for g in texts + joins]
        grs = [None] + [{"column": d, "grain": g} for d in dates for g in ("year", "quarter", "month", "week", "day")]
        fs = [[]] + [[{"column": c, "op": "contains", "value": "ra"}] for c in texts[:1]] + \
             [[{"column": d, "op": "year", "value": 2022}] for d in dates] + [[{"column": n, "op": ">", "value": 1}] for n in nums[:1]]
        plans += [(t, {"metrics": m, "group_by": g, "time_grain": gr, "filters": f, "limit": 1000})
                  for m, g, gr, f in itertools.product(ms, gs, grs, fs)]
    return plans


def dialect_check(name: str, file_url: str) -> dict:
    """The same plans on Postgres Chinook and on a Chinook file, compiled by query.py for each engine: rows must match
    (text trimmed: the public file has 'Edinburgh ' where Postgres has 'Edinburgh'; capped results are skipped, since
    ties past the cap may order either way)."""
    from linkiq.auth import Denied
    from linkiq.query import compile_plan, lite_inspect, run
    from linkiq.workspaces import inspect
    chinook = os.environ.get("CHINOOK_URL", "postgresql://chinook_reader@127.0.0.1:55432/chinook")
    pg, fl = inspect(chinook), lite_inspect(file_url)
    pmeta = {"tables": pg["tables"], "shared": sorted(pg["tables"]), "pii": {}, "fks": pg["fks"]}
    fmeta = {"tables": fl["tables"], "shared": sorted(fl["tables"]), "pii": {}, "fks": fl["fks"], "engine": fl["engine"]}

    def rows(r):
        return sorted((tuple(norm(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else (str(v).strip() if v is not None else None)
                             for v in x.values()) for x in r["rows"]), key=repr)
    tally, diffs = Counter(), []
    for t, p in dialect_plans(pmeta):
        try:
            a = run(chinook, compile_plan(p | {"table": f"public.{t}"}, pmeta))
        except Denied:
            tally["refused"] += 1
            continue
        if a["capped"]:
            tally["capped"] += 1
            continue
        b = run(file_url, compile_plan(p | {"table": f"main.{t}"}, fmeta))
        if rows(a) == rows(b):
            tally["same"] += 1
        else:
            tally["different"] += 1
            diffs.append({"plan": p | {"table": t}, "sql": b["sql"][:300]})
    check(f"{name}: {tally['same']} plans give the same rows as Postgres Chinook, {tally['different']} differ",
          tally["different"] == 0 and tally["same"] > 600, {"tally": dict(tally), "diffs": diffs[:3]})
    return dict(tally)


def database_files_part(c, chinook_ws: str) -> dict:
    print("\nDuckDB and Parquet: the public Chinook file as DuckDB and as Parquet files, vs the Postgres ground truth")
    import duckdb
    DATA.mkdir(parents=True, exist_ok=True)
    src = DATA / "chinook_public.sqlite"
    if not src.exists():
        src.write_bytes(httpx.get(CHINOOK_SQLITE, follow_redirects=True, timeout=120).content)
    duck_path = DATA / "chinook.duckdb"
    sqlite_to_duckdb(src, duck_path)
    pq_dir = DATA / "chinook_parquet"
    pq_dir.mkdir(exist_ok=True)
    names = {"InvoiceLine": "invoice_line", "MediaType": "media_type", "PlaylistTrack": "playlist_track"}
    conn = duckdb.connect(str(duck_path), read_only=True)
    for (t,) in conn.execute("SELECT table_name FROM information_schema.tables WHERE table_schema = 'main'").fetchall():
        conn.execute(f"COPY \"{t}\" TO '{pq_dir / (names.get(t, t.lower()) + '.parquet')}' (FORMAT parquet)")
    conn.close()
    out: dict = {"dialect": {"sqlite": dialect_check("SQLite dialect (public Chinook file)", f"sqlite://{src.resolve()}"),
                             "duckdb": dialect_check("DuckDB dialect (Chinook as DuckDB)", f"duckdb://{duck_path.resolve()}")}}

    db = api(c, "POST", "/api/sqlite", json={"label": "Chinook duck", "filename": "chinook.duckdb",
                                              "content": base64.b64encode(duck_path.read_bytes()).decode()})
    check("connect a DuckDB file (11 tables, personal columns withheld)", db["engine"] == "duckdb" and db["tables"] == 11
          and {"email", "phone"} <= set(db["withheld"].get("main.customer", [])), db)
    info = api(c, "GET", f"/api/workspaces/{db['id']}")
    check("foreign keys read from the DuckDB file", len(info["fks"]) >= 10 and info["file"]["engine"] == "duckdb", info["fks"])
    questions, tally = chinook_questions(c, db["id"], "the DuckDB file")
    sqls = " ".join(r["sql"] or "" for r in questions)
    check("the SQL shown is DuckDB's (the file's own names, DECIMAL rounding, date_trunc/strftime)",
          '"InvoiceLine"' in sqls and "DECIMAL(38,10)" in sqls, sqls[:200])
    out["duckdb"] = {"workspace": db["id"], "tally": dict(tally), "questions": questions}

    files = [{"filename": p.name, "content": base64.b64encode(p.read_bytes()).decode()} for p in sorted(pq_dir.glob("*.parquet"))]
    pq = api(c, "POST", "/api/sqlite", json={"label": "Chinook parquet", "files": files})
    check("connect 11 Parquet files as one source (a table each)", pq["engine"] == "duckdb" and pq["tables"] == 11
          and len(pq.get("parquet") or []) == 11, {k: pq.get(k) for k in ("tables", "parquet", "engine")})
    pinfo = api(c, "GET", f"/api/workspaces/{pq['id']}")
    check("Parquet has no keys: <name>_id links are inferred (invoice_line -> track -> genre)",
          ["main.track", "genre_id", "main.genre", "genre_id"] in pinfo["fks"] and ["main.invoice_line", "track_id", "main.track", "track_id"] in pinfo["fks"],
          pinfo["fks"])
    questions, tally = chinook_questions(c, pq["id"], "the Parquet files")
    out["parquet"] = {"workspace": pq["id"], "tally": dict(tally), "questions": questions}

    # a new version of a database file, uploaded in place: same workspace, members and rules; new tables wait to be shared
    copy = DATA / "chinook_view.sqlite"
    copy.write_bytes(src.read_bytes())
    lite = sqlite3.connect(copy)
    lite.execute("CREATE VIEW CountryRevenue AS SELECT BillingCountry, SUM(Total) AS Revenue, COUNT(*) AS Invoices FROM Invoice GROUP BY BillingCountry")
    lite.commit()
    lite.close()
    ref = api(c, "POST", f"/api/workspaces/{chinook_ws}/refresh", json={"filename": "chinook_view.sqlite",
                                                                         "content": base64.b64encode(copy.read_bytes()).decode()})
    check("upload a new version of the SQLite file: same workspace, profiled again, the new view waits to be shared",
          ref["workspace"] == chinook_ws and sum(ref["rows"].values()) > 15000 and "main.country_revenue" in ref["unlockable"],
          {k: ref.get(k) for k in ("workspace", "unlockable")})
    api(c, "POST", f"/api/workspaces/{chinook_ws}/unlock", json={"table": "main.country_revenue"})
    info = api(c, "GET", f"/api/workspaces/{chinook_ws}")
    view = next((t for t in info["tables"] if t["table"] == "main.country_revenue"), {})
    check("a SQLite view is read as a read-only table (typed from its values)", view.get("view") is True
          and {"name": "revenue", "type": "double precision", "withheld": False, "masked": False} in view.get("columns", []), view)
    exp = c.get(f"/api/workspaces/{chinook_ws}/export", params={"table": "main.country_revenue"})
    got = sorted((r["billing_country"], norm(float(r["revenue"]))) for r in csv.DictReader(io.StringIO(exp.text)))
    with psycopg.connect(PG + "chinook") as conn:
        want = sorted((k, norm(v)) for k, v in conn.execute("select billing_country, sum(total) from invoice group by 1").fetchall())
    check("the view's rows equal the Postgres ground truth (24 countries)", got == want, {"got": got[:3], "want": want[:3]})
    a = ask(c, chinook_ws, "total revenue by country")
    check("questions still answer after the new version", a.get("kind") == "answer" and len(a.get("rows") or []) == 24, a.get("message"))
    code, bad = api(c, "POST", f"/api/workspaces/{db['id']}/refresh", expect=True,
                    json={"content": base64.b64encode(copy.read_bytes()).decode()})
    check("a new version must be the same kind of file (SQLite into a DuckDB source is refused)", code == 422, bad)
    return out


def sheets_part(c) -> dict:
    print("\nExcel: several sheets of Microsoft's customer feedback workbook (Power BI sample) as one dataset")
    tag = uuid.uuid4().hex[:4]
    listed = api(c, "POST", "/api/datasets/sheets", json={"url": FEEDBACK_XLSX})
    names = [s["sheet"] for s in listed["sheets"]]
    check("list the workbook's sheets with row counts (7 sheets)", names == ["Customer Table", "Support Tickets", "Device", "Company",
                                                                              "Subscription", "Geography", "Role"], listed)
    chosen = ["Customer Table", "Geography", "Subscription", "Company"]
    made = api(c, "POST", "/api/datasets/url", json={"name": f"Feedback {tag}", "url": FEEDBACK_XLSX, "sheets": chosen})
    ds = made["dataset"]
    import openpyxl
    book = openpyxl.load_workbook(io.BytesIO(httpx.get(FEEDBACK_XLSX, timeout=120).content), read_only=True, data_only=True)
    sheet_rows = {n: [r for r in book[n].iter_rows(values_only=True) if any(v is not None for v in r)] for n in chosen}
    check("4 chosen sheets become 4 tables of one dataset, every row imported",
          [t["sheet"] for t in ds["tables"]] == chosen and all(t["rows"] == len(sheet_rows[t["sheet"]]) - 1 for t in ds["tables"]),
          [(t["table"], t["rows"]) for t in ds["tables"]])
    info = api(c, "GET", f"/api/workspaces/{made['workspace']}")
    check("the sheets are linked by their ID columns (customer_table -> geography)",
          any(f[0].endswith(".customer_table") and f[1] == "geography_id" for f in info["fks"]), info["fks"])
    hdr = sheet_rows["Geography"][0]
    continent = {r[hdr.index("Geography ID")]: r[hdr.index("Continent")] for r in sheet_rows["Geography"][1:]}
    chdr = sheet_rows["Customer Table"][0]
    want = sorted(Counter(continent[r[chdr.index("Geography ID")]] for r in sheet_rows["Customer Table"][1:]).items(), key=lambda x: -x[1])
    a = ask(c, made["workspace"], "number of customers by continent")
    got = sorted(rows_of(a), key=lambda x: -x[-1]) if a.get("kind") == "answer" else []
    ok = got == [(k, norm(v)) for k, v in want]
    check("ask across sheets: customers by continent equals the workbook (joined, or asked back, never wrong)",
          ok or a.get("kind") != "answer", {"got": got, "want": want, "kind": a.get("kind"), "msg": a.get("message")})
    ref = api(c, "POST", f"/api/workspaces/{made['workspace']}/refresh")
    check("refresh the workbook in place: all 4 sheets re-read", sum(ref["rows"].values()) == sum(len(v) - 1 for v in sheet_rows.values()), ref["rows"])
    return {"workspace": made["workspace"], "tables": ds["tables"], "answer_correct": ok}


COUNTRIES_SDL = """
type Query {
  "A country by its ISO code"
  country(code: ID!): Country
  continents: [Continent!]!
}
type Country { code: ID! name(lang: String): String! capital: String currency: String }
type Continent { code: ID! name: String! }
"""


def graphql_more_part(c, ws: str) -> dict:
    print("\nGraphQL: fields with arguments, nested lists as rows, a pasted schema")
    info = api(c, "GET", f"/api/workspaces/{ws}")
    tools = {t["name"]: t for t in info["tools"]}
    props = (tools.get("country") or {}).get("input_schema", {}).get("properties", {})
    check("a field that takes an argument (Country.name(lang:)) is a tool input", "name_lang" in props, sorted(props))
    pt = api(c, "POST", f"/api/workspaces/{ws}/system/call", json={"tool": "country", "arguments": {"code": "BR", "name_lang": "pt"}})
    truth = gql('{ country(code: "BR") { name native: name(lang: "pt") } }')["country"]
    check("call country(code: BR) with name_lang pt: equal to a direct GraphQL request",
          pt["rows"] and pt["rows"][0].get("name_lang") == truth["native"] and pt["rows"][0].get("name") == truth["name"],
          {"row": (pt["rows"] or [{}])[0], "truth": truth})
    oc = api(c, "POST", f"/api/workspaces/{ws}/system/call", json={"tool": "continent", "arguments": {"code": "OC"}})
    truth = gql('{ continent(code: "OC") { name countries { code } } }')["continent"]
    check("continent(code: OC): its countries are the rows (not JSON text), with the continent's fields",
          sorted(r.get("code") for r in oc["rows"]) == sorted(x["code"] for x in truth["countries"])
          and all(r.get("continent.name") == truth["name"] for r in oc["rows"]), {"got": len(oc["rows"]), "cols": oc["columns"][:8]})
    # an introspection result as a person would paste it (read in LinkIQ's two shallow queries: the service caps depth)
    from linkiq.systems import graphql_schema
    schema = {"data": {"__schema": graphql_schema(lambda body: httpx.post(GRAPHQL, json=body, timeout=30).json())}}
    pasted = api(c, "POST", "/api/systems", json={"label": "Countries json", "kind": "graphql", "url": GRAPHQL, "schema": json.dumps(schema)})
    pinfo = api(c, "GET", f"/api/workspaces/{pasted['id']}")
    check("a pasted introspection result (JSON) gives the same query tools", {t["name"] for t in pinfo["tools"]} >= set(tools)
          and pinfo["system"]["schema"] == "pasted", sorted(t["name"] for t in pinfo["tools"]))
    sdl = api(c, "POST", "/api/systems", json={"label": "Countries sdl", "kind": "graphql", "url": GRAPHQL, "schema": COUNTRIES_SDL})
    res = api(c, "POST", f"/api/workspaces/{sdl['id']}/system/call", json={"tool": "continents", "arguments": {}})
    truth = sorted(x["name"] for x in gql("{ continents { name } }")["continents"])
    check("a pasted SDL schema: tools call the live service (continents equal a direct request)", sdl["tools"] == 2
          and sorted(r["name"] for r in res["rows"]) == truth, {"tools": sdl["tools"], "rows": res["rows"][:2]})
    a = api(c, "POST", f"/api/workspaces/{ws}/ask", json={"question": "list the countries of the continent with code OC"})
    got = sorted(r.get("code") for r in a.get("rows") or [])
    want = sorted(x["code"] for x in gql('{ continent(code: "OC") { countries { code } } }')["continent"]["countries"])
    check("ask 'countries of the continent with code OC': rows equal GraphQL (or the form, never a guess)",
          (a.get("kind") == "answer" and got == want) or a.get("kind") in ("confirm", "clarify"),
          {"kind": a.get("kind"), "got": got[:5], "msg": a.get("message")})
    return {"pasted_json": pasted["id"], "pasted_sdl": sdl["id"]}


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
    dbfiles = database_files_part(c, lite["workspace"])
    sheets = sheets_part(c)
    graph |= graphql_more_part(c, graph["workspace"])
    refusals_part(c)
    out = {"when": time.strftime("%Y-%m-%d %H:%M"), "passed": sum(r["ok"] for r in results), "total": len(results),
           "seconds": round(time.time() - started), "sqlite": {"tally": lite["tally"], "questions": lite["questions"]},
           "files": files, "graphql": graph, "duckdb": {k: dbfiles.get(k) for k in ("duckdb", "parquet")},
           "dialect": dbfiles["dialect"], "excel_sheets": sheets, "checks": results}
    Path("eval/connectors.json").write_text(json.dumps(out, indent=2, default=str) + "\n")
    print(f"\n{out['passed']}/{out['total']} passed -> eval/connectors.json")
    return 0 if out["passed"] == out["total"] else 1


if __name__ == "__main__":
    sys.exit(main())
