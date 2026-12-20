"""F47: WhatsApp through WAHA (no network: WAHA's HTTP calls are captured, the service is stubbed)."""
import hashlib
import hmac
import json

import pytest

from linkiq import pictures
from linkiq import whatsapp as wa
from linkiq.auth import Auth, Denied
from linkiq.store import Store

ENV = {"LINKIQ_WAHA_KEY": "k", "LINKIQ_WAHA_HMAC": "hk"}
CHAT = "919800000001@c.us"
GRAPH = {"nodes": [{"id": "f", "label": "Flights", "kind": "database"}, {"id": "s", "label": "Stays", "kind": "database"},
                   {"id": "e", "label": "ECB", "kind": "system"}],
         "links": [{"a": {"workspace": "f", "label": "Flights"}, "b": {"workspace": "s", "label": "Stays"}}]}


class Obj:
    def __init__(self, **kw):
        self.__dict__.update(kw)


class FakeService:
    def __init__(self):
        self.calls = []
        self.knowledge = Obj(graph=lambda who: GRAPH)
        self.policies = Obj(ask=lambda who, q: {"answer": f"About {q}: 250 euros [1].",
                                                "citations": [{"title": "Flight delays"}, {"title": "Baggage"}]})
        self.sie = Obj(costs=lambda: {"calls": 4, "usd": 0.0002, "by_feature": {"ask": {"calls": 4, "usd": 0.0002}}})

    def ask_all(self, who, question, conversation=None, workspace=None):
        self.calls.append((question, conversation))
        return {"kind": "answer", "workspace_label": "Stays", "conversation": "c1", "columns": ["city", "price"],
                "rows": [{"city": "Porto", "price": 152.55}, {"city": "Lisbon", "price": 194.58}]}

    def summary(self, who, cid):
        return {"questions": 1, "points": [{"question": "price by city", "found": "2 rows"}]}


@pytest.fixture
def env(tmp_path, monkeypatch):
    store = Store(tmp_path / "s.db")
    auth = Auth(store)
    auth.signup("Ana", "ana@example.com", "long-password")
    ana = auth.who(auth.login("ana@example.com", "long-password"))
    svc = FakeService()
    bot = wa.Waha(store, auth, svc, env=ENV)
    posts = []
    monkeypatch.setattr(bot, "_post", lambda path, body: posts.append((path, body)))
    return bot, svc, ana, posts


def post(bot, body, chat=CHAT, key="hk", **extra):
    post.n = getattr(post, "n", 0) + 1
    raw = json.dumps({"event": "message", "session": "default", "payload": {
        "id": f"m{post.n}", "from": chat, "fromMe": False, "body": body, "hasMedia": False, **extra}}).encode()
    return bot.receive(raw, hmac.new(key.encode(), raw, hashlib.sha512).hexdigest(), background=False)


def texts(posts):
    return [b["text"] for p, b in posts if p == "/api/sendText"]


def linked(bot, ana):
    code = bot.new_code(ana)["code"]
    post(bot, f"link {code}")


def test_off_without_config_and_bad_signature_refused(env):
    bot, _, _, posts = env
    assert not wa.Waha.configured({}) and wa.Waha.configured(ENV)
    with pytest.raises(Denied) as e:
        post(bot, "hi", key="wrong")
    assert e.value.status == 403 and posts == []


def test_only_direct_chats_from_others_once(env):
    bot, svc, ana, posts = env
    post(bot, "hi", chat="1203630@g.us")  # a group
    post(bot, "hi", fromMe=True)  # the phone's own message
    assert posts == []
    raw = json.dumps({"event": "message", "payload": {"id": "dup", "from": CHAT, "body": "hi"}}).encode()
    sig = hmac.new(b"hk", raw, hashlib.sha512).hexdigest()
    bot.receive(raw, sig, background=False)
    bot.receive(raw, sig, background=False)  # WAHA's retry: answered once
    assert texts(posts) == [wa.HELP]  # not linked yet


def test_follow_up_keeps_the_conversation_and_sends_a_chart(env):
    bot, svc, ana, posts = env
    linked(bot, ana)
    posts.clear()
    post(bot, "average price by city")
    post(bot, "only Porto")
    assert svc.calls == [("average price by city", None), ("only Porto", "c1")]
    images = [b for p, b in posts if p == "/api/sendImage"]
    assert len(images) == 2 and images[0]["chatId"] == CHAT and images[0]["file"]["mimetype"] == "image/jpeg"


def test_commands(env):
    bot, svc, ana, posts = env
    linked(bot, ana)
    for c in ("menu", "sources", "map", "policy: delayed flight?", "costs", "summary"):
        posts.clear()
        post(bot, c)
        out = texts(posts)[0]
        if c == "menu":
            assert "policy: <question>" in out
        if c == "sources":
            assert "3 sources" in out and "ECB (API / MCP)" in out
        if c == "map":
            assert "Flights ↔ Stays" in out and [p for p, _ in posts].count("/api/sendImage") == 1
        if c.startswith("policy"):
            assert "delayed flight?" in out and "[1] Flight delays" in out and "Baggage" not in out  # only cited
        if c == "costs":
            assert "4 model calls" in out
        if c == "summary":
            assert out.startswith("Nothing to summarize")  # no question asked yet
    assert svc.calls == []  # commands never reach the planner
    post(bot, "price by city")
    posts.clear()
    post(bot, "summary")
    assert "price by city: 2 rows" in texts(posts)[0]
    post(bot, "new")
    assert bot.convs == {}


def test_voice_note_only_from_waha(env):
    bot, _, ana, posts = env
    with pytest.raises(Denied):
        bot._download("https://evil.example.com/api/files/a.oga")
    linked(bot, ana)
    posts.clear()
    post(bot, "", hasMedia=True, media={"mimetype": "image/jpeg", "url": "http://127.0.0.1:3100/api/files/x.jpg"})
    assert texts(posts) == [wa.TEXT_ONLY]


def test_pictures():
    assert pictures.chart({"kind": "answer", "columns": ["n"], "rows": [{"n": 1}, {"n": 2}]}) is None  # no labels
    assert pictures.chart({"kind": "answer", "columns": ["city", "n"], "rows": [{"city": "A", "n": 1}]}) is None  # one row
    img = pictures.chart({"kind": "answer", "columns": ["city", "n"], "rows": [{"city": "A", "n": 1}, {"city": "B", "n": "2"}]})
    assert img[:2] == b"\xff\xd8" and pictures.source_map(GRAPH)[:2] == b"\xff\xd8"


def test_suggested_questions_become_numbered_options(env):
    bot, svc, ana, posts = env
    linked(bot, ana)
    reply, options = wa.render({"kind": "clarify", "workspace": "w", "message": "Try one of these:",
                                "choices": ["average price by city", "listings by room type"]})
    assert "2. listings by room type" in reply and options[1] == {"label": "listings by room type", "workspace": "w",
                                                                  "question": "listings by room type"}
    bot.pending[CHAT] = {"question": "something vague", "options": options}
    post(bot, "2")
    assert svc.calls[-1] == ("listings by room type", None)
