"""Every bad input a person (or a remote system) can hand the data-in paths: files, file URLs, company systems and CSV
parsing. Each one must end in a clear Denied, never a crash or silently partial data. No network, database or SIE."""
import io
import ipaddress
import json
import time

import httpx
import openpyxl
import pytest

from linkiq import connectors, systems
from linkiq.auth import Denied
from linkiq.datasets import Datasets
from linkiq.systems import Http, MCPClient, Systems, check_arguments, check_url

PUBLIC = {"files.example": "93.184.216.35", "acme.example": "93.184.216.34"}


@pytest.fixture
def fake_dns(monkeypatch):
    real = systems._addresses
    monkeypatch.setattr(systems, "_addresses", lambda host, port: {ipaddress.ip_address(PUBLIC[host])} if host in PUBLIC else real(host, port))
    monkeypatch.delenv("LINKIQ_SYSTEMS_PRIVATE", raising=False)


def denied(fn, *a, **k) -> Denied:
    with pytest.raises(Denied) as e:
        fn(*a, **k)
    return e.value


PARSE = Datasets.__new__(Datasets)._parse_csv


# --- CSV text ----------------------------------------------------------------------------------------------------------
def test_empty_and_header_only_csv_are_refused():
    for text in ("", "a,b\n", "a,b\n,\n\n"):
        assert denied(PARSE, text).code == "empty_csv", repr(text)


def test_column_names_are_unique_valid_and_short():
    long = "x" * 100
    _, _, cols, _ = PARSE(f"{long}1,{long}2,,Name,name,Café,名前\n1,2,3,4,5,6,7\n")
    assert len(set(cols)) == len(cols) and all(len(c) <= 60 for c in cols)
    assert "cafe" in cols


def test_ragged_rows_never_lose_cells():
    header, rows, cols, kinds = PARSE("a,b\n1,2\n3,4,5\n")
    assert len(cols) == 3 and len(kinds) == 3  # the extra cell gets its own column instead of being dropped
    _, _, cols, _ = PARSE("a,b\n1,2,\n3,4,\n")  # trailing commas only: no empty extra column
    assert cols == ["a", "b"]


def test_european_decimals_are_not_read_as_thousands():
    _, _, cols, kinds = PARSE("item;price\nA;3,5\nB;12,25\n")
    assert cols == ["item", "price"] and kinds[1] == "text"  # 3,5 must never load as 35
    _, _, _, kinds = PARSE('n,v\n1,"1,234.5"\n2,"12,000"\n')
    assert kinds[1] == "numeric"


def test_broken_csv_text_is_a_clear_error():
    assert denied(PARSE, 'a,b\n1,"' + "x" * 200000 + "\n").code == "invalid_file"
    _, rows, _, _ = PARSE("a,b\n1,x\x00y\n")  # NUL can't go into Postgres text
    assert rows == [["1", "xy"]]


def test_too_many_columns_is_refused():
    assert denied(PARSE, ",".join(f"c{i}" for i in range(2000)) + "\n" + ",".join("1" * 2000) + "\n").code == "too_large"


# --- encodings and formats ---------------------------------------------------------------------------------------------
def test_text_encodings():
    for raw in ("a,b\nç,2\n".encode("utf-16"), "a,b\nç,2\n".encode("utf-16-be"), b"\xef\xbb\xbfa,b\n\xc3\xa7,2\n",
                "a,b\nç,2\n".encode("latin-1")):
        text, _ = connectors.to_csv(raw, "csv")
        assert text.replace("\r", "") == "a,b\nç,2\n", raw


def test_html_instead_of_a_file_is_refused():
    for raw in (b"<!DOCTYPE html><html><body>Sign in</body></html>", b"\n  <html lang=en><head>"):
        assert denied(connectors.to_csv, raw, "csv").code == "not_a_file"


