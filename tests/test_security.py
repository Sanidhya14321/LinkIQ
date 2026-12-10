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
