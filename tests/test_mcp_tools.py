"""F18: MCP tools generated per person: what is offered, what is refused, when the version changes."""
import pytest

from linkiq import systems
from linkiq.auth import Denied, Who
from linkiq.mcp_tools import McpTools, clean_description, table_plan
from linkiq.store import Store

META = {"shared": ["public.customer", "public.invoice"],
        "tables": {"public.customer": [{"name": "customer_id", "type": "integer"}, {"name": "email", "type": "text"},
                                       {"name": "country", "type": "text"}, {"name": "notes", "type": "text"}],
                   "public.invoice": [{"name": "invoice_id", "type": "integer"}, {"name": "total", "type": "numeric"}],
                   "public.secret": [{"name": "x", "type": "text"}]},
        "pii": {"public.customer": ["email"]}, "mask": {"public.customer": ["notes"]}, "rows": {"public.invoice": 412}}
SYSTEM = {"system": {}, "tools": [
    {"name": "list_tickets", "title": "List tickets", "description": "Open tickets", "read_only": True, "enabled": True,
     "input_schema": {"type": "object", "properties": {"status": {"type": "string"}}}},
    {"name": "close_ticket", "title": "Close", "read_only": False, "enabled": True, "input_schema": {}},
    {"name": "export_all", "title": "Export", "read_only": True, "enabled": False, "input_schema": {}}]}


class FakeWs:
    def __init__(self):
        self.data = {"w1": {"label": "Chinook Music", "kind": "database", "meta": META},
                     "w2": {"label": "Help Desk", "kind": "system", "meta": SYSTEM}}

    def get(self, ws):
        return self.data.get(ws)


class FakeSie:
    models = {"llm": "qwen"}

    def gen_ready(self):
        return False


class FakeService:
    def __init__(self):
        self.calls = []

    def run_plan(self, who, ws, plan):
        self.calls.append(("plan", ws, plan))
        return {"rows": []}

    def run_tool(self, who, ws, slug):
        self.calls.append(("saved", ws, slug))
        return {"rows": []}

    def call_tool(self, who, ws, name, args):
        self.calls.append(("system", ws, name, args))
        return {"rows": []}


@pytest.fixture
def env(tmp_path):
    store = Store(tmp_path / "s.db")
    svc = FakeService()
    tools = McpTools(store, FakeWs(), svc, FakeSie())
    who = Who("u1", "a@example.com", "A", "token", {"w1": "analyst", "w2": "analyst"})
    return store, tools, who, svc


def test_generated_tools(env):
    _, tools, who, _ = env
    m = tools.manifest(who)
    by = {t["name"]: t for t in m["tools"]}
    assert set(by) == {"chinook_music_customer", "chinook_music_invoice", "help_desk_list_tickets"}
    cust = by["chinook_music_customer"]["input_schema"]["properties"]
    assert "email" not in cust["columns"]["items"]["enum"]  # personal: never offered
    assert "notes" in cust["columns"]["items"]["enum"]  # masked: returned masked...
    assert "notes" not in cust["filters"]["items"]["properties"]["column"]["enum"]  # ...but never filtered on
    assert by["help_desk_list_tickets"]["input_schema"]["properties"] == {"status": {"type": "string"}}
    assert "412" in by["chinook_music_invoice"]["description"]
    assert all(t["read_only"] for t in m["tools"])


def test_no_access_no_tools(env):
    _, tools, _, _ = env
    assert tools.manifest(Who("u2", "b@example.com", "B", "token", {"w2": "analyst"}))["tools"][0]["workspace"] == "w2"
    assert tools.manifest(Who("u3", "c@example.com", "C", "token", {}))["tools"] == []


def test_version_changes_with_saved_tool(env):
    store, tools, who, svc = env
    v1 = tools.manifest(who)["version"]
    with store.tx() as db:
        db.execute("INSERT INTO saved_tools VALUES (?,?,?,?,?,?,?)", ("w1", "revenue_by_country", "Revenue by country",
                                                                       "revenue by country", "{}", "u1", 1.0))
    m = tools.manifest(who)
    assert m["version"] != v1 and "chinook_music_revenue_by_country" in {t["name"] for t in m["tools"]}
    tools.call(who, "chinook_music_revenue_by_country", {})
    assert svc.calls[-1] == ("saved", "w1", "revenue_by_country")


def test_calls_are_checked(env):
    _, tools, who, svc = env
    tools.call(who, "chinook_music_customer", {"columns": ["country"], "filters": [{"column": "country", "op": "=", "value": "Brazil"}], "limit": 5})
    assert svc.calls[-1][2] == {"table": "public.customer", "columns": ["country"], "limit": 5,
                                "filters": [{"column": "country", "op": "=", "value": "Brazil"}]}
    for bad in ({"columns": ["email"]}, {"filters": [{"column": "notes", "op": "contains", "value": "@"}]},
                {"filters": [{"column": "email", "op": "=", "value": "x"}]}, {"limit": 5000}, {"sql": "drop"}):
        with pytest.raises(Denied):
            tools.call(who, "chinook_music_customer", bad)
    with pytest.raises(Denied):
        tools.call(who, "help_desk_close_ticket", {})  # changes data: never generated
    tools.call(who, "help_desk_list_tickets", {"status": "open"})
    assert svc.calls[-1] == ("system", "w2", "list_tickets", {"status": "open"})


def test_table_plan_defaults():
    t = {"table": "public.t", "columns": [f"c{i}" for i in range(20)], "filterable": ["c0"]}
    assert table_plan(t, {}) == {"table": "public.t", "columns": t["columns"][:12], "filters": [], "limit": 20}


def test_clean_description():
    cols = ["invoice_id", "billing_country", "total"]
    assert clean_description("Invoices with totals by billing_country.", "invoice", cols) == "Invoices with totals by billing_country."
    assert clean_description("Invoices by customer_email.", "invoice", cols) is None  # invented column
    assert clean_description("Has 412 invoices.", "invoice", cols) is None  # numbers are not checked, so not kept
    assert clean_description("", "invoice", cols) is None


def test_http_allowlist(monkeypatch):
    monkeypatch.setattr(systems, "_addresses", lambda host, port: [__import__("ipaddress").ip_address("93.184.216.34")])
    monkeypatch.delenv("LINKIQ_SYSTEMS_HTTP_HOSTS", raising=False)
    with pytest.raises(Denied):
        systems.check_url("http://api.partner.example/openapi.json")
    monkeypatch.setenv("LINKIQ_SYSTEMS_HTTP_HOSTS", "api.partner.example")
    assert systems.check_url("http://api.partner.example/openapi.json")
    with pytest.raises(Denied):
        systems.check_url("http://other.example/openapi.json")
