"""F27 unit tests: self-test questions, row comparison, the glossary, learning from use. No database and no SIE."""
import json

import numpy as np
import pytest

from linkiq import adapt
from linkiq.adapt import SelfTest, generate, same_rows
from linkiq.auth import Denied
from linkiq.glossary import Glossary, match, parse_definition, validate
from linkiq.memory import Memory
from linkiq.planner import Planner, Result
from linkiq.store import Store
from tests.test_core import COLS, META, NoSIE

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


# --- every word of a question is placed (F27, rule 2) ----------------------------------------------------------------------
@pytest.mark.parametrize("question, word", [
    ("how many long tracks per genre", "long"),
    ("how many recent invoices per billing country", "recent"),
    ("how many big customers per country", "big"),
    ("total revenue by billing country since 2023", "since"),
    ("median invoice total by billing country", "median"),
])
def test_an_unplaced_qualifier_asks_back(question, word):
    res = Planner(NoSIE()).plan("w", META, question, [], [])
    assert res.plan is None and res.clarify and res.define and word in res.define["words"], (res.plan, res.clarify)
    assert word in res.clarify and res.define["question"] == question
    assert any(s["step"] == "clarify" and word in s.get("result", "") for s in res.trace)


def test_the_define_form_names_the_table_and_its_safe_columns():
    res = Planner(NoSIE()).plan("w", FLAGGED, "how many long tracks per genre", [], [])
    assert res.define["table"] == "public.track" and res.define["phrase"] == "long track"
    assert "milliseconds" in res.define["columns"] and "name" not in res.define["columns"]  # masked stays out
    assert "What counts as a long track?" in res.clarify


@pytest.mark.parametrize("question", [
    "how many tracks per genre", "total revenue by billing country", "top 5 genres by revenue", "sales by nation",
    "how many invoices with total above 15 per billing country", "average invoice total by billing country",
    "revenue of Rock in 2024", "which genre has the most tracks", "number of distinct customers per billing country",
    "monthly revenue in 2024", "total revenue for Germany and Brazil",
])
def test_plain_questions_place_every_word(question):
    res = Planner(NoSIE()).plan("w", META, question, [], [])
    assert res.plan and not res.define, (question, res.clarify)


def test_loose_words_checks_numbers_values_and_join_paths():
    count = {"table": "invoice", "metrics": [{"op": "count", "column": "*"}], "group_by": ["billing_country"],
             "filters": [{"column": "total", "op": ">", "value": 15.0}]}
    assert Planner.loose_words(META, "how many invoices with total above 15 per billing country", count) == []
    assert Planner.loose_words(META, "how many invoices with total above 20 per billing country", count) == ["20"]
    jazz = {"table": "invoice_line", "metrics": [{"op": "sum", "column": "unit_price*quantity"}],
            "filters": [{"column": "genre.name", "op": "=", "value": "Jazz"}],
            "time_grain": {"column": "invoice.invoice_date", "grain": "year"}}
    assert Planner.loose_words(META, "sales of Jazz tracks by year", jazz) == []  # joins through track
    assert Planner.loose_words(META, "sales of long Jazz tracks by year", jazz) == ["long"]
    assert Planner.loose_words(META, "revenue by music style", {"table": "invoice_line", "metrics": [
        {"op": "sum", "column": "unit_price*quantity"}], "group_by": ["genre.name"]}, said=["music style"]) == []


def test_a_follow_up_value_replaces_the_old_one_without_asking():
    res = Planner(NoSIE()).plan("w", META, "what about Brazil", [{"question": "total revenue for Germany", "status": "success"}], [])
    assert res.plan and [f["value"] for f in res.plan["filters"]] == ["Brazil"]


def test_an_llm_plan_must_place_the_flagged_word_too():
    class Guesser(NoSIE):  # a small model that answers "long" with a threshold nobody defined
        def ready(self): return True
        def safe(self, fn, *a, default=None, **k): return fn(*a, **k) if fn == self.chat_json else default

        def chat_json(self, *a, **k):
            return {"table": "track", "metrics": [{"op": "count", "column": "*"}], "group_by": ["genre.name"],
                    "filters": [{"column": "milliseconds", "op": ">", "value": 240000}]}

    res = Planner(Guesser()).plan("w", META, "how many long tracks per genre", [], [])
    assert res.plan is None and res.define and res.define["word"] == "long"