def test_json_that_is_not_records():
    for raw in (b'"text"', b"42", b"null", b"[]", b"[[1, 2]]", b'{"a": {"b": 1}}', b"", b"[" * 100000):
        assert denied(connectors.json_csv, raw).code == "invalid_file", raw
    wide = json.dumps([{f"k{i}": i for i in range(600)}]).encode()
    assert denied(connectors.json_csv, wide).code == "too_large"  # never cut columns off silently


def xlsx(fill) -> bytes:
    book = openpyxl.Workbook()
    fill(book)
    buf = io.BytesIO()
    book.save(buf)
    return buf.getvalue()


def test_workbooks_empty_multi_sheet_and_formulas():
    empty = xlsx(lambda b: None)
    assert denied(connectors.xlsx_csv, empty).code == "empty_file"

    def two(b):
        b.active.title = "Notes"
        b.active.append(["only a title"])
        s = b.create_sheet("Data")
        s.append(["k", "v"])
        s.append([1, 2])
    text, info = connectors.xlsx_csv(xlsx(two))
    assert info["sheet"] == "Data" and text.splitlines() == ["k,v", "1,2"]

    def formulas(b):
        b.active.append(["a", "b", "total"])
        b.active.append([1, 2, "=A2+B2"])
    assert denied(connectors.xlsx_csv, xlsx(formulas)).code == "formulas_unsaved"  # would load as an empty column

    def chart(b):
        b.active.append(["k", "v"])
        b.active.append([1, 2])
        from openpyxl.chart import BarChart, Reference
        bars = BarChart()
        bars.add_data(Reference(b.active, min_col=2, min_row=1, max_row=2))
        b.create_chartsheet("Chart").add_chart(bars)
    raw = xlsx(chart)
    assert [s["importable"] for s in connectors.xlsx_sheets(raw)] == [True, False]
    assert denied(connectors.xlsx_csv, raw, "Chart").code == "empty_file"


# --- file URLs ---------------------------------------------------------------------------------------------------------
def test_file_urls_that_fail(fake_dns):
    def handle(request):
        if request.url.path == "/missing.csv":
            return httpx.Response(404, text="<html>Not Found</html>")
        if request.url.path == "/private.csv":
            return httpx.Response(403, text="nope")
        if request.url.path == "/slow.csv":
            raise httpx.ReadTimeout("slow")
        return httpx.Response(500, text="boom")
    http = Http(httpx.MockTransport(handle))
    for path, code in (("/missing.csv", "not_found"), ("/private.csv", "file_auth"), ("/slow.csv", "unreachable"),
                       ("/boom.csv", "file_error")):
        e = denied(connectors.fetch, http, f"https://files.example{path}", 1000)
        assert e.code == code and "file" in e.message.lower(), (path, e.message)


def test_a_slow_drip_answer_is_cut_off(fake_dns, monkeypatch):
    monkeypatch.setattr(systems, "DEADLINE", 0.2)

    def drip():
        for _ in range(20):
            time.sleep(0.05)
            yield b"a"
    http = Http(httpx.MockTransport(lambda r: httpx.Response(200, content=drip())))
    assert denied(http.request, "GET", "https://files.example/x.csv").code == "too_slow"


def test_ssrf_addresses_are_refused(monkeypatch):
    monkeypatch.delenv("LINKIQ_SYSTEMS_PRIVATE", raising=False)
    for url in ("https://127.0.0.1/", "https://[::1]/", "https://169.254.169.254/latest", "https://[::ffff:169.254.169.254]/",
                "https://0.0.0.0/", "https://2130706433/", "https://100.100.100.200/", "https://[2002:a9fe:a9fe::1]/",
                "https://[64:ff9b::a9fe:a9fe]/", "https://10.0.0.1/", "https://[fd00::1]/"):
        assert denied(check_url, url).code in ("blocked_address", "private_address"), url
    monkeypatch.setenv("LINKIQ_SYSTEMS_PRIVATE", "1")  # inside a company network: metadata services stay blocked
    for url in ("https://169.254.169.254/", "https://100.100.100.200/", "https://[fd00:ec2::254]/", "https://[2002:a9fe:a9fe::1]/"):
        assert denied(check_url, url).code == "blocked_address", url


