"""Company systems over HTTPS (systems.py): URL checks, MCP and OpenAPI discovery and calls, grounding, masking.
No network: a fake MCP server and a fake REST service answer through httpx.MockTransport."""
import ipaddress
import json

import httpx
import pytest

from linkiq import systems
from linkiq.auth import Auth, Denied
from linkiq.store import Store
from linkiq.systems import Http, Systems, check_arguments, check_url, clean_auth, grounded, openapi_tools, tabulate
from linkiq.workspaces import Workspaces

PUBLIC = {"acme.example": "93.184.216.34", "metadata.example": "169.254.169.254", "intranet.example": "10.1.2.3",
          "localhost": "127.0.0.1"}


@pytest.fixture(autouse=True)
def fake_dns(monkeypatch):
    monkeypatch.setattr(systems, "_addresses", lambda host, port: {ipaddress.ip_address(PUBLIC[host])} if host in PUBLIC else set())
    monkeypatch.delenv("LINKIQ_SYSTEMS_PRIVATE", raising=False)


TICKETS = [{"id": 1, "status": "open", "priority": "high", "customerEmail": "ana@example.org",
            "summary": "Refund for order 7, call +1 415 555 0101"},
           {"id": 2, "status": "closed", "priority": "low", "customerEmail": "bo@example.org", "summary": "Login works again"}]
MCP_TOOLS = [
    {"name": "list_tickets", "description": "List support tickets, optionally by status",
     "inputSchema": {"type": "object", "properties": {"status": {"type": "string", "enum": ["open", "closed"]}}},
     "annotations": {"readOnlyHint": True, "title": "List tickets"}},
    {"name": "close_ticket", "description": "Close a ticket",
     "inputSchema": {"type": "object", "properties": {"id": {"type": "integer"}}, "required": ["id"]}},
]


def mcp_handler(calls: list):
    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.method == "DELETE":
            return httpx.Response(200)
        msg = json.loads(request.content)
        assert request.headers.get("authorization") == "Bearer s3cret"
        if msg["method"] == "initialize":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": msg["id"], "result": {
                "protocolVersion": "2025-06-18", "serverInfo": {"name": "acme-helpdesk", "version": "1.0"}, "capabilities": {}}},
                headers={"mcp-session-id": "sess-1"})
        assert request.headers.get("mcp-session-id") == "sess-1"
        if msg["method"] == "notifications/initialized":
            return httpx.Response(202)
        if msg["method"] == "tools/list":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": msg["id"], "result": {"tools": MCP_TOOLS}})
        if msg["method"] == "tools/call":  # answered as an SSE stream, like many servers do
            args = msg["params"]["arguments"]
            rows = [t for t in TICKETS if not args.get("status") or t["status"] == args["status"]]
            body = json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": {
                "content": [{"type": "text", "text": json.dumps(rows)}], "isError": False}})
            return httpx.Response(200, text=f"event: message\ndata: {body}\n\n", headers={"content-type": "text/event-stream"})
        return httpx.Response(400)
    return handle


SPEC = {"openapi": "3.0.3", "info": {"title": "Acme CRM", "version": "2"}, "servers": [{"url": "/v2"}],
        "paths": {"/accounts/{account_id}": {"get": {"operationId": "getAccount", "summary": "Get an account",
                                                        "parameters": [{"$ref": "#/components/parameters/AccountId"}]}},
                  "/accounts": {"get": {"operationId": "listAccounts", "summary": "List accounts by region",
                                        "parameters": [{"name": "region", "in": "query", "schema": {"type": "string"}}]},
                                "post": {"operationId": "createAccount", "summary": "Create an account",
                                         "requestBody": {"required": True, "content": {"application/json": {
                                             "schema": {"$ref": "#/components/schemas/Account"}}}}}}},
        "components": {"parameters": {"AccountId": {"name": "account_id", "in": "path", "required": True,
                                                    "schema": {"type": "string"}}},
                       "schemas": {"Account": {"type": "object", "properties": {"name": {"type": "string"}}}}}}


