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


# --- totals-only hardening: base rows for k, the differencing guard --------------------------------------------------
def test_k_counts_base_rows_not_joined_rows():
    p = Policy(aggregate_only=True, k=5)
    q, _ = sql({"table": "invoice", "metrics": [{"op": "sum", "column": "invoice_line.quantity"}], "group_by": ["billing_country"]}, p)
    assert 'HAVING count(DISTINCT t0."invoice_id") >= 5' in q  # invoice rows, however many lines each has
    q, _ = sql({"table": "invoice_line", "metrics": [{"op": "sum", "column": "quantity"}], "group_by": ["genre.name"]}, p)
    assert "HAVING count(*) >= 5" in q  # many-to-one joins never repeat a base row


def test_totals_only_filters_name_values_on_dimensions():
    p = Policy(aggregate_only=True, dimensions=["public.invoice.billing_country"])
    total = {"table": "invoice", "metrics": [{"op": "sum", "column": "total"}]}
    for f in ({"column": "billing_country", "op": "!=", "value": "USA"}, {"column": "billing_country", "op": ">", "value": "M"},
              {"column": "billing_country", "op": "contains", "value": "a"}):
        with pytest.raises(Denied) as e:
            sql(total | {"filters": [f]}, p)
        assert e.value.code == "aggregate_only"
    with pytest.raises(Denied):  # not a dimension of this agreement
        sql(total | {"group_by": ["invoice_date"]}, p)
    with pytest.raises(Denied):
        sql(total | {"filters": [{"column": "invoice_date", "op": "year", "value": 2010}]}, p)
    _, c = sql(total | {"filters": [{"column": "billing_country", "op": "in", "value": ["USA", "Brazil"]}],
                        "group_by": ["billing_country"]}, p)
    assert len(c.guards) == 3 and c.k == 5  # cells, the complement of the filter, the hidden remainder
    _, c = sql(total, Policy())
    assert c.guards == []  # only totals-only agreements are guarded


@pytest.fixture
def shop(tmp_path):
    import sqlite3

    from linkiq.query import lite_inspect
    path = tmp_path / "shop.sqlite"
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE sales (id INTEGER PRIMARY KEY, country TEXT, amount REAL)")
    db.executemany("INSERT INTO sales (country, amount) VALUES (?,?)", [("A", 1.0)] * 10 + [("B", 2.0)] * 6 + [("C", 100.0)] * 2)
    db.commit()
    db.close()
    url = f"sqlite://{path}"
    meta = lite_inspect(url)
    meta["shared"] = sorted(meta["tables"])
    return url, meta, path


def test_differencing_guard_on_real_rows(shop):
    import sqlite3

    from linkiq.query import run
    url, meta, path = shop
    p = Policy(aggregate_only=True, k=5)

    def ask(plan):
        return run(url, compile_plan({"table": "sales", "metrics": [{"op": "sum", "column": "amount"}]} | plan, meta, p))

    assert ask({})["rows"][0]["sum_amount"] == 222.0  # the total of 18 rows
    for plan in ({"group_by": ["country"]},  # C (2 rows) is left out, so the total minus A minus B would reveal it
                 {"filters": [{"column": "country", "op": "in", "value": ["A", "B"]}]},  # what it leaves out is C alone
                 {"filters": [{"column": "country", "op": "=", "value": "C"}]}):  # a group of 2 rows
        with pytest.raises(Denied) as e:
            ask(plan)
        assert e.value.code == "small_group", plan
    db = sqlite3.connect(path)
    db.executemany("INSERT INTO sales (country, amount) VALUES (?,?)", [("D", 5.0)] * 3)
    db.commit()
    db.close()
    out = ask({"group_by": ["country"]})  # C and D together are 5 rows: safe to leave out together
    assert {r["country"] for r in out["rows"]} == {"A", "B"}
    assert ask({"filters": [{"column": "country", "op": "in", "value": ["A", "B"]}]})["rows"][0]["sum_amount"] == 22.0
    with pytest.raises(Denied):
        ask({"filters": [{"column": "country", "op": "in", "value": ["A", "D"]}]})  # D alone is 3 rows


