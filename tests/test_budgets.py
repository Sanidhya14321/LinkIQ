"""F37: daily SIE credit caps with the SIE-off path as the fallback (no network: SIE answers from an httpx mock)."""
import contextvars
import dataclasses
import json
import threading

import httpx
import pytest

from linkiq.adapt import SelfTest
from linkiq.alliance import BILL
from linkiq.auth import Auth, Denied
from linkiq.budgets import NOTE, Budgets
from linkiq.search import SearchIndex
from linkiq.sie import SIE
from linkiq.store import Store

DAY = 86400
T0 = 1_800_000_000.0  # a fixed instant, well inside a UTC day


class Clock:
    def __init__(self):
        self.t = T0

    def __call__(self):
        return self.t


@pytest.fixture
def env(tmp_path):
    store = Store(tmp_path / "s.db")
    auth = Auth(store)
    owner = auth.who(auth.signup("Owner", "owner@example.com", "long-password"))
    auth.signup("Ana", "ana@example.com", "long-password")
    with store.tx() as db:
        for ws in ("a", "b"):
            db.execute("INSERT INTO workspaces VALUES (?,?,'database','x',?,'{}',0,0)", (ws, ws.upper(), owner.id))
            db.execute("INSERT INTO members (workspace, email, role, invited_by, created) VALUES (?,'owner@example.com','owner',?,0)", (ws, owner.id))
        db.execute("INSERT INTO members (workspace, email, role, invited_by, created) VALUES ('a','ana@example.com','analyst',?,0)", (owner.id,))
    owner = auth.who(auth.login("owner@example.com", "long-password"))
    ana = auth.who(auth.login("ana@example.com", "long-password"))
    clock = Clock()
    budgets = Budgets(store, clock)
    told = []
    budgets.notify = lambda uid, text: told.append((uid, text))
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": []})
        n = len(json.loads(request.content)["items"])
        return httpx.Response(200, json={"items": [{"dense": {"values": [1.0, 0.0]}} for _ in range(n)]},
                              headers={"x-sie-credits-debited": "10"})

    sie = SIE(url="https://sie.test", gen_url="https://sie.test", api_key="k")
    sie.url = sie.gen_url = "https://sie.test"
    sie.http = httpx.Client(transport=httpx.MockTransport(handler))
    sie.budget = budgets
    return store, budgets, sie, owner, ana, clock, told, calls


def in_scope(bill, fn, *args):
    ctx = contextvars.Context()
    ctx.run(BILL.set, bill)
    return ctx.run(fn, *args)


def encode(sie, text):
    return sie.safe(sie.encode, [text], is_query=True)


def spent(store, scope):
    r = store.one("SELECT credits FROM budget_spend WHERE scope=?", (scope,))
    return r["credits"] if r else 0.0


def test_spend_accumulates_per_scope(env):
    store, budgets, sie, owner, ana, *_ = env
    bill = {"ws": "a", "user": "ana@example.com", "org": "o1"}
    in_scope(bill, encode, sie, "one")
    in_scope(bill, encode, sie, "two")
    in_scope({"ws": "b"}, encode, sie, "three")
    assert spent(store, "ws:a") == 20 and spent(store, "member:a:ana@example.com") == 20 and spent(store, "org:o1") == 20
    assert spent(store, "ws:b") == 10
    view = budgets.overview(owner)
    assert view["workspaces"]["a"]["spent"] == 20 and view["workspaces"]["a"]["members"]["ana@example.com"]["spent"] == 20
    assert view["workspaces"]["a"]["cap"] is None


