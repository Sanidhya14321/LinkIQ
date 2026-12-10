"""Adapters that let the dataset engine (datasets.py) run on LinkIQ's store and workspaces."""
from __future__ import annotations

import time
from contextlib import contextmanager, nullcontext

from .auth import Who, require
from .store import Store
from .workspaces import Workspaces


class Ledger:
    """The tiny slice of a versioned record store the dataset engine needs, on the SQLite `records` table."""

    def __init__(self, store: Store):
        self.store = store
        self.engine = self

    def connect(self):
        return nullcontext(None)

    @contextmanager
    def transaction(self, _space):
        yield None

    def record(self, _conn, _space, kind, id):
        data = self.store.get(kind, id)
        return {"data": data, "version": 0} if data is not None else None

    def put(self, _conn, _space, kind, id, _actor, _correlation, data, expected_version=None):
        self.store.put(kind, id, data)

    def records(self, _space, kind, latest=True, limit=1000):
        return [{"id": i, "data": d} for i, d in self.store.list(kind)[:limit]]


class Settings(dict):
    """`sources.settings[ws]` -> {"label", "pii"}, read live from the workspace table."""

    def __init__(self, ws: Workspaces):
        super().__init__()
        self.ws = ws

    def _row(self, key):
        r = self.ws.store.one("SELECT id FROM workspaces WHERE id=? AND removed=0", (key,))
        if not r:
            return None
        w = self.ws.get(key)
        return {"label": w["label"], "pii": w["meta"]["pii"], "mask": w["meta"].get("mask", {})}

    def __contains__(self, key):
        return self._row(key) is not None

    def __getitem__(self, key):
        found = self._row(key)
        if found is None:
            raise KeyError(key)
        return found

    def get(self, key, default=None):
        found = self._row(key)
        return default if found is None else found


class Sources:
    def __init__(self, ws: Workspaces):
        self.ws = ws
        self.settings = Settings(ws)

    def columns(self, workspace):
        return self.ws.columns(workspace)

    def url(self, workspace):
        return self.ws.url(workspace)

    def mask(self, workspace, table, column, values):
        """Personal spans inside a masked column are masked before any value is copied or exported (F7)."""
        return self.ws.mask_values(workspace, table, column, values)

    def route_id(self, workspace):
        return workspace

    def _who(self, actor) -> Who:
        user = self.ws.store.one("SELECT * FROM users WHERE id=?", (actor,))
        require(user, 401, "signed_out", "Sign in first.")
        return Who(user["id"], user["email"], user["name"], "session", {})

    def register(self, actor, email, name, url, schemas, correlation, dataset=True, workspace=None):
        made = self.ws.connect(self._who(actor), name, url, kind="dataset", schemas=schemas, ws_id=workspace)
        return {"workspace": made["id"], "label": made["label"], "tables": made["tables"], "created_at": time.time()}

    def disconnect(self, workspace, actor, correlation):
        who = self._who(actor)
        who.roles = {workspace: "owner"}
        self.ws.remove(who, workspace)