# --- overlapping agreements ---------------------------------------------------------------------------------------------
def test_combine_keeps_every_restriction():
    from linkiq.query import combine
    a = Policy([{"table": "public.invoice", "column": "billing_country", "values": ["USA", "Brazil"]}],
               tables=["public.invoice", "public.customer"], columns={"public.invoice": ["invoice_id", "billing_country", "total"]},
               share="s1", org_name="Acme")
    b = Policy([{"table": "public.invoice", "column": "billing_country", "values": ["Brazil"]}], tables=["public.invoice"],
               columns={"public.invoice": ["billing_country", "total", "invoice_date"]}, aggregate_only=True, k=8, share="s2")
    c = combine([a, b])
    assert c.tables == ["public.invoice"] and c.columns["public.invoice"] == ["billing_country", "total"]
    assert len(c) == 2 and c.aggregate_only and c.k == 8 and c.share == "s1+s2"
    q, _ = sql({"table": "invoice", "metrics": [{"op": "sum", "column": "total"}]}, c)
    assert "IN ('USA', 'Brazil')" in q and "IN ('Brazil')" in q  # both row rules hold: only Brazil
    s1 = Policy(tools=["tickets", "stats"], fixed={"tickets": {"region": "EU"}})
    s2 = Policy(tools=["tickets", "stats", "kb"], fixed={"tickets": {"region": "US"}, "stats": {"period": "month"}})
    s = combine([s1, s2])
    assert s.tools == ["stats"] and s.fixed == {"stats": {"period": "month"}}  # region EU and US can't both hold


def test_org_specific_agreement_replaces_alliance_wide(world):
    store, auth, al, who, alliance = world
    al.share(who("acme"), {"workspace": "chinook", "alliance": alliance, "tables": ["invoice", "genre"]})
    al.share(who("acme"), {"workspace": "chinook", "alliance": alliance, "tables": ["invoice", "track"]})
    assert who("beta").scopes["chinook"].tables == ["public.invoice"]  # two alliance-wide agreements: what both share
    al.share(who("acme"), {"workspace": "chinook", "alliance": alliance, "org": who("beta").org, "tables": ["genre"],
                           "aggregate_only": True})
    p = who("beta").scopes["chinook"]
    assert p.tables == ["public.genre"] and p.aggregate_only  # made for Beta: replaces the alliance-wide terms
    al.share(who("acme"), {"workspace": "chinook", "alliance": alliance, "org": who("beta").org, "tables": ["invoice"]})
    assert "chinook" not in who("beta").roles  # Beta's two own agreements share no table in common: nothing is shared


# --- company systems ---------------------------------------------------------------------------------------------------
SYSTEM_META = {"tools": [
    {"name": "list_tickets", "title": "List tickets", "read_only": True, "enabled": True,
     "input_schema": {"type": "object", "properties": {"region": {"type": "string", "enum": ["EU", "US"]}, "status": {"type": "string"}},
                      "required": ["region"]}},
    {"name": "close_ticket", "title": "Close ticket", "read_only": False, "enabled": True,
     "input_schema": {"type": "object", "properties": {"id": {"type": "integer"}}}},
    {"name": "kb", "title": "Search articles", "read_only": True, "enabled": False, "input_schema": {"type": "object"}}],
    "tables": {}, "shared": []}


def test_system_share_rules_and_view():
    from linkiq.alliance import check_system_rules
    ok = check_system_rules(SYSTEM_META, {"tools": ["list_tickets"], "fixed": {"list_tickets": {"region": "EU"}}})
    assert ok == {"tools": ["list_tickets"], "fixed": {"list_tickets": {"region": "EU"}}}
    for bad in ({"tools": ["close_ticket"]},  # changes data: never shareable
                {"tools": ["kb"]}, {"tools": []}, {},  # switched off; nothing named
                {"tools": ["list_tickets"], "fixed": {"list_tickets": {"region": "Mars"}}},  # not in the schema's enum
                {"tools": ["list_tickets"], "fixed": {"list_tickets": {"nope": 1}}}):
        with pytest.raises(Denied):
            check_system_rules(SYSTEM_META, bad)
    v = Policy(tools=["list_tickets"], fixed={"list_tickets": {"region": "EU"}}).system_view(SYSTEM_META)
    assert [t["name"] for t in v["tools"]] == ["list_tickets"]
    assert "region" not in v["tools"][0]["input_schema"]["properties"] and v["tools"][0]["input_schema"]["required"] == []
    assert Policy().system_view(SYSTEM_META)["tools"] == []  # a database agreement shares no tool


