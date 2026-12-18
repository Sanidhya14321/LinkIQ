"""F35: approval inbox (no network: the helpdesk is a fake MCP server behind httpx.MockTransport)."""
import json
import time

import pytest

from linkiq import whatsapp as wa
from linkiq.approvals import Approvals
from linkiq.auth import Denied
from tests.test_core import NoSIE
from tests.test_systems import fake_dns, make, mcp_handler  # noqa: F401 - fake_dns is an autouse fixture
from tests.test_whatsapp import ENV, FakeService, post, text


@pytest.fixture
def env(tmp_path):
    calls = []
    sysm, ws, auth, owner = make(tmp_path, mcp_handler(calls))
    sysm.connect(owner, "Helpdesk", "mcp", "https://acme.example/mcp", {"type": "bearer", "token": "s3cret"})
    sysm.set_tool(owner, "helpdesk", "close_ticket", True, acknowledge=True)
    auth.signup("Ana", "ana@example.com", "long-password")
    with sysm.store.tx() as db:
        db.execute("INSERT INTO members (workspace, email, role, invited_by, created, status) VALUES "
                   "('helpdesk','ana@example.com','analyst',?,0,'active')", (owner.id,))
    ana = auth.who(auth.login("ana@example.com", "long-password"))
    owner = auth.who(auth.login("owner@example.com", "long-password"))
    ran = lambda: sum(1 for r in calls if r.method == "POST" and json.loads(r.content).get("method") == "tools/call")  # noqa: E731
    return Approvals(sysm.store, sysm), sysm, auth, owner, ana, ran


def audit(store, action):
    return [(r["outcome"], json.loads(r["detail"])) for r in store.all("SELECT * FROM audit WHERE action=? ORDER BY seq", (action,))]


def test_a_member_who_cant_approve_is_sent_to_the_inbox_not_run(env):
    ap, sysm, _, owner, ana, ran = env
    with pytest.raises(Denied) as e:  # systems.call itself never runs it for a non-owner, confirmed or not
        sysm.call(ana, "helpdesk", "close_ticket", {"id": 1}, confirmed=True)
    assert e.value.code == "approval_needed"
    out = ap.request(ana, "helpdesk", "close_ticket", {"id": 1}, "close ticket 1")
    assert out["kind"] == "pending" and "owner for approval" in out["message"] and ran() == 0
    a = out["approval"]
    assert a["status"] == "pending" and a["arguments"] == {"id": 1} and a["grounded"] == ["id"] and a["via"] == "session"
    assert a["expires"] - a["created"] == pytest.approx(24 * 3600) and not a["can_decide"]
    inbox = ap.listing(owner)
    assert inbox["pending"] == 1 and inbox["items"][0]["can_decide"] and inbox["items"][0]["asked_by"] == "Ana"
    assert ap.pending_count(owner) == 1 and ap.pending_count(ana) == 0
    assert audit(ap.store, "approval.request")[0][1]["via"] == "session"


def test_bad_or_read_only_requests_are_refused_at_creation(env):
    ap, _, _, _, ana, _ = env
    for args, code in [({"id": "one"}, "invalid_input"), ({}, "invalid_input")]:
        with pytest.raises(Denied) as e:
            ap.request(ana, "helpdesk", "close_ticket", args)
        assert e.value.code == code
    with pytest.raises(Denied) as e:
        ap.request(ana, "helpdesk", "list_tickets", {})
    assert e.value.code == "read_only"


def test_token_requests_but_never_approves_and_args_stay_frozen(env):
    ap, _, auth, owner, _, ran = env
    token = auth.who(auth.create_token(owner, "cursor"))  # even the owner's own token is read-only
    a = ap.request(token, "helpdesk", "close_ticket", {"id": 2})["approval"]
    assert a["via"] == "token" and a["mine"]
    with pytest.raises(Denied) as e:
        ap.approve(token, a["id"])
    assert e.value.code == "session_only"
    with pytest.raises(Denied):
        ap.reject(token, a["id"], "no")
    assert ran() == 0 and ap.get(owner, a["id"])["status"] == "pending"
    done = ap.approve(owner, a["id"])
    assert done["status"] == "approved" and done["decided_by"] == "Owner" and ran() == 1
    assert ap.get(token, a["id"])["status"] == "approved"  # the asker sees the outcome


def test_a_non_owner_session_cannot_approve(env):
    ap, _, _, owner, ana, ran = env
    a = ap.request(ana, "helpdesk", "close_ticket", {"id": 1})["approval"]
    with pytest.raises(Denied) as e:
        ap.approve(ana, a["id"])
    assert e.value.code == "owner_only" and ran() == 0


