"""Invitations, sign-in rate limits, store migrations and masked values (no database or SIE needed)."""
import json
import sqlite3

import pytest

from linkiq.auth import Auth, Denied, Limiter
from linkiq.store import MIGRATIONS, Store
from linkiq.workspaces import Workspaces, _strip_masked, hidden


def _workspace(store, owner_id, owner_email, ws="w", meta=None):
    with store.tx() as db:
        db.execute("INSERT INTO workspaces VALUES (?,?,?,?,?,?,0,0)", (ws, "W", "database", "x", owner_id, json.dumps(meta or {})))
        db.execute("INSERT INTO members (workspace, email, role, invited_by, created) VALUES (?,?,?,?,0)",
                   (ws, owner_email, "owner", owner_id))


@pytest.fixture
def env(tmp_path):
    store = Store(tmp_path / "s.db")
    auth = Auth(store)
    owner = auth.who(auth.signup("Owner", "owner@example.com", "long-password"))
    _workspace(store, owner.id, owner.email)
    return store, auth, Workspaces(store, tmp_path), auth.who(auth.signup("Owner2", "x@example.com", "long-password"))


def test_an_invite_needs_the_link_and_the_invited_email(env):
    store, auth, ws, _ = env
    owner = auth.who(auth.login("owner@example.com", "long-password"))
    inv = ws.invite(owner, "w", "ana@example.com", "analyst")
    assert inv["status"] == "pending" and inv["code"].startswith("liq_inv_")
    # signing up with the invited email alone grants nothing
    ana = auth.who(auth.signup("Ana", "ana@example.com", "long-password"))
    assert "w" not in ana.roles
    # someone else holding the link can't use it
    mallory = auth.who(auth.signup("Mallory", "mallory@example.com", "long-password"))
    with pytest.raises(Denied) as e:
        auth.accept_invite(mallory, inv["code"])
    assert e.value.code == "wrong_account"
    assert auth.accept_invite(ana, inv["code"])["role"] == "analyst"
    assert auth.who(auth.login("ana@example.com", "long-password")).roles == {"w": "analyst"}
    with pytest.raises(Denied):  # one use only
        auth.accept_invite(ana, inv["code"])
    assert inv["code"] not in (store.path).read_bytes().decode("latin-1")  # only the hash is stored


def test_inviting_a_member_again_only_changes_the_role(env):
    _, auth, ws, _ = env
    owner = auth.who(auth.login("owner@example.com", "long-password"))
    out = ws.invite(owner, "w", "owner@example.com", "owner")
    assert out["status"] == "active" and "code" not in out


def test_sign_in_is_rate_limited(env):
    _, auth, _, _ = env
    for _ in range(10):
        with pytest.raises(Denied) as e:
            auth.login("owner@example.com", "wrong-password", "10.0.0.1")
        assert e.value.code == "bad_login"
    with pytest.raises(Denied) as e:  # even the right password waits now
        auth.login("owner@example.com", "long-password", "10.0.0.1")
    assert e.value.status == 429


def test_limiter_window_expires():
    lim = Limiter(limit=2, window=0)
    lim.fail("k")
    lim.fail("k")
    assert not lim.blocked("k")  # a zero-length window forgets at once


