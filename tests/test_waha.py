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
    assert bot._conv(CHAT) is None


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


def test_natural_phrasings_reach_the_commands(env):
    bot, svc, ana, posts = env
    linked(bot, ana)
    for said, expect in [("give me map of all the sources", "Source map"), ("what sources do I have?", "3 sources"),
                         ("how much have we spent", "model calls")]:
        posts.clear()
        post(bot, said)
        assert expect in texts(posts)[0], said
    assert svc.calls == []
    post(bot, "average price by city")  # a data question is never taken for a command
    assert svc.calls[-1][0] == "average price by city"


def test_a_tool_to_check_runs_on_yes_with_inputs_filled_in(env):
    bot, svc, ana, posts = env
    linked(bot, ana)
    confirm = {"kind": "confirm", "workspace": "weather", "message": "Check city.", "arguments": {"days": 3},
               "tool": {"name": "forecast", "title": "Forecast", "read_only": True,
                        "input_schema": {"properties": {"city": {}, "days": {}}}}}
    svc.ask_all = lambda who, q, conversation=None, workspace=None: confirm
    ran = []
    svc.call_tool = lambda who, ws, name, args, question="", conversation=None: ran.append((ws, name, args)) or {
        "kind": "answer", "workspace_label": "Weather", "columns": ["t"], "rows": [{"t": 14}]}
    posts.clear()
    post(bot, "forecast")
    assert "Inputs: city=?, days=3" in texts(posts)[-1] and "Reply yes" in texts(posts)[-1]
    post(bot, "city=Lisbon")
    assert "city=Lisbon, days=3" in texts(posts)[-1] and ran == []
    post(bot, "yes")
    assert ran == [("weather", "forecast", {"days": 3, "city": "Lisbon"})] and "t = 14" in texts(posts)[-1]
    confirm["tool"]["read_only"] = False  # a tool that changes data still goes to the app

    def declined(*a):
        raise Denied(422, "missing_inputs", "inputs missing")
    svc.approvals = Obj(request=declined)
    post(bot, "change it")
    assert "Open LinkIQ" in texts(posts)[-1]


def test_a_source_error_is_a_plain_sentence(env):
    bot, svc, ana, posts = env
    linked(bot, ana)

    def fails(*a, **k):
        raise Denied(502, "system_error", 'The system answered HTTP 400: {"type":"MediaWikiError"}')
    svc.ask_all = fails
    posts.clear()
    post(bot, "something")
    assert texts(posts) == [wa.SOURCE_ERROR]


def test_allowlist_answers_only_listed_numbers(tmp_path, monkeypatch):
    store = Store(tmp_path / "s.db")
    bot = wa.Waha(store, Auth(store), FakeService(), env=ENV | {"LINKIQ_WAHA_ALLOW": "91 87007 39666"})
    posts = []
    monkeypatch.setattr(bot, "_post", lambda path, body: posts.append((path, body)))
    monkeypatch.setattr(wa.httpx, "get", lambda url, **k: type("R", (), {"status_code": 200, "json": lambda s: {
        "pn": "918700739666@c.us" if "1799" in url else "919999999999@c.us"}})())
    post(bot, "hi", chat="919800000001@c.us")  # not listed
    post(bot, "hi", chat="5550001@lid")  # a @lid that maps to another number
    assert posts == []
    post(bot, "hi", chat="918700739666@c.us")
    post(bot, "hi", chat="1799850@lid")  # maps to the listed number
    assert len(texts(posts)) == 2


def test_the_chat_stays_one_conversation_until_ended_or_idle(env, monkeypatch):
    bot, svc, ana, posts = env
    linked(bot, ana)
    post(bot, "price by city")
    fresh = wa.Waha(bot.store, bot.auth, svc, env=ENV)  # the app restarted: the conversation is still there
    assert fresh._conv(CHAT) == "c1"
    post(bot, "map")  # a command counts as activity
    real = wa.time.time
    later = real() + bot.IDLE - 5
    monkeypatch.setattr(wa.time, "time", lambda: later)
    assert bot._conv(CHAT) == "c1"
    monkeypatch.setattr(wa.time, "time", lambda: later + 10)  # 10 minutes idle: a new conversation
    assert bot._conv(CHAT) is None
    monkeypatch.setattr(wa.time, "time", real)
    post(bot, "price by city")
    post(bot, "bye")
    assert bot._conv(CHAT) is None and "ended" in texts(posts)[-1]


def test_missing_input_keeps_the_tool_waiting(env):
    bot, svc, ana, posts = env
    linked(bot, ana)
    svc.ask_all = lambda who, q, conversation=None, workspace=None: {
        "kind": "confirm", "workspace": "countries", "message": "Check code.", "arguments": {},
        "tool": {"name": "language", "title": "Language", "read_only": True,
                 "input_schema": {"properties": {"code": {}}, "required": ["code"]}}}
    ran = []
    svc.call_tool = lambda who, ws, name, args, question="", conversation=None: ran.append(args) or {
        "kind": "answer", "columns": ["name"], "rows": [{"name": "Portuguese"}]}
    post(bot, "language of portugal")
    post(bot, "yes")
    assert "I still need code" in texts(posts)[-1] and ran == []
    post(bot, "code=pt")
    post(bot, "yes")
    assert ran == [{"code": "pt"}]


def test_small_talk_stickers_and_saving_a_tool(env):
    bot, svc, ana, posts = env
    linked(bot, ana)
    posts.clear()
    post(bot, "wow")
    post(bot, "can you make this into a mcp tool")
    assert "Ask me another question" in texts(posts)[0] and "Save as tool" in texts(posts)[1]
    posts.clear()
    post(bot, "", hasMedia=True, media={"mimetype": "image/webp"})  # a sticker
    post(bot, "")  # a reaction
    assert posts == [] and svc.calls == []


def test_shorthand_and_no_empty_suggestion_list(env):
    bot, svc, ana, posts = env
    linked(bot, ana)
    post(bot, "top 5 airlines by no. of routes")
    assert svc.calls[-1][0] == "top 5 airlines by number of routes"
    assert wa.shorthand("listings with no reviews") == "listings with no reviews"
    reply, options = wa.render({"kind": "clarify", "choices": [], "message": "I won't guess. Name what to measure, or try one of these:"})
    assert reply == "I won't guess. Name what to measure." and options == []
