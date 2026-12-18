"""F40: labels over text columns (no network: SIE answers from an httpx mock, the datasets database is a fake)."""
import contextvars
import dataclasses
import json

import httpx
import pytest

from linkiq.auth import Auth, Denied
from linkiq.budgets import Budgets
from linkiq.labels import Labeller
from linkiq.sie import SIE
from linkiq.store import Store

TICKETS = {"01": "I was charged twice, give me my money back", "02": "My parcel never arrived",
           "03": "Can I change my seat?", "04": "", "05": "Refund my booking please"}
META = {"shared": ["ds_tickets.tickets"], "rows": {"ds_tickets.tickets": 5},
        "tables": {"ds_tickets.tickets": [{"name": "tickets_id", "type": "bigint"}, {"name": "body", "type": "text"},
                                          {"name": "notes", "type": "text"}, {"name": "customer_email", "type": "text"},
                                          {"name": "amount", "type": "numeric"}]},
        "pii": {"ds_tickets.tickets": ["customer_email"]}, "mask": {"ds_tickets.tickets": ["notes"]}}
LABELS = ["billing", "delivery", "refund", "other"]


class FakeWorkspaces:
    def __init__(self, store):
        self.store, self.reloads = store, []

    def get(self, ws):
        r = self.store.one("SELECT * FROM workspaces WHERE id=?", (ws,))
        return {**r, "meta": json.loads(r["meta"])}

    def reload(self, ws):
        self.reloads.append(ws)
        return {"withheld": {}}


class FakeDatasets:
    """The F40 SQL surface of datasets.py over an in-memory table."""

    def __init__(self, rows):
        self.rows, self.stages, self.columns, self.comment, self.on_stage = dict(rows), {}, {}, None, None

    def label_key(self, ws, table):
        return "tickets_id"

    def label_pending(self, table, column, key, stage, n):
        st = self.stages.setdefault(stage, {})
        return [(k, t) for k, t in sorted(self.rows.items()) if k not in st][:n]

    def label_stage(self, stage, rows):
        for k, lab, score in rows:
            self.stages[stage].setdefault(k, (lab, score))
        if self.on_stage:
            self.on_stage()

    def label_drop(self, stage):
        self.stages.pop(stage, None)

    def label_finish(self, table, key, stage, out, score, comment):
        st = self.stages.pop(stage)
        self.columns = {out: {k: v[0] for k, v in st.items()}, score: {k: v[1] for k, v in st.items()}}
        self.comment = comment
        return sum(1 for v in st.values() if v[0] is not None)


def decisions(text):
    p = {"refund": 0.8, "billing": 0.1, "delivery": 0.05, "other": 0.05}
    if "parcel" in text:
        p = {"refund": 0.05, "billing": 0.05, "delivery": 0.7, "other": 0.2}
    if "seat" in text:  # nothing clearly wins: must stay NULL
        p = {"refund": 0.25, "billing": 0.2, "delivery": 0.19, "other": 0.36}
    best = max(p, key=p.get)
    return {"answers": [{"type": "choice", "name": "label", "choice": best,
                         "probabilities": [{"value": k, "probability": v} for k, v in p.items()]}]}