def test_cap_switches_only_that_scope_to_the_sie_off_path(env):
    store, budgets, sie, owner, ana, clock, told, calls = env
    budgets.set(owner, {"workspace": "a", "cap": 15})
    in_scope({"ws": "a"}, encode, sie, "one")
    in_scope({"ws": "a"}, encode, sie, "two")  # 20 >= 15: reached
    before = len(calls)
    bill = {"ws": "a"}
    assert in_scope(bill, sie.ready) is False
    assert in_scope(bill, encode, sie, "one") is None  # not even the cached vector: the same as SIE down
    with pytest.raises(httpx.ConnectError):
        in_scope(bill, sie.rerank, "q", ["d"])
    assert len(calls) == before and bill["budget"] is True
    # another workspace's requests, at the same time, on other threads, still use SIE
    got, barrier = {}, threading.Barrier(2)

    def run(key, scope):
        barrier.wait()
        got[key] = in_scope(scope, encode, sie, f"x-{key}")

    threads = [threading.Thread(target=run, args=("a", {"ws": "a"})), threading.Thread(target=run, args=("b", {"ws": "b"}))]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert got["a"] is None and got["b"] is not None
    assert in_scope({}, encode, sie, "no scope") is not None  # nothing billed to a: unaffected


def test_member_cap_only_stops_that_member(env):
    store, budgets, sie, owner, *_ = env
    budgets.set(owner, {"workspace": "a", "email": "ana@example.com", "cap": 5})
    in_scope({"ws": "a", "user": "ana@example.com"}, encode, sie, "one")
    assert in_scope({"ws": "a", "user": "ana@example.com"}, encode, sie, "two") is None
    assert in_scope({"ws": "a", "user": "owner@example.com"}, encode, sie, "two") is not None


def test_day_rollover_reopens_the_models(env):
    store, budgets, sie, owner, ana, clock, *_ = env
    budgets.set(owner, {"workspace": "a", "cap": 5})
    in_scope({"ws": "a"}, encode, sie, "one")
    assert in_scope({"ws": "a"}, encode, sie, "two") is None
    clock.t += DAY
    assert in_scope({"ws": "a"}, encode, sie, "two") is not None
    assert budgets.overview(owner)["workspaces"]["a"]["spent"] == 10


def test_alerts_once_per_day_at_80_and_100(env):
    store, budgets, sie, owner, ana, clock, told, _ = env
    budgets.set(owner, {"workspace": "a", "cap": 100})
    bill = {"ws": "a"}
    for credits in (50, 30, 5, 10, 20, 30):  # 50, 80 (alert), 85, 95, 115 (alert), 145
        in_scope(bill, budgets.charge, credits)
    alerts = store.all("SELECT outcome, workspace FROM audit WHERE action='budget.alert' ORDER BY seq")
    assert [a["outcome"] for a in alerts] == ["80%", "100%"] and {a["workspace"] for a in alerts} == {"a"}
    assert [uid for uid, _ in told] == [owner.id, owner.id] and "100%" in told[1][1]
    clock.t += DAY
    in_scope(bill, budgets.charge, 85)
    assert len(store.all("SELECT 1 FROM audit WHERE action='budget.alert'")) == 3
    # a restart keeps the day's state: no second alert for the same level
    again = Budgets(store, clock)
    in_scope(bill, again.charge, 1)
    assert len(store.all("SELECT 1 FROM audit WHERE action='budget.alert'")) == 3


def test_background_threads_count_against_the_workspace_and_stop_at_the_cap(env):
    store, budgets, sie, owner, *_ = env
    seen = {}

    class Ws:
        def get(self, ws):
            return {"kind": "system", "meta": {}}

    def fake_build(self, ws):
        seen["first"] = self.sie.safe(self.sie.encode, ["row one"], is_query=False)
        seen["second"] = self.sie.safe(self.sie.encode, ["row two"], is_query=False)
        self.status[ws] = {"state": "ready"}

    idx = SearchIndex(store, Ws(), sie)
    idx.build = fake_build.__get__(idx)
    budgets.set(owner, {"workspace": "a", "cap": 10})
    idx._safe_build("a")  # what build_async runs on its own thread
    assert seen["first"] is not None and seen["second"] is None and spent(store, "ws:a") == 10

    st = SelfTest(store, Ws(), None, None, sie, None)
    st.run = lambda ws, paraphrase: seen.__setitem__("selftest", sie.safe(sie.encode, ["q"], is_query=True))
    t = threading.Thread(target=st._safe_run, args=("a", False))
    t.start()
    t.join()
    assert seen["selftest"] is None and spent(store, "ws:a") == 10


