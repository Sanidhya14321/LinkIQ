"""F26: the cross-source orchestrator: which questions span sources, DAG validation, combine operations, refusals."""
import numpy as np
import pytest

from linkiq import orchestrator as o


def db(label, tables, values=None, pii=None):
    meta = {"shared": list(tables), "tables": {t: [{"name": c, "type": ty} for c, ty in cols] for t, cols in tables.items()},
            "pii": pii or {}, "values": values or {}, "fks": [], "rows": {}}
    return {"label": label, "kind": "database", "meta": meta}


SOURCES = {
    "nw": db("Northwind", {"public.orders": [("ship_country", "text"), ("freight", "real"), ("order_id", "integer")],
                           "public.customers": [("country", "text"), ("phone", "text")]}, pii={"public.customers": ["phone"]}),
    "wb": db("World Bank", {"public.population": [("country_name", "text"), ("year", "integer"), ("population", "bigint")]}),
    "fx": {"label": "ECB exchange rates", "kind": "system", "meta": {"tools": [
        {"name": "get_latest", "title": "Get the latest rates", "description": "Latest exchange rates", "enabled": True,
         "read_only": True, "input_schema": {"type": "object", "properties": {"base": {}, "symbols": {}}}}]}},
}


def test_spans_two_named_sources_but_not_one():
    cands, strong = o.Orchestrator.spans(None, "Northwind freight by ship country converted from USD to EUR at the latest ECB rate", SOURCES)
    assert strong and set(cands) == {"nw", "fx"}
    cands, _ = o.Orchestrator.spans(None, "World Bank population in 2020 of the countries Northwind ships to", SOURCES)
    assert set(cands) == {"nw", "wb"}
    assert o.Orchestrator.spans(None, "how many orders were shipped to Brazil", SOURCES) == ([], False)
    assert o.Orchestrator.spans(None, "total by country", SOURCES) == ([], False)


CONVERT = {"steps": [{"id": "s1", "source": "Northwind", "question": "total freight by ship country"},
                     {"id": "s2", "source": "ECB exchange rates", "question": "latest exchange rate from USD to EUR"}],
           "combine": "convert", "target": "s1", "using": "s2"}
Q = "Northwind total freight by ship country converted from USD to EUR at the latest ECB rate"


def test_validate_accepts_a_grounded_plan():
    dag, problems = o.validate(CONVERT, Q, SOURCES)
    assert not problems and dag["combine"] == "convert" and [s["workspace"] for s in dag["steps"]] == ["nw", "fx"]


@pytest.mark.parametrize("change, expect", [
    (lambda d: d["steps"][0].update(question="total freight by ship country in 1997"), "adds 1997"),
    (lambda d: d["steps"][0].update(question="total freight for Germany"), "adds germany"),
    (lambda d: d["steps"][0].update(source="Chinook"), "isn't a source"),
    (lambda d: d.update(combine="merge_sql"), "isn't one of"),
    (lambda d: d["steps"][1].update(source="Northwind"), "same source"),
    (lambda d: d["steps"].pop(), "steps"),
    (lambda d: d["steps"][0].update(question="total by ship country"), "no step covers freight"),
    (lambda d: d["steps"][0].update(id="DROP"), "isn't s1"),
])
def test_validate_refuses_ungrounded_or_malformed_plans(change, expect):
    import copy
    d = copy.deepcopy(CONVERT)
    change(d)
    dag, problems = o.validate(d, Q, SOURCES)
    assert dag is None and expect in " ".join(problems), problems


def test_validate_needs_every_named_source():
    d = {"steps": [{"id": "s1", "source": "Northwind", "question": "total freight by ship country"},
                   {"id": "s2", "source": "World Bank", "question": "population by country"}], "combine": "join", "target": "s1"}
    dag, problems = o.validate(d, Q, SOURCES)
    assert dag is None and any("ECB" in p for p in problems)


def test_levels_run_independent_steps_together():
    steps = [{"id": "s1"}, {"id": "s2", "after": "s1"}, {"id": "s3"}]
    assert [[s["id"] for s in w] for w in o.levels(steps)] == [["s1", "s3"], ["s2"]]
    with pytest.raises(o.Stop):
        o.levels([{"id": "s1", "after": "s2"}, {"id": "s2", "after": "s1"}])


