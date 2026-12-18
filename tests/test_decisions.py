"""F38: decision records and the OpenTelemetry export (no network, no Postgres: query.run is stubbed)."""
import json

import httpx
import pytest

from linkiq import decisions as dc
from linkiq import service as sv
from linkiq.approvals import Approvals
from linkiq.auth import Auth, Denied
from linkiq.service import Service
from linkiq.store import Store
from tests.test_core import NoSIE
from tests.test_systems import fake_dns, make, mcp_handler  # noqa: F401 - fake_dns is an autouse fixture
from tests.test_watches import _Ws as WatchWs

COUNT_BY = "number of invoices by billing country"


class _Ws(WatchWs):
    def __init__(self):
        super().__init__()
        self.meta["mask"] = {"public.customer": ["city"]}

    def unlockable(self, ws):
        return []

    def mask_values(self, ws, table, column, values):
        return ["[masked]" for _ in values]


class _SIE(NoSIE):
    guard = chat_tool = chat_text = None
    models: dict = {}


def fake_run(url, c):
    rows = [{c.columns[0]: "Lisbon-secret" if "city" in c.columns[0] else "Brazil", **{k: 3 for k in c.columns[1:]}}]
    return {"rows": rows, "columns": c.columns, "origins": c.origins, "sql": c.query.as_string(None), "capped": False,
            "tables": c.tables, "scope": c.scope}


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    store = Store(tmp_path / "s.db")
    auth = Auth(store)
    owner = auth.who(auth.signup("Owner", "owner@example.com", "long-password"))
    with store.tx() as db:
        db.execute("INSERT INTO workspaces VALUES ('w','Chinook','database','x',?,'{}',0,0)", (owner.id,))
        db.execute("INSERT INTO members (workspace, email, role, invited_by, created) VALUES ('w','owner@example.com','owner',?,0)",
                   (owner.id,))
    monkeypatch.setattr(sv, "run", fake_run)
    return store, Service(store, _Ws(), _SIE()), auth.who(auth.login("owner@example.com", "long-password"))


def records(store, ws="w"):
    return [json.loads(r["record"]) for r in store.all("SELECT record FROM decisions WHERE ws=? ORDER BY seq", (ws,))]


def test_answers_and_refusals_are_recorded_once_with_hashes_not_rows(env):
    store, svc, owner = env
    out = svc.ask(owner, "w", COUNT_BY)
    assert out["kind"] == "answer"
    svc.ask(owner, "w", "list customer emails")
    a, r = records(store)  # one record each: the nested run is part of the answer
    assert a["op"] == "ask" and a["kind"] == "answer" and a["who"] == {"user": owner.id, "via": "session"}
    assert a["plan"]["table"] == "public.invoice" and a["sql"].startswith("SELECT") and a["rows"] == 1
    assert a["rows_sha256"] == dc.rows_hash(out["columns"], out["rows"])
    assert a["trace"] and all(set(t) <= {"step", "how", "model", "ms"} for t in a["trace"])
    assert "Brazil" not in json.dumps(a["trace"]) and '"rows": [' not in json.dumps(a)
    assert r["kind"] == "refusal" and r["question"] == "list customer emails"


def test_a_query_refused_for_personal_data_is_recorded_and_still_refused(env):
    store, svc, owner = env
    with pytest.raises(Denied):
        svc.run_plan(owner, "w", {"table": "customer", "columns": ["email"]})
    (r,) = records(store)
    assert r["op"] == "query" and r["kind"] == "refusal" and r["code"] == "personal_data"


def test_masked_filter_values_and_their_sql_are_never_recorded(env):
    store, svc, owner = env
    plan = {"table": "customer", "group_by": ["country"], "metrics": [{"op": "count", "column": "*"}],
            "filters": [{"column": "customer.city", "op": "=", "value": "Porto"}]}
    svc.run_plan(owner, "w", plan)
    svc.run_plan(owner, "w", {"table": "customer", "columns": ["city"]})  # a masked column: rows come back masked
    first, second = records(store)
    text = json.dumps(records(store))
    assert first["plan"]["filters"][0]["value"] == "[withheld]" and "sql" not in first and "sql_withheld" in first
    assert "Porto" not in text and "Lisbon-secret" not in text and second["masked"] == ["city"]
    assert dc.clean_question("orders of ana@example.org, +1 415-555-0101") == "orders of [email], [phone number]"
    assert dc.tool_arguments({"id": 3, "email": "a@b.co", "note": "call +1 415-555-0101", "status": "open"}) == \
        {"id": 3, "email": None, "note": None, "status": "open"}


