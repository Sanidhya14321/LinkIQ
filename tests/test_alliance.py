"""F25: alliances. Sharing agreements are enforced in the compiler; orgs, alliances and shares live in the store."""
import json
import time

import pytest

from linkiq.alliance import Alliances, check_rules, parse_expiry, partner_access
from linkiq.auth import Auth, Denied
from linkiq.query import Policy, compile_plan
from linkiq.store import Store
from tests.test_core import META


def sql(plan, policy):
    c = compile_plan(plan, META, policy)
    return c.query.as_string(None), c


# --- the compiler ------------------------------------------------------------------------------------------------------
def test_view_keeps_only_shared_tables_and_columns():
    p = Policy(tables=["public.invoice", "public.customer"], columns={"public.invoice": ["invoice_id", "billing_country", "total"]})
    v = p.view(META)
    assert v["shared"] == ["public.customer", "public.invoice"] and set(v["tables"]) == set(v["shared"])
    assert set(v["unshared"]["public.invoice"]) == {"customer_id", "invoice_date"}
    assert "email" in v["pii"]["public.customer"]  # personal stays withheld
    assert p.view(v) == v  # idempotent: compile_plan may view an already viewed schema
    with pytest.raises(Denied):
        sql({"table": "public.genre", "metrics": [{"op": "count", "column": "*"}]}, p)  # table not shared


def test_unshared_column_refused_and_left_out_of_listings():
    p = Policy(columns={"public.invoice": ["invoice_id", "billing_country", "total"]})
    with pytest.raises(Denied) as e:
        sql({"table": "public.invoice", "metrics": [{"op": "count", "column": "*"}], "group_by": ["invoice_date"]}, p)
    assert e.value.code == "personal_data" and "isn't shared" in e.value.message
    with pytest.raises(Denied):
        sql({"table": "public.invoice", "metrics": [{"op": "sum", "column": "total"}],
             "filters": [{"column": "customer_id", "op": "=", "value": 3}]}, p)  # no filtering on it either
    q, c = sql({"table": "public.invoice"}, p)
    assert c.columns == ["invoice_id", "billing_country", "total"] and "invoice_date" not in q


def test_aggregate_only_refuses_listings_and_single_row_measures():
    p = Policy(aggregate_only=True)
    for plan in ({"table": "public.invoice"}, {"table": "public.invoice", "columns": ["total"]},
                 {"table": "public.invoice", "group_by": ["billing_country"]},
                 {"table": "public.invoice", "metrics": [{"op": "max", "column": "total"}]}):
        with pytest.raises(Denied) as e:
            sql(plan, p)
        assert e.value.code == "aggregate_only"


def test_aggregate_only_suppresses_small_groups_in_sql():
    p = Policy(aggregate_only=True, k=7)
    q, c = sql({"table": "public.invoice", "metrics": [{"op": "sum", "column": "total"}], "group_by": ["billing_country"]}, p)
    assert "GROUP BY" in q and "HAVING count(*) >= 7" in q and q.index("HAVING") < q.index("ORDER BY")
    q, _ = sql({"table": "public.invoice", "metrics": [{"op": "count", "column": "*"}]}, p)
    assert "HAVING count(*) >= 7" in q  # a total over fewer than k rows is left out too
    assert any("groups under 7 rows" in s for s in c.scope)


def test_share_row_rules_apply_like_member_scope():
    p = Policy([{"table": "public.invoice", "column": "billing_country", "values": ["Brazil"]}], org_name="Acme")
    q, c = sql({"table": "public.invoice_line", "metrics": [{"op": "sum", "column": "unit_price*quantity"}],
                "group_by": ["genre.name"]}, p)
    assert "IN ('Brazil')" in q and "shared by Acme" in c.scope


def test_policy_is_truthy_so_scoped_paths_refuse():
    assert bool(Policy()) and not bool([])


def test_check_rules():
    ok = check_rules(META, {"tables": ["invoice"], "columns": {"invoice": ["total", "billing_country"]}, "aggregate_only": True})
    assert ok["tables"] == ["public.invoice"] and ok["columns"] == {"public.invoice": ["billing_country", "total"]} and ok["k"] == 5
    for bad in ({"columns": {"customer": ["email"]}},  # personal data is never shareable
                {"tables": ["invoice"], "columns": {"genre": ["name"]}},  # columns of a table not shared
                {"tables": ["nope"]}, {"k": 1}, {"rows": [{"table": "invoice", "column": "region", "values": ["x"]}]}):
        with pytest.raises(Denied):
            check_rules(META, bad)
    with pytest.raises(Denied):
        parse_expiry(time.time() - 10)
    assert parse_expiry("2999-01-01") > time.time()


# --- organizations, alliances, shares -----------------------------------------------------------------------------------
class FakeWorkspaces:
    def get(self, ws):
        return {"id": ws, "label": "Chinook", "kind": "database", "meta": META}