def rest_handler(seen: list):
    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/openapi.json":
            return httpx.Response(200, json=SPEC)
        if request.url.path == "/v2/accounts":
            return httpx.Response(200, json={"data": [{"name": "Globex", "region": request.url.params.get("region"),
                                                       "owner": {"name": "Hank", "phone": "+1 415 555 0199"}}], "total": 1})
        if request.url.path.startswith("/v2/accounts/"):
            return httpx.Response(200, json={"id": request.url.path.rsplit("/", 1)[1], "name": "Initech"})
        if request.url.path == "/moved":
            return httpx.Response(302, headers={"location": "http://169.254.169.254/"})
        return httpx.Response(404, text="not found")
    return handle


class FakeSIE:
    models = {"llm": "fake-llm", "pii": "fake-pii"}
    encode = rerank = entities_many = None  # SIE is "down": safe() returns the default without calling them

    def __init__(self, choice=None):
        self.choice = choice

    def ready(self): return False
    def gen_ready(self): return self.choice is not None
    def safe(self, fn, *a, default=None, **k): return default
    def chat_tool(self, system, user, tools): return self.choice


def make(tmp_path, handler, sie=None):
    store = Store(tmp_path / "s.db")
    auth = Auth(store)
    who = auth.who(auth.signup("Owner", "owner@example.com", "long-password"))
    ws = Workspaces(store, tmp_path)
    return Systems(store, ws, sie or FakeSIE(), Http(httpx.MockTransport(handler))), ws, auth, who


# --- URL and credential checks -------------------------------------------------------------------------------------------
def test_only_public_https_urls_are_called():
    assert check_url("https://acme.example/mcp")
    for url, code in [("http://acme.example/mcp", "https_only"), ("https://metadata.example/", "blocked_address"),
                      ("https://intranet.example/", "private_address"), ("https://localhost:8400/mcp", "private_address"),
                      ("https://user:pw@acme.example/", "invalid_url"), ("ftp://acme.example/", "invalid_url"),
                      ("https://nowhere.example/", "unreachable")]:
        with pytest.raises(Denied) as e:
            check_url(url)
        assert e.value.code == code, url


def test_private_and_local_addresses_need_the_switch(monkeypatch):
    monkeypatch.setenv("LINKIQ_SYSTEMS_PRIVATE", "1")
    assert check_url("https://intranet.example/api") and check_url("http://localhost:8400/mcp")
    with pytest.raises(Denied):  # http stays loopback-only; metadata addresses stay blocked
        check_url("http://intranet.example/api")
    with pytest.raises(Denied):
        check_url("https://metadata.example/")


def test_credentials_are_validated():
    assert clean_auth({"type": "header", "header": "X-API-Key", "value": "k"}) == {"type": "header", "header": "X-API-Key", "value": "k"}
    for bad in [{"type": "header", "header": "Host", "value": "x"}, {"type": "bearer", "token": "a\r\nX: y"}, {"type": "magic"}]:
        with pytest.raises(Denied):
            clean_auth(bad)


def test_redirects_are_never_followed(tmp_path):
    sysm, *_ = make(tmp_path, rest_handler([]))
    with pytest.raises(Denied) as e:
        sysm.http.request("GET", "https://acme.example/moved")
    assert e.value.code == "redirect"


# --- MCP ----------------------------------------------------------------------------------------------------------------
def test_mcp_system_connect_and_call(tmp_path):
    calls = []
    sysm, ws, auth, who = make(tmp_path, mcp_handler(calls))
    out = sysm.connect(who, "Helpdesk", "mcp", "https://acme.example/mcp", {"type": "bearer", "token": "s3cret"})
    assert out == {"id": "helpdesk", "label": "Helpdesk", "kind": "system", "tools": 2, "enabled": 1, "needs_review": 1}
    stored = ws.get("helpdesk")
    assert "s3cret" not in json.dumps(stored["meta"]) and "s3cret" not in stored["url"]  # encrypted, not in metadata
    res = sysm.call(who, "helpdesk", "list_tickets", {"status": "open"})
    assert [r["id"] for r in res["rows"]] == [1]
    assert res["withheld_columns"] == ["customerEmail"]  # personal by name
    assert res["rows"][0]["summary"] == "Refund for order 7, call [phone number]"  # masked inside text
    assert res["masked"] == ["summary"]
    with pytest.raises(Denied) as e:  # disabled until an owner switches it on
        sysm.call(who, "helpdesk", "close_ticket", {"id": 1})
    assert e.value.code == "no_tool"