def test_chain_verifies_then_breaks_on_edit_or_delete(env):
    store, svc, owner = env
    for _ in range(3):
        svc.ask(owner, "w", COUNT_BY)
    assert dc.verify(store, "w") | {"last_hash": None} == {"ok": True, "records": 3, "broken_at": None, "last_hash": None}
    seqs = [r["seq"] for r in store.all("SELECT seq FROM decisions WHERE ws='w' ORDER BY seq")]
    rec = store.one("SELECT record FROM decisions WHERE seq=?", (seqs[1],))["record"]
    with store.tx() as db:
        db.execute("UPDATE decisions SET record=? WHERE seq=?", (rec.replace('"rows":1', '"rows":9'), seqs[1]))
    assert dc.verify(store, "w")["broken_at"] == seqs[1]
    with store.tx() as db:
        db.execute("UPDATE decisions SET record=? WHERE seq=?", (rec, seqs[1]))
        db.execute("DELETE FROM decisions WHERE seq=?", (seqs[1],))
    v = dc.verify(store, "w")
    assert not v["ok"] and v["broken_at"] == seqs[2]


def test_a_recording_failure_never_breaks_the_answer(env, caplog):
    store, svc, owner = env
    with store.tx() as db:
        db.execute("DROP TABLE decisions")
    out = svc.ask(owner, "w", COUNT_BY)
    assert out["kind"] == "answer" and out["rows"]
    assert "decision record not written" in caplog.text


def test_system_tool_calls_are_recorded_with_argument_names(env, monkeypatch):
    store, svc, owner = env
    svc.ws.get = lambda ws: {"id": ws, "label": "Helpdesk", "kind": "system",
                             "meta": {"tools": [{"name": "find", "read_only": True}]}}
    monkeypatch.setattr(svc, "_tool_answer", lambda who, ws, w, name, args, trace, confirmed=False: {
        "kind": "answer", "columns": ["id"], "rows": [{"id": 1}], "withheld": {"Find": ["customerEmail"]},
        "tool": {"name": name, "arguments": args}})
    svc.call_tool(owner, "w", "find", {"status": "open", "email": "ana@example.org"})
    (r,) = records(store)
    assert r["op"] == "tool" and r["tool"] == "find" and r["arguments"] == {"status": "open", "email": None}
    assert r["withheld"] == {"Find": ["customerEmail"]} and "ana@example.org" not in json.dumps(r)


def test_approval_requests_and_decisions_are_recorded(tmp_path):
    sysm, _, auth, owner = make(tmp_path, mcp_handler([]))
    sysm.connect(owner, "Helpdesk", "mcp", "https://acme.example/mcp", {"type": "bearer", "token": "s3cret"})
    sysm.set_tool(owner, "helpdesk", "close_ticket", True, acknowledge=True)
    owner = auth.who(auth.login("owner@example.com", "long-password"))
    token = auth.who(auth.create_token(owner, "cursor"))
    ap = Approvals(sysm.store, sysm)
    a = ap.request(token, "helpdesk", "close_ticket", {"id": 1}, "close ticket 1")["approval"]
    b = ap.request(token, "helpdesk", "close_ticket", {"id": 2})["approval"]
    ap.approve(owner, a["id"])
    ap.reject(owner, b["id"], "not now")
    got = [(r["op"], r["kind"], r.get("approval")) for r in records(sysm.store, "helpdesk")]
    assert got == [("tool", "pending", a["id"]), ("tool", "pending", b["id"]), ("approval", "approved", a["id"]),
                   ("approval", "rejected", b["id"])]
    approved = records(sysm.store, "helpdesk")[2]
    assert approved["arguments"] == {"id": 1} and approved["who"]["via"] == "session" and "rows_sha256" in approved
    assert dc.verify(sysm.store, "helpdesk")["ok"]


def test_watch_alerts_are_recorded(env, monkeypatch):
    from linkiq import watches as wt
    from tests.test_watches import FakeWhatsApp
    store, svc, owner = env
    monkeypatch.setattr(wt, "run", lambda url, c: {"rows": [{"n": 50}], "columns": ["n"], "sql": "SELECT 50"})
    watches = wt.Watches(store, Auth(store), svc, FakeWhatsApp())
    w = watches.create(owner, "w", {"name": "Invoices", "plan": {"table": "invoice", "metrics": [{"op": "count", "column": "*"}]},
                                    "schedule": "daily", "condition": "change"})
    monkeypatch.setattr(wt, "run", lambda url, c: {"rows": [{"n": 51}], "columns": ["n"], "sql": "SELECT 51"})
    row = store.one("SELECT * FROM watches WHERE id=?", (w["id"],))
    assert watches.run_one(row, row["next_run"]) == "alert"
    (r,) = [r for r in records(store) if r["op"] == "alert"]
    assert r["kind"] == "alert" and r["who"]["via"] == "watch" and r["value"] == 51 and r["sql"] == "SELECT 51"
    assert r["rows_sha256"] == dc.rows_hash(["n"], [{"n": 51}])


