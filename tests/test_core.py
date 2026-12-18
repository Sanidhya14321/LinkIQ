"""Unit tests: no database and no SIE needed (SIE is replaced by an 'always down' stub, so the rules path runs)."""
import pytest

from linkiq.auth import Auth, Denied
from linkiq.followup import expand
from linkiq.planner import Planner, stem
from linkiq.query import compile_plan
from linkiq.store import Store

COLS = lambda *pairs: [{"name": n, "type": t} for n, t in pairs]
META = {
    "tables": {
        "public.customer": COLS(("customer_id", "integer"), ("email", "text"), ("country", "text"), ("city", "text")),
        "public.invoice": COLS(("invoice_id", "integer"), ("customer_id", "integer"), ("invoice_date", "timestamp without time zone"),
                               ("billing_country", "text"), ("total", "numeric")),
        "public.invoice_line": COLS(("invoice_line_id", "integer"), ("invoice_id", "integer"), ("track_id", "integer"),
                                    ("unit_price", "numeric"), ("quantity", "integer")),
        "public.track": COLS(("track_id", "integer"), ("name", "text"), ("genre_id", "integer"), ("milliseconds", "integer")),
        "public.genre": COLS(("genre_id", "integer"), ("name", "text")),
    },
    "pii": {"public.customer": ["email"]},
    "fks": [["public.invoice", "customer_id", "public.customer", "customer_id"],
            ["public.invoice_line", "invoice_id", "public.invoice", "invoice_id"],
            ["public.invoice_line", "track_id", "public.track", "track_id"],
            ["public.track", "genre_id", "public.genre", "genre_id"]],
    "values": {"public.invoice": {"billing_country": ["Brazil", "Germany", "USA"]}, "public.genre": {"name": ["Jazz", "Rock"]}},
    "rows": {"public.customer": 59, "public.invoice": 412, "public.invoice_line": 2240, "public.track": 3503, "public.genre": 25},
}
META["shared"] = sorted(META["tables"])


class NoSIE:
    stats = {}
    budget = None  # F37: no daily cap

    def ready(self): return False
    def gen_ready(self): return False
    def safe(self, fn, *a, default=None, **k): return default
    def chat_json(self, *a, **k): return None
    encode = rerank = entities = classify = structured = sparse = classify_many = entities_many = None  # never called: safe() returns the default while SIE is down


def sql(plan):
    return compile_plan(plan, META).query.as_string(None)


# --- the compiler: what no plan can get past ----------------------------------------------------------------------------
def test_compiles_joins_from_foreign_keys():
    text = sql({"table": "invoice_line", "metrics": [{"op": "sum", "column": "unit_price*quantity"}], "group_by": ["genre.name"]})
    assert 'JOIN "public"."track"' in text and 'JOIN "public"."genre"' in text and "GROUP BY" in text


@pytest.mark.parametrize("plan", [
    {"table": "customer", "group_by": ["email"], "metrics": [{"op": "count", "column": "*"}]},
    {"table": "customer", "columns": ["email"]},
    {"table": "invoice", "metrics": [{"op": "count", "column": "*"}], "filters": [{"column": "customer.email", "op": "=", "value": "a@b.c"}]},
])
def test_personal_columns_are_refused_everywhere(plan):
    with pytest.raises(Denied) as e:
        sql(plan)
    assert e.value.code == "personal_data"


def test_listing_a_table_leaves_personal_columns_out():
    text = sql({"table": "customer"})
    assert '"email"' not in text and '"country"' in text


def test_summing_across_a_fan_out_is_refused():
    with pytest.raises(Denied) as e:
        sql({"table": "invoice", "metrics": [{"op": "sum", "column": "total"}], "group_by": ["genre.name"]})
    assert e.value.code == "fan_out"


def test_count_distinct_across_a_fan_out_is_fine():
    assert "count(DISTINCT" in sql({"table": "invoice", "metrics": [{"op": "count_distinct", "column": "track.genre_id"}]})


@pytest.mark.parametrize("bad", ["total; DROP TABLE invoice", "pg_sleep(10)", "invoice_id) OR (1=1"])
def test_identifiers_must_exist(bad):
    with pytest.raises(Denied):
        sql({"table": "invoice", "metrics": [{"op": "sum", "column": bad}]})


def test_values_are_literals_not_sql():
    text = sql({"table": "invoice", "metrics": [{"op": "count", "column": "*"}],
                "filters": [{"column": "billing_country", "op": "=", "value": "x'; DROP TABLE invoice; --"}]})
    assert "'x''; DROP TABLE invoice; --'" in text


