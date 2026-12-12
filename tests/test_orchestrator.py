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
    cands, mode, _ = o.Orchestrator.spans(None, "Northwind freight by ship country converted from USD to EUR at the latest ECB rate", SOURCES)
    assert mode == "named" and set(cands) == {"nw", "fx"}
    cands, _, _ = o.Orchestrator.spans(None, "World Bank population in 2020 of the countries Northwind ships to", SOURCES)
    assert set(cands) == {"nw", "wb"}
    assert o.Orchestrator.spans(None, "how many orders were shipped to Brazil", SOURCES) == ([], "", "")
    assert o.Orchestrator.spans(None, "total by country", SOURCES) == ([], "", "")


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


# --- F26 gaps: currencies, unnamed sources, sequences of combines, `after`, follow-ups ---------------------------------
from linkiq import currency  # noqa: E402


@pytest.mark.parametrize("q, canon, direction", [
    ("revenue in euros", "revenue in EUR", (None, "EUR")),
    ("revenue in €", "revenue in EUR", (None, "EUR")),
    ("revenue USD→EUR", "revenue USD to EUR", ("USD", "EUR")),
    ("revenue usd -> eur", "revenue USD to EUR", ("USD", "EUR")),
    ("convert revenue to pounds", "convert revenue to GBP", (None, "GBP")),
    ("revenue in pounds sterling", "revenue in GBP", (None, "GBP")),
    ("freight from US dollars into yen", "freight from USD into JPY", ("USD", "JPY")),
    ("total amt by ctry in Swiss francs", "total amt by ctry in CHF", (None, "CHF")),
    ("sales in £ from USD", "sales in GBP from USD", ("USD", "GBP")),
    ("revenue converted from USD to EUR", "revenue converted from USD to EUR", ("USD", "EUR")),
])
def test_currency_names_and_symbols_map_to_iso_codes(q, canon, direction):
    text, _ = currency.canonical(q)
    assert text == canon and currency.direction(text) == direction


@pytest.mark.parametrize("q", ["revenue in dollars", "revenue converted to $", "revenue in pesos", "convert sales to francs",
                               "revenue in rupees", "price in ¥"])
def test_currencies_several_countries_share_ask_back(q):
    with pytest.raises(currency.Unclear):
        currency.canonical(q)


def test_currency_words_that_are_not_money_stay_put():
    assert currency.canonical("average weight in pounds")[0] == "average weight in pounds"
    assert currency.canonical("revenue in real terms")[0] == "revenue in real terms"
    for q in ("sales from USD to EUR in GBP", "revenue from EUR to EUR"):
        with pytest.raises(currency.Unclear):
            currency.direction(currency.canonical(q)[0])
    assert currency.in_columns(["amt_usd", "ctry", "price_eur", "try_count"]) == {"USD": ["amt_usd"], "EUR": ["price_eur"]}


def test_direction_reads_the_source_currency_off_columns_only_when_inferred():
    args = {"base": "USD", "symbols": "EUR"}
    assert o.direction("amount by country in EUR", args, inferred="USD") == ("USD", "EUR")
    with pytest.raises(o.Stop):
        o.direction("amount by country in EUR", args)  # neither stated nor inferred
    with pytest.raises(o.Stop):
        o.direction("amount by country from GBP to EUR", args, inferred="USD")  # the call doesn't match the question


def test_measure_currency_checks_the_converted_columns():
    plan = {"metrics": [{"op": "sum", "column": "amt_usd", "as": "total"}]}
    o.measure_currency([plan], ["total"], "USD", strict=True)
    with pytest.raises(o.Stop):
        o.measure_currency([plan], ["total"], "EUR", strict=False)  # amt_usd isn't in EUR
    with pytest.raises(o.Stop):
        o.measure_currency([{"metrics": [{"op": "sum", "column": "freight", "as": "total"}]}], ["total"], "USD", strict=True)


TK = db("Tickets", {"public.tickets": [("ctry", "text"), ("amt_usd", "numeric"), ("opened", "date"), ("ticket_id", "integer")]})