def test_a_remembered_plan_is_not_reused_for_a_question_with_more_words(tmp_path):
    class Vecs(VecSIE):
        def safe(self, fn, *a, default=None, **k): return fn(*a, **k) if fn else default

    mem = Memory(Store(tmp_path / "s.db"), Vecs())
    p = Planner(NoSIE(), mem)
    plain = {"table": "public.track", "metrics": [{"op": "count", "column": "*"}], "group_by": ["public.genre.name"],
             "filters": [], "limit": 100}
    mem.remember("w", META, "how many tracks per genre", plain, verified=True, source="selftest")
    assert p.plan("w", META, "how many tracks per genre", [], []).planner in ("rules", "memory")  # the zero-call rules come first
    hit = mem.recall("w", META, "how many long tracks per genre")
    res = p.plan("w", META, "how many long tracks per genre", [], [])
    assert res.planner != "memory" and res.plan is None and res.define
    assert hit is None or any(s["step"] == "placement" for s in res.trace)


# --- answering a question back defines a term ----------------------------------------------------------------------------
@pytest.mark.parametrize("reply, op, value", [
    ("long = milliseconds > 300000", ">", 300000), ("long means milliseconds above 300,000", ">", 300000),
    ("milliseconds >= 300000", ">=", 300000), ("long tracks: milliseconds is under 60000", "<", 60000),
])
def test_a_reply_parses_into_a_glossary_filter(reply, op, value):
    e = parse_definition(FLAGGED, reply, {"word": "long", "table": "public.track"})
    assert e["kind"] == "filter" and e["term"] in ("long", "long track")
    assert e["definition"] == {"table": "public.track", "column": "milliseconds", "op": op, "value": value}


@pytest.mark.parametrize("reply", ["what about Brazil", "long = name = x", "long = email = a", "long = milliseconds > soon",
                                   "long = billing_country = USA"])
def test_a_reply_that_isnt_a_safe_definition_is_not_one(reply):
    assert parse_definition(FLAGGED, reply, {"word": "long", "table": "public.track"}) is None  # masked, other table


def test_a_definition_answers_once_without_joining_the_glossary():
    p = planner_with()  # an empty glossary
    res = p.plan("w", FLAGGED, "how many long tracks per genre", [], [], extra_terms=[validate(FLAGGED, LONG)])
    assert res.planner == "glossary" and {"column": "milliseconds", "op": ">", "value": 300000} in res.plan["filters"]
    assert p.plan("w", FLAGGED, "how many long tracks per genre", [], []).define  # not kept


# --- faster self-tests --------------------------------------------------------------------------------------------------
def test_sie_encode_and_rerank_are_cached(monkeypatch):
    from linkiq.sie import SIE
    sie = SIE(url="http://127.0.0.1:9", gen_url="http://127.0.0.1:9", api_key="")
    sent = []

    def post(base, path, body, kind, **k):
        sent.append([it["text"] for it in body["items"]])
        if kind == "score":
            return {"scores": [{"item_id": it["id"], "score": 0.5} for it in body["items"]]}
        return {"items": [{"dense": {"values": [float(len(it["text"])), 1.0]}} for it in body["items"]]}

    monkeypatch.setattr(sie, "_post", post)
    a = sie.encode(["one", "three"], is_query=True)
    b = sie.encode(["three", "five", "three"], is_query=True)
    assert sent == [["one", "three"], ["five"]] and b.shape == (3, 2) and np.allclose(a[1], b[0]) and np.allclose(b[0], b[2])
    sie.encode(["three"], is_query=False)  # documents and queries are encoded apart
    assert sent[-1] == ["three"]
    assert sie.rerank("q", ["x", "y"]) == sie.rerank("q", ["x", "y"]) and len(sent) == 4


