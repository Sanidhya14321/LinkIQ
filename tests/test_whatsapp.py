"""F33: WhatsApp channel (no network: sends are captured, the service is stubbed)."""
import hashlib
import hmac
import json
import time

import pytest

from linkiq import whatsapp as wa
from linkiq.auth import Auth, Denied
from linkiq.store import Store

ENV = {"LINKIQ_WA_VERIFY_TOKEN": "vt", "LINKIQ_WA_APP_SECRET": "app-secret", "LINKIQ_WA_TOKEN": "tok", "LINKIQ_WA_PHONE_ID": "123"}
PHONE = "351910000001"


class FakeService:
    def __init__(self):
        self.calls, self.next = [], None

    def ask_all(self, who, question, conversation=None, workspace=None):
        self.calls.append(("ask_all", who, question, workspace))
        return self.next or {"kind": "answer", "workspace_label": "Stays", "columns": ["host"], "rows": [{"host": "A*** B***"}]}

    def ask(self, who, ws, question, conversation=None, choice=None):
        self.calls.append(("ask", who, question, ws, choice))
        return {"kind": "answer", "workspace_label": "Stays", "columns": ["n"], "rows": [{"n": 7}]}


@pytest.fixture
def env(tmp_path, monkeypatch):
    store = Store(tmp_path / "s.db")
    auth = Auth(store)
    owner = auth.who(auth.signup("Owner", "owner@example.com", "long-password"))
    ana = auth.who(auth.signup("Ana", "ana@example.com", "long-password"))
    with store.tx() as db:
        db.execute("INSERT INTO workspaces VALUES ('w','Stays','database','x',?, '{}',0,0)", (owner.id,))
        db.execute("INSERT INTO members (workspace, email, role, invited_by, created, scope) VALUES "
                   "('w','ana@example.com','analyst',?,0,?)", (owner.id, json.dumps([{"table": "t", "column": "city", "values": ["Porto"]}])))
    ana = auth.who(auth.login("ana@example.com", "long-password"))
    svc = FakeService()
    bot = wa.WhatsApp(store, auth, svc, env=ENV)
    sent = []
    monkeypatch.setattr(bot, "send", lambda to, text: sent.append((to, text)))
    return store, bot, svc, ana, sent


def post(bot, msg, secret="app-secret"):
    raw = json.dumps({"object": "whatsapp_business_account", "entry": [{"changes": [{"field": "messages", "value": {
        "metadata": {"phone_number_id": "123"}, "messages": [msg]}}]}]}).encode()
    sig = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return bot.receive(raw, sig, background=False)


_n = [0]


def text(body, sender=PHONE):
    _n[0] += 1
    return {"from": sender, "id": f"wamid.{_n[0]}", "type": "text", "text": {"body": body}}


def test_off_without_config_and_verification_handshake(env):
    store, bot, *_ = env
    off = wa.WhatsApp(store, None, None, env={})
    with pytest.raises(Denied) as e:
        off.verify("subscribe", "vt", "42")
    assert e.value.status == 404
    with pytest.raises(Denied) as e:
        off.receive(b"{}", "")
    assert e.value.status == 404
    assert bot.verify("subscribe", "vt", "1158201444") == "1158201444"
    with pytest.raises(Denied) as e:
        bot.verify("subscribe", "wrong", "1")
    assert e.value.status == 403


def test_bad_signature_is_rejected_before_anything(env):
    _, bot, svc, _, sent = env
    with pytest.raises(Denied) as e:
        post(bot, text("hello"), secret="other-secret")
    assert e.value.code == "bad_signature"
    with pytest.raises(Denied):
        bot.receive(b'{"entry": []}', "")
    assert sent == [] and svc.calls == []


def test_unlinked_number_gets_only_the_instruction(env):
    _, bot, svc, _, sent = env
    post(bot, text("how many listings in Porto?"))
    assert sent == [(PHONE, wa.HELP)] and svc.calls == []


