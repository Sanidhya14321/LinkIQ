"""F29 corrections: "wrong, because …" -> a proposed fix, checked, tested against recorded cases, applied as a version
by an owner, routed for the same question, and rolled back. No network: the fake helpdesk of test_systems answers."""
import types

import httpx
import pytest

from linkiq.auth import Auth, Denied
from linkiq.corrections import Corrections, _expected_in
from linkiq.service import Service
from linkiq.store import Store
from linkiq.systems import Http, Systems
from linkiq.workspaces import Workspaces
from tests.test_systems import FakeSIE, fake_dns, mcp_handler  # noqa: F401 - fake_dns is an autouse fixture


class FixSIE(FakeSIE):
    def __init__(self, fix):
        super().__init__(choice=None)
        self.fix = fix

    def gen_ready(self): return self.fix is not None
    def chat_tool(self, system, user, tools, max_tokens=400):
        return {"name": "fix_call", "arguments": self.fix}


def setup(tmp_path, fix):
    store = Store(tmp_path / "s.db")
    auth = Auth(store)
    owner = auth.who(auth.signup("Owner", "owner@example.com", "long-password"))
    ws = Workspaces(store, tmp_path)
    sie = FixSIE(fix)
    sysm = Systems(store, ws, sie, Http(httpx.MockTransport(mcp_handler([]))))
    sysm.connect(owner, "Helpdesk", "mcp", "https://acme.example/mcp", {"type": "bearer", "token": "s3cret"})
    svc = types.SimpleNamespace(store=store, ws=ws, sie=sie, systems=sysm, view=Service.view)
    return Corrections(store, svc), sysm, auth, owner


BEFORE = {"tool": "list_tickets", "arguments": {}, "columns": ["id", "status"], "rows": [{"id": 1, "status": "open"}, {"id": 2, "status": "closed"}]}
QUESTION = "which tickets need attention"


def test_a_tested_fix_is_applied_as_a_version_routed_and_rolled_back(tmp_path):
    fixes, sysm, auth, owner = setup(tmp_path, {"tool": "list_tickets", "arguments": {"status": "open"},
                                                "defaults": {"status": "open"}, "note": "only open tickets need attention"})
    rec = fixes.propose_call(owner, "helpdesk", QUESTION, BEFORE, "closed tickets don't need attention, only open ones",
                             "Refund", "filter")
    assert rec["status"] == "proposed" and all(t["ok"] for t in rec["tests"]), rec["tests"]
    assert [r["id"] for r in rec["proposal"]["after"]["rows"]] == [1]
    assert fixes.route("helpdesk", QUESTION) is None  # nothing changes before an owner applies it
    assert len(sysm.call(owner, "helpdesk", "list_tickets", {})["rows"]) == 2
    out = fixes.apply(owner, rec["id"])
    assert out["status"] == "active" and out["version"] == 1
    assert fixes.route("helpdesk", "Which  tickets need attention")["arguments"] == {"status": "open"}
    got = sysm.call(owner, "helpdesk", "list_tickets", {})  # the default input now applies to every call (MCP too)
    assert [r["id"] for r in got["rows"]] == [1] and got["tool"]["version"] == 1
    assert len(sysm.call(owner, "helpdesk", "list_tickets", {"status": "closed"})["rows"]) == 1  # a given input wins
    assert any(c["source"] == "correction" for c in fixes.cases(owner, "helpdesk"))  # the fix becomes a test case
    fixes.rollback(owner, rec["id"])
    assert len(sysm.call(owner, "helpdesk", "list_tickets", {})["rows"]) == 2 and fixes.route("helpdesk", QUESTION) is None


def test_a_value_nobody_said_fails_and_cannot_be_applied(tmp_path):
    fixes, *_, owner = setup(tmp_path, {"tool": "list_tickets", "arguments": {"status": "closed"}, "note": "guess"})
    rec = fixes.propose_call(owner, "helpdesk", QUESTION, BEFORE, "this list is wrong")
    assert rec["status"] == "failed"
    assert next(t for t in rec["tests"] if t["test"].startswith("every input"))["ok"] is False
    with pytest.raises(Denied) as e:
        fixes.apply(owner, rec["id"])
    assert e.value.code == "not_proposed"


