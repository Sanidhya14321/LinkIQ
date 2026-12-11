"""F20: row rules per member are applied inside the compiler, on every query that reads the scoped rows."""
import pytest

from linkiq.auth import Denied
from linkiq.query import compile_plan
from tests.test_core import META

BR = [{"table": "public.invoice", "column": "billing_country", "values": ["Brazil"]}]


def sql(plan, scope=BR):
    c = compile_plan(plan, META, scope)
    return c.query.as_string(None), c.scope


def test_base_table_filtered():
    q, applied = sql({"table": "public.invoice", "metrics": [{"op": "sum", "column": "total"}]})
    assert "\"billing_country\" IN ('Brazil')" in q and applied == ["invoice.billing_country in Brazil"]


def test_child_table_joined_up_and_filtered():
    """invoice_line rows belong to invoices: revenue by genre must only count Brazil's invoices."""
    q, applied = sql({"table": "public.invoice_line", "metrics": [{"op": "sum", "column": "unit_price*quantity"}],
                      "group_by": ["genre.name"]})
    assert 'JOIN "public"."invoice"' in q and "IN ('Brazil')" in q and applied


def test_unrelated_and_parent_tables_untouched():
    q, applied = sql({"table": "public.genre", "columns": ["name"]})
    assert "Brazil" not in q and applied == []
    q, applied = sql({"table": "public.customer", "metrics": [{"op": "count", "column": "*"}]})
    assert "Brazil" not in q  # invoice hangs below customer: add a customer rule for customer rows


def test_parent_query_reaching_scoped_child_is_filtered():
    q, _ = sql({"table": "public.customer", "metrics": [{"op": "sum", "column": "invoice.total"}], "group_by": ["country"]})
    assert "IN ('Brazil')" in q


def test_user_filter_cannot_widen():
    q, _ = sql({"table": "public.invoice", "metrics": [{"op": "sum", "column": "total"}],
                "filters": [{"column": "billing_country", "op": "=", "value": "USA"}]})
    assert "= 'USA'" in q and "IN ('Brazil')" in q  # both hold: USA rows are simply empty for a Brazil analyst


def test_stale_rule_refuses():
    with pytest.raises(Denied):
        sql({"table": "public.invoice", "metrics": [{"op": "count", "column": "*"}]},
            [{"table": "public.invoice", "column": "region", "values": ["South"]}])


def test_no_scope_no_change():
    q, applied = sql({"table": "public.invoice", "metrics": [{"op": "sum", "column": "total"}]}, None)
    assert "IN (" not in q and applied == []