def test_column_currencies_and_rate_sources():
    assert o.column_currencies({**SOURCES, "tk": TK}, ["nw", "tk", "fx"]) == {"USD": ["tickets.amt_usd"]}
    assert o.rate_capable(SOURCES["fx"]) and not o.rate_capable(SOURCES["nw"])
    assert o.converts("revenue by ship country in EUR") and not o.converts("population in 2020")
    assert not o.converts("how is routing done in PHP")  # a code, but no money or conversion


def test_unnamed_sources_need_words_only_a_set_knows():
    q = "freight by ship country converted from USD to EUR at the latest rate"
    cands, note = o.unnamed(q, SOURCES)
    assert set(cands) == {"nw", "fx"} and not note.startswith("ask")
    cands, _ = o.unnamed("population in 2020 of the countries orders ship to", SOURCES)
    assert set(cands) == {"nw", "wb"}
    # one source knows every word: routed as before
    assert o.unnamed("how many orders were shipped to Brazil", SOURCES)[0] == []
    assert o.unnamed("total by country", SOURCES)[0] == []
    assert o.unnamed("latest exchange rate from EUR to USD", SOURCES)[0] == []
    # the router's best two sources aren't in the set: no split (or ask, when money must be converted)
    other = {**SOURCES, "tk": TK, "x": db("Sales", {"public.sales": [("region", "text")]})}
    assert o.unnamed("population in 2020 of the countries orders ship to", other, {"rerank": ["tk", "x"]})[0] == []
    cands, note = o.unnamed(q, other, {"rerank": ["tk", "x"]})
    assert note.startswith("ask") and set(cands) == {"nw", "fx"}


def test_a_value_alone_does_not_make_a_source_needed():
    wx = {"label": "Weather", "kind": "system", "meta": {"tools": [
        {"name": "alerts", "title": "Active weather alerts", "description": "alerts by state", "enabled": True, "read_only": True,
         "input_schema": {"type": "object", "properties": {"area": {}}}}]}}
    nw = db("Northwind", {"public.us_states": [("state_name", "text"), ("state_abbr", "text")]},
            values={"public.us_states": {"state_name": ["Texas", "Ohio"]}})
    assert o.unnamed("active weather alerts for Texas", {"wx": wx, "nw": nw})[0] == []


THREE = {"steps": [{"id": "s1", "source": "Northwind", "question": "total freight by ship country"},
                   {"id": "s2", "source": "World Bank", "question": "population by country in 2020"},
                   {"id": "s3", "source": "ECB exchange rates", "question": "latest exchange rate from USD to EUR"}],
         "combine": "convert", "target": "s1", "using": "s3", "then": [{"combine": "join", "using": "s2"}]}
Q3 = "Northwind total freight by ship country from USD to EUR at the latest ECB rate, with the World Bank population of each country in 2020"


def test_validate_accepts_a_sequence_of_combines():
    dag, problems = o.validate(THREE, Q3, SOURCES)
    assert not problems and [c["op"] for c in dag["combines"]] == ["convert", "join"]
    assert dag["combines"][1] == {"op": "join", "target": "s1", "using": "s2"}
    import copy
    for change, expect in [(lambda d: d["then"].append({"combine": "join", "using": "s2"}), "combined twice"),
                           (lambda d: d["then"].clear(), "isn't combined"),
                           (lambda d: d["then"].__setitem__(0, {"combine": "union", "using": "s2"}), "isn't convert"),
                           (lambda d: d["then"].__setitem__(0, {"combine": "join", "using": "s9"}), "isn't a step")]:
        d = copy.deepcopy(THREE)
        change(d)
        dag, problems = o.validate(d, Q3, SOURCES)
        assert dag is None and expect in " ".join(problems), problems