def test_selftest_asks_concurrently_and_bills_every_call(tmp_path, monkeypatch):
    import threading

    from linkiq.sie import FEATURE, SPENT
    cases = [{"question": f"q{i}", "kind": "count by", "plan": {"table": "invoice", "metrics": [{"op": "count", "column": "*"}],
                                                                "group_by": [], "filters": [], "limit": 100, "i": i}} for i in range(12)]
    monkeypatch.setattr(adapt, "generate", lambda meta, entries: cases)
    monkeypatch.setattr(adapt, "compile_plan", lambda plan, meta, scope=None: plan)
    monkeypatch.setattr(adapt, "run", lambda url, plan: {"columns": ["n"], "rows": [{"n": plan["i"]}], "capped": False})
    threads, features, spent = set(), set(), [0.0, 0]
    gate = threading.Barrier(3, timeout=5)

    class Stub:
        def plan(self, ws, meta, q, history, unlockable, recall=True):
            threads.add(threading.get_ident())
            features.add(FEATURE.get())
            assert SPENT.get() is spent  # the run's own counter, on every pool thread
            if int(q[1:]) < 3:
                gate.wait()  # three questions in flight at once, or this times out
            return Result(question=q, plan=dict(cases[int(q[1:])]["plan"]), planner="rules")

    FEATURE.set("self-test (background)")
    SPENT.set(spent)
    rep = SelfTest(Store(tmp_path / "s.db"), FakeWorkspaces(), Stub(), FakeMemory(), NoSIE(), FakeGlossary()).run("w", paraphrase=False)
    assert rep["score"]["right"] == 12 and len(threads) >= 3 and features == {"self-test (background)"}
    assert [r["question"] for r in rep["results"]] == [f"q{i}" for i in range(12)]  # reported in question order


def test_single_table_sources_get_thirty_questions():
    meta = {"tables": {"public.population": COLS(("country_name", "text"), ("country_code", "text"), ("year", "integer"),
                                                 ("population", "bigint"))},
            "pii": {}, "fks": [], "rows": {"public.population": 17460},
            "values": {"public.population": {"country_name": ["Brazil", "France", "Germany", "India", "Japan", "Kenya",
                                                              "Mexico", "Norway", "Peru", "Spain"]}}}
    meta["shared"] = ["public.population"]
    cases = generate(meta, [], limit=50)
    assert len(cases) >= 30, [c["question"] for c in cases]
    assert {"value stats", "two values", "bottom", "in a year"} <= {c["kind"] for c in cases}
    assert any(f.get("op") == "in" for c in cases for f in c["plan"]["filters"])


def test_abbreviated_columns_place_their_words():
    meta = {"tables": {"public.tickets": COLS(("ticket_id", "integer"), ("ctry", "text"), ("csat", "integer"), ("amt_usd", "numeric"))},
            "pii": {}, "fks": [], "values": {}, "rows": {"public.tickets": 50}}
    meta["shared"] = ["public.tickets"]
    plan = {"table": "tickets", "metrics": [{"op": "avg", "column": "csat"}], "group_by": ["ctry"]}
    assert Planner.loose_words(meta, "average satisfaction per country", plan) == []
    assert Planner.loose_words(meta, "average satisfaction per big country", plan) == ["big"]


def test_an_llm_plan_may_not_add_a_breakdown_nobody_asked_for():
    class Grouper(NoSIE):
        def ready(self): return True
        def safe(self, fn, *a, default=None, **k): return fn(*a, **k) if fn == self.chat_json else default

        def chat_json(self, *a, **k):  # "how many ... for Brazil and Germany" answered per country
            return {"table": "invoice", "metrics": [{"op": "count", "column": "*"}], "group_by": ["billing_country"],
                    "filters": [{"column": "billing_country", "op": "in", "value": ["Brazil", "Germany"]}]}

    assert not Planner._breakdown_asked("how many invoices for Brazil and Germany")
    assert Planner._breakdown_asked("how many invoices per billing country")
    res = Planner(Grouper()).plan("w", META, "how many invoices sold in shops for Brazil and Germany", [], [])
    assert not (res.plan or {}).get("group_by")