@pytest.fixture
def env(tmp_path):
    store = Store(tmp_path / "s.db")
    auth = Auth(store)
    auth.signup("Owner", "owner@example.com", "long-password")
    auth.signup("Ana", "ana@example.com", "long-password")
    owner_id = store.one("SELECT id FROM users WHERE email='owner@example.com'")["id"]
    with store.tx() as db:
        db.execute("INSERT INTO workspaces (id, label, kind, url, owner, meta, created) VALUES ('d','Tickets','dataset','x',?,?,0)",
                   (owner_id, json.dumps(META)))
        db.execute("INSERT INTO workspaces (id, label, kind, url, owner, meta, created) VALUES ('db','Flights','database','x',?,?,0)",
                   (owner_id, json.dumps(META)))
        for ws in ("d", "db"):
            db.execute("INSERT INTO members (workspace, email, role, invited_by, created) VALUES (?,'owner@example.com','owner',?,0)",
                       (ws, owner_id))
        db.execute("INSERT INTO members (workspace, email, role, invited_by, created) VALUES ('d','ana@example.com','analyst',?,0)",
                   (owner_id,))
    owner = auth.who(auth.login("owner@example.com", "long-password"))
    ana = auth.who(auth.login("ana@example.com", "long-password"))
    seen = {"decide": 0, "extract": 0, "decide_down": False, "decide_broken": False}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v1/models":
            return httpx.Response(200, json={"data": []})
        body = json.loads(request.content)
        if path == "/v1/decisions":
            seen["decide"] += 1
            if seen["decide_broken"]:
                return httpx.Response(400, json={"error": {"message": "model does not answer typed questions"}})
            if seen["decide_down"]:
                return httpx.Response(500, text="boom")
            return httpx.Response(200, json=decisions(body["input"]), headers={"x-sie-credits-debited": "1"})
        seen["extract"] += 1
        items = [{"id": it["id"], "classifications": [{"label": d["choice"], "score": 0.95 if d["choice"] == "refund" else
                                                      max(p["probability"] for p in d["probabilities"])}]}
                 for it in body["items"] for d in [decisions(it["text"])["answers"][0]]]
        return httpx.Response(200, json={"items": items}, headers={"x-sie-credits-debited": "1"})

    sie = SIE(url="https://sie.test", gen_url="https://sie.test", api_key="k")
    sie.url = sie.gen_url = "https://sie.test"
    sie.http = httpx.Client(transport=httpx.MockTransport(handler))
    sie.models["decide"] = "fastino/GLiNER2.5-Decide"
    data = FakeDatasets(TICKETS)
    wss = FakeWorkspaces(store)
    after = []
    lab = Labeller(store, wss, data, sie, after=after.append)
    lab.spawn = lambda fn: contextvars.copy_context().run(fn)  # run the job inline, in its own context as a thread would
    return store, lab, data, wss, sie, owner, ana, seen, after


def start(lab, who, **kw):
    return lab.start(who, "d", {"table": "ds_tickets.tickets", "column": "body", "labels": LABELS} | kw)


def test_labels_written_only_above_the_threshold(env):
    store, lab, data, wss, sie, owner, _, seen, after = env
    start(lab, owner)
    job = lab.jobs(owner, "d")[0]
    assert job["state"] == "done" and job["model"] == "fastino/GLiNER2.5-Decide"
    assert data.columns["body_label"] == {"01": "refund", "02": "delivery", "03": None, "04": None, "05": "refund"}
    assert data.columns["body_label_score"]["03"] == 0.36 and data.columns["body_label_score"]["04"] is None
    assert seen["decide"] == 4  # the empty row costs no call
    assert job["labelled"] == 3 and job["done"] == 5 and job["unsure"] == 2
    assert wss.reloads == ["d"] and after == ["d"]  # the planner sees the column; search index rebuilt
    assert "Model-derived" in data.comment and "below 0.5" in data.comment
    note = store.one("SELECT * FROM knowledge_notes WHERE ws='d'")
    assert note["tbl"] == "ds_tickets.tickets" and note["col"] == "body_label" and "Not ground truth" in note["text"]
    steps = job["trace"]
    assert steps and steps[0]["step"] == "label" and steps[0]["model"] == "fastino/GLiNER2.5-Decide" and "ms" in steps[0]
    actions = [r["action"] for r in store.all("SELECT action FROM audit WHERE workspace='d' ORDER BY rowid")]
    assert actions[-2:] == ["labels.start", "labels.done"]


def test_a_stricter_threshold_keeps_fewer(env):
    _, lab, data, _, _, owner, *_ = env
    start(lab, owner, threshold=0.75)
    assert data.columns["body_label"] == {"01": "refund", "02": None, "03": None, "04": None, "05": "refund"}