def test_export_is_owner_and_session_only(tmp_path, monkeypatch):
    import importlib

    from fastapi.testclient import TestClient
    monkeypatch.setenv("LINKIQ_STATE", str(tmp_path))
    monkeypatch.setenv("LINKIQ_DATASETS_URL", "")
    monkeypatch.setenv("LINKIQ_SELFTEST", "0")
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    app = importlib.reload(importlib.import_module("linkiq.app"))
    c = TestClient(app.app)
    c.post("/api/signup", json={"name": "Dana", "email": "dana@example.com", "password": "long-password"})
    dana = app.auth.who(c.cookies.get(app.COOKIE))
    with app.store.tx() as db:
        db.execute("INSERT INTO workspaces VALUES ('w','Chinook','database','x',?,'{}',0,0)", (dana.id,))
        db.execute("INSERT INTO members (workspace, email, role, invited_by, created) VALUES ('w','dana@example.com','owner',?,0)",
                   (dana.id,))
        db.execute("INSERT INTO workspaces VALUES ('v','Other','database','x','someone','{}',0,0)")
    dc.record(app.store, "w", dana.id, "session", "ask", "answer", question="q1")
    dc.record(app.store, "w", dana.id, "session", "ask", "refusal", question="q2")
    r = c.get("/api/workspaces/w/decisions/export?start=2000-01-01")
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/x-ndjson")
    lines = [json.loads(x) for x in r.text.splitlines()]
    assert [x["record"]["question"] for x in lines] == ["q1", "q2"] and lines[1]["prev"] == lines[0]["hash"]
    assert c.get("/api/workspaces/w/decisions/export?start=2000-01-01&end=2000-01-02").text == ""
    assert c.get("/api/workspaces/w/decisions/export?start=nope").json()["error"]["code"] == "bad_date"
    assert c.get("/api/workspaces/w/decisions/verify").json()["ok"] is True
    assert c.get("/api/workspaces/v/decisions/verify").json()["error"]["code"] == "owner_only"
    token = app.auth.create_token(dana, "cursor")
    r = c.get("/api/workspaces/w/decisions/export", headers={"authorization": f"Bearer {token}"})
    assert r.status_code == 403 and r.json()["error"]["code"] == "session_only"


# --- OpenTelemetry ---------------------------------------------------------------------------------------------------
def test_otel_is_off_by_default(env, monkeypatch):
    store, svc, owner = env
    monkeypatch.setattr(httpx, "post", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no export when off")))
    assert dc.exporter() is None
    svc.ask(owner, "w", COUNT_BY)
    assert records(store)


def test_otel_payload_follows_genai_names_and_carries_no_question(env, monkeypatch):
    store, svc, owner = env
    sent = []
    exp = dc.Exporter("http://collector.example:4318/", send=lambda url, body: sent.append((url, body)))
    monkeypatch.setattr(dc, "exporter", lambda: exp)
    monkeypatch.setattr(exp, "put", lambda spans: exp.flush(spans))
    svc.ask(owner, "w", COUNT_BY)
    rec = dc.record(store, "w", owner.id, "session", "tool", "answer", calls=[("bge-m3", "encode", 1.0, 12)],
                    tool="list_tickets", question="secret question")
    url, body = sent[-1]
    assert url == "http://collector.example:4318/v1/traces"
    scope = body["resourceSpans"][0]["scopeSpans"][0]
    assert scope["schemaUrl"].endswith("/" + dc.SEMCONV)
    root, model, tool = scope["spans"]
    attrs = lambda s: {a["key"]: next(iter(a["value"].values())) for a in s["attributes"]}  # noqa: E731
    assert attrs(root)["gen_ai.operation.name"] == "invoke_agent" and attrs(root)["linkiq.decision.hash"] == rec["hash"]
    assert attrs(model) == {"gen_ai.operation.name": "embeddings", "gen_ai.request.model": "bge-m3",
                            "gen_ai.provider.name": "superlinked.sie"}
    assert model["parentSpanId"] == root["spanId"] and len(root["traceId"]) == 32 and len(root["spanId"]) == 16
    assert attrs(tool) == {"gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": "list_tickets"}
    assert "secret question" not in json.dumps(sent) and COUNT_BY not in json.dumps(sent)
    assert exp.flush([]) is True and dc.Exporter("x", send=lambda *a: 1 / 0).flush([]) is False  # failures are dropped


def test_otel_endpoint_is_checked_unless_localhost(monkeypatch):
    posted = []
    monkeypatch.setattr(httpx, "post", lambda url, **k: posted.append(url) or httpx.Response(200, request=httpx.Request("POST", url)))
    dc.Exporter("http://localhost:4318")._post("http://localhost:4318/v1/traces", {})
    with pytest.raises(Denied):
        dc.Exporter("https://intranet.example")._post("https://intranet.example/v1/traces", {})
    assert posted == ["http://localhost:4318/v1/traces"]
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://localhost:4318")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_HEADERS", "authorization=Bearer%20abc")
    assert dc.exporter().headers == {"authorization": "Bearer abc"}
