"""F27 unit tests: self-test questions, row comparison, the glossary, learning from use. No database and no SIE."""
import json

import numpy as np
import pytest

from linkiq import adapt
from linkiq.adapt import SelfTest, generate, same_rows
from linkiq.auth import Denied
from linkiq.glossary import Glossary, match, validate
from linkiq.memory import Memory
from linkiq.planner import Planner, Result
from linkiq.store import Store
from tests.test_core import META, NoSIE

FLAGGED = json.loads(json.dumps(META))
FLAGGED["tables"]["public.track"].append({"name": "explicit", "type": "integer"})
FLAGGED["values"]["public.customer"] = {"country": ["Brazil", "Canada", "France", "Germany", "USA"]}
FLAGGED["mask"] = {"public.track": ["name"]}

EXPLICIT = {"term": "explicit", "kind": "filter", "definition": {"table": "track", "column": "explicit", "op": "=", "value": 1}}
REVENUE = {"term": "revenue", "kind": "measure", "aliases": ["sales"],
           "definition": {"table": "invoice_line", "op": "sum", "column": "unit_price*quantity"}}
LONG = {"term": "long track", "kind": "filter", "definition": {"table": "track", "column": "milliseconds", "op": ">", "value": 300000}}


def planner_with(*entries):
    p = Planner(NoSIE())
    clean = [validate(FLAGGED, e) for e in entries]
    p.glossary = lambda ws: clean
    return p


# --- the glossary ------------------------------------------------------------------------------------------------------
def test_glossary_entries_are_compiled_and_qualified():
    e = validate(FLAGGED, REVENUE)
    assert e["definition"]["table"] == "public.invoice_line" and e["aliases"] == ["sales"] and e["active"]


@pytest.mark.parametrize("bad, code", [
    ({"term": "mail", "kind": "dimension", "definition": {"table": "customer", "column": "email"}}, "personal_data"),
    ({"term": "masked", "kind": "filter", "definition": {"table": "track", "column": "name", "op": "=", "value": "x"}}, "personal_data"),
    ({"term": "nope", "kind": "measure", "definition": {"table": "invoice", "op": "sum", "column": "billing_country"}}, "not_numeric"),
    ({"term": "ghost", "kind": "dimension", "definition": {"table": "invoice", "column": "region"}}, "invalid_term"),
    ({"term": "x", "kind": "dimension", "definition": {"table": "invoice", "column": "billing_country"}}, "invalid_term"),
    ({"term": "nested", "kind": "filter", "definition": {"table": "invoice", "column": "total", "op": "=", "value": {"a": 1}}}, "invalid_term"),
    ({"term": "elsewhere", "kind": "dimension", "definition": {"table": "nowhere", "column": "x"}}, "unknown_table"),
])
def test_glossary_refuses_what_a_plan_may_not_touch(bad, code):
    with pytest.raises(Denied) as e:
        validate(FLAGGED, bad)
    assert e.value.code == code


def test_glossary_match_prefers_longest_phrase_and_plurals():
    entries = [validate(FLAGGED, LONG), validate(FLAGGED, {"term": "track", "kind": "dimension",
                                                           "definition": {"table": "track", "column": "milliseconds"}})]
    found = match(entries, "how many long tracks per genre")
    assert [p for _, p, _ in found] == ["long track"]
    assert not match([validate(FLAGGED, EXPLICIT)], "inexplicitly")
    assert not match([validate(FLAGGED, EXPLICIT) | {"active": False}], "explicit tracks")


def test_glossary_store_seeds_once_and_owner_edits_win(tmp_path):
    g = Glossary(Store(tmp_path / "s.db"))
    g.put("w", validate(FLAGGED, EXPLICIT) | {"note": "owner"}, "owner", "u1")
    meta = json.loads(json.dumps(FLAGGED))
    meta["tables"]["public.invoice_line"].append({"name": "discount", "type": "numeric"})
    entries = g.seed("w", meta, None)  # no database: flags are not read; money is
    assert {e["term"] for e in entries} == {"explicit", "revenue"}
    assert next(e for e in entries if e["term"] == "revenue")["active"] is False  # a suggestion, never silently on
    assert next(e for e in entries if e["term"] == "explicit")["source"] == "owner"
    g.remove("w", "revenue")
    assert {e["term"] for e in g.seed("w", meta, None)} == {"explicit"}  # seeded once: a removed term stays removed