def test_tools_that_change_data_need_acknowledgement_and_confirmation(tmp_path):
    sysm, ws, auth, who = make(tmp_path, mcp_handler([]))
    sysm.connect(who, "Helpdesk", "mcp", "https://acme.example/mcp", {"type": "bearer", "token": "s3cret"})
    with pytest.raises(Denied) as e:
        sysm.set_tool(who, "helpdesk", "close_ticket", True)
    assert e.value.code == "acknowledge"
    sysm.set_tool(who, "helpdesk", "close_ticket", True, acknowledge=True)
    with pytest.raises(Denied) as e:
        sysm.call(who, "helpdesk", "close_ticket", {"id": 1})
    assert e.value.code == "confirm"
    token = auth.who(auth.create_token(who, "cursor"))
    with pytest.raises(Denied) as e:
        sysm.call(token, "helpdesk", "close_ticket", {"id": 1}, confirmed=True)
    assert e.value.code == "read_only_token"
    with pytest.raises(Denied) as e:
        sysm.call(who, "helpdesk", "close_ticket", {"id": "one"}, confirmed=True)
    assert e.value.code == "invalid_input"


def test_a_question_runs_a_tool_only_with_values_from_the_question(tmp_path):
    sysm, ws, auth, who = make(tmp_path, mcp_handler([]), FakeSIE({"name": "list_tickets", "arguments": {"status": "open"}}))
    sysm.connect(who, "Helpdesk", "mcp", "https://acme.example/mcp", {"type": "bearer", "token": "s3cret"})
    w = ws.get("helpdesk")
    p = sysm.plan(w, "show me the open tickets", [])
    assert p["kind"] == "call" and p["arguments"] == {"status": "open"}
    p = sysm.plan(w, "what needs attention today", [])  # "open" isn't in the question: show the form instead
    assert p["kind"] == "confirm" and p["arguments"] == {"status": "open"} and "status" in p["message"]


def test_without_the_llm_the_closest_tool_is_offered_not_run(tmp_path):
    sysm, ws, auth, who = make(tmp_path, mcp_handler([]))
    sysm.connect(who, "Helpdesk", "mcp", "https://acme.example/mcp", {"type": "bearer", "token": "s3cret"})
    p = sysm.plan(ws.get("helpdesk"), "list the tickets", [])
    assert p["kind"] == "confirm" and p["tool"]["name"] == "list_tickets"


# --- OpenAPI ------------------------------------------------------------------------------------------------------------
def test_openapi_operations_become_tools():
    base, tools = openapi_tools(SPEC, "https://acme.example/openapi.json")
    assert base == "https://acme.example/v2"
    by = {t["name"]: t for t in tools}
    assert by["getAccount"]["input_schema"]["required"] == ["account_id"] and by["getAccount"]["read_only"]
    assert not by["createAccount"]["read_only"] and by["createAccount"]["input_schema"]["properties"]["body"]["type"] == "object"


def test_openapi_system_call_escapes_path_values(tmp_path):
    seen = []
    sysm, ws, auth, who = make(tmp_path, rest_handler(seen))
    out = sysm.connect(who, "CRM", "openapi", "https://acme.example/openapi.json", {"type": "header", "header": "X-API-Key", "value": "k1"})
    assert out["tools"] == 3 and out["enabled"] == 2
    res = sysm.call(who, "crm", "listAccounts", {"region": "EMEA"})
    assert res["rows"] == [{"name": "Globex", "region": "EMEA", "owner.name": "Hank"}]  # owner.phone withheld by name
    assert seen[-1].headers["x-api-key"] == "k1" and seen[-1].url.params["region"] == "EMEA"
    sysm.call(who, "crm", "getAccount", {"account_id": "../../admin?x=1"})
    assert seen[-1].url.raw_path == b"/v2/accounts/..%2F..%2Fadmin%3Fx%3D1"


# --- small pieces -----------------------------------------------------------------------------------------------------
def test_grounding():
    assert grounded("open", "show open tickets") and grounded("in-progress", "tickets in progress")
    assert not grounded("open", "tickets that need attention") and not grounded("a", "what are tickets")
    assert grounded(5, "top 5 accounts") and not grounded(10, "top 5 accounts")
    assert grounded(10, "accounts", {"default": 10}) and not grounded(True, "open tickets")


