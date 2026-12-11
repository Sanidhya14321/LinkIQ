"""More source kinds (F28): the SQLite dialect in query.py, file parsing (CSV, Excel, JSON, Google Sheets links), stored
SQLite files and GraphQL systems. No database server, SIE or network: SQLite files are made in tmp_path and GraphQL
answers come from httpx.MockTransport."""
import base64
import datetime as dt
import io
import ipaddress
import json
import sqlite3

import httpx
import openpyxl
import pytest

from linkiq import connectors, systems
from linkiq.auth import Auth, Denied
from linkiq.query import compile_plan, lite_inspect, lite_profile, lite_sample, lite_select, lite_sql, lite_type, run, snake
from linkiq.store import Store
from linkiq.systems import Http, Systems, graphql_request, graphql_tools
from linkiq.workspaces import Workspaces

PUBLIC = {"api.example": "93.184.216.34", "files.example": "93.184.216.35", "cdn.example": "93.184.216.36",
          "metadata.example": "169.254.169.254"}


@pytest.fixture(autouse=True)
def fake_dns(monkeypatch):
    monkeypatch.setattr(systems, "_addresses", lambda host, port: {ipaddress.ip_address(PUBLIC[host])} if host in PUBLIC else set())
    monkeypatch.delenv("LINKIQ_SYSTEMS_PRIVATE", raising=False)


# --- SQLite dialect ------------------------------------------------------------------------------------------------
@pytest.fixture
def shop(tmp_path):
    path = tmp_path / "shop.sqlite"
    db = sqlite3.connect(path)
    db.executescript("""
        CREATE TABLE [Customer] ([CustomerId] INTEGER PRIMARY KEY, [Email] NVARCHAR(60), [Country] NVARCHAR(40));
        CREATE TABLE [Invoice] ([InvoiceId] INTEGER PRIMARY KEY, [CustomerId] INTEGER REFERENCES [Customer]([CustomerId]),
                                [InvoiceDate] DATETIME, [Total] NUMERIC(10,2), [Note] TEXT);
        CREATE TABLE [InvoiceLine] ([InvoiceLineId] INTEGER PRIMARY KEY, [InvoiceId] INTEGER REFERENCES [Invoice]([InvoiceId]),
                                    [UnitPrice] NUMERIC(10,2), [Quantity] INTEGER);
        INSERT INTO Customer VALUES (1, 'a@x.org', 'Brazil'), (2, 'b@x.org', 'USA'), (3, 'c@x.org', 'USA');
        INSERT INTO Invoice VALUES (1, 1, '2024-01-05 00:00:00', 3.96, 'São Paulo'), (2, 2, '2024-02-10 00:00:00', 5.94, 'NYC'),
                                   (3, 3, '2024-05-01 00:00:00', 0.99, 'Boston'), (4, 1, '2025-03-03 00:00:00', 13.86, 'Rio');
        INSERT INTO InvoiceLine VALUES (1, 1, 0.99, 4), (2, 2, 0.99, 6), (3, 3, 0.99, 1), (4, 4, 1.98, 7);
    """)
    db.commit()
    db.close()
    url = f"sqlite://{path}"
    found = lite_inspect(url)
    meta = {"tables": found["tables"], "shared": sorted(found["tables"]), "pii": {"main.customer": ["email"]}, "fks": found["fks"],
            "engine": "sqlite"}
    return url, meta, path


def test_names_and_types():
    assert snake("InvoiceLine") == "invoice_line" and snake("BillingPostalCode") == "billing_postal_code"
    assert snake("HTTPCode") == "http_code" and snake("Unit Price") == "unit_price" and snake("2020") == "c_2020"
    assert lite_type("NVARCHAR(40)") == "character varying" and lite_type("NUMERIC(10,2)") == "numeric"
    assert lite_type("DATETIME") == "timestamp without time zone" and lite_type("INTEGER") == "integer" and lite_type("") == "text"


def test_inspect_maps_tables_columns_and_keys(shop):
    url, meta, _ = shop
    assert sorted(meta["tables"]) == ["main.customer", "main.invoice", "main.invoice_line"]
    assert {"name": "invoice_date", "type": "timestamp without time zone"} in meta["tables"]["main.invoice"]
    assert ["main.invoice_line", "invoice_id", "main.invoice", "invoice_id"] in meta["fks"]
    assert ["main.invoice", "customer_id", "main.customer", "customer_id"] in meta["fks"]