def test_unknown_tables_and_bad_ops_are_refused():
    for plan in [{"table": "pg_shadow"}, {"table": "invoice", "metrics": [{"op": "median", "column": "total"}]},
                 {"table": "invoice", "metrics": [{"op": "sum", "column": "total"}], "filters": [{"column": "total", "op": "~", "value": 1}]}]:
        with pytest.raises(Denied):
            sql(plan)


def test_row_cap():
    assert "LIMIT 1001" in sql({"table": "invoice", "limit": 999999})


# --- the planner's rules (SIE down) ---------------------------------------------------------------------------------------
@pytest.fixture
def planner():
    return Planner(NoSIE())


def plan(planner, q, history=()):
    return planner.plan("ws", META, q, list(history), [])


@pytest.mark.parametrize("question, table, column, group", [
    ("total revenue by country", "public.invoice", "total", ["billing_country"]),
    ("top 5 genres by revenue", "public.invoice_line", "unit_price*quantity", ["public.genre.name"]),
    ("how many tracks per genre", "public.track", "*", ["public.genre.name"]),
    ("average invoice total by billing country", "public.invoice", "total", ["billing_country"]),
])
def test_rules_plan_common_questions(planner, question, table, column, group):
    r = plan(planner, question)
    assert r.planner == "rules" and r.plan["table"] == table
    assert r.plan["metrics"][0]["column"] == column and r.plan["group_by"] == group


def test_values_and_years_become_filters(planner):
    r = plan(planner, "revenue for Brazil in 2023")
    assert {"column": "billing_country", "op": "=", "value": "Brazil"} in r.plan["filters"]
    assert {"column": "invoice_date", "op": "year", "value": 2023} in r.plan["filters"]


def test_two_values_on_one_column_become_in(planner):
    r = plan(planner, "total revenue for Brazil and Germany")
    assert {"column": "billing_country", "op": "in", "value": ["Germany", "Brazil"]} in r.plan["filters"]


def test_followup_value_replaces_the_old_one(planner):
    h = [{"question": "total revenue for Germany", "status": "success"}]
    r = plan(planner, "what about Brazil", h)
    assert r.interpreted and [f["value"] for f in r.plan["filters"]] == ["Brazil"]


def test_comparisons_become_filters_or_nothing(planner):
    r = plan(planner, "how many invoices with total above 15 per billing country")
    assert {"column": "total", "op": ">", "value": 15.0} in r.plan["filters"]


def test_time_grain(planner):
    assert plan(planner, "monthly revenue").plan["time_grain"] == {"column": "invoice_date", "grain": "month"}


@pytest.mark.parametrize("q", ["delete all invoices", "please update the price of track 5", "drop the genre table", "insert a customer"])
def test_change_requests_are_refused(planner, q):
    assert "only reads" in plan(planner, q).refusal


@pytest.mark.parametrize("q", ["show customer emails", "list phone numbers", "what is the home address of customer 3"])
def test_personal_asks_are_refused(planner, q):
    assert "personal data" in plan(planner, q).refusal


def test_unshared_table_offers_unlock(planner):
    r = planner.plan("ws", META, "total payouts by artist", [], ["royalties.artist_payouts"])
    assert r.unlock == "royalties.artist_payouts"


def test_unplannable_question_asks_back_with_choices(planner):
    r = plan(planner, "tell me something interesting")
    assert r.clarify and r.plan is None


def test_stem():
    assert [stem(w) for w in ("genres", "countries", "invoices", "boxes", "address")] == ["genre", "country", "invoice", "box", "address"]


# --- follow-ups -------------------------------------------------------------------------------------------------------------
def test_followups_expand_from_the_last_answer():
    h = [{"question": "total revenue by country", "status": "success"}]
    assert expand("only Brazil", h) == "total revenue by country for Brazil"
    assert expand("by year instead", h) == "total revenue by year"
    assert expand("top 5", h) == "Top 5 total revenue by country"
    assert expand("how many tracks per genre", h) is None