def test_settings_are_owner_only_and_from_a_session(env):
    store, budgets, sie, owner, ana, *_ = env
    with pytest.raises(Denied) as e:
        budgets.set(ana, {"workspace": "a", "cap": 5})
    assert e.value.code == "owner_only"
    with pytest.raises(Denied) as e:
        budgets.set(dataclasses.replace(owner, via="token"), {"workspace": "a", "cap": 5})
    assert e.value.code == "session_only"
    with pytest.raises(Denied) as e:
        budgets.set(owner, {"org": True, "cap": 5})
    assert e.value.code == "org_admin_only"
    with pytest.raises(Denied) as e:
        budgets.set(owner, {"workspace": "a", "email": "nobody@example.com", "cap": 5})
    assert e.value.code == "no_member"
    for bad in (-1, "10", True):
        with pytest.raises(Denied) as e:
            budgets.set(owner, {"workspace": "a", "cap": bad})
        assert e.value.code == "invalid_cap"
    assert budgets.set(owner, {"workspace": "a", "cap": 5})["workspaces"]["a"]["cap"] == 5
    assert budgets.set(owner, {"workspace": "a", "cap": None})["workspaces"]["a"]["cap"] is None
    assert "a" not in budgets.overview(ana)["workspaces"]
    assert store.all("SELECT 1 FROM audit WHERE action='budget.set'")


def test_org_admin_sets_an_org_cap(env):
    store, budgets, sie, owner, *_ = env
    with store.tx() as db:
        db.execute("INSERT INTO orgs (id, name, created_by, created) VALUES ('o1','Wayfare',?,0)", (owner.id,))
        db.execute("INSERT INTO org_members (org, email, role, status, created) VALUES ('o1','owner@example.com','admin','active',0)")
    admin = dataclasses.replace(owner, org="o1", org_role="admin")
    assert budgets.set(admin, {"org": True, "cap": 10})["org"]["cap"] == 10
    in_scope({"org": "o1", "ws": "b"}, encode, sie, "one")
    assert in_scope({"org": "o1", "ws": "b"}, encode, sie, "two") is None
    assert in_scope({"org": "o2", "ws": "b"}, encode, sie, "two") is not None


def test_the_answer_says_it_was_made_without_models(env):
    from linkiq.service import Service
    store, budgets, sie, owner, *_ = env
    budgets.set(owner, {"workspace": "a", "cap": 0})
    svc = Service.__new__(Service)
    svc.sie = sie
    out = in_scope({"ws": "a"}, svc.budget_note, {"trace": []})
    assert out["budget"] == NOTE and out["trace"][-1]["result"] == NOTE
    assert "budget" not in in_scope({"ws": "b"}, svc.budget_note, {"trace": []})


def test_through_the_api_session_only_and_the_answer_carries_the_note(tmp_path, monkeypatch):
    from tests.test_api_errors import api as api_fixture
    app, c, ws = api_fixture.__wrapped__(tmp_path, monkeypatch)
    token = c.post("/api/tokens", json={"label": "t"}).json()["token"]
    r = c.put("/api/budgets", json={"workspace": ws, "cap": 0}, headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 403 and r.json()["error"]["code"] == "session_only"
    assert c.put("/api/budgets", json={"workspace": ws, "cap": 0}).json()["workspaces"][ws]["reached"] is True
    out = c.post(f"/api/workspaces/{ws}/ask", json={"question": "how many sales"}).json()
    assert out["budget"] == NOTE and out["kind"] == "answer" and out["rows"]
    assert c.get(f"/api/conversations/{out['conversation']}").json()["turns"][-1]["budget"] == NOTE
    assert c.put("/api/budgets", json={"workspace": ws, "cap": None}).status_code == 200
    assert "budget" not in c.post(f"/api/workspaces/{ws}/ask", json={"question": "how many sales"}).json()