def test_systems_call_merges_fixed_arguments_server_side(tmp_path, monkeypatch):
    import linkiq.systems as systems_mod
    from linkiq.auth import Who
    from tests.test_core import NoSIE
    sent = {}

    class Reply:
        type = "application/json"

        def json(self):
            return [{"id": 1, "region": sent.get("region"), "status": sent.get("status")}]

    class Http:
        def request(self, method, url, **kw):
            sent.update(kw.get("params") or {})
            return Reply()

    class WS:
        def get(self, ws):
            meta = json.loads(json.dumps(SYSTEM_META))
            meta["system"] = {"kind": "openapi", "url": "https://helpdesk.example"}
            return {"id": ws, "label": "Helpdesk", "kind": "system", "meta": meta}

        def url(self, ws):
            return json.dumps({"url": "https://helpdesk.example", "auth": {"type": "none"}, "base": "https://helpdesk.example"})

    monkeypatch.setattr(systems_mod, "openapi_request", lambda base, tool, args: ("GET", base + "/tickets", dict(args), None))
    nosie = NoSIE()
    nosie.models = {"pii": "none"}
    sysm = systems_mod.Systems(Store(tmp_path / "s.db"), WS(), nosie, Http())
    partner = Who("u1", "p@beta.com", "P", "session", {"hd": "partner"},
                  {"hd": Policy(tools=["list_tickets"], fixed={"list_tickets": {"region": "EU"}})})
    out = sysm.call(partner, "hd", "list_tickets", {"region": "US", "status": "open"})
    assert sent == {"region": "EU", "status": "open"}  # the partner asked for US: the agreement's EU was sent
    assert out["tool"]["arguments"]["region"] == "EU" and out["tool"]["fixed"] == {"region": "EU"}
    with pytest.raises(Denied) as e:
        sysm.call(partner, "hd", "close_ticket", {"id": 1}, confirmed=True)  # not shared (and it changes data)
    assert e.value.code == "not_shared"


# --- joining without email invitations -----------------------------------------------------------------------------------
def test_join_keys(world):
    store, auth, al, who, alliance = world
    k = al.create_key(who("beta"), {"kind": "org", "max_uses": 1, "domain": "bob.com"})
    assert k["key"].startswith("liq_key_") and not store.one("SELECT 1 FROM join_keys WHERE hash=?", (k["key"],))  # hash only
    carol = auth.who(auth.signup("Carol", "carol@carol.com", "long-password"))
    with pytest.raises(Denied) as e:
        al.use_key(carol, k["key"])
    assert e.value.code == "wrong_domain"  # the key is for @bob.com people
    assert al.use_key(who("bob"), k["key"])["kind"] == "org" and who("bob").org == who("beta").org
    dave = auth.who(auth.signup("Dave", "dave@bob.com", "long-password"))
    with pytest.raises(Denied) as e:
        al.use_key(dave, k["key"])
    assert e.value.code == "key_used_up"
    uses = [r["outcome"] for r in store.all("SELECT outcome FROM key_uses WHERE key=? ORDER BY seq", (k["id"],))]
    assert uses == ["wrong_domain", "ok", "used_up"]  # every attempt is recorded
    with pytest.raises(Denied):
        al.create_key(who("beta"), {"kind": "alliance", "alliance": alliance})  # Beta doesn't run the alliance
    ak = al.create_key(who("acme"), {"kind": "alliance", "alliance": alliance, "max_uses": 3})
    with pytest.raises(Denied) as e:
        al.use_key(dave, ak["key"])  # not an org admin
    assert e.value.code == "org_admin_only"
    assert al.use_key(who("gamma"), ak["key"])["kind"] == "alliance"
    al.share(who("acme"), {"workspace": "chinook", "alliance": alliance})
    assert who("gamma").roles.get("chinook") == "partner"
    al.revoke_key(who("acme"), ak["id"])
    with pytest.raises(Denied) as e:
        al.use_key(who("beta"), ak["key"])
    assert e.value.code == "key_revoked"
    with pytest.raises(Denied):
        al.create_key(who("acme"), {"kind": "org", "expires": time.time() + 200 * 86400})  # at most 90 days


def test_join_key_attempts_are_rate_limited(world):
    store, auth, al, who, alliance = world
    bob = who("bob")
    for _ in range(10):
        with pytest.raises(Denied) as e:
            al.use_key(bob, "liq_key_guess", ip="10.0.0.9")
        assert e.value.code == "no_key"
    with pytest.raises(Denied) as e:
        al.use_key(bob, "liq_key_guess", ip="10.0.0.9")
    assert e.value.status == 429