def test_invented_text_filter_does_not_place_a_qualifier():
    from linkiq.planner import Planner
    meta = {"tables": {"public.customer": COLS(("customer_id", "integer"), ("company", "text"), ("country", "text"))},
            "shared": ["public.customer"], "fks": [], "values": {"public.customer": {"country": ["Germany", "USA"]}}}
    plan = {"table": "public.customer", "metrics": [{"op": "count", "column": "*"}], "group_by": ["country"],
            "filters": [{"column": "company", "op": "like", "value": "%big%"}]}
    assert "big" in Planner.loose_words(meta, "how many big customers per country", plan)
    plan["filters"] = [{"column": "country", "op": "=", "value": "Germany"}]
    assert "germany" not in [w.lower() for w in Planner.loose_words(meta, "how many customers in Germany", plan)]


def test_listing_cannot_honour_an_ordering_word():
    from linkiq.planner import Planner
    meta = {"tables": {"public.tickets": COLS(("ticket_id", "integer"), ("opened", "date"), ("ctry", "text"))},
            "pii": {}, "fks": [], "values": {}, "rows": {"public.tickets": 50}, "shared": ["public.tickets"]}
    plan = {"table": "public.tickets", "columns": ["opened"], "limit": 1}
    assert "latest" in Planner.loose_words(meta, "the latest opened date", plan)
    assert "oldest" in Planner.loose_words(meta, "show the oldest opened dates", {**plan, "limit": 5})


def test_counting_rows_counts_what_a_row_names():
    from linkiq.planner import Planner
    meta = {"tables": {"ds.class_data": COLS(("student_name", "text"), ("major", "text"))},
            "pii": {}, "fks": [], "values": {}, "rows": {"ds.class_data": 30}, "shared": ["ds.class_data"]}
    plan = {"table": "ds.class_data", "metrics": [{"op": "count", "column": "*"}], "group_by": ["major"]}
    assert Planner.loose_words(meta, "how many students per major", plan) == []
    assert "big" in Planner.loose_words(meta, "how many big students per major", plan)
    assert "students" in Planner.loose_words(meta, "average students per major",
                                             {**plan, "metrics": [{"op": "avg", "column": "major"}]})


def test_a_filter_the_question_never_gave_is_ungrounded():
    from linkiq.planner import Planner
    plan = {"table": "invoice_line", "metrics": [{"op": "sum", "column": "unit_price*quantity"}], "group_by": ["genre.name"],
            "filters": [{"column": "track.genre_id", "op": "=", "value": 1}]}
    assert Planner.ungrounded("revenue by music style", plan)
    ok = [("tracks longer than 5 minutes", {"column": "milliseconds", "op": ">", "value": 300000}),
          ("sales in Germany", {"column": "billing_country", "op": "=", "value": "Germany"}),
          ("orders in 1997", {"column": "order_date", "op": "year", "value": 1997}),
          ("discontinued products", {"column": "discontinued", "op": "=", "value": 1}),
          ("orders shipped to the united states", {"column": "ship_country", "op": "=", "value": "United States"})]
    for q, f in ok:
        assert not Planner.ungrounded(q, {"filters": [f]}), q
    assert not Planner.ungrounded("rock revenue", {"filters": [{"column": "genre.name", "op": "=", "value": "Rock"}]})
    assert Planner.ungrounded("revenue by country", {"filters": [{"column": "genre.name", "op": "=", "value": "Rock"}]})
    assert not Planner.ungrounded("heavy metal tracks", {"filters": [{"column": "genre.name", "op": "=", "value": "Heavy Metal"}]},
                                  [{"value": "Heavy Metal"}])


