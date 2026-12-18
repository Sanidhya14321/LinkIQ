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


# --- F42: voice notes (Meta media and SIE stubbed) ------------------------------------------------------------------
OGG = b"OggS" + b"\0" * 200


class FakeSIE:
    def __init__(self, text="How many listings are there in Porto?", up=True):
        self.text, self.up, self.audio = text, up, []

    def ready(self):
        return self.up

    def gen_ready(self):
        return False  # no translator: a non-English transcript can't be confirmed

    def safe(self, fn, *a, default=None, **kw):
        return fn(*a, **kw) if self.up else default

    def transcribe(self, audio, fmt):
        self.audio.append((audio, fmt))
        return {"text": self.text, "duration_ms": 2422, "model": "openai/whisper-large-v3-turbo", "ms": 900}


class FakeHttp:
    def __init__(self, mime="audio/ogg; codecs=opus", size=204, url="https://lookaside.fbsbx.com/whatsapp_business/attachments/?mid=1", body=OGG):
        self.meta = {"url": url, "mime_type": mime, "file_size": size, "id": "1908647269898587"}
        self.body, self.calls = body, []

    def request(self, method, url, limit, headers=None, params=None):
        from linkiq.systems import Reply
        self.calls.append((url, headers, limit))
        if url.startswith(wa.GRAPH):
            return Reply(200, {}, json.dumps(self.meta).encode())
        if len(self.body) > limit:
            raise Denied(502, "too_large", "big")
        return Reply(200, {"content-type": "audio/ogg"}, self.body)


def voice(sender=PHONE, media="1908647269898587"):
    _n[0] += 1
    return {"from": sender, "id": f"wamid.v{_n[0]}", "type": "audio",
            "audio": {"id": media, "mime_type": "audio/ogg; codecs=opus", "voice": True}}


@pytest.fixture
def venv(env):
    store, bot, svc, ana, sent = env
    svc.sie, bot.http = FakeSIE(), FakeHttp()
    post(bot, text(f"link {bot.new_code(ana)['code']}"))
    sent.clear()
    return store, bot, svc, ana, sent


def test_voice_from_a_linked_number_is_echoed_then_answered(venv):
    _, bot, svc, ana, sent = venv
    post(bot, voice())
    assert sent[0] == (PHONE, "I heard: “How many listings are there in Porto?”")
    assert sent[1][1] == "Stays: host = A*** B***" and len(sent) == 2
    kind, who, question, _ = svc.calls[-1]
    assert (kind, question, who.id, who.via) == ("ask_all", "How many listings are there in Porto?", ana.id, "whatsapp")
    assert svc.sie.audio == [(OGG, "ogg")]
    (meta_url, h1, _), (media_url, h2, limit) = bot.http.calls
    assert meta_url == f"{wa.GRAPH}/1908647269898587" and media_url.startswith("https://lookaside.fbsbx.com/")
    assert h1 == h2 == {"Authorization": "Bearer tok"} and limit == wa.MAX_AUDIO


def test_voice_from_an_unlinked_number_downloads_nothing(venv):
    _, bot, svc, _, sent = venv
    post(bot, voice(sender="351910000009"))
    assert sent == [("351910000009", wa.HELP)] and bot.http.calls == [] and svc.sie.audio == []


@pytest.mark.parametrize("http,reply", [
    (FakeHttp(size=wa.MAX_AUDIO + 1), wa.TOO_LONG),                      # too big by Meta's metadata
    (FakeHttp(size=10, body=OGG * 6000), wa.TOO_LONG),                    # too big as it arrives
    (FakeHttp(mime="audio/mpeg"), wa.TEXT_ONLY),                          # not a voice note
    (FakeHttp(body=b"<html>not audio</html>"), wa.TEXT_ONLY),             # not an Ogg file
    (FakeHttp(url="https://evil.example/fbsbx.com/x"), wa.CANT),          # the token goes to Meta's media host only
    (FakeHttp(url="https://lookaside.fbsbx.com.evil.example/x"), wa.CANT),
])
def test_bad_media_is_refused_and_never_transcribed(venv, http, reply):
    _, bot, svc, _, sent = venv
    bot.http = http
    post(bot, voice())
    assert sent == [(PHONE, reply)] and svc.sie.audio == [] and svc.calls == []
    assert all(u.startswith((wa.GRAPH, "https://lookaside.fbsbx.com/")) for u, *_ in http.calls)


def test_bad_media_id_is_refused_before_any_request(venv):
    _, bot, _, _, sent = venv
    post(bot, voice(media="../me?fields=x"))
    assert sent == [(PHONE, wa.CANT)] and bot.http.calls == []


@pytest.mark.parametrize("heard", ["", "  ", " Thank you.", "¡Gracias!", "...", "12"])
def test_silence_noise_or_empty_asks_to_type(venv, heard):
    _, bot, svc, _, sent = venv
    svc.sie.text = heard
    post(bot, voice())
    assert sent == [(PHONE, wa.UNCLEAR)] and svc.calls == []


def test_non_english_without_a_confident_translation_asks_to_type(venv):
    _, bot, svc, _, sent = venv
    svc.sie.text = "Quantos alojamentos existem no Porto?"
    post(bot, voice())
    assert sent == [(PHONE, wa.UNCLEAR)] and svc.calls == []


def test_sie_down_or_over_budget_asks_to_type(venv):
    _, bot, svc, _, sent = venv
    svc.sie.up = False
    post(bot, voice())
    assert sent == [(PHONE, wa.VOICE_OFF)] and bot.http.calls == [] and svc.calls == []


def test_the_token_never_reaches_the_logs(venv, caplog):
    import logging
    _, bot, svc, _, sent = venv
    caplog.set_level(logging.DEBUG)
    post(bot, voice())
    bot.http = FakeHttp(url="https://evil.example/x")
    post(bot, voice())

    def boom(*a, **k):
        raise RuntimeError("down")
    bot.http.request = boom
    post(bot, voice())
    assert "tok" not in caplog.text and "Bearer" not in caplog.text
    assert "transcribed" in caplog.text and "Porto" not in caplog.text  # the model and timing, never the words


def test_transcribe_sends_the_audio_through_extract(monkeypatch):
    import base64

    from linkiq.sie import SIE
    s = SIE(url="http://sie.test", api_key="")
    seen = {}

    def fake_post(base, path, body, kind, timeout=60.0):
        seen.update(path=path, body=body, kind=kind)
        return {"items": [{"id": "a", "data": {"text": " Hello. ", "language": None, "duration_ms": 1000}}]}
    monkeypatch.setattr(s, "_post", fake_post)
    out = s.transcribe(b"OggS..", "ogg")
    assert out["text"] == "Hello." and out["model"] == "openai/whisper-large-v3-turbo"
    assert seen["path"] == "/v1/extract/openai/whisper-large-v3-turbo" and seen["kind"] == "transcribe"
    assert seen["body"]["items"][0]["audio"] == {"data": base64.b64encode(b"OggS..").decode(), "format": "ogg"}
    monkeypatch.setattr(s, "_post", lambda *a, **k: {"items": [{"id": "a", "error": {"code": "INVALID_INPUT"}, "data": {}}]})
    with pytest.raises(ValueError):
        s.transcribe(b"x")