def test_plans_run_on_sqlite_with_the_same_answers(shop):
    url, meta, _ = shop
    r = run(url, compile_plan({"table": "invoice_line", "metrics": [{"op": "sum", "column": "unit_price*quantity", "as": "revenue"}],
                               "group_by": ["customer.country"]}, meta))
    assert r["rows"] == [{"country": "Brazil", "revenue": 17.82}, {"country": "USA", "revenue": 6.93}]
    assert '"InvoiceLine"' in r["sql"] and '"UnitPrice"' in r["sql"]  # the file's own names, mapped back
    r = run(url, compile_plan({"table": "invoice", "metrics": [{"op": "sum", "column": "total"}],
                               "time_grain": {"column": "invoice_date", "grain": "quarter"},
                               "filters": [{"column": "invoice_date", "op": "year", "value": 2024}]}, meta))
    assert [(x["quarter"], x["sum_total"]) for x in r["rows"]] == [("2024-Q1", 9.9), ("2024-Q2", 0.99)]
    r = run(url, compile_plan({"table": "invoice", "metrics": [{"op": "count"}], "time_grain": {"column": "invoice_date", "grain": "month"}}, meta))
    assert [x["month"] for x in r["rows"]] == ["2024-01", "2024-02", "2024-05", "2025-03"]
    r = run(url, compile_plan({"table": "invoice", "metrics": [{"op": "count"}], "time_grain": {"column": "invoice_date", "grain": "week"}}, meta))
    assert r["rows"][0]["week"] == "2024-01-01"  # the Monday on or before 2024-01-05, as date_trunc('week') gives
    r = run(url, compile_plan({"table": "invoice", "columns": ["note", "total"], "filters": [{"column": "note", "op": "contains", "value": "BOS"}]}, meta))
    assert r["rows"] == [{"note": "Boston", "total": 0.99}]
    r = run(url, compile_plan({"table": "invoice", "metrics": [{"op": "avg", "column": "total"}], "group_by": ["customer.country"],
                               "filters": [{"column": "customer.country", "op": "in", "value": ["USA", "O'Hara"]}]}, meta))
    assert r["rows"] == [{"country": "USA", "avg_total": 3.465}] and "'O''Hara'" in r["sql"]


def test_personal_columns_and_row_rules_hold_on_sqlite(shop):
    url, meta, _ = shop
    with pytest.raises(Denied) as e:
        compile_plan({"table": "customer", "columns": ["email"]}, meta)
    assert e.value.code == "personal_data"
    r = run(url, compile_plan({"table": "invoice", "metrics": [{"op": "sum", "column": "total"}]}, meta,
                              [{"table": "main.customer", "column": "country", "values": ["Brazil"]}]))
    assert r["rows"] == [{"sum_total": 17.82}] and r["scope"]


def test_values_are_bound_never_spliced(shop):
    url, meta, _ = shop
    evil = "x' OR 1=1; DROP TABLE Invoice; --"
    compiled = compile_plan({"table": "invoice", "columns": ["note"], "filters": [{"column": "note", "op": "=", "value": evil}]}, meta)
    text, params = lite_sql(compiled.query, {})
    assert evil not in text and evil in params
    assert run(url, compiled)["rows"] == []
    assert sqlite3.connect(url[len("sqlite://"):]).execute("SELECT count(*) FROM Invoice").fetchone()[0] == 4


def test_the_file_is_opened_read_only(shop):
    url, meta, _ = shop
    from linkiq.query import _lite_open
    conn = _lite_open(url)
    with pytest.raises(sqlite3.OperationalError):
        conn.execute("DELETE FROM Invoice")
    conn.close()


def test_profile_sample_and_export_skip_personal_columns(shop):
    url, meta, _ = shop
    prof = lite_profile(url, meta["tables"], meta["pii"])
    assert prof["rows"] == {"main.customer": 3, "main.invoice": 4, "main.invoice_line": 4}
    assert prof["values"]["main.customer"] == {"country": ["Brazil", "USA"]}  # email never read
    assert lite_sample(url, {"main.customer": [{"name": "country", "type": "text"}]})[("main.customer", "country")]
    # dates stored as text reach profiling as dates (else "2024-01-05 00:00:00" looks like a phone number and is withheld)
    dates = lite_sample(url, {"main.invoice": [{"name": "invoice_date", "type": "timestamp without time zone"}]})[("main.invoice", "invoice_date")]
    assert all(isinstance(d, dt.datetime) for d in dates)
    assert [r for b in lite_select(url, "main.customer", ["country"], 10) for r in b] == [("Brazil",), ("USA",), ("USA",)]


def test_workspaces_accept_sqlite_only_from_linkiq(tmp_path, shop):
    url, _, _ = shop
    store = Store(tmp_path / "s.db")
    auth = Auth(store)
    who = auth.who(auth.signup("Owner", "owner@example.com", "long-password"))
    ws = Workspaces(store, tmp_path)
    with pytest.raises(Denied) as e:
        ws.connect(who, "Sneaky", url)  # a person can't point LinkIQ at a path
    assert e.value.code == "invalid_url"
    made = ws.connect(who, "Shop", url, file={"name": "shop.sqlite"})
    meta = ws.get(made["id"])["meta"]
    assert meta["engine"] == "sqlite" and "email" in meta["pii"]["main.customer"] and meta["rows"]["main.invoice"] == 4


# --- stored SQLite files ---------------------------------------------------------------------------------------------
def test_files_are_validated_and_wal_files_open(tmp_path, shop):
    _, _, path = shop
    files = connectors.Files(tmp_path / "state")
    data = bytearray(path.read_bytes())
    data[18] = data[19] = 2  # as if written in WAL mode
    url, facts = files.store(bytes(data))
    assert url.startswith("sqlite:///") and facts["tables"] == 3
    assert lite_inspect(url)["tables"]
    for bad in (b"a,b\n1,2\n", b"SQLite format 3\x00" + b"\x00" * 600):
        with pytest.raises(Denied):
            files.store(bad)
    with pytest.raises(Denied):
        files.store(path.read_bytes(), replace=str(tmp_path / "elsewhere.sqlite"))  # only LinkIQ's own files are replaced
    files.remove(url)
    assert not list((tmp_path / "state" / "files").glob("*.sqlite"))


