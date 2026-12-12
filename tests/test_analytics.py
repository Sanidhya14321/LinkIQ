"""Deterministic usage analytics: real turns only, private by role, no model calls."""
import json
import time
from types import SimpleNamespace

import pytest

from linkiq.auth import Denied, Who
from linkiq.service import Service
from linkiq.store import Store


def _turn(store, cid, turn_id, kind, created, *, planner="rules", ms=120, sources=None):
    response = {"kind": kind, "planner": planner, "ms": ms,
                "sources": [{"table": s, "rows": 3} for s in (sources or [])]}
    with store.tx() as db:
        db.execute("INSERT INTO turns VALUES (?,?,?,?,?)", (turn_id, cid, "question", json.dumps(response), created))


def test_analytics_counts_real_turns_and_scopes_them_by_role(tmp_path):
    store = Store(tmp_path / "s.db")
    now = time.time()
    owner = Who("u_owner", "owner@example.com", "Owner", "session", {"w": "owner"})
    analyst = Who("u_analyst", "analyst@example.com", "Analyst", "session", {"w": "analyst"})
    with store.tx() as db:
        db.execute("INSERT INTO workspaces VALUES ('w','Sales','database','',?,'{}',?,0)", (owner.id, now))
        db.execute("INSERT INTO conversations VALUES ('c1','u_owner','w','Mine',0,?,?)", (now, now))
        db.execute("INSERT INTO conversations VALUES ('c2','u_analyst','w','Theirs',0,?,?)", (now, now))
        db.execute("INSERT INTO conversations VALUES ('c3','u_other','w','Other',0,?,?)", (now, now))
    _turn(store, "c1", "t1", "answer", now - 60, ms=100, sources=["public.invoice", "public.customer"])
    _turn(store, "c2", "t2", "answer", now - 120, planner="memory", ms=300, sources=["public.invoice"])
    _turn(store, "c3", "t3", "answer", now - 180, ms=900, sources=["private.other"])
    _turn(store, "c2", "t4", "clarify", now - 240)
    _turn(store, "c2", "t5", "refusal", now - 8 * 86400)  # outside the 7-day window
    store.audit("w", owner.id, "ask", "answer")
    store.audit("w", analyst.id, "search")
    store.audit("w", analyst.id, "ask", "clarify")
    svc = SimpleNamespace(store=store)

    all_stats = Service.analytics(svc, owner, "w", 7)
    assert all_stats["scope"] == "workspace"
    assert all_stats["totals"]["questions"] == 4
    assert all_stats["totals"]["answered"] == 3
    assert all_stats["totals"]["asked_back"] == 1
    assert all_stats["totals"]["answer_rate"] == 75
    assert all_stats["totals"]["median_ms"] == 300
    assert all_stats["totals"]["p95_ms"] == 900
    assert sum(d["questions"] for d in all_stats["daily"]) == 4
    assert len(all_stats["daily"]) == 7
    assert {s["label"]: s["value"] for s in all_stats["sources"]} == {"public.invoice": 2, "public.customer": 1, "private.other": 1}
    assert {p["label"] for p in all_stats["planners"]} == {"rules", "memory"}
    assert {a["label"] for a in all_stats["actions"]} == {"ask", "search"}

    own = Service.analytics(svc, analyst, "w", 7)
    assert own["scope"] == "personal"
    assert own["totals"]["questions"] == 2  # another person's conversation never leaks in
    assert own["totals"]["answered"] == 1
    assert own["totals"]["asked_back"] == 1
    assert {a["label"] for a in own["actions"]} == {"search", "ask"}
    assert all(s["label"] != "private.other" for s in own["sources"])

    with pytest.raises(Denied):
        Service.analytics(svc, analyst, "w", 3)
    with pytest.raises(Denied):
        Service.analytics(svc, Who("x", "x@x.com", "X", "session"), "w", 14)