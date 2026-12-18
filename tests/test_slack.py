"""F39: Slack channel (no network: sends are captured, the service is stubbed)."""
import hashlib
import hmac
import json
import time

import pytest

from linkiq import slack as sl
from linkiq.auth import Auth, Denied
from linkiq.store import Store
from tests.test_approvals import env as approvals_env  # noqa: F401 - a fixture, with a fake MCP helpdesk
from tests.test_systems import fake_dns  # noqa: F401 - autouse fixture
from tests.test_whatsapp import FakeService

ENV = {"LINKIQ_SLACK_SIGNING_SECRET": "sign-secret", "LINKIQ_SLACK_BOT_TOKEN": "xoxb-test"}
TEAM, USER = "T0001", "U0ANA"


def _env(store, auth, svc, monkeypatch):
    bot = sl.Slack(store, auth, svc, env=ENV)
    sent = []
    monkeypatch.setattr(bot, "send", lambda ch, t, ts=None: sent.append((ch, t, ts)))
    return bot, sent


@pytest.fixture
def env(tmp_path, monkeypatch):
    store = Store(tmp_path / "s.db")
    auth = Auth(store)
    owner = auth.who(auth.signup("Owner", "owner@example.com", "long-password"))
    auth.signup("Ana", "ana@example.com", "long-password")
    with store.tx() as db:
        db.execute("INSERT INTO workspaces VALUES ('w','Stays','database','x',?, '{}',0,0)", (owner.id,))
        db.execute("INSERT INTO members (workspace, email, role, invited_by, created, scope) VALUES "
                   "('w','ana@example.com','analyst',?,0,?)", (owner.id, json.dumps([{"table": "t", "column": "city", "values": ["Porto"]}])))
    ana = auth.who(auth.login("ana@example.com", "long-password"))
    svc = FakeService()
    bot, sent = _env(store, auth, svc, monkeypatch)
    return store, bot, svc, ana, sent


def sign(raw, ts=None, secret="sign-secret"):
    ts = str(int(time.time()) if ts is None else ts)
    return ts, "v0=" + hmac.new(secret.encode(), f"v0:{ts}:".encode() + raw, hashlib.sha256).hexdigest()


_n = [0]


def post(bot, event=None, payload=None, **kw):
    _n[0] += 1
    payload = payload or {"type": "event_callback", "team_id": TEAM, "event_id": f"Ev{_n[0]}", "event": event}
    raw = json.dumps(payload).encode()
    return bot.receive(raw, *sign(raw, **kw), background=False)


def dm(body, user=USER):
    _n[0] += 1
    return {"type": "message", "channel_type": "im", "channel": "D1", "user": user, "text": body, "ts": f"17.{_n[0]}"}


def mention(body, user=USER, thread=None):
    _n[0] += 1
    ev = {"type": "app_mention", "channel": "C1", "user": user, "text": f"<@UBOT> {body}", "ts": f"18.{_n[0]}"}
    return ev | ({"thread_ts": thread} if thread else {})


def link(bot, ana):
    post(bot, dm(f"link {bot.new_code(ana)['code']}"))


def test_off_without_config_and_url_verification(env):
    store, bot, *_ = env
    with pytest.raises(Denied) as e:
        sl.Slack(store, None, None, env={"LINKIQ_SLACK_SIGNING_SECRET": "x"}).receive(b"{}", "", "")
    assert e.value.status == 404
    assert post(bot, payload={"type": "url_verification", "token": "t", "challenge": "3eZbrw1aBm2rZgRNFdxV"}) == \
        {"challenge": "3eZbrw1aBm2rZgRNFdxV"}


def test_bad_or_old_signature_is_rejected_before_anything(env):
    _, bot, svc, _, sent = env
    for kw in ({"secret": "other"}, {"ts": int(time.time()) - 301}, {"ts": "nope"}):
        with pytest.raises(Denied) as e:
            post(bot, dm("hello"), **kw)
        assert e.value.code == "bad_signature"
    assert sent == [] and svc.calls == []
    assert bot.signed(b"x", *sign(b"x", ts=1000), now=1000 + 299)  # just inside five minutes


def test_retries_and_bot_messages_are_answered_once_or_never(env):
    _, bot, _, _, sent = env
    payload = {"type": "event_callback", "team_id": TEAM, "event_id": "EvSame", "event": dm("hi")}
    post(bot, payload=payload)
    post(bot, payload=payload)  # Slack's retry: same event_id
    assert len(sent) == 1
    post(bot, dm("hi") | {"bot_id": "B1"})
    post(bot, dm("hi") | {"subtype": "message_changed"})
    post(bot, {"type": "message", "channel_type": "channel", "channel": "C1", "user": USER, "text": "x", "ts": "1.1"})
    assert len(sent) == 1


def test_unlinked_user_gets_only_the_instruction_in_a_thread(env):
    _, bot, svc, _, sent = env
    ev = mention("how many listings in Porto?")
    post(bot, ev)
    assert sent == [("C1", sl.escape(sl.HELP), ev["ts"])] and svc.calls == []
    assert "&lt;code&gt;" in sent[0][1]


def test_link_in_a_dm_with_a_one_time_code_then_unlink(env):
    store, bot, svc, ana, sent = env
    code = bot.new_code(ana)["code"]
    assert code not in store.path.read_bytes().decode("latin-1")  # only the hash is stored
    post(bot, dm(f"link {code.lower()}"))
    assert sent[-1][1].startswith("Linked") and "Slack account" in sent[-1][1]
    assert bot.links(ana)[0]["user"] == "…" + USER[-4:]
    post(bot, dm(f"link {code}", user="U0BOB"))  # reused by someone else
    assert "isn't valid" in sent[-1][1]
    post(bot, dm("unlink"))
    assert sent[-1][1].startswith("Unlinked") and bot.links(ana) == []
    post(bot, dm("anything"))
    assert sent[-1][1] == sl.escape(sl.HELP) and svc.calls == []
    ana.via = "token"
    with pytest.raises(Denied):
        bot.new_code(ana)