@pytest.fixture
def world(tmp_path):
    store = Store(tmp_path / "s.db")
    auth = Auth(store)
    al = Alliances(store, FakeWorkspaces())
    people = {n: auth.signup(n.capitalize(), f"{n}@{n}.com", "long-password") for n in ("acme", "beta", "gamma", "bob")}
    me = {n: auth.who(s) for n, s in people.items()}
    with store.tx() as db:
        db.execute("INSERT INTO workspaces VALUES ('chinook','Chinook','database','x',?,?,0,0)", (me["acme"].id, json.dumps(META)))
        db.execute("INSERT INTO members (workspace, email, role, invited_by, created, status) VALUES "
                   "('chinook','acme@acme.com','owner',?,0,'active')", (me["acme"].id,))
    for n in ("acme", "beta", "gamma"):
        al.create_org(me[n], n.capitalize())
    who = lambda n: auth.who(people[n])  # noqa: E731
    a = al.create_alliance(who("acme"), "Retail Alliance")
    code = al.invite_org(who("acme"), a["id"], "beta@beta.com")["code"]
    with pytest.raises(Denied):
        al.accept(who("gamma"), code)  # the link alone is not enough: it needs the invited email
    al.accept(who("beta"), code)
    return store, auth, al, who, a["id"]


def test_shares_reach_only_alliance_members(world):
    store, auth, al, who, alliance = world
    al.share(who("acme"), {"workspace": "chinook", "alliance": alliance, "tables": ["invoice"], "aggregate_only": True})
    beta, gamma = who("beta"), who("gamma")
    assert beta.roles.get("chinook") == "partner" and isinstance(beta.scopes["chinook"], Policy)
    assert beta.scopes["chinook"].aggregate_only and beta.scopes["chinook"].org_name == "Acme"
    assert "chinook" not in gamma.roles  # not in the alliance
    assert who("acme").roles["chinook"] == "owner"  # the owner's own access is unchanged
    assert al.overview(beta)["incoming"][0]["from"] == "Acme"


def test_org_invite_needs_the_invited_email_and_one_org(world):
    store, auth, al, who, alliance = world
    code = al.invite_member(who("beta"), "bob@bob.com", "member")["code"]
    with pytest.raises(Denied):
        al.accept(who("gamma"), code)
    assert al.accept(who("bob"), code)["kind"] == "org"
    al.share(who("acme"), {"workspace": "chinook", "alliance": alliance})
    assert who("bob").roles.get("chinook") == "partner"  # every member of a partner org gets the share
    with pytest.raises(Denied):
        al.create_org(who("bob"), "Second")  # one org per person
    with pytest.raises(Denied):
        al.create_alliance(who("bob"), "Nope")  # members aren't admins


def test_expiry_revoke_target_and_leaving(world):
    store, auth, al, who, alliance = world
    s = al.share(who("acme"), {"workspace": "chinook", "alliance": alliance, "expires": time.time() + 0.3})
    assert "chinook" in who("beta").roles
    time.sleep(0.4)
    assert "chinook" not in who("beta").roles  # expired
    s = al.share(who("acme"), {"workspace": "chinook", "alliance": alliance})
    al.revoke(who("acme"), s["id"])
    assert "chinook" not in who("beta").roles  # revoked
    code = al.invite_org(who("acme"), alliance, "gamma@gamma.com")["code"]
    al.accept(who("gamma"), code)
    al.share(who("acme"), {"workspace": "chinook", "alliance": alliance, "org": who("gamma").org})
    assert "chinook" in who("gamma").roles and "chinook" not in who("beta").roles  # shared with one org only
    al.remove_org(who("gamma"), alliance, who("gamma").org)
    assert "chinook" not in who("gamma").roles  # left the alliance: its shares stop
    _, _, access = partner_access(store, "gamma@gamma.com")
    assert access == {}


def test_only_owner_admins_share_and_audit(world):
    store, auth, al, who, alliance = world
    with pytest.raises(Denied):
        al.share(who("beta"), {"workspace": "chinook", "alliance": alliance})  # doesn't own it
    with pytest.raises(Denied):
        al.share(who("acme"), {"workspace": "chinook", "alliance": "a_other"})  # not in that alliance
    al.share(who("acme"), {"workspace": "chinook", "alliance": alliance})
    store.audit("chinook", who("beta").id, "ask", "answer", question="revenue by country", rows=3)
    al.bill(who("beta").org, "chinook", "ask", 4, 2.5)
    out = al.audit(who("acme"))
    assert out["events"][0]["org_name"] == "Beta" and out["events"][0]["partner"]
    assert out["by_org"][0]["org_name"] == "Beta" and out["costs"][0]["credits"] == 2.5
    with pytest.raises(Denied):
        al.audit(who("bob"))  # not in an org