def test_a_fix_that_breaks_a_recorded_case_fails(tmp_path):
    fixes, *_, owner = setup(tmp_path, {"tool": "list_tickets", "arguments": {"status": "open"},
                                        "defaults": {"status": "open"}, "note": "open only"})
    fixes._record_case("helpdesk", "list_tickets", None, {}, {"rows": [1, 2]}, "connect", contains="Login works")
    rec = fixes.propose_call(owner, "helpdesk", QUESTION, BEFORE, "only open tickets should come back")
    assert rec["status"] == "failed"
    assert any("recorded test case" in t["test"] and not t["ok"] for t in rec["tests"])


def test_only_owners_in_the_web_app_apply(tmp_path):
    fixes, sysm, auth, owner = setup(tmp_path, {"tool": "list_tickets", "arguments": {"status": "open"}, "note": "open only"})
    rec = fixes.propose_call(owner, "helpdesk", QUESTION, BEFORE, "only open tickets should come back")
    token = auth.who(auth.create_token(owner, "cursor"))
    with pytest.raises(Denied) as e:
        fixes.apply(token, rec["id"])
    assert e.value.code in ("owner_only", "session_only")  # a read-only token never applies a fix


def test_without_the_llm_nothing_is_proposed(tmp_path):
    fixes, *_, owner = setup(tmp_path, None)
    rec = fixes.propose_call(owner, "helpdesk", QUESTION, BEFORE, "only open tickets should come back")
    assert rec["status"] == "failed" and rec["proposal"] is None


def test_connect_records_test_cases(tmp_path):
    fixes, *_, owner = setup(tmp_path, None)
    fixes.capture(owner, "helpdesk", background=False)
    cases = fixes.cases(owner, "helpdesk")
    assert [c["tool"] for c in cases] == ["list_tickets"] and cases[0]["expect"]["rows"] == 2  # close_ticket is off


def test_expected_values():
    res = {"columns": ["rate"], "rows": [{"rate": 0.9234, "currency": "EUR"}]}
    assert _expected_in("0.9234", res) and _expected_in("eur", res) and _expected_in("rate", res)
    assert not _expected_in("1.2", res) and _expected_in(None, res)


def test_an_input_carried_over_from_the_call_counts_as_checked_but_not_as_a_default(tmp_path):
    before = {**BEFORE, "arguments": {"status": "closed"}}
    fixes, *_ , owner = setup(tmp_path, {"tool": "list_tickets", "arguments": {"status": "closed"}, "note": "same input"})
    rec = fixes.propose_call(owner, "helpdesk", "show tickets", before, "the list should keep its order")
    grounded = next(t for t in rec["tests"] if t["test"].startswith("every input value"))
    assert grounded["ok"]  # the call that ran already passed the gate with status=closed
    fixes, *_ , owner = setup(tmp_path / "b", {"tool": "list_tickets", "arguments": {}, "defaults": {"status": "closed"}, "note": "x"})
    rec = fixes.propose_call(owner, "helpdesk", "show tickets", before, "the list should keep its order")
    grounded = next(t for t in rec["tests"] if t["test"].startswith("every input value"))
    assert not grounded["ok"] and rec["status"] == "failed"  # a default for every caller must be in the person's words


def test_a_comma_list_for_an_array_input_becomes_a_list():
    tools = [{"name": "forecast", "title": "Forecast", "input_schema": {"properties": {"daily": {"type": "array", "items": {"type": "string"}}}}}]
    svc = types.SimpleNamespace(sie=types.SimpleNamespace(gen_ready=lambda: True, models={"llm": "m"},
        chat_tool=lambda *a, **k: {"name": "fix_call", "arguments": {"tool": "forecast", "arguments": {"daily": "t_max, t_min"}, "note": "n"}}))
    fix = Corrections(None, svc)._llm_call_fix({"label": "W"}, tools, "q", {"tool": "forecast", "arguments": {}}, "r", None, [])
    assert fix["arguments"]["daily"] == ["t_max", "t_min"]