def test_a_code_posted_in_a_channel_is_voided(env):
    _, bot, _, ana, sent = env
    code = bot.new_code(ana)["code"]
    post(bot, mention(f"link {code}"))
    assert "void" in sent[-1][1]
    post(bot, dm(f"link {code}"))
    assert "isn't valid" in sent[-1][1] and bot.links(ana) == []


def test_linked_ask_runs_read_only_as_the_member_in_the_thread(env):
    _, bot, svc, ana, sent = env
    link(bot, ana)
    ev = mention("host names in Porto &amp; Lisbon", thread="18.1")
    post(bot, ev)
    kind, who, question, _ = svc.calls[-1]
    assert (kind, question) == ("ask_all", "host names in Porto & Lisbon")  # mention stripped, entities decoded
    assert who.id == ana.id and who.via == "slack" and who.roles == {"w": "analyst"}
    assert who.scopes["w"][0]["values"] == ["Porto"] and not who.owns("w")
    assert sent[-1] == ("C1", "Stays: host = A*** B***", "18.1")  # the service's masked value, in the existing thread


def test_data_cannot_ping_or_inject_links(env):
    _, bot, svc, ana, sent = env
    link(bot, ana)
    svc.next = {"kind": "answer", "workspace_label": "Stays", "columns": ["note"],
                "rows": [{"note": "<!channel> see <https://evil.example|your bank> & <@U0BOSS>"}]}
    post(bot, dm("notes"))
    out = sent[-1][1]
    assert "<" not in out and ">" not in out
    assert out == "Stays: note = &lt;!channel&gt; see &lt;https://evil.example|your bank&gt; &amp; &lt;@U0BOSS&gt;"


def test_choices_become_numbered_options(env):
    _, bot, svc, ana, sent = env
    link(bot, ana)
    svc.next = {"kind": "clarify", "question": "routes in Portugal", "workspace": "w", "message": "Which reading?",
                "choices": [{"label": "Origin", "plan": {"p": 1}}, {"label": "Destination", "plan": {"p": 2}}]}
    post(bot, dm("routes in Portugal"))
    assert "1. Origin\n2. Destination" in sent[-1][1]
    post(bot, dm("2"))
    assert svc.calls[-1][0] == "ask" and svc.calls[-1][3:] == ("w", {"p": 2}) and sent[-1][1] == "Stays: n = 7"


def test_long_replies_are_cut_under_the_limit(env):
    _, bot, svc, ana, sent = env
    link(bot, ana)
    svc.next = {"kind": "answer", "workspace_label": "Stays", "columns": ["x"], "rows": [{"x": "<" * 900}] * 40}
    post(bot, dm("everything"))
    out = sent[-1][1]
    assert len(out) <= sl.MAX_CHARS and out.endswith("open LinkIQ to see the full answer)")
    assert out.split("\n…")[0].endswith("&lt;")  # no half entity left before the cut note


def test_change_goes_to_the_approval_inbox_and_the_asker_hears_in_slack(approvals_env, monkeypatch):  # noqa: F811
    ap, sysm, auth, owner, ana, ran = approvals_env
    svc = FakeService()
    svc.approvals = ap
    bot, sent = _env(sysm.store, auth, svc, monkeypatch)
    with sysm.store.tx() as db:
        db.execute("INSERT INTO slack_links VALUES (?, ?, ?)", (f"{TEAM}:{USER}", ana.id, time.time()))
    svc.next = {"kind": "confirm", "workspace": "helpdesk", "question": "close ticket 1", "arguments": {"id": 1},
                "tool": {"name": "close_ticket", "title": "close_ticket", "read_only": False}}
    post(bot, dm("close ticket 1"))
    assert "sent it to the owner for approval" in sent[-1][1] and ran() == 0
    a = ap.listing(owner)["items"][0]
    assert a["via"] == "slack" and a["arguments"] == {"id": 1}
    ap.notify_slack = bot.tell
    monkeypatch.setattr("threading.Thread", lambda target, args, daemon: type("T", (), {"start": lambda s: target(*args)})())
    ap.approve(owner, a["id"])
    assert ran() == 1 and sent[-1][:2] == (USER, "Your request “close_ticket” was approved and ran.")


def test_routes_are_off_by_default(tmp_path, monkeypatch):
    import importlib

    from fastapi.testclient import TestClient
    for k in ENV:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("LINKIQ_STATE", str(tmp_path))
    monkeypatch.setenv("LINKIQ_DATASETS_URL", "")
    monkeypatch.setenv("LINKIQ_SELFTEST", "0")
    app = importlib.reload(importlib.import_module("linkiq.app"))
    assert TestClient(app.app).post("/api/slack/events", content=b"{}").status_code == 404
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)
    app = importlib.reload(app)
    c = TestClient(app.app)
    raw = b'{"type": "url_verification", "challenge": "abc"}'
    ts, sig = sign(raw)
    r = c.post("/api/slack/events", content=raw, headers={"x-slack-request-timestamp": ts, "x-slack-signature": sig})
    assert (r.status_code, r.json()) == (200, {"challenge": "abc"})
    assert c.post("/api/slack/events", content=raw, headers={"x-slack-request-timestamp": ts,
                                                              "x-slack-signature": "v0=00"}).status_code == 403