# --- the planner uses glossary terms before its general rules -----------------------------------------------------------
def test_filter_term_is_placed_by_the_rules():
    res = planner_with(EXPLICIT).plan("w", FLAGGED, "how many explicit tracks per genre", [], [])
    assert res.planner == "glossary"
    assert res.plan["table"] == "public.track" and res.plan["group_by"] == ["public.genre.name"]
    assert {"column": "explicit", "op": "=", "value": 1} in res.plan["filters"]
    assert any(s["step"] == "glossary" for s in res.trace)


def test_measure_term_pins_table_and_column():
    res = planner_with(REVENUE).plan("w", FLAGGED, "total sales by billing country", [], [])
    assert res.planner == "glossary", res
    assert res.plan["table"] == "public.invoice_line"
    assert res.plan["metrics"][0]["column"] == "unit_price*quantity" and res.plan["metrics"][0]["as"] == "total_revenue"
    assert res.plan["group_by"] == ["public.invoice.billing_country"]


def test_without_the_term_the_same_question_reads_differently():
    plain = Planner(NoSIE()).plan("w", FLAGGED, "how many long tracks per genre", [], [])
    termed = planner_with(LONG).plan("w", FLAGGED, "how many long tracks per genre", [], [])
    assert {"column": "milliseconds", "op": ">", "value": 300000} in termed.plan["filters"]
    assert not plain.plan or {"column": "milliseconds", "op": ">", "value": 300000} not in plain.plan.get("filters", [])


def test_a_term_that_cant_be_placed_asks_back():
    other = {"term": "margin", "kind": "measure", "definition": {"table": "invoice", "op": "sum", "column": "total"}}
    res = planner_with(REVENUE, other).plan("w", FLAGGED, "revenue and margin by billing country", [], [])
    assert res.plan is None and res.clarify and "glossary" in res.clarify


def test_honours_checks_every_term():
    terms = match([validate(FLAGGED, EXPLICIT)], "explicit tracks per genre")
    ok = {"table": "track", "metrics": [{"op": "count", "column": "*"}], "group_by": ["genre.name"],
          "filters": [{"column": "track.explicit", "op": "=", "value": 1}]}
    assert Planner.honours(FLAGGED, ok, terms)
    assert not Planner.honours(FLAGGED, ok | {"filters": []}, terms)
    assert not Planner.honours(FLAGGED, ok | {"filters": [{"column": "explicit", "op": "=", "value": 0}]}, terms)


# --- self-test questions ------------------------------------------------------------------------------------------------
def test_generated_questions_compile_and_avoid_hidden_columns():
    cases = generate(FLAGGED, [validate(FLAGGED, EXPLICIT)], limit=50)
    assert 8 <= len(cases) <= 50
    kinds = {c["kind"] for c in cases}
    assert {"count by", "total by", "glossary"} <= kinds
    assert len({c["question"].lower() for c in cases}) == len(cases)
    text = json.dumps([c["plan"] for c in cases])
    assert "email" not in text and '"name"' not in text.replace("genre.name", "")  # withheld and masked stay out
    assert not any(c["plan"]["metrics"][0]["column"] == "explicit" for c in cases)  # a yes/no column isn't a measure
    assert any(c["question"] == "how many explicit tracks" for c in cases)


def test_same_rows_ignores_names_and_order_but_not_values():
    a = {"columns": ["genre", "n"], "rows": [{"genre": "Rock", "n": 2}, {"genre": "Jazz", "n": 1.0}]}
    b = {"columns": ["count", "name"], "rows": [{"count": 1, "name": "Jazz"}, {"count": 2.004, "name": "Rock"}]}
    assert same_rows(a, b)
    assert not same_rows(a, {"columns": ["g", "n"], "rows": [{"g": "Rock", "n": 2}]})
    assert not same_rows(a, b | {"capped": True})
    assert not same_rows({"columns": ["n"], "rows": []}, {"columns": ["n"], "rows": []})


# --- the runner never stores a pair whose rows didn't match --------------------------------------------------------------
class FakeWorkspaces:
    def get(self, ws): return {"kind": "database", "meta": META}
    def url(self, ws): return "postgresql://x"


class FakeMemory:
    def __init__(self): self.stored, self.forgot = [], []
    def remember(self, ws, meta, q, plan, verified=False, source="answer", **k): self.stored.append((q, plan, verified, source))
    def forget(self, ws, **k): self.forgot.append(k)


class FakeGlossary:
    def seed(self, ws, meta, url): return []