def test_migrations_upgrade_an_old_store(tmp_path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript("""CREATE TABLE users (id TEXT PRIMARY KEY, email TEXT UNIQUE NOT NULL, name TEXT NOT NULL,
        password TEXT NOT NULL, created REAL NOT NULL);
        CREATE TABLE members (workspace TEXT NOT NULL, email TEXT NOT NULL, role TEXT NOT NULL, invited_by TEXT,
        created REAL NOT NULL, PRIMARY KEY (workspace, email));
        INSERT INTO users VALUES ('u1', 'a@x.io', 'A', 'p', 0);
        INSERT INTO members VALUES ('w', 'a@x.io', 'owner', 'u1', 0), ('w', 'never@x.io', 'analyst', 'u1', 0);""")
    conn.commit()
    conn.close()
    store = Store(path)
    assert store.one("PRAGMA user_version")["user_version"] == len(MIGRATIONS)
    status = {r["email"]: r["status"] for r in store.all("SELECT email, status FROM members")}
    assert status == {"a@x.io": "active", "never@x.io": "pending"}  # unsigned-up invites must be re-sent
    Store(path)  # running again is a no-op


def test_masked_columns_are_hidden_and_their_values_purged(tmp_path):
    meta = {"pii": {"t": ["email"]}, "mask": {"t": ["notes"]}, "values": {"t": {"notes": ["mail a@b.co"], "status": ["open"]}}}
    assert hidden(meta, "t") == {"email", "notes"}
    assert _strip_masked(meta) and meta["values"] == {"t": {"status": ["open"]}}
    assert not _strip_masked(meta)
    store = Store(tmp_path / "s.db")
    with store.tx() as db:
        db.execute("INSERT INTO workspaces VALUES ('w','W','database','x','u', ?, 0, 0)",
                   (json.dumps({"mask": {"t": ["notes"]}, "values": {"t": {"notes": ["call +1 415 555 0101"]}}}),))
    Workspaces(store, tmp_path)  # purges on start
    assert "415" not in store.one("SELECT meta FROM workspaces")["meta"]


def test_value_lookups_skip_masked_columns():
    from linkiq.extras import match_values

    class Enc:
        def encode(self, texts, is_query=None):
            import numpy as np
            return np.ones((len(texts), 2), dtype="float32") / 2 ** 0.5

    meta = {"pii": {}, "mask": {"t": ["notes"]}, "values": {"t": {"notes": ["write to ana@example.org"], "status": ["open"]}}}
    assert [v["value"] for v in match_values(Enc(), meta, "ana")] == ["open"]


def test_dataset_copies_and_exports_mask_personal_spans():
    from linkiq.datasets import Datasets
    from linkiq.profiling import mask_text, personal_spans

    class Sources:
        settings = {"w": {"label": "W", "pii": {}, "mask": {"t": ["notes"]}}}

        def mask(self, ws, table, column, values):
            return [mask_text(v, s) for v, s in zip(values, personal_spans(None, values))]

    d = Datasets(Sources(), None, None, url="")
    rows = d._mask_rows("w", "t", ["id", "notes"], [1], [(1, "mail ana@example.org"), (2, "fine")])
    assert rows == [[1, "mail [email]"], [2, "fine"]]
    assert d._masked("w", "t") == {"notes"}


def test_one_hot_columns_stay_unique_when_a_category_is_called_other():
    from linkiq.datasets import onehot_names
    cols, rest = onehot_names("race", ["white", "black", "other"])
    assert [c for _, c in cols] == ["race__white", "race__black", "race__other"] and rest == "race__other_2"


# --- security review of F25-F28 (docs/SECURITY_REVIEW.md) ---------------------------------------------------------------
from tests.test_core import META, NoSIE  # noqa: E402


class _Ws:
    """Just enough of Workspaces for Service: one Chinook-like database."""

    def get(self, ws):
        return {"id": ws, "label": "Chinook", "kind": "database", "meta": META}

    def url(self, ws):
        return None

    def unlockable(self, ws):
        return []

    def mask_values(self, ws, table, column, values):
        return values


def _service(tmp_path):
    from linkiq.service import Service
    tmp_path.mkdir(parents=True, exist_ok=True)
    return Service(Store(tmp_path / "s.db"), _Ws(), NoSIE())


def _partner(**rules):
    from linkiq.auth import Who
    from linkiq.query import Policy
    return Who("u_beta", "beta@beta.com", "Beta", "session", {"w": "partner"}, {"w": Policy(**rules)})


def test_glossary_terms_outside_a_sharing_agreement_stay_hidden(tmp_path):
    from linkiq.auth import Who
    svc = _service(tmp_path)
    svc.glossary.put("w", {"term": "short track", "kind": "filter", "aliases": [],
                           "definition": {"table": "public.track", "column": "milliseconds", "op": "<", "value": 60000}}, "owner", "u")
    svc.glossary.put("w", {"term": "german sales", "kind": "filter", "aliases": [],
                           "definition": {"table": "public.invoice", "column": "billing_country", "op": "=", "value": "Germany"}}, "owner", "u")
    owner = Who("u", "o@o.com", "O", "session", {"w": "owner"})
    assert {e["term"] for e in svc.glossary_list(owner, "w")} >= {"short track", "german sales"}
    seen = {e["term"] for e in svc.glossary_list(_partner(tables=["public.invoice"]), "w")}
    assert "german sales" in seen and "short track" not in seen  # the track table isn't shared
    seen = {e["term"] for e in svc.glossary_list(_partner(columns={"public.invoice": ["invoice_id", "total"]}), "w")}
    assert "german sales" not in seen  # billing_country isn't shared


def test_conversations_close_when_access_ends(tmp_path):
    from linkiq.auth import Who
    svc = _service(tmp_path)
    beta = _partner()
    cid = svc._save_turn(beta, "w", None, "revenue by country", {"kind": "answer", "rows": [{"billing_country": "USA", "x": 1}]})
    assert svc.conversation(beta, cid)["turns"][0]["rows"]
    gone = Who(beta.id, beta.email, beta.name, "session", {}, {})  # the share was revoked
    for call in (lambda: svc.conversation(gone, cid), lambda: svc.summary(gone, cid),
                 lambda: svc.export_conversation(gone, cid, "json")):
        with pytest.raises(Denied) as e:
            call()
        assert e.value.code == "no_access"
    svc.update_conversation(gone, cid, pinned=True)  # tidying up your own history still works
    svc.delete_conversation(gone, cid)


def test_cross_source_conversations_close_when_any_source_is_revoked(tmp_path):
    from linkiq.auth import Who
    svc = _service(tmp_path)
    both = Who("u_beta", "beta@beta.com", "Beta", "session", {"w": "member", "rates": "member"})
    cid = svc._save_turn(both, "w", None, "revenue in euros", {"kind": "answer", "rows": [{"x": 1}], "steps": [
        {"id": "s1", "workspace": "w", "rows": [{"x": 1}]}, {"id": "s2", "workspace": "rates", "rows": [{"rate": 0.9}]}]})
    assert svc.conversation(both, cid)["turns"]
    gone = Who(both.id, both.email, both.name, "session", {"w": "member"})  # access to the rates source was removed
    for call in (lambda: svc.conversation(gone, cid), lambda: svc.summary(gone, cid)):
        with pytest.raises(Denied) as e:
            call()
        assert e.value.code == "no_access"
    svc.delete_conversation(gone, cid)


def test_suggestions_are_not_shared_between_views_of_one_source(tmp_path):
    svc = _service(tmp_path)
    view = _partner(columns={"public.invoice": ["invoice_id", "invoice_date", "total"]}).scopes["w"].view(META)
    owner_view = svc._candidates("w", META)
    partner_view = svc._candidates("w", view)
    assert partner_view == _service(tmp_path / "fresh")._candidates("w", view)  # computed for the view, not cached
    assert not any("billing country" in q for q in partner_view) and any("billing country" in q for q in owner_view)


def test_cross_source_steps_plan_on_the_partners_view(tmp_path):
    from linkiq.orchestrator import Orchestrator, Stop
    from linkiq.planner import Result
    svc = _service(tmp_path)
    seen = {}

    class Spy:
        def plan(self, ws, meta, question, history, unlockable):
            seen["meta"] = meta
            return Result(question=question, refusal="stop here")

    svc.planner = Spy()
    with pytest.raises(Stop):
        Orchestrator(svc)._step(_partner(tables=["public.invoice"]), {"workspace": "w", "question": "revenue", "id": "s1",
                                                                       "label": "Chinook"}, "revenue", {"join"}, None, None)
    assert seen["meta"]["shared"] == ["public.invoice"] and not seen["meta"]["values"].get("public.genre")


def test_csv_exports_neutralise_formulas_in_cells_and_headers():
    from linkiq.service import rows_csv
    out = rows_csv(["=cmd|' /C calc'!A0", "v"], [{"=cmd|' /C calc'!A0": "\t=1+1", "v": "\r@SUM(A1)"}, {"v": "-12.5"}])
    assert out.startswith("'=cmd") and "'\t=1+1" in out and "'\r@SUM" in out and out.rstrip().endswith("-12.5")


def test_xlsx_that_unpacks_too_large_is_refused_before_reading(monkeypatch):
    import io
    import zipfile

    from linkiq import connectors
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("xl/sharedStrings.xml", b"a" * 3_000_000)  # 3 MB of XML in a few KB
    monkeypatch.setattr(connectors, "MAX_XLSX_UNPACKED", 1_000_000)
    with pytest.raises(Denied) as e:
        connectors.xlsx_csv(buf.getvalue())
    assert e.value.status == 413 and len(buf.getvalue()) < 20_000


def test_refreshing_a_file_does_not_share_tables_that_appeared(tmp_path):
    path = tmp_path / "f.sqlite"
    db = sqlite3.connect(path)
    db.executescript("CREATE TABLE sales (id INTEGER PRIMARY KEY, amount NUMERIC); INSERT INTO sales VALUES (1, 2.5);")
    db.commit()
    store = Store(tmp_path / "s.db")
    auth = Auth(store)
    who = auth.who(auth.signup("Owner", "owner@example.com", "long-password"))
    ws = Workspaces(store, tmp_path)
    made = ws.connect(who, "Shop", f"sqlite://{path}", file={"name": "f.sqlite"})
    db.executescript("CREATE TABLE salaries (id INTEGER PRIMARY KEY, pay NUMERIC); INSERT INTO salaries VALUES (1, 9);")
    db.commit()
    db.close()
    ws.reload(made["id"])
    assert ws.get(made["id"])["meta"]["shared"] == ["main.sales"]
    assert ws.unlockable(made["id"]) == ["main.salaries"]  # waits for the owner, like any new table


def _app(tmp_path, monkeypatch):
    import importlib
    monkeypatch.setenv("LINKIQ_STATE", str(tmp_path))
    monkeypatch.setenv("LINKIQ_DATASETS_URL", "")
    monkeypatch.setenv("LINKIQ_SELFTEST", "0")
    return importlib.reload(importlib.import_module("linkiq.app"))


def test_request_bodies_are_capped_before_sign_in(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    app = _app(tmp_path, monkeypatch)
    c = TestClient(app.app)
    big = b'{"email": "' + b"a" * (3 * 1024 * 1024) + b'"}'
    assert c.post("/api/login", content=big, headers={"content-type": "application/json"}).status_code == 413
    chunked = c.post("/api/login", content=iter([big[:10], big[10:]]), headers={"content-type": "application/json"})
    assert chunked.status_code in (400, 413)  # refused while it streams in, never parsed
    assert c.post("/api/login", json={"email": "x@y.com", "password": "nope-nope"}).status_code == 401  # small bodies pass
    assert app.body_limit("/api/sqlite") > app.body_limit("/api/datasets/file") > app.body_limit("/api/login")


def test_only_a_systems_owner_saves_its_rows_as_a_dataset(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    app = _app(tmp_path, monkeypatch)
    ana = TestClient(app.app)
    app.auth.signup("Owner", "owner@example.com", "long-password")
    ana.post("/api/signup", json={"name": "Ana", "email": "ana@example.com", "password": "long-password"})
    uid = app.store.one("SELECT id FROM users WHERE email='owner@example.com'")["id"]
    with app.store.tx() as db:
        db.execute("INSERT INTO workspaces VALUES ('s','Helpdesk','system','x',?,?,0,0)", (uid, json.dumps({"tools": []})))
        db.execute("INSERT INTO members (workspace, email, role, invited_by, created, status) VALUES "
                   "('s','owner@example.com','owner',?,0,'active'), ('s','ana@example.com','analyst',?,0,'active')", (uid, uid))
    r = ana.post("/api/workspaces/s/system/snapshot", json={"tool": "list_tickets", "arguments": {}})
    assert r.status_code == 403 and r.json()["error"]["code"] == "owner_only"


def test_people_by_role_are_personal_and_code_lists_are_not_phone_numbers():
    from linkiq.profiling import regex_hits
    from linkiq.workspaces import personal
    assert all(personal(c) for c in ("host_name", "reviewer_name", "customer_name", "passengername", "username"))
    assert not any(personal(c) for c in ("name", "city_name", "product_name", "airline_name", "country_name"))
    assert regex_hits("320 321 319 738") == [] and regex_hits("CR2 ERJ 319 320 321") == []
    assert [h[2] for h in regex_hits("call +351 912 345 678")] == ["phone number"]
    assert [h[2] for h in regex_hits("at (555) 123 4567 or 555-123-4567")] == ["phone number", "phone number"]