def test_after_only_for_system_steps_and_providers_need_no_combine():
    srcs = {**SOURCES, "tk": TK}
    q = "Tickets total amount by country in EUR at the ECB rate on the opened date of ticket 50"
    d = {"steps": [{"id": "s1", "source": "Tickets", "question": "total amount by country"},
                   {"id": "s2", "source": "ECB exchange rates", "question": "exchange rate on the date", "after": "s3"},
                   {"id": "s3", "source": "Tickets", "question": "opened date of ticket 50"}],
         "combine": "convert", "target": "s1", "using": "s2"}
    dag, problems = o.validate(d, q, srcs, {"usd", "eur"})
    assert not problems and [s["after"] for s in dag["steps"]] == [None, "s3", None]
    assert [[s["id"] for s in w] for w in o.levels(dag["steps"])] == [["s1", "s3"], ["s2"]]
    d["steps"][0]["after"] = "s3"
    assert "only a company system step" in " ".join(o.validate(d, q, srcs, {"usd", "eur"})[1])


def test_repair_makes_the_rate_step_a_conversion_and_gives_it_its_date():
    rate = {"from": "USD", "to": "EUR", "inferred": None}
    p = {"steps": THREE["steps"], "combine": "join", "target": "s1", "using": "s3", "then": [{"combine": "join", "using": "s2"}]}
    fixed = o.repair(p, SOURCES, rate, [])
    assert (fixed["combine"], fixed["target"], fixed["using"]) == ("convert", "s1", "s3")
    assert fixed["then"] == [{"combine": "join", "using": "s2"}]
    p = {"steps": THREE["steps"], "combine": "join", "target": "s1", "using": "s2", "then": [{"combine": "join", "using": "s3"}]}
    fixed = o.repair(p, SOURCES, rate, [])
    assert (fixed["combine"], fixed["using"], fixed["then"]) == ("convert", "s3", [{"combine": "join", "using": "s2"}])
    srcs = {**SOURCES, "tk": TK}
    p = {"steps": [{"id": "s1", "source": "Tickets", "question": "total amount by country"},
                   {"id": "s2", "source": "ECB exchange rates", "question": "exchange rate on the opened date of ticket 50"}],
         "combine": "convert", "target": "s1", "using": "s2"}
    fixed = o.repair(p, srcs, rate, [])
    assert [(s["id"], s["question"], s.get("after")) for s in fixed["steps"]] == [
        ("s1", "total amount by country", None), ("s2", "exchange rate on the date", "s3"), ("s3", "opened date of ticket 50", None)]
    assert o.repair(p, srcs, None, []) is p  # no conversion: the proposal is checked as it is


@pytest.mark.parametrize("q, change", [
    ("only Germany", ("only", "Germany")), ("what about France?", ("only", "France")),
    ("by year instead", ("by", "year")), ("in GBP instead", ("currency", "GBP")), ("in pounds instead", ("currency", "GBP")),
    ("convert to yen", ("currency", "JPY")), ("what about in euros", ("currency", "EUR")),
    ("tell me something else entirely please now", None),
])
def test_follow_changes(q, change):
    assert o.follow_change(q) == change


def test_follow_changes_apply_to_the_right_text():
    with pytest.raises(o.Stop):
        o.follow_change("in dollars instead")
    assert o.replace_by("revenue by ship country converted from USD to EUR", "year") == "revenue by year converted from USD to EUR"
    assert o.replace_by("population in 2020 of the countries", "year") is None
    assert o.replace_to("revenue converted from USD to EUR at the rate", "EUR", "GBP") == "revenue converted from USD to GBP at the rate"
    assert o.replace_to("revenue from EUR to USD", "EUR", "GBP") is None  # EUR is the source there, not the target
    assert o.has_value(db("x", {"t": [("c", "text")]}, values={"t": {"c": ["Germany"]}}), "germany")


RATE = {"from": "USD", "to": "EUR", "inferred": None}


@pytest.mark.parametrize("q", [Q, "Northwind total freight by ship country USD to EUR at the latest ECB rate",
                               "Convert Northwind total freight by ship country from USD to EUR at the latest ECB rate"])