def test_selftest_scores_and_stores_only_matching_rows(tmp_path, monkeypatch):
    cases = [{"question": f"q{i}", "kind": "count by", "plan": {"table": "invoice", "metrics": [{"op": "count", "column": "*"}],
                                                                "group_by": [], "filters": [], "limit": 100, "i": i}} for i in range(4)]
    monkeypatch.setattr(adapt, "generate", lambda meta, entries: cases)
    monkeypatch.setattr(adapt, "compile_plan", lambda plan, meta, scope=None: plan)
    monkeypatch.setattr(adapt, "run", lambda url, plan: {"columns": ["n"], "rows": [{"n": plan["i"]}], "capped": False})

    class Stub:
        def plan(self, ws, meta, q, history, unlockable, recall=True):
            assert recall is False  # the score measures the planner, not what it remembers
            i = int(q[1:])
            if i == 2:
                return Result(question=q, clarify="Which one?")
            return Result(question=q, plan=dict(cases[i]["plan"], i=i if i != 3 else 99), planner="rules")

    store, mem = Store(tmp_path / "s.db"), FakeMemory()
    rep = SelfTest(store, FakeWorkspaces(), Stub(), mem, NoSIE(), FakeGlossary()).run("w", paraphrase=False)
    assert rep["score"] == {"right": 2, "asked": 1, "wrong": 1, "error": 0, "total": 4, "accuracy": 0.5}
    assert [q for q, *_ in mem.stored] == ["q0", "q1"] and all(v and s == "selftest" for _, _, v, s in mem.stored)
    assert mem.forgot == [{"source": "selftest"}]
    keys = {k for r in rep["results"] for k in r}  # questions, plans and outcomes: never the rows themselves
    assert keys <= {"question", "kind", "plan", "got", "planner", "outcome", "note", "ms", "stored", "of"}
    assert json.loads(store.one("SELECT report FROM selftest WHERE ws='w'")["report"])["stored"] == 2


# --- learning from use ---------------------------------------------------------------------------------------------------
class VecSIE(NoSIE):
    models = {"embed": "test-embed"}

    def ready(self): return True
    def safe(self, fn, *a, default=None, **k): return fn(*a, **k)

    def encode(self, texts, is_query=False):
        out = []
        for t in texts:
            v = np.zeros(16, dtype=np.float32)
            for w in t.lower().split():
                v[hash(w) % 16] += 1
            out.append(v / (np.linalg.norm(v) or 1))
        return np.array(out)


def test_migration_5_and_learned_list(tmp_path):
    store = Store(tmp_path / "s.db")
    assert store.one("PRAGMA user_version")["user_version"] >= 5  # later migrations add to it
    mem = Memory(store, VecSIE())
    plan = {"table": "invoice", "metrics": [{"op": "sum", "column": "total"}], "group_by": ["billing_country"]}
    mem.remember("w", META, "revenue by country", plan)  # an ordinary answer: not learned yet
    assert mem.learned("w", META) == []
    assert mem.recall("w", META, "revenue by country")["plan"] == plan  # reused: now it's learned
    row = mem.learned("w", META)[0]
    assert row["reused"] == 1 and row["last_used"] and row["source"] == "answer"
    mem.remember("w", META, "sales by nation", plan, verified=True, source="choice", by="u1")
    mem.remember("w", META, "revenue by country", plan, verified=True, source="helpful", by="u1")
    rows = {r["question"]: r for r in mem.learned("w", META)}
    assert rows["sales by nation"]["source"] == "choice" and rows["revenue by country"]["source"] == "helpful"
    assert mem.forget("w", ids=[rows["sales by nation"]["id"]]) == 1
    assert mem.forget("w", phrases=["revenue"]) == 1 and mem.learned("w", META) == []


# --- planner gaps the self-test found (general rules) ----------------------------------------------------------------------
def test_llm_listing_plan_is_refused_for_a_count_question():
    class Lister(NoSIE):
        def ready(self): return True
        def safe(self, fn, *a, default=None, **k): return fn(*a, **k) if fn == self.chat_json else default

        def chat_json(self, *a, **k):  # a small model that lists rows instead of counting them
            return {"table": "track", "metrics": [], "columns": ["genre.name"], "group_by": [], "filters": []}

    res = Planner(Lister()).plan("w", FLAGGED, "how many tracks feel moody and slow, roughly", [], [])
    assert res.plan is None or res.plan.get("metrics")


def test_comparison_on_a_three_word_column():
    meta = json.loads(json.dumps(FLAGGED))
    meta["tables"]["public.track"].append({"name": "units_in_stock", "type": "integer"})
    res = Planner(NoSIE()).plan("w", meta, "how many tracks with units in stock below 10 per genre", [], [])
    assert {"column": "units_in_stock", "op": "<", "value": 10.0} in res.plan["filters"]