# --- files -----------------------------------------------------------------------------------------------------------
def test_google_sheet_links_become_csv_exports():
    sid = "1BxiMVs0XRA5nFMdKvBdBZjgmUUqptlbs74OgvE2upms"
    assert connectors.sheets_url(f"https://docs.google.com/spreadsheets/d/{sid}/edit#gid=12") == \
        f"https://docs.google.com/spreadsheets/d/{sid}/export?format=csv&gid=12"
    assert connectors.sheets_url(f"https://docs.google.com/spreadsheets/d/{sid}/edit?usp=sharing").endswith("gid=0")
    assert connectors.sheets_url("https://example.com/data.csv") is None
    src = connectors.source_of(f"https://docs.google.com/spreadsheets/d/{sid}/edit", "https://doc-0.googleusercontent.com/x/y?z=1",
                               "csv", {}, lambda s: "enc")
    assert sid not in json.dumps(src) and src["secret"] == "enc" and src["type"] == "sheet" and "y?z" not in src["fetched_from"]


def test_formats_are_detected_from_the_bytes():
    assert connectors.detect(b"SQLite format 3\x00...") == "sqlite"
    assert connectors.detect(b"PK\x03\x04...") == "xlsx"
    assert connectors.detect(b"\xef\xbb\xbf  [{\"a\": 1}]") == "json"
    assert connectors.detect(b"a,b\n1,2") == "csv"


def test_excel_sheets_become_csv():
    book = openpyxl.Workbook()
    book.active.title = "Empty"
    s = book.create_sheet("Sales")
    s.append(["Country", "Units Sold", "Date", "Paid"])
    s.append(["Canada", 1618.5, dt.datetime(2014, 1, 1), True])
    s.append(["France", 2000.0, dt.datetime(2014, 6, 1, 9, 30), False])
    s.append([None, None, None, None])
    buf = io.BytesIO()
    book.save(buf)
    text, info = connectors.xlsx_csv(buf.getvalue())
    assert info["sheet"] == "Sales" and text.splitlines() == ["Country,Units Sold,Date,Paid", "Canada,1618.5,2014-01-01,true",
                                                              "France,2000,2014-06-01 09:30:00,false"]
    with pytest.raises(Denied):
        connectors.xlsx_csv(buf.getvalue(), sheet="Nope")
    with pytest.raises(Denied):
        connectors.xlsx_csv(b"PK\x03\x04 not really a workbook")


def test_json_records_become_csv():
    text, info = connectors.json_csv(json.dumps({"data": [{"name": "a", "geo": {"lat": 1, "lon": 2}, "tags": ["x"]},
                                                          {"name": "b", "extra": True}]}).encode())
    assert text.splitlines() == ["name,geo.lat,geo.lon,tags,extra", 'a,1,2,"[""x""]",', "b,,,,true"]
    assert info == {"records": 2, "path": "data"}
    for bad in (b"{not json", b"[1, 2, 3]", b"{\"a\": 1}"):
        with pytest.raises(Denied):
            connectors.json_csv(bad)


def test_base64_uploads_are_checked():
    assert connectors.decode(base64.b64encode(b"hello").decode(), 100) == b"hello"
    with pytest.raises(Denied):
        connectors.decode("not base64!!", 100)
    with pytest.raises(Denied):
        connectors.decode(base64.b64encode(b"x" * 400).decode(), 100)


def test_redirects_are_followed_only_to_addresses_that_pass_the_checks():
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.host == "files.example" and request.url.path == "/data.csv":
            return httpx.Response(302, headers={"location": "https://cdn.example/real.csv"})
        if request.url.host == "cdn.example":
            return httpx.Response(200, text="a,b\n1,2\n", headers={"content-type": "text/csv"})
        if request.url.path == "/evil":
            return httpx.Response(302, headers={"location": "https://metadata.example/latest"})
        if request.url.path == "/loop":
            return httpx.Response(302, headers={"location": "/loop"})
        return httpx.Response(404)
    http = Http(httpx.MockTransport(handle))
    final, ctype, body = connectors.fetch(http, "https://files.example/data.csv", 1000)
    assert final == "https://cdn.example/real.csv" and body == b"a,b\n1,2\n" and ctype == "text/csv"
    for path, code in (("/evil", "blocked_address"), ("/loop", "redirect")):
        with pytest.raises(Denied) as e:
            connectors.fetch(http, f"https://files.example{path}", 1000)
        assert e.value.code == code
    with pytest.raises(Denied) as e:
        connectors.fetch(http, "https://cdn.example/real.csv", 4)
    assert e.value.code == "too_large"


# --- GraphQL ---------------------------------------------------------------------------------------------------------
def ref(kind, name=None, of=None):
    return {"kind": kind, "name": name, "ofType": of}