def test_fixed_split_of_a_conversion_matches_the_llms_shape_and_validates(q):
    cq, _ = o.currency.canonical(q)
    plan = o.split(cq, ["nw", "fx"], SOURCES, RATE)
    assert plan.pop("_how").startswith("fixed rules")
    assert plan["steps"][0]["question"] == "total freight by ship country" and plan["combine"] == "convert"
    dag, problems = o.validate(plan, cq, SOURCES, {"usd", "eur"})
    assert dag and not problems


def test_fixed_split_of_alongside_and_what_it_leaves_to_the_llm():
    q = "number of Northwind orders per ship country alongside the World Bank population of each country in 2020"
    plan = o.split(q, ["nw", "wb"], SOURCES, None)
    assert [s["source"] for s in plan["steps"]] == ["Northwind", "World Bank"] and plan["combine"] == "join"
    assert "northwind" not in plan["steps"][0]["question"].lower()
    assert o.split("World Bank population in 2020 of the countries Northwind ships to", ["nw", "wb"], SOURCES, None) is None
    assert o.split(Q.replace("latest", "2020-01-02"), ["nw", "fx"], SOURCES, RATE) is None  # a dated rate: the LLM's job
    assert o.split(Q, ["nw", "wb", "fx"], SOURCES, RATE) is None  # three sources


def test_latest_rate_tool_is_chosen_only_when_unambiguous():
    fx = SOURCES["fx"]
    assert o.latest_rate_tool(fx)["name"] == "get_latest"
    two = {"meta": {"tools": fx["meta"]["tools"] + [dict(fx["meta"]["tools"][0], name="get_rate", title="Rate", description="A rate")]}}
    assert o.latest_rate_tool(two)["name"] == "get_latest"  # the only one named latest
    dated = {"meta": {"tools": [dict(fx["meta"]["tools"][0], input_schema={"type": "object", "required": ["date"],
                                                                             "properties": {"base": {}, "symbols": {}, "date": {}}})]}}
    assert o.latest_rate_tool(dated) is None


def test_a_one_word_source_name_that_is_also_a_schema_word_must_be_written_as_a_name():
    srcs = dict(SOURCES, gq={"label": "Countries", "kind": "system", "meta": {"tools": [
        {"name": "countries", "title": "Countries", "description": "List countries", "enabled": True, "read_only": True,
         "input_schema": {"type": "object", "properties": {}}}]}})
    assert "gq" not in o.named("World Bank population in 2020 of the countries Northwind ships to", srcs)
    assert "gq" in o.named("list continents from Countries", srcs)


def test_place_codes_are_grounded_by_their_names_and_back():
    from linkiq.systems import grounded
    assert grounded("TX", "active weather alerts for Texas") and grounded("Texas", "alerts in TX")
    assert not grounded("CA", "alerts in Texas") and not grounded("TX", "active weather alerts")


def test_a_join_key_left_empty_is_asked_back_not_crashed_or_dropped():
    from linkiq.orchestrator import Stop, combine_join
    a = {"columns": ["city", "tickets"], "rows": [{"city": "Lisbon", "tickets": 3}, {"city": None, "tickets": 2}]}
    b = {"columns": ["city", "listings"], "rows": [{"city": "Lisbon", "listings": 9}, {"city": "Porto", "listings": 4}]}
    with pytest.raises(Stop) as e:
        combine_join(a, b)
    assert "no city" in str(e.value.args[1] if len(e.value.args) > 1 else e.value)


def test_keys_are_pushed_down_only_when_every_key_is_a_stored_value():
    from linkiq.orchestrator import Orchestrator
    meta = {"shared": ["public.routes"], "values": {"public.routes": {"destination": ["LIS", "OPO", "BCN", "JFK"]}}}
    plan = {"table": "public.routes", "group_by": ["destination"]}
    assert Orchestrator.push_keys(plan, meta, [["Lisbon"], ["LIS", "OPO", "BCN"]]) == ("destination", ["LIS", "OPO", "BCN"])
    assert Orchestrator.push_keys(plan, meta, [["LIS", "XXX"]]) is None