def test_domains_pending_auto_and_declared_admins(world):
    store, auth, al, who, alliance = world
    out = al.register_org(who("acme"), alliance, {"name": "Delta", "domains": ["delta.io"], "admins": ["boss@delta.io"]})
    with pytest.raises(Denied):
        al.register_org(who("beta"), alliance, {"name": "Echo"})  # only the alliance's admin org registers partners
    with pytest.raises(Denied):
        al.add_domain(who("acme"), alliance, out["id"], "gmail.com")  # anyone can have one
    auth.signup("Boss", "boss@delta.io", "long-password")
    al.claim("boss@delta.io")
    boss = auth.who(auth.login("boss@delta.io", "long-password"))
    assert boss.org == out["id"] and boss.org_role == "admin"  # the declared admin is in at sign-in
    auth.signup("Eve", "eve@delta.io", "long-password")
    assert al.claim("eve@delta.io")["status"] == "requested"  # pending until an org admin approves
    assert auth.who(auth.login("eve@delta.io", "long-password")).org is None
    al.approve(boss, "eve@delta.io")
    assert auth.who(auth.login("eve@delta.io", "long-password")).org == out["id"]
    al.set_join(boss, "delta.io", "auto")
    auth.signup("Fay", "fay@delta.io", "long-password")
    assert al.claim("fay@delta.io")["status"] == "active"
    with pytest.raises(Denied):
        al.set_join(who("beta"), "delta.io", "off")  # another org's domain


def test_operator_config_is_idempotent_and_managed(world, tmp_path, monkeypatch):
    from linkiq.alliance import apply_config, load_config
    store, auth, al, who, alliance = world
    cfg = tmp_path / "alliances.toml"
    cfg.write_text('[[orgs]]\nname = "Zeta"\nadmins = ["ops@zeta.org"]\ndomains = ["zeta.org"]\njoin = "auto"\n\n'
                   '[[orgs]]\nname = "Acme"\n\n[[alliances]]\nname = "Managed Alliance"\nadmin_org = "Zeta"\norgs = ["Zeta", "Acme"]\n')
    monkeypatch.setenv("LINKIQ_ALLIANCE_CONFIG", str(cfg))
    monkeypatch.delenv("LINKIQ_ALLIANCE_JSON", raising=False)
    first = apply_config(store, load_config())
    second = apply_config(store, load_config())
    assert first == second == {"orgs": 2, "admins": 1, "domains": 1, "alliances": 1, "skipped": []}
    assert store.one("SELECT count(*) AS n FROM orgs WHERE name='Zeta'")["n"] == 1
    assert store.one("SELECT count(*) AS n FROM alliances WHERE name='Managed Alliance'")["n"] == 1
    auth.signup("Ops", "ops@zeta.org", "long-password")
    ops = auth.who(auth.login("ops@zeta.org", "long-password"))
    assert ops.org_role == "admin"
    a = next(x for x in al.overview(ops)["alliances"] if x["name"] == "Managed Alliance")
    assert a["managed"] and all(o["managed"] for o in a["orgs"])
    with pytest.raises(Denied) as e:
        al.remove_org(ops, a["id"], who("acme").org)  # managed: change it in the config file
    assert e.value.code == "managed"
    with pytest.raises(Denied):
        al.set_join(ops, "zeta.org", "off")
    auth.signup("New", "new@zeta.org", "long-password")
    assert al.claim("new@zeta.org")["status"] == "active"  # the config's join policy
    monkeypatch.setenv("LINKIQ_ALLIANCE_CONFIG", str(tmp_path / "missing.json"))
    with pytest.raises(FileNotFoundError):
        load_config()  # a configured file that isn't there stops the start, rather than running unmanaged


# --- a question naming something the agreement holds back is refused, never answered with a look-alike ---------------
def test_withheld_names_are_refused_not_substituted():
    from linkiq.service import withheld_message, withheld_named
    p = Policy(tables=["public.invoice", "public.invoice_line", "public.track", "public.genre"],
               columns={"public.invoice": ["invoice_id", "billing_country", "total"]})
    view = p.view(META)
    assert withheld_named("Number of invoices by invoice date", META, view) == ["invoice date"]
    assert withheld_named("Revenue per customer", META, view) == ["customer"]  # a table outside the agreement
    assert withheld_named("Customers by city", META, view) == ["customers", "city"]
    assert withheld_named("Total revenue by billing country", META, view) == []  # all shared
    assert withheld_named("Revenue by genre", META, META) == []  # the owner's own view: nothing held back
    assert "isn't shared with you" in withheld_message(["invoice date"])