def test_match_values_rules_and_meaning():
    pool = ["United States", "United Kingdom", "Venezuela, RB", "Korea, Rep.", "Korea, Dem. People's Rep.", "Germany"]
    m, how, left = o.match_values(["Germany", "UK", "Venezuela", "Korea", "USA"], pool)
    assert m == {"Germany": "Germany", "UK": "United Kingdom", "Venezuela": "Venezuela, RB"}
    assert left == ["Korea", "USA"]  # two Koreas: never guessed; USA needs meaning (no SIE here)

    class Sie:
        models = {"embed": "e"}

        def safe(self, fn, *a, **k):
            return fn(*a, **k)

        def encode(self, texts, is_query=None):
            table = {"USA": [1, 0, 0], "United States": [0.95, 0.31, 0], "Korea": [0, 0, 1],
                     "Korea, Rep.": [0, 0.6, 0.8], "Korea, Dem. People's Rep.": [0, 0.62, 0.78]}
            v = np.array([table.get(t, [0, 1, 0]) for t in texts], dtype=float)
            return v / np.linalg.norm(v, axis=1, keepdims=True)
    m, how, left = o.match_values(["UK", "USA", "Korea"], pool, Sie(), trace=[])
    assert m["USA"] == "United States" and "meaning" in how["USA"] and left == ["Korea"]


def res(columns, rows, masked=()):
    return {"columns": columns, "rows": [dict(zip(columns, r)) for r in rows], "masked": list(masked)}


def test_join_matches_keys_and_guards_fan_out():
    a = res(["ship_country", "orders"], [("France", 122), ("UK", 56)])
    b = res(["country_name", "population"], [("United States", 331), ("United Kingdom", 67), ("France", 68)])
    out, detail = o.combine_join(a, b, names=("Northwind", "World Bank"))
    assert out["rows"] == [{"ship_country": "France", "orders": 122, "population": 68},
                           {"ship_country": "UK", "orders": 56, "population": 67}]
    assert detail["key"] == ["ship_country", "country_name"]
    dup = res(["country_name", "population"], [("France", 1), ("France", 2), ("United Kingdom", 67)])
    with pytest.raises(o.Stop, match="fan-out"):
        o.combine_join(a, dup, names=("a", "b"))
    missing = res(["country_name", "population"], [("France", 68), ("Germany", 83)])
    with pytest.raises(o.Stop, match="UK"):  # never a silent drop
        o.combine_join(a, missing, names=("a", "b"))


def test_join_never_matches_on_masked_values():
    a = res(["note", "n"], [("x@y.com", 1)], masked=["note"])
    b = res(["note", "m"], [("x@y.com", 2)])
    with pytest.raises(o.Stop, match="no column"):
        o.combine_join(a, b)


def test_filter_keeps_rows_and_shows_mapping():
    target = res(["country_name", "population"], [("United States", 331), ("France", 68), ("United Kingdom", 67)])
    by = res(["ship_country"], [("UK",), ("UK",), ("France",)])
    out, _ = o.combine_filter(target, by, names=("World Bank", "Northwind"))
    assert [r["country_name"] for r in out["rows"]] == ["France", "United Kingdom"]
    assert out["columns"] == ["country_name", "ship_country", "population"]
    with pytest.raises(o.Stop, match="Spain"):
        o.combine_filter(target, res(["ship_country"], [("Spain",), ("France",)]), names=("a", "b"))