@pytest.mark.parametrize("column,code", [("customer_email", "personal_column"), ("notes", "personal_column"),
                                         ("amount", "not_text"), ("nope", "unknown_column")])
def test_personal_masked_and_bad_columns_are_refused(env, column, code):
    _, lab, data, _, _, owner, *_ = env
    with pytest.raises(Denied) as e:
        start(lab, owner, column=column)
    assert e.value.code == code and not data.stages


def test_only_owners_in_a_session_and_never_scoped_or_partners(env):
    _, lab, _, _, _, owner, ana, *_ = env
    for who in (ana, dataclasses.replace(owner, via="token"), dataclasses.replace(owner, roles={"d": "partner"})):
        with pytest.raises(Denied) as e:
            start(lab, who)
        assert e.value.code == "owner_only"
    with pytest.raises(Denied) as e:
        start(lab, dataclasses.replace(owner, scopes={"d": [{"column": "body", "op": "=", "value": "x"}]}))
    assert e.value.code == "scoped"
    for fn in (lambda: lab.jobs(ana, "d"), lambda: lab.cancel(ana, "d", "x")):
        with pytest.raises(Denied):
            fn()


def test_source_databases_and_big_tables_are_refused(env, monkeypatch):
    _, lab, _, _, _, owner, *_ = env
    with pytest.raises(Denied) as e:
        lab.start(owner, "db", {"table": "ds_tickets.tickets", "column": "body", "labels": LABELS})
    assert e.value.code == "not_a_dataset"
    monkeypatch.setattr("linkiq.labels.MAX_ROWS", 4)
    with pytest.raises(Denied) as e:
        start(lab, owner)
    assert e.value.code == "too_many_rows" and "LINKIQ_LABEL_MAX_ROWS" in e.value.message


@pytest.mark.parametrize("labels", [["one"], ["a", "A"], "x" * 41 + ",b", 5, [{"name": "a", "description": "d" * 201}, "b"]])
def test_label_sets_are_checked(env, labels):
    _, lab, _, _, _, owner, *_ = env
    with pytest.raises(Denied) as e:
        start(lab, owner, labels=labels)
    assert e.value.code == "invalid_labels"


def test_descriptions_go_to_the_decision_model(env):
    _, lab, data, _, sie, owner, *_ = env
    sent = []
    real = sie.decide
    sie.decide = lambda text, instr, choices: (sent.append(choices), real(text, instr, choices))[1]
    start(lab, owner, labels="billing, delivery, refund, other")
    start(lab, owner, labels=[{"name": "refund", "description": "asks for money back"}, "billing", "delivery", "other"])
    assert {"value": "refund", "description": "asks for money back"} in sent[-1]


def test_budget_stop_pauses_and_resumes_without_lost_rows(env, monkeypatch):
    store, lab, data, _, sie, owner, _, seen, _ = env
    monkeypatch.setattr("linkiq.labels.BATCH", 2)
    monkeypatch.setattr("linkiq.labels.WORKERS", 1)
    budgets = Budgets(store)
    budgets._caps["ws:d"] = 2.0  # two credits a day: the first batch (two calls, a credit each) fits, then it stops
    sie.budget = budgets
    start(lab, owner)
    job = lab.jobs(owner, "d")[0]
    assert job["state"] == "paused" and "budget" in job["note"] and job["done"] == 2
    staged = next(iter(data.stages.values()))
    assert set(staged) == {"01", "02"} and not data.columns  # the rest is not labelled NULL: left for the resume
    assert any(r["action"] == "labels.paused" for r in store.all("SELECT action FROM audit"))
    budgets._caps.pop("ws:d")
    start(lab, owner)  # same labels: resumes
    job = lab.jobs(owner, "d")[0]
    assert job["state"] == "done" and data.columns["body_label"]["05"] == "refund"
    assert seen["decide"] == 4  # each non-empty row sent once