def _music_meta():
    return {"tables": {"public.track": COLS(("track_id", "integer"), ("name", "text"), ("genre_id", "integer"), ("milliseconds", "integer")),
                       "public.genre": COLS(("genre_id", "integer"), ("name", "text")),
                       "public.playlist": COLS(("playlist_id", "integer"), ("name", "text"))},
            "pii": {}, "fks": [["public.track", "genre_id", "public.genre", "genre_id"]],
            "values": {"public.genre": {"name": ["Heavy Metal", "Rock"]}, "public.playlist": {"name": ["Music"]}},
            "rows": {}, "shared": ["public.track", "public.genre", "public.playlist"]}


def test_listing_rule_lists_rows_with_the_named_value():
    from linkiq.planner import Planner
    meta = _music_meta()
    f = [{"table": "public.genre", "column": "name", "op": "=", "value": "Heavy Metal"}]
    plan = Planner._listing(meta, "tracks in heavy metal", f)
    assert plan["table"] == "public.track" and not plan["metrics"] and plan["filters"][0]["column"] == "public.genre.name"
    assert Planner._listing(meta, "the latest tracks", []) is None  # an order a listing can't honour
    assert Planner._listing(meta, "track in heavy metal", f) is None  # singular, no list verb: not a request for rows
    assert Planner._listing(meta, "list the track names", [])["table"] == "public.track"


def test_a_word_after_a_value_describes_it():
    from linkiq.planner import Planner

    class Off:
        def safe(self, *a, **k):
            return k.get("default")
    p = Planner.__new__(Planner)
    p.sie, p._values, p._value_jobs = Off(), {}, {}
    trace = []
    found = p.filters(_music_meta(), ["public.track"], "tracks in heavy metal music", trace, use_sie=False)
    assert [f["value"] for f in found] == ["Heavy Metal"] and trace[-1]["described"] == ["music"]
    assert [f["value"] for f in p.filters(_music_meta(), ["public.track"], "tracks in the Music playlist", [], use_sie=False)] == ["Music"]
    assert not p.filters(_music_meta(), ["public.track"], "revenue by music style", [], use_sie=False)


def _bare_planner():
    from linkiq.planner import Planner

    class Off:
        def safe(self, *a, **k):
            return k.get("default")
    p = Planner.__new__(Planner)
    p.sie, p._values, p._value_jobs = Off(), {}, {}
    return p


@pytest.mark.parametrize("q", ["how many tracks not in Rock", "how many tracks except Rock", "number of tracks other than Rock",
                               "count of non-Rock tracks"])
def test_a_negated_value_is_excluded(q):
    filters = _bare_planner().filters(_music_meta(), ["public.track"], q, [], use_sie=False)
    assert [(f["op"], f["value"]) for f in filters] == [("!=", "Rock")]


def test_two_excluded_values_on_one_column_are_not_guessed():
    meta = _music_meta()
    meta["values"]["public.genre"]["name"].append("Jazz")
    filters = _bare_planner().filters(meta, ["public.track"], "tracks not in Rock or Jazz", [], use_sie=False)
    assert filters and all(f["op"] != "!=" for f in filters)
    assert _bare_planner().filters(meta, ["public.track"], "tracks in Rock, not Jazz", [], use_sie=False)  # not merged


def test_not_in_a_value_is_answered_with_the_value_excluded():
    res = Planner(NoSIE()).plan("w", META, "how many tracks not in Rock", [], [])
    assert res.plan and {"column": "public.genre.name", "op": "!=", "value": "Rock"} in res.plan["filters"], res.clarify
    assert Planner(NoSIE()).plan("w", META, "how many tracks not bought by anyone", [], []).plan is None  # nothing to exclude


def test_a_retry_is_skipped_only_when_the_invented_filter_has_nothing_to_do_with_the_word():
    long_ = {"filters": [{"column": "milliseconds", "op": ">=", "value": 300000}]}
    countries = {"filters": [{"column": "country_name", "op": "in", "value": ["Brazil"]}]}
    assert not Planner._names_filter(["long"], long_) and Planner._names_filter(["countries"], countries)