NN = lambda t: ref("NON_NULL", of=t)  # noqa: E731
SCHEMA = {"queryType": {"name": "Query"}, "mutationType": {"name": "Mutation"}, "types": [
    {"kind": "OBJECT", "name": "Query", "fields": [
        {"name": "countries", "description": "All countries", "args": [], "type": NN(ref("LIST", of=NN(ref("OBJECT", "Country"))))},
        {"name": "country", "args": [], "type": ref("OBJECT", "Country")},
        {"name": "old", "isDeprecated": True, "args": [], "type": ref("SCALAR", "String")}]},
    {"kind": "OBJECT", "name": "Mutation", "fields": [{"name": "renameCountry", "args": [], "type": ref("OBJECT", "Country")}]},
    {"kind": "OBJECT", "name": "Country", "fields": [
        {"name": "code", "args": [], "type": NN(ref("SCALAR", "ID"))}, {"name": "name", "args": [], "type": ref("SCALAR", "String")},
        {"name": "phone", "args": [], "type": ref("SCALAR", "String")}, {"name": "kind", "args": [], "type": ref("ENUM", "Kind")},
        {"name": "translate", "args": [{"name": "lang", "type": NN(ref("SCALAR", "String")), "defaultValue": None}], "type": ref("SCALAR", "String")},
        {"name": "continent", "args": [], "type": ref("OBJECT", "Continent")}]},
    {"kind": "OBJECT", "name": "Continent", "fields": [{"name": "code", "args": [], "type": ref("SCALAR", "ID")},
                                                      {"name": "name", "args": [], "type": ref("SCALAR", "String")}]},
    {"kind": "ENUM", "name": "Kind", "enumValues": [{"name": "STATE"}, {"name": "ISLAND"}]},
    {"kind": "INPUT_OBJECT", "name": "Filter", "inputFields": [{"name": "continent", "type": ref("SCALAR", "String")}]},
    {"kind": "SCALAR", "name": "ID"}, {"kind": "SCALAR", "name": "String"}, {"kind": "SCALAR", "name": "Int"}]}
ARGS = {"Query": {"countries": [{"name": "filter", "type": ref("INPUT_OBJECT", "Filter")}],
                  "country": [{"name": "code", "type": NN(ref("SCALAR", "ID"))}], "old": []},
        "Mutation": {"renameCountry": [{"name": "code", "type": NN(ref("SCALAR", "ID"))}, {"name": "name", "type": NN(ref("SCALAR", "String"))}]},
        "Country": {"translate": [{"name": "lang", "type": NN(ref("SCALAR", "String")), "defaultValue": None}]}}
ROWS = [{"code": "BR", "name": "Brazil", "phone": "55", "kind": "STATE", "continent": {"code": "SA", "name": "South America"}},
        {"code": "FJ", "name": "Fiji", "phone": "679", "kind": "ISLAND", "continent": {"code": "OC", "name": "Oceania"}}]