# --- company systems ---------------------------------------------------------------------------------------------------
def mcp_replying(answer):
    def handle(request):
        msg = json.loads(request.content)
        if "id" not in msg:
            return httpx.Response(202)
        return answer(msg) if callable(answer) else answer
    return Http(httpx.MockTransport(handle))


def test_malformed_mcp_answers(fake_dns):
    cases = [httpx.Response(200, text="not json", headers={"content-type": "application/json"}),
             httpx.Response(200, text="<html>hi</html>", headers={"content-type": "text/html"}),
             httpx.Response(200, json=[1, 2]),
             lambda m: httpx.Response(200, json={"jsonrpc": "2.0", "id": m["id"], "result": [1]}),
             lambda m: httpx.Response(200, json={"jsonrpc": "2.0", "id": m["id"], "error": "nope"}),
             httpx.Response(401), httpx.Response(500, text="crash")]
    for answer in cases:
        e = denied(MCPClient(mcp_replying(answer), "https://acme.example/mcp", {}).open)
        assert e.status in (422, 502), answer


class NoSIE:
    models = {"llm": "x", "pii": "x"}
    def ready(self): return False
    def gen_ready(self): return False
    def safe(self, fn, *a, default=None, **k): return default


def test_discovery_of_odd_tool_lists_never_crashes(fake_dns, tmp_path):
    def mcp(tools, info):
        def answer(m):
            result = {"protocolVersion": "2025-06-18", "serverInfo": info} if m["method"] == "initialize" else {"tools": tools}
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": m["id"], "result": result})
        return mcp_replying(answer)
    for tools, info in (([{"name": "t", "annotations": "readonly", "inputSchema": "x"}], "srv"),
                        ([{"name": "t"}], {"name": 3})):
        found = Systems(None, None, NoSIE(), mcp(tools, info))._discover("mcp", "https://acme.example/mcp", {"type": "none"}, None)
        assert found["tools"][0]["read_only"] is False and found["tools"][0]["input_schema"] == {"type": "object"}
    specs = [{"openapi": "3.0.0", "servers": ["https://acme.example"], "paths": {"/a": {"get": {}}}},
             {"openapi": "3.0.0", "paths": ["/a"]},
             {"openapi": "3.0.0", "paths": {"/a": {"parameters": "x", "get": {"parameters": {"name": "q"}}}}},
             {"openapi": "3.0.0", "paths": {"/a": {"get": {"parameters": [{"name": "q", "in": "query", "schema": "s",
                                                                            "description": "d"}]}}}},
             {"openapi": "3.0.0", "paths": {"/a": {"post": {"requestBody": {"content": "json"}}}}}]
    for spec in specs:
        http = Http(httpx.MockTransport(lambda r, spec=spec: httpx.Response(200, json=spec)))
        try:
            Systems(None, None, NoSIE(), http)._discover("openapi", "https://acme.example/openapi.json", {"type": "none"}, None)
        except Denied as e:
            assert e.code == "invalid_spec", spec


def test_broken_tool_schemas_leave_judgement_to_the_system():
    for schema in ({"type": "object", "properties": "x"}, {"$ref": "https://evil.example/schema.json"}, {"type": 5},
                   {"properties": {"a": {"pattern": "("}}}):
        assert check_arguments({"input_schema": schema}, {"a": "1"}) == [], schema


def test_graphql_errors_in_odd_shapes():
    for reply in ({"errors": "rate limited"}, {"errors": {"message": "x"}}, {"errors": [None, 3]}):
        e = denied(systems.graphql_data, reply, "f")
        assert e.code == "tool_error"
    assert denied(systems.graphql_data, [1], "f").code == "bad_reply"