def test_a_total_of_the_rows_entity_places_the_entity_word():
    meta = {"tables": {"public.population": COLS(("country_name", "text"), ("year", "integer"), ("population", "bigint"))},
            "pii": {}, "fks": [], "values": {}, "rows": {}, "shared": ["public.population"]}
    plan = {"table": "public.population", "metrics": [{"op": "sum", "column": "population", "as": "population"}],
            "group_by": [], "filters": [{"column": "year", "op": "=", "value": 2020}]}
    assert Planner.loose_words(meta, "population in 2020 of the countries", plan) == []
    assert Planner.loose_words(meta, "population in 2020 of big countries", plan) == ["big", "countries"]


ROUTES_META = {"tables": {"public.routes": COLS(("route_id", "integer"), ("airline_id", "integer"), ("origin", "text"), ("destination", "text")),
                          "public.airports": COLS(("iata_code", "text"), ("name", "text"), ("country_code", "text")),
                          "public.airlines": COLS(("airline_id", "integer"), ("name", "text"), ("country_code", "text")),
                          "public.countries": COLS(("code", "text"), ("name", "text"))},
               "pii": {}, "values": {}, "rows": {},
               "shared": ["public.routes", "public.airports", "public.airlines", "public.countries"],
               "fks": [("public.routes", "origin", "public.airports", "iata_code"),
                       ("public.routes", "destination", "public.airports", "iata_code"),
                       ("public.routes", "airline_id", "public.airlines", "airline_id"),
                       ("public.airports", "country_code", "public.countries", "code"),
                       ("public.airlines", "country_code", "public.countries", "code")]}


def test_a_table_reached_in_several_ways_is_never_joined_by_a_silent_first_pick():
    from linkiq.auth import Denied
    from linkiq.planner import QUESTION, compile_plan, pick_role
    from linkiq.query import compile_plan as strict
    plan = {"table": "public.routes", "metrics": [{"op": "count", "column": "*"}],
            "filters": [{"column": "countries.name", "op": "=", "value": "Portugal"}]}
    with pytest.raises(Denied) as e:
        strict(dict(plan), ROUTES_META)
    assert e.value.code == "ambiguous_join" and set(e.value.roles) == {"origin", "destination", "airline_id"}
    assert pick_role(["airline_id", "origin", "destination"], plan, "number of routes to Portugal") == "destination"
    assert pick_role(["airline_id", "origin", "destination"], plan, "routes departing from Portugal") == "origin"
    assert pick_role(["airline_id", "origin", "destination"], plan, "routes flown by airlines of Portugal") == "airline_id"
    assert pick_role(["airline_id", "origin", "destination"], plan, "routes in Portugal") is None
    QUESTION.set("number of routes to Portugal")
    sql = compile_plan(dict(plan), ROUTES_META).query.as_string(None)
    assert '"destination"' in sql and '"origin"' not in sql and "airlines" not in sql
    QUESTION.set("routes in Portugal")
    with pytest.raises(Denied):
        compile_plan(dict(plan), ROUTES_META)


def test_a_key_named_only_as_the_grouping_is_no_role_hint():
    from linkiq.planner import pick_role
    plan = {"group_by": ["public.airlines.name"], "filters": [{"column": "countries.name", "op": "=", "value": "Portugal"}]}
    assert pick_role(["airline_id", "origin", "destination"], plan, "number of routes per airline from Portugal") == "origin"


def test_a_question_naming_a_withheld_column_is_refused_not_answered_with_another():
    meta = {"pii": {"public.listings": ["host_name"]}, "shared": ["public.listings"]}
    assert Planner.names_personal(meta, "show host names") == ("public.listings", "host_name")
    assert Planner.names_personal(meta, "how many hosts per city") is None


def test_a_row_rule_on_a_table_reached_in_several_ways_refuses():
    from linkiq.auth import Denied
    from linkiq.query import compile_plan as strict
    plan = {"table": "public.routes", "metrics": [{"op": "count", "column": "*"}], "filters": [], "via": ["destination"]}
    with pytest.raises(Denied) as e:
        strict(plan, ROUTES_META, [{"table": "public.airports", "column": "country_code", "values": ["PT"]}])
    assert e.value.code == "scope"
    ok = strict({"table": "public.airports", "metrics": [{"op": "count", "column": "*"}]}, ROUTES_META,
                [{"table": "public.airports", "column": "country_code", "values": ["PT"]}])
    assert "PT" in ok.query.as_string(None)