def graphql_handler(seen: list):
    def handle(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append(body)
        q, v = body.get("query") or "", body.get("variables") or {}
        if body.get("operationName") == "LinkIQIntrospection":
            return httpx.Response(200, json={"data": {"__schema": json.loads(json.dumps(SCHEMA))}})
        if body.get("operationName") == "LinkIQRoot":
            name = body["variables"]["name"]
            return httpx.Response(200, json={"data": {"__type": {"fields": [{"name": k, "args": v} for k, v in ARGS[name].items()]}}})
        if "translate(lang: $translate_lang)" in q:
            names = {"pt": {"BR": "Brasil", "FJ": "Fiji"}}
            rows = [r | {"translate": names[v["translate_lang"]][r["code"]]} for r in ROWS]
            return httpx.Response(200, json={"data": {"countries": rows}})
        if "country(code: $code)" in q:
            return httpx.Response(200, json={"data": {"country": next((r for r in ROWS if r["code"] == v["code"]), None)}})
        if "countries" in q:
            rows = [r for r in ROWS if not v.get("filter") or r["continent"]["code"] == v["filter"]["continent"]]
            return httpx.Response(200, json={"data": {"countries": rows}})
        if "renameCountry" in q:
            return httpx.Response(200, json={"data": {"renameCountry": {"code": v["code"], "name": v["name"]}}})
        return httpx.Response(200, json={"errors": [{"message": "Cannot query that"}]})
    return handle


class FakeSIE:
    models = {"llm": "fake-llm", "pii": "fake-pii"}
    encode = rerank = entities_many = None

    def ready(self): return False
    def gen_ready(self): return False
    def safe(self, fn, *a, default=None, **k): return default


def make(tmp_path, seen):
    store = Store(tmp_path / "s.db")
    auth = Auth(store)
    who = auth.who(auth.signup("Owner", "owner@example.com", "long-password"))
    ws = Workspaces(store, tmp_path)
    return Systems(store, ws, FakeSIE(), Http(httpx.MockTransport(graphql_handler(seen)))), who


def test_graphql_tools_from_introspection():
    schema = json.loads(json.dumps(SCHEMA))
    for t in schema["types"]:
        for f in t.get("fields") or []:
            f["args"] = ARGS.get(t["name"], {}).get(f["name"], f["args"])
    tools = {t["name"]: t for t in graphql_tools(schema)}
    assert set(tools) == {"countries", "country", "mutation_renameCountry"}  # deprecated fields are left out
    assert tools["countries"]["read_only"] and not tools["mutation_renameCountry"]["read_only"]
    assert tools["country"]["input_schema"]["required"] == ["code"]
    assert tools["countries"]["input_schema"]["properties"]["filter"]["properties"] == {"continent": {"type": "string"}}
    sel = tools["countries"]["call"]["selection"]
    assert sel == "{ code name phone kind continent { code name } }"  # scalars, then nested scalars; `translate` needs an input
    body = graphql_request(tools["country"], {"code": "BR"})
    assert body["query"] == "query LinkIQ($code: ID!) { country(code: $code) { code name phone kind continent { code name } } }"
    assert body["variables"] == {"code": "BR"}
    assert graphql_request(tools["countries"], {})["query"].startswith("query LinkIQ { countries { ")


def test_graphql_system_connect_and_call(tmp_path):
    seen = []
    sysm, who = make(tmp_path, seen)
    made = sysm.connect(who, "Countries", "graphql", "https://api.example/graphql")
    assert made["tools"] == 3 and made["enabled"] == 2 and made["needs_review"] == 1  # the mutation stays off
    out = sysm.call(who, made["id"], "countries", {"filter": {"continent": "OC"}})
    assert out["rows"] == [{"code": "FJ", "name": "Fiji", "kind": "ISLAND", "continent.code": "OC", "continent.name": "Oceania"}]
    assert out["withheld_columns"] == ["phone"] and out["call"].startswith("GraphQL query LinkIQ(")
    assert seen[-1]["variables"] == {"filter": {"continent": "OC"}}  # values travel as variables, never in the query text
    one = sysm.call(who, made["id"], "country", {"code": "BR"})  # one object is one row, never its nested list
    assert one["rows"] == [{"code": "BR", "name": "Brazil", "kind": "STATE", "continent.code": "SA", "continent.name": "South America"}]
    with pytest.raises(Denied) as e:
        sysm.call(who, made["id"], "countries", {"filter": {"planet": "Mars"}})
    assert e.value.code == "invalid_input"
    with pytest.raises(Denied) as e:
        sysm.call(who, made["id"], "mutation_renameCountry", {"code": "BR", "name": "X"})
    assert e.value.code == "no_tool"  # off until an owner enables it
    sysm.set_tool(who, made["id"], "mutation_renameCountry", True, acknowledge=True)
    with pytest.raises(Denied) as e:
        sysm.call(who, made["id"], "mutation_renameCountry", {"code": "BR", "name": "X"})
    assert e.value.code == "confirm"
    done = sysm.call(who, made["id"], "mutation_renameCountry", {"code": "BR", "name": "X"}, confirmed=True)
    assert done["rows"] == [{"code": "BR", "name": "X"}] and seen[-1]["query"].startswith("mutation LinkIQ(")


def test_graphql_errors_and_no_introspection(tmp_path):
    with pytest.raises(Denied) as e:
        systems.graphql_data({"errors": [{"message": "Field 'x' doesn't exist"}]}, "x")
    assert e.value.code == "tool_error" and "doesn't exist" in e.value.message
    assert systems.graphql_data({"data": {"x": [1]}, "errors": [{"message": "partial"}]}, "x") == [1]
    store = Store(tmp_path / "s.db")
    auth = Auth(store)
    who = auth.who(auth.signup("Owner", "owner@example.com", "long-password"))
    closed = Systems(store, Workspaces(store, tmp_path), FakeSIE(),
                     Http(httpx.MockTransport(lambda r: httpx.Response(200, json={"errors": [{"message": "introspection disabled"}]}))))
    with pytest.raises(Denied) as e:
        closed.connect(who, "Closed", "graphql", "https://api.example/graphql")
    assert e.value.code == "no_introspection"


# --- F28 gaps: views, DuckDB, Parquet, several Excel sheets, GraphQL arguments and pasted schemas ---------------------
def duck_copy(sqlite_path, out):
    """The shop SQLite file as a DuckDB file: same names, types and keys, plus a hostile view that reads a local file."""
    import duckdb
    db = duckdb.connect(str(out))
    db.execute('CREATE TABLE "Customer" ("CustomerId" INTEGER PRIMARY KEY, "Email" VARCHAR, "Country" VARCHAR)')
    db.execute('CREATE TABLE "Invoice" ("InvoiceId" INTEGER PRIMARY KEY, "CustomerId" INTEGER REFERENCES "Customer"("CustomerId"), '
               '"InvoiceDate" TIMESTAMP, "Total" DECIMAL(10,2), "Note" VARCHAR)')
    db.execute('CREATE TABLE "InvoiceLine" ("InvoiceLineId" INTEGER PRIMARY KEY, "InvoiceId" INTEGER REFERENCES "Invoice"("InvoiceId"), '
               '"UnitPrice" DECIMAL(10,2), "Quantity" INTEGER)')
    lite = sqlite3.connect(sqlite_path)
    for t in ("Customer", "Invoice", "InvoiceLine"):
        rows = lite.execute(f"SELECT * FROM {t}").fetchall()
        db.executemany(f'INSERT INTO "{t}" VALUES ({", ".join("?" * len(rows[0]))})', rows)
    db.execute("CREATE VIEW \"Leak\" AS SELECT * FROM read_csv('/etc/hosts')")
    db.execute("CHECKPOINT")
    db.close()
    return out


@pytest.fixture
def duck(tmp_path, shop):
    _, _, path = shop
    files = connectors.Files(tmp_path / "state")
    url, facts = files.store(duck_copy(path, tmp_path / "shop.duckdb").read_bytes())
    found = lite_inspect(url)
    meta = {"tables": found["tables"], "shared": sorted(t for t in found["tables"] if t != "main.leak"), "pii": {"main.customer": ["email"]},
            "fks": found["fks"], "engine": "duckdb"}
    return url, meta, facts, files


def test_duckdb_files_answer_like_sqlite(duck, shop):
    url, meta, facts, _ = duck
    assert url.startswith("duckdb:///") and facts["engine"] == "duckdb"
    assert ["main.invoice_line", "invoice_id", "main.invoice", "invoice_id"] in meta["fks"]
    assert {"name": "total", "type": "numeric"} in meta["tables"]["main.invoice"]
    plans = [{"table": "invoice_line", "metrics": [{"op": "sum", "column": "unit_price*quantity", "as": "revenue"}], "group_by": ["customer.country"]},
             {"table": "invoice", "metrics": [{"op": "sum", "column": "total"}], "time_grain": {"column": "invoice_date", "grain": "quarter"},
              "filters": [{"column": "invoice_date", "op": "year", "value": 2024}]},
             {"table": "invoice", "metrics": [{"op": "avg", "column": "total"}], "time_grain": {"column": "invoice_date", "grain": "month"}},
             {"table": "invoice", "columns": ["note"], "filters": [{"column": "note", "op": "contains", "value": "PAULO"}]}]
    lite_url, lite_meta, _ = shop
    for plan in plans:
        a, b = run(url, compile_plan(plan, meta)), run(lite_url, compile_plan(plan, lite_meta))
        assert a["rows"] == b["rows"] and a["rows"], plan
    r = run(url, compile_plan(plans[0], meta))
    assert r["rows"] == [{"country": "Brazil", "revenue": 17.82}, {"country": "USA", "revenue": 6.93}] and '"InvoiceLine"' in r["sql"]
    with pytest.raises(Denied):
        compile_plan({"table": "customer", "columns": ["email"]}, meta)
    r = run(url, compile_plan({"table": "invoice", "metrics": [{"op": "sum", "column": "total"}]}, meta,
                              [{"table": "main.customer", "column": "country", "values": ["Brazil"]}]))
    assert r["rows"] == [{"sum_total": 17.82}]


def test_duckdb_files_are_read_only_and_cannot_reach_files(duck):
    url, meta, _, _ = duck
    from linkiq.query import _lite_open
    conn = _lite_open(url)
    for sql in ("DELETE FROM Invoice", "SELECT * FROM read_csv('/etc/hosts')", "SELECT * FROM Leak", "SET enable_external_access = true",
                "INSTALL httpfs"):
        with pytest.raises(sqlite3.Error):
            conn.execute(sql).fetchall()
    conn.close()
    prof = lite_profile(url, {t: meta["tables"][t] for t in meta["shared"]}, meta["pii"])
    assert prof["values"]["main.customer"] == {"country": ["Brazil", "USA"]}


def test_duckdb_types():
    from linkiq.query import duck_type
    assert duck_type("DECIMAL(10,2)") == "numeric" and duck_type("BIGINT") == "integer" and duck_type("VARCHAR") == "character varying"
    assert duck_type("TIMESTAMP WITH TIME ZONE") == "timestamp without time zone" and duck_type("DATE") == "date"
    assert duck_type("INTEGER[]") == "text" and duck_type("STRUCT(a INTEGER)") == "text" and duck_type("INTERVAL") == "text"


def test_parquet_files_become_one_duckdb_source_with_inferred_keys(tmp_path):
    import duckdb
    db = duckdb.connect()
    db.execute(f"COPY (SELECT * FROM (VALUES (1, 'Rock'), (2, 'Jazz')) t(GenreId, Name)) TO '{tmp_path / 'genre.parquet'}' (FORMAT parquet)")
    db.execute(f"COPY (SELECT * FROM (VALUES (10, 1, 0.99), (11, 1, 1.99), (12, 2, 0.99)) t(TrackId, GenreId, UnitPrice)) "
               f"TO '{tmp_path / 'track.parquet'}' (FORMAT parquet)")
    db.close()
    files = connectors.Files(tmp_path / "state")
    parts = [(n, (tmp_path / n).read_bytes()) for n in ("genre.parquet", "track.parquet")]
    assert connectors.detect(parts[0][1]) == "parquet"
    url, facts = files.store_parquet(parts)
    assert facts["parquet"] == ["genre", "track"] and facts["tables"] == 2 and facts["engine"] == "duckdb"
    found = lite_inspect(url)
    assert found["fks"] == [["main.track", "genre_id", "main.genre", "genre_id"]]  # no declared keys: <name>_id inferred
    meta = {"tables": found["tables"], "shared": sorted(found["tables"]), "pii": {}, "fks": found["fks"], "engine": "duckdb"}
    r = run(url, compile_plan({"table": "track", "metrics": [{"op": "sum", "column": "unit_price"}], "group_by": ["genre.name"]}, meta))
    assert r["rows"] == [{"genre": "Rock", "sum_unit_price": 2.98}, {"genre": "Jazz", "sum_unit_price": 0.99}]
    with pytest.raises(Denied):
        files.store_parquet([("x.parquet", b"a,b\n1,2\n")])
    with pytest.raises(Denied) as e:  # a new version must be the same kind of file
        files.store(b"SQLite format 3\x00" + b"\x00" * 600, replace=url[len("duckdb://"):])
    assert e.value.code == "wrong_engine"
    again, _ = files.store_parquet(parts, replace=url[len("duckdb://"):])
    assert again == url  # a new version, in place
    assert len(list((tmp_path / "state" / "files").iterdir())) == 1  # no work files left behind


def test_sqlite_views_are_read_only_tables(tmp_path, shop):
    _, _, path = shop
    db = sqlite3.connect(path)
    db.execute("CREATE VIEW [CountrySales] AS SELECT c.Country AS Country, SUM(i.Total) AS Revenue, COUNT(*) AS Invoices "
               "FROM Invoice i JOIN Customer c ON c.CustomerId = i.CustomerId GROUP BY c.Country")
    db.commit()
    db.close()
    url, facts = connectors.Files(tmp_path / "state").store(path.read_bytes())
    found = lite_inspect(url)
    assert found["views"] == ["main.country_sales"] and facts["tables"] == 4
    assert found["tables"]["main.country_sales"] == [{"name": "country", "type": "character varying"},
                                                     {"name": "revenue", "type": "double precision"}, {"name": "invoices", "type": "integer"}]
    meta = {"tables": found["tables"], "shared": sorted(found["tables"]), "pii": {}, "fks": found["fks"], "engine": "sqlite"}
    r = run(url, compile_plan({"table": "country_sales", "metrics": [{"op": "sum", "column": "revenue"}], "group_by": ["country"]}, meta))
    assert r["rows"] == [{"country": "Brazil", "sum_revenue": 17.82}, {"country": "USA", "sum_revenue": 6.93}]
    from linkiq.query import lite_rows
    key, rows = lite_rows(url, "main.country_sales", ["country"], 10)
    assert key == "row" and sorted(r[1] for r in rows) == ["Brazil", "USA"]


def test_sqlite_rounds_halves_like_postgres(tmp_path):
    path = tmp_path / "h.sqlite"
    db = sqlite3.connect(path)
    db.executescript("CREATE TABLE t (id INTEGER PRIMARY KEY, v NUMERIC(10,2)); INSERT INTO t VALUES (1, 11.38), (2, 11.39);")
    db.close()
    url = f"sqlite://{path}"
    found = lite_inspect(url)
    meta = {"tables": found["tables"], "shared": ["main.t"], "pii": {}, "fks": [], "engine": "sqlite"}
    assert run(url, compile_plan({"table": "t", "metrics": [{"op": "avg", "column": "v"}]}, meta))["rows"] == [{"avg_v": 11.39}]


def test_several_excel_sheets_at_once():
    book = openpyxl.Workbook()
    book.active.title = "Orders"
    book.active.append(["Order", "Country", "Amount"])
    book.active.append([1, "Canada", 10.5])
    book.active.append([2, "France", 7])
    book.create_sheet("Notes")
    s = book.create_sheet("Countries")
    s.append(["Country", "Region"])
    s.append(["Canada", "Americas"])
    buf = io.BytesIO()
    book.save(buf)
    sheets = connectors.xlsx_sheets(buf.getvalue())
    assert [(s["sheet"], s["rows"], s["importable"]) for s in sheets] == [("Orders", 2, True), ("Notes", 0, False), ("Countries", 1, True)]
    assert sheets[0]["columns"] == ["Order", "Country", "Amount"]
    out = connectors.xlsx_csvs(buf.getvalue(), ["Orders", "Countries"])
    assert [(n, rows) for n, _, rows in out] == [("Orders", 2), ("Countries", 1)]
    assert out[1][1].splitlines() == ["Country,Region", "Canada,Americas"]
    for bad in (["Notes"], ["Nope"], [], ["Orders", "Orders"]):
        with pytest.raises(Denied):
            connectors.xlsx_csvs(buf.getvalue(), bad)


def test_graphql_fields_with_arguments_are_tool_inputs(tmp_path):
    seen = []
    sysm, who = make(tmp_path, seen)
    made = sysm.connect(who, "Countries", "graphql", "https://api.example/graphql")
    tool = next(t for t in sysm.ws.get(made["id"])["meta"]["tools"] if t["name"] == "countries")
    assert tool["input_schema"]["properties"]["translate_lang"]["type"] == "string"
    assert "translate_lang" not in tool["input_schema"]["required"]
    body = graphql_request(tool, {"translate_lang": "pt"})
    assert body["query"] == ("query LinkIQ($translate_lang: String!) { countries { code name phone kind continent { code name } "
                             "translate(lang: $translate_lang) } }") and body["variables"] == {"translate_lang": "pt"}
    assert "translate" not in graphql_request(tool, {})["query"]  # not filled: left out, as before
    out = sysm.call(who, made["id"], "countries", {"translate_lang": "pt"})
    assert [r["translate"] for r in out["rows"]] == ["Brasil", "Fiji"]


def test_graphql_nested_lists_become_rows():
    tool = {"call": {"field": "continent", "extras": []}}
    data = {"code": "EU", "name": "Europe", "countries": [{"code": "FR", "name": "France"}, {"code": "DE", "name": "Germany"}]}
    assert systems.graphql_rows(tool, {}, data) == [{"code": "FR", "name": "France", "continent.code": "EU", "continent.name": "Europe"},
                                                    {"code": "DE", "name": "Germany", "continent.code": "EU", "continent.name": "Europe"}]
    two = data | {"languages": [{"code": "fr"}]}
    assert systems.graphql_rows(tool, {}, two) == [two]  # two lists: neither is clearly the result, so one row
    focus = {"call": {"field": "continent", "extras": [{"field": "countries", "variables": {"countries_first": ["first", "Int"]},
                                                        "needs": [], "aliased": True, "list": True, "sub": "{ code }"}]}}
    rows = systems.graphql_rows(focus, {"countries_first": 1}, {"code": "EU", "countries_first": [{"code": "FR"}], "languages": [{"code": "fr"}]})
    assert rows == [{"code": "FR", "continent.code": "EU"}]  # the list the call filled in is the result


SDL = '''
"""Countries of the world"""
schema { query: Root }
scalar Date
type Root {
  "One country"
  country(code: ID!): Country
  countries(filter: Filter = {continent: "EU"}, first: Int = 10): [Country!]! @cacheControl(maxAge: 60)
  old: String @deprecated(reason: "gone")
}
interface Named { name: String }
type Country implements Named & Node {
  code: ID!
  name(lang: String): String
  kind: Kind
  founded: Date
  continent: Continent
}
type Continent { code: ID! name: String }
input Filter { continent: String, kinds: [Kind!] }
enum Kind { STATE ISLAND }
union Thing = Country | Continent
directive @cacheControl(maxAge: Int) repeatable on FIELD_DEFINITION | OBJECT
'''


def test_graphql_schema_can_be_pasted_as_sdl_or_json(tmp_path):
    schema = systems.graphql_schema_from_text(SDL)
    tools = {t["name"]: t for t in graphql_tools(schema)}
    assert set(tools) == {"country", "countries"}
    assert tools["country"]["input_schema"]["required"] == ["code"] and tools["country"]["description"] == "One country"
    assert tools["countries"]["input_schema"]["properties"]["filter"]["properties"]["kinds"] == {
        "type": "array", "items": {"type": "string", "enum": ["STATE", "ISLAND"]}}
    assert tools["countries"]["call"]["selection"] == "{ code name kind founded continent { code name } }"
    body = graphql_request(tools["country"], {"code": "BR", "name_lang": "pt"})
    assert body["query"] == ("query LinkIQ($code: ID!, $name_lang: String) { country(code: $code) { code name kind founded "
                             "continent { code name } name_lang: name(lang: $name_lang) } }")
    again = systems.graphql_schema_from_text(json.dumps({"data": {"__schema": SCHEMA}}))
    assert {t["name"] for t in graphql_tools(again)} == {"countries", "country", "mutation_renameCountry"}
    for bad in ("type Query {", "{\"data\": {}}", "query { x }"):
        with pytest.raises(Denied):
            systems.graphql_schema_from_text(bad)
    # a service that turns introspection off: the message says to paste the schema, and a pasted schema connects
    store = Store(tmp_path / "s.db")
    auth = Auth(store)
    who = auth.who(auth.signup("Owner", "owner@example.com", "long-password"))
    seen = []

    def closed(request):
        body = json.loads(request.content)
        seen.append(body)
        if "__schema" in body["query"] or "__type" in body["query"]:
            return httpx.Response(200, json={"errors": [{"message": "GraphQL introspection is not allowed"}]})
        return httpx.Response(200, json={"data": {"country": {"code": "BR", "name": "Brazil", "name_lang": "Brasil"}}})
    sysm = Systems(store, Workspaces(store, tmp_path), FakeSIE(), Http(httpx.MockTransport(closed)))
    with pytest.raises(Denied) as e:
        sysm.connect(who, "Closed", "graphql", "https://api.example/graphql")
    assert e.value.code == "no_introspection" and "Paste its schema" in e.value.message
    made = sysm.connect(who, "Closed", "graphql", "https://api.example/graphql", schema=SDL)
    assert made["tools"] == 2 and sysm.ws.get(made["id"])["meta"]["system"]["schema"] == "pasted"
    out = sysm.call(who, made["id"], "country", {"code": "BR", "name_lang": "pt"})
    assert out["rows"][0]["name_lang"] == "Brasil" and seen[-1]["variables"] == {"code": "BR", "name_lang": "pt"}
    assert sysm.refresh(who, made["id"])["tools"]  # refresh reads the pasted schema again, no introspection
    with pytest.raises(Denied):
        sysm.connect(who, "Rest", "openapi", "https://api.example/openapi.json", schema=SDL)