def test_arguments_are_checked_against_the_schema():
    tool = {"input_schema": {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]}}
    assert check_arguments(tool, {"n": 3}) == []
    assert check_arguments(tool, {}) and check_arguments(tool, {"n": "x"})


def test_results_become_rows():
    assert tabulate({"data": [{"a": 1}], "total": 1}) == (["a"], [{"a": 1}], False)
    assert tabulate({"name": "x", "meta": {"k": 1}}) == (["name", "meta.k"], [{"name": "x", "meta.k": 1}], False)
    assert tabulate(["x", "y"])[1] == [{"value": "x"}, {"value": "y"}]
    assert tabulate("plain text") == (["value"], [{"value": "plain text"}], False)


def test_an_optional_input_the_question_never_mentions_is_left_out_only_when_nothing_is_left_unexplained():
    tool = {"name": "latest", "title": "Latest exchange rates", "description": "Latest exchange rates for a base currency",
            "input_schema": {"type": "object", "properties": {"symbols": {"type": "string"}, "base": {"type": "string"}}}}
    assert Systems._unasked("show the latest exchange rates", tool, {"symbols": "USD"}, ["symbols"]) == ["symbols"]
    assert Systems._unasked("latest exchange rates in Germany", tool, {"symbols": "DE"}, ["symbols"]) == []  # "Germany" left over
    assert Systems._unasked("latest exchange rates for these symbols", tool, {"symbols": "USD"}, ["symbols"]) == []
    req = dict(tool, input_schema={**tool["input_schema"], "required": ["symbols"]})
    assert Systems._unasked("show the latest exchange rates", req, {"symbols": "USD"}, ["symbols"]) == []
    frank = {"name": "get_latest", "title": "Get the latest rates", "description": "Returns the last working day's rates",
             "input_schema": {"type": "object", "properties": {"base": {"type": "string"}, "symbols": {"type": "string"}}}}
    assert Systems._unasked("show the latest exchange rates", frank, {"symbols": "USD"}, ["symbols"]) == []
    assert Systems._unasked("show the latest exchange rates", frank, {"symbols": "USD"}, ["symbols"], "ECB exchange rates") == ["symbols"]


def test_yaml_specs_and_servers_per_path():
    from linkiq.systems import openapi_request, openapi_tools, parse_spec

    class R:
        def __init__(self, text):
            self._t = text

        def json(self):
            import json
            return json.loads(self._t)

        def text(self):
            return self._t
    spec = parse_spec(R("openapi: '3.1.0'\ninfo: {title: Weather, version: '1'}\npaths:\n  /v1/forecast:\n"
                        "    servers:\n      - url: https://api.example.org\n    get:\n      operationId: forecast\n"
                        "      parameters:\n        - {name: latitude, in: query, required: true, schema: {type: number}}\n"))
    base, tools = openapi_tools(spec, "https://raw.example.com/specs/forecast.yml")
    assert tools[0]["call"]["base"] == "https://api.example.org"
    method, url, query, _ = openapi_request(base, tools[0], {"latitude": 38.7})
    assert (method, url, query) == ("GET", "https://api.example.org/v1/forecast", {"latitude": 38.7})
    with pytest.raises(Exception):
        parse_spec(R("- just\n- a list\n"))


def test_counting_a_listing_and_change_verbs():
    from linkiq.systems import CHANGE, summarise
    rows = [{"id": 1, "team": "billing"}, {"id": 2, "team": "flights"}, {"id": 3, "team": "billing"}]
    out = summarise("how many open tickets per team", ["id", "team"], rows, False)
    assert out["rows"] == [{"team": "billing", "count": 2}, {"team": "flights", "count": 1}]
    assert summarise("how many open tickets", ["id", "team"], rows, False)["rows"] == [{"count": 3}]
    assert "clarify" in summarise("how many tickets per city", ["id", "team"], rows, False)
    assert "clarify" in summarise("how many tickets per team", ["id", "team"], rows, True)
    counted = [{"status": "open", "tickets": 4}, {"status": "closed", "tickets": 2}]
    assert summarise("how many tickets per status", ["status", "tickets"], counted, False) is None
    assert summarise("list open tickets", ["id", "team"], rows, False) is None
    assert CHANGE.match("close ticket 104") and CHANGE.match("Please cancel booking 7") and not CHANGE.match("how many closed tickets")