LISTINGS_META = {"tables": {"public.listings": COLS(("listing_id", "integer"), ("city", "text"), ("number_of_reviews", "integer"), ("price_eur", "numeric")),
                            "public.reviews": COLS(("review_id", "integer"), ("listing_id", "integer"), ("comments", "text"))},
                 "pii": {}, "values": {"public.listings": {"city": ["Lisbon", "Porto"]}}, "rows": {},
                 "shared": ["public.listings", "public.reviews"], "fks": [("public.reviews", "listing_id", "public.listings", "listing_id")]}


def test_a_count_named_column_with_another_aggregate_is_that_column_not_a_count_of_rows():
    from linkiq.planner import count_column
    from linkiq.query import Schema
    sch = Schema(LISTINGS_META)
    assert count_column(sch, "average number of reviews by city") == ("number of reviews", "number_of_reviews")
    assert count_column(sch, "total number of reviews per city") == ("number of reviews", "number_of_reviews")
    assert count_column(sch, "number of reviews by city") is None  # a bare count keeps counting rows
    plan = Planner(None)._rules(LISTINGS_META, ["public.listings", "public.reviews"], "average number of reviews by city", [])
    assert plan and plan["table"] == "public.listings" and plan["metrics"][0]["op"] == "avg" \
        and plan["metrics"][0]["column"].endswith("number_of_reviews")


def test_counting_a_tables_rows_answers_how_many_of_that_table():
    meta = {"tables": {"public.neighbourhoods": COLS(("neighbourhood_id", "integer"), ("city", "text"), ("neighbourhood", "text")),
                       "public.cities": COLS(("city", "text"), ("country_code", "text"))},
            "pii": {}, "values": {}, "rows": {}, "shared": ["public.neighbourhoods", "public.cities"],
            "fks": [("public.neighbourhoods", "city", "public.cities", "city")]}
    plan = Planner(None)._rules(meta, ["public.neighbourhoods", "public.cities"], "how many neighbourhoods per city", [])
    assert plan and plan["table"] == "public.neighbourhoods" and plan["metrics"][0]["op"] == "count"
    listing = {"table": "public.neighbourhoods", "columns": ["city"]}  # a listing doesn't count: the column is still named
    assert Planner.unplaced(meta, "show neighbourhood by city", listing) == ["neighbourhood"]


def test_motion_verbs_are_not_qualifiers():
    plan = {"table": "public.routes", "metrics": [{"op": "count", "column": "*"}],
            "filters": [{"column": "public.airlines.name", "op": "=", "value": "Ryanair"}]}
    assert Planner.loose_words(ROUTES_META, "how many routes does Ryanair fly", plan) == []


# --- F43: checked starter questions --------------------------------------------------------------------------------------

def test_checked_starters_lead_with_proven_questions_one_per_kind_and_respect_the_view():
    from linkiq.service import Service
    cases = generate(META)
    kinds = list(dict.fromkeys(c["kind"] for c in cases))
    results = [{"question": c["question"], "kind": c["kind"], "plan": c["plan"], "outcome": "right"} for c in cases]
    results.insert(0, {"question": "wrong one", "kind": "x", "plan": cases[0]["plan"], "outcome": "wrong"})
    results.insert(0, {"question": "emails", "kind": "pii", "outcome": "right",
                       "plan": {"table": "customer", "group_by": ["email"], "agg": "count"}})
    fake = type("S", (), {"selftest": type("T", (), {"report": lambda self, ws: {"results": results}})()})()
    got = Service.checked_starters(fake, "ws", META, limit=10)
    assert "wrong one" not in got and "emails" not in got  # unmatched rows and withheld columns never offered
    assert len(got) == min(10, len(kinds)) and got[0] == next(c["question"] for c in cases)
    fake.selftest.report = lambda ws: {"state": "not run"}
    assert Service.checked_starters(fake, "ws", META) == []
