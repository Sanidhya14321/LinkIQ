"""Editing a saved tool: owners only, the slug stays, and a changed plan is checked like a new one."""
import json
import time
from types import SimpleNamespace

import pytest

from linkiq.auth import Denied, Who
from linkiq.service import Service
from linkiq.store import Store
from tests.test_core import META


def _service(tmp_path):
    store = Store(tmp_path / "s.db")
    remembered = []
    svc = Service.__new__(Service)
    svc.store = store
    svc.ws = SimpleNamespace(get=lambda ws: {"kind": "database", "meta": META})
    svc.memory = SimpleNamespace(remember=lambda *a, **k: remembered.append(a[2]))
    plan = {"table": "invoice", "metrics": [{"op": "sum", "column": "total"}], "group_by": ["billing_country"]}
    with store.tx() as db:
        db.execute("INSERT INTO saved_tools VALUES (?,?,?,?,?,?,?)",
                   ("w", "revenue_by_country", "Revenue by country", "revenue by country", json.dumps(plan), "u", time.time()))
    return svc, store, remembered


OWNER = Who("u", "o@example.com", "O", "session", {"w": "owner"})
ANALYST = Who("a", "a@example.com", "A", "session", {"w": "analyst"})


def test_owner_renames_and_changes_the_plan_slug_stays(tmp_path):
    svc, store, remembered = _service(tmp_path)
    new_plan = {"table": "invoice", "metrics": [{"op": "avg", "column": "total"}], "group_by": ["billing_country"]}
    out = svc.update_tool(OWNER, "w", "revenue_by_country", name="Average invoice by country",
                          question="average invoice by country", plan=new_plan)
    assert out["slug"] == "revenue_by_country"
    row = store.one("SELECT * FROM saved_tools WHERE slug='revenue_by_country'")
    assert row["name"] == "Average invoice by country" and json.loads(row["plan"])["metrics"][0]["op"] == "avg"
    assert remembered == ["average invoice by country"]


def test_rename_only_keeps_the_plan(tmp_path):
    svc, store, remembered = _service(tmp_path)
    svc.update_tool(OWNER, "w", "revenue_by_country", name="Sales by country")
    row = store.one("SELECT * FROM saved_tools WHERE slug='revenue_by_country'")
    assert row["name"] == "Sales by country" and json.loads(row["plan"])["metrics"][0]["op"] == "sum"
    assert remembered == []


@pytest.mark.parametrize("change", [
    {"plan": {"table": "customer", "group_by": ["email"], "metrics": [{"op": "count", "column": "*"}]}},  # personal column
    {"plan": {"table": "pg_shadow"}},
    {"name": "!"},
    {"question": ""},
])
def test_bad_edits_are_refused_and_nothing_changes(tmp_path, change):
    svc, store, _ = _service(tmp_path)
    before = store.one("SELECT * FROM saved_tools WHERE slug='revenue_by_country'")
    with pytest.raises(Denied):
        svc.update_tool(OWNER, "w", "revenue_by_country", **change)
    assert store.one("SELECT * FROM saved_tools WHERE slug='revenue_by_country'") == before


def test_only_owners_edit_and_the_tool_must_exist(tmp_path):
    svc, _, _ = _service(tmp_path)
    with pytest.raises(Denied) as e:
        svc.update_tool(ANALYST, "w", "revenue_by_country", name="Mine now")
    assert e.value.code == "owner_only"
    with pytest.raises(Denied) as e:
        svc.update_tool(OWNER, "w", "nope", name="Whatever")
    assert e.value.code == "no_tool"