def test_link_with_a_one_time_code_then_unlink(env):
    store, bot, svc, ana, sent = env
    code = bot.new_code(ana)["code"]
    assert code not in store.path.read_bytes().decode("latin-1")  # only the hash is stored
    post(bot, text(f"link {code.lower()}"))
    assert sent[-1][1].startswith("Linked")
    assert bot.links(ana)[0]["phone"] == "…" + PHONE[-4:]
    post(bot, text(f"link {code}", sender="351910000002"))  # reused by someone else
    assert "isn't valid" in sent[-1][1]
    post(bot, text("unlink"))
    assert sent[-1][1].startswith("Unlinked") and bot.links(ana) == []
    post(bot, text("anything"))
    assert sent[-1][1] == wa.HELP and svc.calls == []


def test_expired_code_and_token_sessions_are_refused(env):
    store, bot, _, ana, sent = env
    code = bot.new_code(ana)["code"]
    with store.tx() as db:
        db.execute("UPDATE wa_codes SET expires=?", (time.time() - 1,))
    post(bot, text(f"link {code}"))
    assert "expired" in sent[-1][1]
    ana.via = "token"
    with pytest.raises(Denied):
        bot.new_code(ana)


def test_linked_ask_runs_as_the_member_with_their_row_rules(env):
    _, bot, svc, ana, sent = env
    post(bot, text(f"link {bot.new_code(ana)['code']}"))
    post(bot, text("host names in Porto"))
    kind, who, question, _ = svc.calls[-1]
    assert (kind, question) == ("ask_all", "host names in Porto")
    assert who.id == ana.id and who.via == "whatsapp" and who.roles == {"w": "analyst"}
    assert who.scopes["w"][0]["values"] == ["Porto"]  # row rules travel with the person
    assert not who.owns("w")
    assert sent[-1][1] == "Stays: host = A*** B***"  # the service's masked value, as returned


def test_choices_become_numbered_options(env):
    _, bot, svc, ana, sent = env
    post(bot, text(f"link {bot.new_code(ana)['code']}"))
    svc.next = {"kind": "clarify", "question": "routes in Portugal", "workspace": "w", "message": "Which reading?",
                "choices": [{"label": "Origin", "plan": {"p": 1}}, {"label": "Destination", "plan": {"p": 2}}]}
    post(bot, text("routes in Portugal"))
    assert "1. Origin\n2. Destination" in sent[-1][1]
    post(bot, text("2"))
    assert svc.calls[-1][0] == "ask" and svc.calls[-1][3:] == ("w", {"p": 2}) and sent[-1][1] == "Stays: n = 7"


def test_duplicate_deliveries_are_answered_once(env):
    _, bot, _, _, sent = env
    m = text("hi")
    post(bot, m)
    post(bot, m)
    assert len(sent) == 1


def test_long_replies_are_cut_under_the_limit(env):
    _, bot, svc, ana, sent = env
    post(bot, text(f"link {bot.new_code(ana)['code']}"))
    svc.next = {"kind": "answer", "workspace_label": "Stays", "columns": ["x"], "rows": [{"x": "y" * 900}] * 40}
    post(bot, text("everything"))
    assert len(sent[-1][1]) <= wa.MAX_CHARS and sent[-1][1].endswith(wa.MORE)
    assert wa.clip("short") == "short"


def test_non_text_messages_get_a_polite_reply(env):
    _, bot, svc, _, sent = env
    post(bot, {"from": PHONE, "id": "wamid.img", "type": "image", "image": {"id": "x"}})
    assert sent[-1][1] == wa.TEXT_ONLY and svc.calls == []


def test_routes_are_off_by_default(tmp_path, monkeypatch):
    import importlib

    from fastapi.testclient import TestClient
    for k in ENV:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("LINKIQ_STATE", str(tmp_path))
    monkeypatch.setenv("LINKIQ_DATASETS_URL", "")
    monkeypatch.setenv("LINKIQ_SELFTEST", "0")
    app = importlib.reload(importlib.import_module("linkiq.app"))
    c = TestClient(app.app)
    assert c.get("/api/whatsapp/webhook", params={"hub.mode": "subscribe"}).status_code == 404
    assert c.post("/api/whatsapp/webhook", content=b"{}").status_code == 404
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)
    app = importlib.reload(app)
    c = TestClient(app.app)
    r = c.get("/api/whatsapp/webhook", params={"hub.mode": "subscribe", "hub.verify_token": "vt", "hub.challenge": "99"})
    assert (r.status_code, r.text) == (200, "99")
    assert c.post("/api/whatsapp/webhook", content=b"{}", headers={"x-hub-signature-256": "sha256=00"}).status_code == 403