def test_double_approve_runs_once_and_result_is_protected(env):
    ap, _, _, owner, ana, ran = env
    a = ap.request(ana, "helpdesk", "close_ticket", {"id": 1})["approval"]
    done = ap.approve(owner, a["id"])
    with pytest.raises(Denied) as e:
        ap.approve(owner, a["id"])
    assert e.value.code == "already_decided" and ran() == 1
    res = done["result"]
    assert res["withheld_columns"] == ["customerEmail"] and "customerEmail" not in res["columns"]
    assert all("415 555" not in str(r) for r in res["rows"]) and res["masked"] == ["summary"]
    assert [o for o, _ in audit(ap.store, "approval.approve")] == ["ok", "refused"]
    assert ap.get(ana, a["id"])["result"]["rows"] == res["rows"]


def test_reject_with_reason_and_expiry(env):
    ap, _, _, owner, ana, ran = env
    a = ap.request(ana, "helpdesk", "close_ticket", {"id": 1})["approval"]
    r = ap.reject(owner, a["id"], "  still waiting on the customer ")
    assert r["status"] == "rejected" and r["reason"] == "still waiting on the customer"
    with pytest.raises(Denied) as e:
        ap.approve(owner, a["id"])
    assert e.value.code == "already_decided"
    old = ap.request(ana, "helpdesk", "close_ticket", {"id": 2}, ttl=-1)["approval"]
    with pytest.raises(Denied) as e:
        ap.approve(owner, old["id"])
    assert e.value.code == "expired" and ran() == 0
    assert ap.get(owner, old["id"])["status"] == "expired" and ap.listing(owner)["pending"] == 0
    assert audit(ap.store, "approval.reject")[0][0] == "ok"


def test_a_failed_call_is_recorded_once(env, monkeypatch):
    ap, sysm, _, owner, ana, _ = env
    a = ap.request(ana, "helpdesk", "close_ticket", {"id": 1})["approval"]
    monkeypatch.setattr(sysm, "call", lambda *a, **k: (_ for _ in ()).throw(Denied(502, "system_error", "Helpdesk is down.")))
    out = ap.approve(owner, a["id"])
    assert out["status"] == "failed" and out["error"] == "Helpdesk is down."
    assert audit(ap.store, "approval.approve")[0][0] == "failed"


def test_strangers_dont_see_requests(env):
    ap, _, auth, _, ana, _ = env
    bo = auth.who(auth.signup("Bo", "bo@example.com", "long-password"))
    a = ap.request(ana, "helpdesk", "close_ticket", {"id": 1})["approval"]
    with pytest.raises(Denied) as e:
        ap.approve(bo, a["id"])
    assert e.value.status == 404
    assert ap.listing(bo)["items"] == []


def test_whatsapp_change_goes_to_the_owner_and_the_asker_hears_back(env, monkeypatch):
    ap, sysm, auth, owner, ana, ran = env
    svc = FakeService()
    svc.approvals = ap
    bot = wa.WhatsApp(sysm.store, auth, svc, env=ENV)
    sent = []
    monkeypatch.setattr(bot, "send", lambda to, t: sent.append((to, t)))
    with sysm.store.tx() as db:
        db.execute("INSERT INTO wa_links VALUES ('351910000002', ?, ?)", (ana.id, time.time()))
    svc.next = {"kind": "confirm", "workspace": "helpdesk", "question": "close ticket 1", "arguments": {"id": 1},
                "tool": {"name": "close_ticket", "title": "close_ticket", "read_only": False}}
    post(bot, text("close ticket 1", sender="351910000002"))
    assert "sent it to the owner for approval" in sent[-1][1] and ran() == 0
    a = ap.listing(owner)["items"][0]
    assert a["via"] == "whatsapp" and a["arguments"] == {"id": 1}
    told = []
    ap.notify = lambda uid, t: told.append((uid, t))
    ap.approve(owner, a["id"])
    assert told == [(ana.id, "Your request “close_ticket” was approved and ran.")] and ran() == 1


def test_service_call_tool_routes_requests_to_the_inbox(env):
    from linkiq.service import Service
    ap, sysm, auth, owner, ana, ran = env
    svc = Service(sysm.store, sysm.ws, NoSIE())
    svc.systems = ap.systems = sysm
    svc.approvals = ap
    token = auth.who(auth.create_token(owner, "cursor"))
    assert svc.call_tool(token, "helpdesk", "close_ticket", {"id": 1})["kind"] == "pending"
    with pytest.raises(Denied) as e:  # a member checks the inputs first, then it goes to the inbox
        svc.call_tool(ana, "helpdesk", "close_ticket", {"id": 1})
    assert e.value.code == "confirm"
    assert svc.call_tool(ana, "helpdesk", "close_ticket", {"id": 1}, confirmed=True)["kind"] == "pending"
    assert svc.call_tool(owner, "helpdesk", "close_ticket", {"id": 1}, confirmed=True)["kind"] == "answer"
    assert ran() == 1 and ap.listing(owner)["pending"] == 2