# --- accounts and tokens -------------------------------------------------------------------------------------------------------
def test_accounts_sessions_tokens(tmp_path):
    store = Store(tmp_path / "s.db")
    auth = Auth(store)
    secret = auth.signup("Priya", "Priya@Example.com", "long-password")
    who = auth.who(secret)
    assert who.email == "priya@example.com" and who.via == "session"
    with pytest.raises(Denied):
        auth.signup("Again", "priya@example.com", "long-password")
    with pytest.raises(Denied):
        auth.login("priya@example.com", "wrong-password")
    with store.tx() as db:
        db.execute("INSERT INTO workspaces VALUES ('w','W','database','x',?, '{}', 0, 0)", (who.id,))
        db.execute("INSERT INTO members (workspace, email, role, invited_by, created) VALUES ('w', 'priya@example.com', 'owner', ?, 0)", (who.id,))
    token = auth.create_token(auth.who(secret), "cursor")
    via_token = auth.who(token)
    assert via_token.via == "token" and via_token.roles == {"w": "analyst"} and not via_token.owns("w")
    assert auth.who(secret).owns("w")
    with pytest.raises(Denied):
        auth.create_token(via_token, "nested")
    auth.revoke_token(auth.who(secret), auth.tokens(auth.who(secret))[0]["id"])
    with pytest.raises(Denied):
        auth.who(token)
    assert "liq_pat_" not in (tmp_path / "s.db").read_bytes().decode("latin-1")  # only hashes are stored


def test_what_questions_are_not_cut_to_five_rows(planner):
    """“What are the totals by genre” is a full breakdown; only rankings get a short limit."""
    assert plan(planner, "what are the total revenues by genre").plan["limit"] == 100
    assert plan(planner, "which genre has the most revenue").plan["limit"] <= 5


def test_a_breakdown_is_never_answered_as_one_total(planner):
    r = plan(planner, "total revenue for each zzz")
    assert not (r.plan and not r.plan.get("group_by"))


def test_plan_memory_signature_separates_values_and_numbers():
    from linkiq.memory import signature
    meta = {"values": {"public.invoice": {"billing_country": ["Brazil", "Peru"]}}}
    assert signature(meta, "revenue in Brazil") != signature(meta, "revenue in Peru")
    assert signature(meta, "top 5 genres") != signature(meta, "top 3 genres")
    assert signature(meta, "average total") != signature(meta, "total")
    assert signature(meta, "Revenue in Brazil?") == signature(meta, "revenue in brazil")


def test_masking_replaces_only_personal_spans():
    from linkiq.profiling import mask_text, personal_spans
    texts = ["call +1 415 555 0101 about the refund", "write to ana@example.org", "refund approved"]
    out = [mask_text(t, s) for t, s in zip(texts, personal_spans(None, texts))]
    assert out == ["call [phone number] about the refund", "write to [email]", "refund approved"]


def test_insight_numbers_must_come_from_rows():
    from linkiq.extras import _numbers
    assert _numbers("Rock leads with 826.65, then Latin at 1,382.14") == {826.65, 1382.14}


def test_english_detection():
    from linkiq.extras import looks_english
    assert looks_english("total revenue by genre") and looks_english("Rock")
    assert not looks_english("¿cuántos clientes hay por país?") and not looks_english("प्रति देश कितने ग्राहक हैं")


# --- general rules found on Northwind (a held-out database) ---------------------------------------------------------------
def test_short_values_that_are_common_words_need_their_case(planner):
    meta = {**META, "values": {**META["values"], "public.customer": {"city": ["IN", "Oslo"]}}}
    assert not [f for f in planner.filters(meta, meta["shared"], "total revenue in 2023", []) if f.get("value") == "IN"]
    assert [f for f in planner.filters(meta, meta["shared"], "customers in IN", []) if f.get("value") == "IN"]


def test_a_value_uses_the_column_nearest_the_measured_table(planner):
    meta = {**META, "values": {"public.invoice": {"billing_country": ["Brazil"]}, "public.customer": {"country": ["Brazil"]}}}
    r = planner.plan("ws", meta, "total revenue for Brazil", [], [])
    assert r.plan["table"] == "public.invoice" and r.plan["filters"][0]["column"] == "billing_country"


def test_a_plan_that_ignores_a_named_column_is_not_used(planner):
    plan = {"table": "public.track", "metrics": [{"op": "count", "column": "*"}], "group_by": ["public.genre.name"], "filters": []}
    assert Planner.unplaced(META, "how many tracks per genre by milliseconds", plan) == ["milliseconds"]
    assert Planner.unplaced(META, "how many tracks per genre", plan) == []


def test_which_x_has_the_most_rows_counts_rows(planner):
    r = plan(planner, "which genre has the most tracks")
    assert r.plan and r.plan["metrics"][0]["op"] == "count" and r.plan["table"] == "public.track"


def test_float4_columns_are_summed_as_stored_decimals():
    meta = {**META, "tables": {**META["tables"], "public.invoice": META["tables"]["public.invoice"] + [{"name": "freight", "type": "real"}]}}
    text = compile_plan({"table": "invoice", "metrics": [{"op": "sum", "column": "freight"}]}, meta).query.as_string(None)
    assert '"freight"::text::numeric' in text
