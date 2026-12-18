"""F34: watches (no network, no Postgres: `watches.run` is stubbed; plans still go through the real compile_plan)."""
import copy
import json
import time

import pytest

from linkiq import watches as wt
from linkiq.auth import Auth, Denied
from linkiq.service import Service
from linkiq.store import Store
from tests.test_core import META, NoSIE

COUNT = {"table": "invoice", "metrics": [{"op": "count", "column": "*"}]}
DAY = 86400


class _Ws:
    def __init__(self):
        self.meta = copy.deepcopy(META)

    def get(self, ws):
        return {"id": ws, "label": "Chinook", "kind": "database", "meta": self.meta}

    def url(self, ws):
        return "postgresql://stub"

    def mask_values(self, ws, table, column, values):
        raise AssertionError("a watch run never masks (that would call a model)")


class FakeWhatsApp:
    enabled = True

    def __init__(self):
        self.sent = []

    def send(self, phone, text):
        self.sent.append((phone, text))


@pytest.fixture
def env(tmp_path, monkeypatch):
    store = Store(tmp_path / "s.db")
    auth = Auth(store)
    owner = auth.who(auth.signup("Owner", "owner@example.com", "long-password"))
    auth.signup("Ana", "ana@example.com", "long-password")
    with store.tx() as db:
        db.execute("INSERT INTO workspaces VALUES ('w','Chinook','database','x',?,'{}',0,0)", (owner.id,))
        db.execute("INSERT INTO members (workspace, email, role, invited_by, created) VALUES ('w','owner@example.com','owner',?,0)", (owner.id,))
        db.execute("INSERT INTO members (workspace, email, role, invited_by, created, scope) VALUES ('w','ana@example.com','analyst',?,0,?)",
                   (owner.id, json.dumps([{"table": "public.invoice", "column": "billing_country", "values": ["Brazil"]}])))
    ana = auth.who(auth.login("ana@example.com", "long-password"))
    owner = auth.who(auth.login("owner@example.com", "long-password"))
    ws = _Ws()
    svc = Service(store, ws, NoSIE())
    bot = FakeWhatsApp()
    watches = wt.Watches(store, auth, svc, bot)
    state = {"rows": [{"n": 5}], "columns": ["n"], "sql": []}

    def fake_run(url, compiled):
        state["sql"].append(compiled.query.as_string(None))
        return {"rows": copy.deepcopy(state["rows"]), "columns": list(state["columns"]), "origins": compiled.origins}

    monkeypatch.setattr(wt, "run", fake_run)
    monkeypatch.setattr(watches.http.client, "send", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no network in tests")))
    return store, watches, ws, state, owner, ana, bot


def _new(watches, who, **over):
    data = {"name": "Invoices", "plan": COUNT, "schedule": "daily", "condition": "above", "threshold": 10} | over
    return watches.create(who, "w", data)


def _get(watches, who, wid):
    return next(w for w in watches.list(who) if w["id"] == wid)


def test_conditions_alert_once_per_crossing():
    seen, firing = [], False
    for v in (5, 12, 15, 8, 13):
        alert, _, firing = wt.check("above", 10, {}, firing, v, "d")
        seen.append(alert)
    assert seen == [False, True, False, False, True]
    assert wt.check("below", 10, {}, False, 3, "d")[0] and not wt.check("below", 10, {}, True, 3, "d")[0]
    # change by more than N%: compared with the value at the last alert, which moves only on an alert
    ref = {"value": 100.0, "digest": "a"}
    alert, ref2, _ = wt.check("change_pct", 20, ref, False, 115, "b")
    assert not alert and ref2 == ref
    alert, ref3, _ = wt.check("change_pct", 20, ref, False, 125, "c")
    assert alert and ref3["value"] == 125
    assert wt.check("change_pct", 20, {"value": 0, "digest": "x"}, False, 1, "y")[0]
    assert not wt.check("change", None, {"digest": "a"}, False, None, "a")[0] and wt.check("change", None, {"digest": "a"}, False, None, "b")[0]


def test_schedules_are_due_after_their_period():
    w = {"active": 1, "next_run": 1000.0}
    assert wt.due(w, 1000.0) and not wt.due(w, 999.0) and not wt.due(w | {"active": 0}, 5000.0)


def test_runs_alert_once_and_record_every_run(env):
    store, watches, _, state, owner, _, bot = env
    made = _new(watches, owner, whatsapp=False)
    assert made["value"] == 5 and not made["met"]
    now = time.time()
    assert watches.tick(now) == 0  # not due for a day
    state["rows"] = [{"n": 12}]
    assert watches.tick(now + DAY + 1) == 1
    state["rows"] = [{"n": 14}]
    assert watches.tick(now + 2 * DAY + 2) == 1
    w = _get(watches, owner, made["id"])
    assert [r["status"] for r in w["runs"]] == ["ok", "alert", "ok"]  # newest first: one alert for one crossing
    assert w["runs"][1]["message"] == "Invoices (Chinook): 12 is above 10."
    assert w["last_value"] == 14 and w["active"]
    assert store.one("SELECT count(*) AS n FROM audit WHERE action='watch.alert'")["n"] == 1
    assert bot.sent == []  # WhatsApp only when asked for


def test_alerts_go_to_the_linked_whatsapp_number(env):
    store, watches, _, state, owner, _, bot = env
    with pytest.raises(Denied) as e:
        _new(watches, owner, whatsapp=True)
    assert e.value.code == "no_whatsapp"
    with store.tx() as db:
        db.execute("INSERT INTO wa_links VALUES ('351910000001', ?, 0)", (owner.id,))
    _new(watches, owner, whatsapp=True)
    state["rows"] = [{"n": 11}]
    watches.tick(time.time() + DAY + 1)
    assert bot.sent == [("351910000001", "Invoices (Chinook): 11 is above 10.")]


def test_runs_use_the_current_row_rules_and_pause_on_lost_access(env):
    store, watches, _, state, _, ana, _ = env
    made = _new(watches, ana)
    assert "'Brazil'" in state["sql"][-1] or "Brazil" in state["sql"][-1]
    with store.tx() as db:  # the owner changes Ana's rule after she made the watch
        db.execute("UPDATE members SET scope=? WHERE email='ana@example.com'",
                   (json.dumps([{"table": "public.invoice", "column": "billing_country", "values": ["Germany"]}]),))
    watches.tick(time.time() + DAY + 1)
    assert "Germany" in state["sql"][-1] and "Brazil" not in state["sql"][-1]
    with store.tx() as db:
        db.execute("DELETE FROM members WHERE email='ana@example.com'")
    calls = len(state["sql"])
    watches.tick(time.time() + 2 * DAY + 2)
    w = _get(watches, ana, made["id"])
    assert not w["active"] and w["reason"] == "You no longer have access to this source."
    assert w["runs"][0]["status"] == "paused" and len(state["sql"]) == calls  # nothing ran
    assert watches.tick(time.time() + 9 * DAY) == 0  # paused watches stay paused


def test_a_plan_the_schema_no_longer_accepts_pauses_the_watch(env):
    _, watches, ws, state, owner, _, _ = env
    made = _new(watches, owner)
    del ws.meta["tables"]["public.invoice"]
    ws.meta["shared"] = sorted(ws.meta["tables"])
    calls = len(state["sql"])
    watches.tick(time.time() + DAY + 1)
    w = _get(watches, owner, made["id"])
    assert not w["active"] and w["reason"] and w["runs"][0]["status"] == "paused" and len(state["sql"]) == calls
    watches.set_active(owner, made["id"], True)  # resuming runs the same checks again
    watches.tick(time.time() + DAY + 2)
    assert not _get(watches, owner, made["id"])["active"]


def test_a_number_condition_pauses_when_the_answer_is_no_longer_one_number(env):
    _, watches, _, state, owner, _, _ = env
    made = _new(watches, owner)
    state["rows"], state["columns"] = [{"c": "Brazil", "n": 3}, {"c": "USA", "n": 4}], ["c", "n"]
    watches.tick(time.time() + DAY + 1)
    assert _get(watches, owner, made["id"])["reason"] == "The answer is no longer a single number."


def test_alerts_never_carry_rows_and_masked_columns_cannot_be_watched(env):
    _, watches, ws, state, owner, _, _ = env
    state["rows"], state["columns"] = [{"billing_country": "Brazil"}], ["billing_country"]
    listing = {"table": "invoice", "columns": ["billing_country"]}
    made = _new(watches, owner, plan=listing, condition="change", threshold=None)
    state["rows"] = [{"billing_country": "Brazil"}, {"billing_country": "Ana Silva <ana@x.pt>"}]
    watches.tick(time.time() + DAY + 1)
    msg = _get(watches, owner, made["id"])["runs"][0]["message"]
    assert msg == "Invoices (Chinook): the answer changed (2 rows)." and "Ana" not in msg
    ws.meta["mask"] = {"public.invoice": ["billing_country"]}  # personal details found inside the column
    with pytest.raises(Denied) as e:
        _new(watches, owner, plan=listing, condition="change", threshold=None)
    assert e.value.code == "cannot_watch"
    watches.tick(time.time() + 2 * DAY + 2)  # an existing watch pauses rather than send (or mask with a model)
    assert "personal details" in _get(watches, owner, made["id"])["reason"]


def test_personal_columns_and_bad_input_are_refused(env):
    _, watches, _, _, owner, _, _ = env
    for over, code in [({"plan": {"table": "customer", "columns": ["email"]}, "condition": "change"}, "cannot_watch"),
                       ({"schedule": "minutely"}, "invalid_schedule"), ({"threshold": "ten"}, "invalid_threshold"),
                       ({"condition": "change_pct", "threshold": 0}, "invalid_threshold"), ({"tool": "x"}, "invalid_watch"),
                       ({"plan": None, "tool": "gone"}, "cannot_watch")]:
        with pytest.raises(Denied) as e:
            _new(watches, owner, **over)
        assert e.value.code == code, over


def test_webhook_urls_to_internal_addresses_are_refused(env, monkeypatch):
    store, watches, _, state, owner, _, _ = env
    monkeypatch.delenv("LINKIQ_SYSTEMS_PRIVATE", raising=False)
    for url, code in [("http://169.254.169.254/latest/meta-data", "blocked_address"), ("https://127.0.0.1/hook", "private_address"),
                      ("https://10.0.0.5/hook", "private_address"), ("file:///etc/passwd", "invalid_url")]:
        with pytest.raises(Denied) as e:
            _new(watches, owner, webhook=url)
        assert e.value.code == code, url
    made = _new(watches, owner)  # a URL changed to an internal one is checked again before every send
    with store.tx() as db:
        db.execute("UPDATE watches SET webhook='https://127.0.0.1/hook' WHERE id=?", (made["id"],))
    state["rows"] = [{"n": 50}]
    watches.tick(time.time() + DAY + 1)  # sending raises if called
    assert "Webhook not called" in _get(watches, owner, made["id"])["runs"][0]["message"]


def test_only_a_session_sets_up_watches_and_only_its_owner_changes_them(env):
    store, watches, _, _, owner, ana, _ = env
    from linkiq.auth import Who
    with pytest.raises(Denied) as e:
        _new(watches, Who(owner.id, owner.email, owner.name, "token", {"w": "analyst"}))
    assert e.value.code == "session_only"
    made = _new(watches, owner)
    with pytest.raises(Denied) as e:
        watches.set_active(ana, made["id"], False)
    assert e.value.code == "no_watch"
    watches.set_active(owner, made["id"], False)
    assert _get(watches, owner, made["id"])["reason"] == "Paused by you."
    watches.delete(owner, made["id"])
    assert watches.list(owner) == [] and not store.one("SELECT 1 FROM watch_runs")


def test_the_background_thread_runs_due_watches_and_stops(env):
    store, watches, _, state, owner, _, _ = env
    made = _new(watches, owner)
    with store.tx() as db:
        db.execute("UPDATE watches SET next_run=0 WHERE id=?", (made["id"],))
    watches.interval = 0.05
    watches.start()
    try:
        for _ in range(100):
            if len(_get(watches, owner, made["id"])["runs"]) > 1:
                break
            time.sleep(0.02)
    finally:
        watches.stop()
    assert len(_get(watches, owner, made["id"])["runs"]) == 2 and not watches._thread.is_alive()


def test_routes_are_wired_and_answer_in_linkiq_shape(tmp_path, monkeypatch):
    import importlib

    from fastapi.testclient import TestClient
    monkeypatch.setenv("LINKIQ_STATE", str(tmp_path))
    monkeypatch.setenv("LINKIQ_DATASETS_URL", "")
    monkeypatch.setenv("LINKIQ_SELFTEST", "0")
    app = importlib.reload(importlib.import_module("linkiq.app"))
    c = TestClient(app.app)
    assert c.get("/api/watches").status_code == 401
    assert c.post("/api/signup", json={"name": "Dana", "email": "dana@example.com", "password": "long-password"}).status_code in (200, 201)
    assert c.get("/api/watches").json() == {"watches": []}
    r = c.post("/api/workspaces/nope/watches", json={"name": "x", "plan": COUNT, "schedule": "daily", "condition": "change"})
    assert r.status_code == 403 and r.json()["error"]["code"] == "no_access"
    r = c.post("/api/workspaces/nope/watches", json={"tool": 5})
    assert r.status_code == 422 and r.json()["error"]["code"] == "invalid_input"
    assert c.post("/api/watches/wt_missing/pause").json()["error"]["code"] == "no_watch"
    assert not app.watches._thread  # the thread starts with the server's lifespan, not on import