def test_convert_direction_rate_and_measures():
    assert o.direction("revenue converted from USD to EUR", {"base": "USD", "symbols": ["EUR"]}) == ("USD", "EUR")
    assert o.direction("revenue in USD into GBP", {"base": "USD", "symbols": "GBP"}) == ("USD", "GBP")
    for q, args in [("revenue in EUR", {"base": "EUR", "symbols": ["EUR"]}),        # source currency never stated
                    ("revenue converted from EUR to USD", {"base": "USD", "symbols": ["EUR"]}),  # the wrong way round
                    ("revenue converted from USD to EUR", {"base": "USD", "symbols": ["EUR", "GBP"]})]:
        with pytest.raises(o.Stop):
            o.direction(q, args)
    rate, cur = o.rate_of(res(["amount", "base", "date", "rates.EUR"], [(1.0, "USD", "2026-12-10", 0.92)]))
    assert (rate, cur) == (0.92, "EUR")
    assert o.rate_of(res(["amount", "rates.EUR"], [(100.0, 92.0)]))[0] == pytest.approx(0.92)
    with pytest.raises(o.Stop):
        o.rate_of(res(["rates.EUR", "rates.GBP"], [(0.9, 0.8)]))
    plan = {"metrics": [{"op": "sum", "column": "unit_price*quantity", "as": "revenue"}, {"op": "count", "as": "orders"},
                        {"op": "sum", "column": "population", "as": "total_population"}]}
    assert o.money_measures(plan, ["country", "revenue", "orders", "total_population"]) == ["revenue"]
    out, detail = o.combine_convert(res(["country", "revenue"], [("USA", 100.0)]), 0.92, "EUR", ["revenue"])
    assert out["columns"] == ["country", "revenue", "revenue_eur"] and out["rows"][0]["revenue_eur"] == 92.0
    with pytest.raises(o.Stop, match="money"):
        o.combine_convert(res(["country", "orders"], [("USA", 3)]), 0.92, "EUR", [])


def test_union_needs_matching_columns():
    out, _ = o.combine_union([res(["country", "n"], [("USA", 1)]), res(["country_name", "m"], [("France", 2)])], ["A", "B"])
    assert out["rows"] == [{"source": "A", "country": "USA", "n": 1}, {"source": "B", "country": "France", "n": 2}]
    with pytest.raises(o.Stop):
        o.combine_union([res(["country", "n"], [("USA", 1)]), res(["n", "country"], [(2, "France")])], ["A", "B"])
    with pytest.raises(o.Stop):
        o.combine_union([res(["a"], [(1,)]), res(["a", "b"], [(1, 2)])], ["A", "B"])


def test_yearly_tables_and_measures_ask_back():
    meta = SOURCES["wb"]["meta"]
    plan = {"table": "public.population", "metrics": [{"op": "sum", "column": "population"}], "group_by": ["country_name"]}
    assert "Which year" in o.across_years(meta, plan, "population of the countries Northwind ships to")
    assert o.across_years(meta, dict(plan, filters=[{"column": "year", "op": "=", "value": 2020}]), "x") is None
    assert o.measure_problem("number of orders per country", [{"metrics": [{"op": "sum"}]}])
    assert o.measure_problem("number of orders per country", [{"metrics": [{"op": "count"}]}]) is None


def test_counted_restores_the_questions_measure_words():
    d = {"steps": [{"id": "s1", "question": "total orders per ship country"}, {"id": "s2", "question": "total revenue by country"}]}
    o.counted(d, "Number of Northwind orders per ship country with revenue")
    assert [s["question"] for s in d["steps"]] == ["number of orders per ship country", "total revenue by country"]
    d = {"steps": [{"id": "s1", "question": "total orders per ship country"}]}
    assert o.counted(d, "orders per ship country")["steps"][0]["question"] == "total orders per ship country"


class FakeSvc:
    """Just enough of Service for the refusal paths (no database, no SIE)."""

    def __init__(self):
        self.sie = type("S", (), {"gen_ready": lambda self: False, "models": {"llm": "x"}})()
        self.store = type("St", (), {"audit": lambda *a, **k: None})()

    def _save_turn(self, *a):
        return "c_x"


def test_refusals_and_no_llm_ask_back():
    orch = o.Orchestrator(FakeSvc())
    who = type("W", (), {"id": "u", "via": "session"})()
    g = {"step": "guard", "how": "rules", "result": "safe"}
    out = orch.answer(who, "Northwind customer phone numbers next to World Bank population", SOURCES, g)
    assert out["kind"] == "refusal"
    out = orch.answer(who, "World Bank population in 2020 of the countries Northwind ships to", SOURCES, g)
    assert out["kind"] == "clarify" and {s["workspace"] for s in out["sources"]} == {"nw", "wb"}
    assert any(t["step"] == "decompose" for t in out["trace"])
    assert orch.answer(who, "how many orders were shipped to Brazil", SOURCES, g) is None  # one source: routed as before