def test_sie_down_pauses_instead_of_writing_nulls(env):
    _, lab, data, _, _, owner, _, seen, _ = env
    seen["decide_down"] = True
    start(lab, owner)
    job = lab.jobs(owner, "d")[0]
    assert job["state"] == "paused" and "aren't answering" in job["note"]
    assert not data.columns and not any(data.stages.values())


def test_a_decision_model_that_is_not_offered_falls_back_to_the_classifier(env):
    _, lab, data, _, sie, owner, _, seen, _ = env
    seen["decide_broken"] = True
    start(lab, owner)
    job = lab.jobs(owner, "d")[0]
    assert job["state"] == "done" and job["model"] == sie.models["classify"] and seen["extract"] == 1
    assert any(s["step"] == "fallback" for s in job["trace"])
    # GLiClass scores aren't calibrated: the stricter floor (0.9) keeps only the 0.95 labels, the 0.7 one stays NULL
    assert data.columns["body_label"] == {"01": "refund", "02": None, "03": None, "04": None, "05": "refund"}
    assert "below 0.9" in data.comment


def test_cancel_then_resume_and_rerun_replaces(env, monkeypatch):
    store, lab, data, _, _, owner, _, seen, _ = env
    monkeypatch.setattr("linkiq.labels.BATCH", 2)

    def cancel_once():
        data.on_stage = None
        lab.cancel(owner, "d", lab.jobs(owner, "d")[0]["id"])
    data.on_stage = cancel_once
    start(lab, owner)
    job = lab.jobs(owner, "d")[0]
    assert job["state"] == "cancelled" and job["done"] == 2 and not data.columns
    with pytest.raises(Denied) as e:
        lab.cancel(owner, "d", job["id"])
    assert e.value.code == "not_running"
    start(lab, owner)  # same labels: resumes, keeps the two staged rows
    assert lab.jobs(owner, "d")[0]["id"] == job["id"] and seen["decide"] == 4
    assert data.columns["body_label"]["01"] == "refund"
    # a new label set replaces the column; old staged rows aren't reused
    start(lab, owner, labels=["money", "travel"])
    jobs = lab.jobs(owner, "d")
    assert len(jobs) == 1 and jobs[0]["id"] != job["id"] and jobs[0]["labels"][0] == {"name": "money"}
    assert set(data.columns["body_label"].values()) <= {None}  # the stub never answers "money"/"travel"
    assert len(store.all("SELECT * FROM knowledge_notes WHERE ws='d'")) == 1
    assert [r["action"] for r in store.all("SELECT action FROM audit WHERE action LIKE 'labels.%'")].count("labels.cancel") == 1


def test_a_running_job_cannot_be_started_twice_and_restart_pauses_it(env):
    store, lab, data, wss, sie, owner, *_ = env
    lab.spawn = lambda fn: None  # leave it running
    start(lab, owner)
    with pytest.raises(Denied) as e:
        start(lab, owner)
    assert e.value.code == "label_running"
    Labeller(store, wss, data, sie)
    assert lab.jobs(owner, "d")[0]["state"] == "paused"


def test_an_existing_column_of_that_name_is_not_overwritten(env):
    store, lab, _, _, _, owner, *_ = env
    meta = json.loads(json.dumps(META))
    meta["tables"]["ds_tickets.tickets"].append({"name": "body_label", "type": "text"})
    with store.tx() as db:
        db.execute("UPDATE workspaces SET meta=? WHERE id='d'", (json.dumps(meta),))
    with pytest.raises(Denied) as e:
        start(lab, owner)
    assert e.value.code == "column_exists"


def test_labelling_is_billed_to_its_feature_and_scopes(env):
    store, lab, _, _, sie, owner, *_ = env
    sie.budget = Budgets(store)
    start(lab, owner)
    assert sie.costs()["by_feature"]["column labels (F40)"]["calls"] == 4
    spent = {r["scope"]: r["credits"] for r in store.all("SELECT scope, credits FROM budget_spend")}
    assert spent == {"ws:d": 4.0, "member:d:owner@example.com": 4.0}
