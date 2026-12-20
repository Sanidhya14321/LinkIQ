"""F30: the shared knowledge base. What LinkIQ knows across every source a person can read, in one place.

  * Links: columns of two different sources that hold the same keys (flights.airports.iata_code and
    stays.cities.airport_code, ISO country codes in four sources). Found from the values profiled at connect, so they
    cost no model call. Only sources the person owns or reads in full count: never a partner's agreement view or a
    member's row-scoped view (their values would leak through the examples).
  * Place facts: a question names a place a tool needs coordinates for ("weather forecast for Lisbon"). The place is
    looked up in the person's own sources, through `query.compile_plan` with their row rules and agreements, and the
    tool's latitude/longitude come from those rows, with the source named in the trace. Several sources that disagree
    by more than half a degree fill nothing (the person is asked).
  * Notes: what people know about a source, a table or a column ("routes are OpenFlights' June 2014 snapshot"),
    shown on the Knowledge page, in answers that read the table and to AI clients over MCP.
"""
from __future__ import annotations

import re
import time
import uuid

from .auth import Who, require

LAT = re.compile(r"^(?:lat|latitude)$", re.I)
LON = re.compile(r"^(?:lon|lng|long|longitude)$", re.I)
MIN_SHARED = 2          # keys two columns must share to be linked
MIN_CONTAINMENT = 0.8   # of the smaller column's keys
MAX_LINKS = 60
MAX_NOTE = 1000


def named(value: str, question: str) -> bool:
    """The question names this value: a code in capitals only as written ("LIS", never the word "for" for FOR),
    a name in any case ("lisbon")."""
    if value.isupper() and len(value) <= 4:
        return bool(re.search(rf"(?<![A-Za-z0-9]){re.escape(value)}(?![A-Za-z0-9])", question))
    return bool(re.search(rf"(?<![a-z0-9]){re.escape(value.lower())}(?![a-z0-9])", question.lower()))


def _columns(meta: dict) -> dict[str, dict[str, str]]:
    return {t: {c["name"]: c["type"] for c in meta.get("tables", {}).get(t, [])} for t in meta.get("shared", [])}


GENERIC = {"id", "name", "code", "key", "no", "public", "main", "ds", "value", "type"}


def _stems(*names: str) -> set[str]:
    out = set()
    for n in names:
        for w in re.split(r"[^a-z0-9]+", n.lower().split(".")[-1]):
            w = re.sub(r"ies$", "y", w)
            w = re.sub(r"(?<=[a-z]{3})s$", "", w)
            if w and w not in GENERIC and not w.startswith("ds_"):
                out.add(w)
    return out


def _related(ta: str, ca: str, tb: str, cb: str) -> bool:
    """Do two columns' names (with their tables) share a word? Needed when they share only a few values."""
    return bool(_stems(ta, ca) & _stems(tb, cb))


class Knowledge:
    def __init__(self, store, workspaces):
        self.store, self.ws = store, workspaces

    # --- which sources count --------------------------------------------------------------------------------------
    def sources(self, who: Who) -> list[dict]:
        """Database and dataset sources the person reads in full: owned, or a member without row rules. Never a
        partner's agreement view or a row-scoped member (F20/F25): links and facts must not widen what they see."""
        out = []
        for ws, role in who.roles.items():
            if role == "partner" or who.scopes.get(ws):
                continue
            try:
                w = self.ws.get(ws)
            except Exception:  # removed meanwhile
                continue
            if w.get("kind") in ("database", "dataset") and w.get("meta", {}).get("shared"):
                out.append({"id": ws, "label": w["label"], "meta": w["meta"], "owner": role == "owner"})
        return sorted(out, key=lambda s: (not s["owner"], s["label"]))

    # --- links ----------------------------------------------------------------------------------------------------
    def links(self, who: Who) -> list[dict]:
        cols = []
        for s in self.sources(who):
            hidden = {t: set(s["meta"].get("pii", {}).get(t, [])) | set(s["meta"].get("mask", {}).get(t, []))
                      for t in s["meta"].get("shared", [])}
            for t, values in (s["meta"].get("values") or {}).items():
                if t not in s["meta"].get("shared", []):
                    continue
                for c, vals in values.items():
                    keys = {str(v).strip().lower() for v in vals if str(v).strip()}
                    if c not in hidden.get(t, set()) and len(keys) >= MIN_SHARED:
                        cols.append((s, t, c, keys, vals))
        out = []
        for i, (sa, ta, ca, ka, va) in enumerate(cols):
            for sb, tb, cb, kb, vb in cols[i + 1:]:
                if sa["id"] == sb["id"]:
                    continue  # inside one source, foreign keys already say it
                shared = ka & kb
                if len(shared) < MIN_SHARED or len(shared) / min(len(ka), len(kb)) < MIN_CONTAINMENT:
                    continue
                if len(shared) < 10 and not _related(ta, ca, tb, cb):
                    continue  # a few short values in common ("AF", "EU": continents and airline codes) prove nothing
                examples = sorted((v for v in va if str(v).strip().lower() in shared), key=str)[:4]
                out.append({"a": {"workspace": sa["id"], "label": sa["label"], "table": ta, "column": ca, "values": len(ka)},
                            "b": {"workspace": sb["id"], "label": sb["label"], "table": tb, "column": cb, "values": len(kb)},
                            "shared": len(shared), "examples": examples,
                            "how": "the same values, profiled at connect (no model call)"})
        out.sort(key=lambda link: (-link["shared"], link["a"]["label"], link["b"]["label"]))
        return out[:MAX_LINKS]

    # --- place facts ----------------------------------------------------------------------------------------------
    def places(self, who: Who, question: str, run_plan) -> dict | None:
        """{"latitude", "longitude", "place", "source"} for a place the question names word for word, from the
        person's sources (`run_plan(ws, plan) -> rows`, which applies their row rules), else None."""
        found = []
        for s in self.sources(who):
            meta = s["meta"]
            for t, cols in _columns(meta).items():
                lat = next((c for c in cols if LAT.match(c)), None)
                lon = next((c for c in cols if LON.match(c)), None)
                if not lat or not lon or {lat, lon} & set(meta.get("pii", {}).get(t, [])):
                    continue
                for c, vals in (meta.get("values") or {}).get(t, {}).items():
                    hits = [v for v in vals if isinstance(v, str) and len(v) >= 3 and named(v, question)]
                    for v in sorted(hits, key=len, reverse=True)[:2]:
                        try:
                            rows = run_plan(s["id"], {"table": t, "columns": [c, lat, lon], "limit": 20,
                                                       "filters": [{"column": c, "op": "=", "value": v}]})
                        except Exception:  # noqa: BLE001 - a source that's down or refuses: no fact from it
                            continue
                        pts = [(float(r[lat]), float(r[lon])) for r in rows if r.get(lat) is not None and r.get(lon) is not None]
                        if not pts or max(p[0] for p in pts) - min(p[0] for p in pts) > 0.25 or \
                                max(p[1] for p in pts) - min(p[1] for p in pts) > 0.25:
                            continue  # nothing, or one name for places far apart ("Paris" in two countries)
                        found.append({"latitude": round(sum(p[0] for p in pts) / len(pts), 4),
                                      "longitude": round(sum(p[1] for p in pts) / len(pts), 4), "place": v,
                                      "source": f"{s['label']} · {t.split('.')[-1]}.{c}", "rows": len(pts)})
        if not found:
            return None
        lat0, lon0 = found[0]["latitude"], found[0]["longitude"]
        if any(abs(f["latitude"] - lat0) > 0.5 or abs(f["longitude"] - lon0) > 0.5 for f in found):
            return None  # the sources disagree: ask, don't pick
        return found[0] | {"agree": len(found)}

    # --- notes ----------------------------------------------------------------------------------------------------
    def notes(self, who: Who, ws: str | None = None) -> list[dict]:
        rows = self.store.all("SELECT n.*, u.name AS author FROM knowledge_notes n LEFT JOIN users u ON u.id=n.user_id "
                              "ORDER BY n.created DESC")
        return [dict(r) for r in rows if who.can_read(r["ws"]) and (ws is None or r["ws"] == ws)]

    def add_note(self, who: Who, ws: str, text: str, table: str | None = None, column: str | None = None) -> dict:
        require(who.can_read(ws), 403, "no_access", "You don't have access to that source.")
        require(who.via == "session", 403, "session_only", "Notes are written in the app, not with a token.")
        text = " ".join(str(text or "").split())
        require(0 < len(text) <= MAX_NOTE, 422, "invalid_note", f"A note is 1 to {MAX_NOTE} characters.")
        w = self.ws.get(ws)
        if table:
            require(table in (w.get("meta") or {}).get("shared", []) or w.get("kind") == "system", 422, "unknown_table",
                    "That table isn't in the source.")
        note = {"id": uuid.uuid4().hex[:12], "user_id": who.id, "ws": ws, "tbl": table, "col": column, "text": text,
                "created": time.time()}
        with self.store.tx() as db:
            db.execute("INSERT INTO knowledge_notes VALUES (:id,:user_id,:ws,:tbl,:col,:text,:created)", note)
        return note

    def delete_note(self, who: Who, note: str) -> None:
        row = self.store.one("SELECT * FROM knowledge_notes WHERE id=?", (note,))
        require(row and who.can_read(row["ws"]), 404, "no_note", "No such note.")
        require(row["user_id"] == who.id or who.owns(row["ws"]), 403, "not_yours", "Only its author or the source's owner can remove a note.")
        with self.store.tx() as db:
            db.execute("DELETE FROM knowledge_notes WHERE id=?", (note,))

    def for_tables(self, who: Who, ws: str, tables: list[str]) -> list[dict]:
        """Notes on a source or on the tables an answer read: shown with the answer."""
        short = {t.split(".")[-1] for t in tables} | set(tables)
        return [{"text": n["text"], "table": n["tbl"], "author": n["author"]} for n in self.notes(who, ws)
                if not n["tbl"] or n["tbl"] in short]

    def graph(self, who: Who) -> dict:
        """F45: every source this person reads as a node (kind, what it offers: tables or tools) and the value links
        between them as edges. Names and counts only, never values; a partner's node shows only what its agreement does."""
        from .query import Policy
        nodes = []
        for ws, role in who.roles.items():
            try:
                w = self.ws.get(ws)
            except Exception:  # removed meanwhile
                continue
            meta, scope = w.get("meta") or {}, who.scopes.get(ws)
            if isinstance(scope, Policy):
                meta = scope.system_view(meta) if w["kind"] == "system" else scope.view(meta)
            node = {"id": ws, "label": w["label"], "kind": w["kind"], "role": role,
                    "engine": (meta.get("system") or {}).get("kind") or meta.get("engine") or ("postgres" if w["kind"] == "database" else w["kind"])}
            if w["kind"] == "system":
                node["tools"] = [{"title": t.get("title") or t.get("name"), "read_only": bool(t.get("read_only"))}
                                 for t in meta.get("tools", []) if t.get("enabled")]
            else:
                hidden = {t: set(meta.get("pii", {}).get(t, [])) | set(meta.get("mask", {}).get(t, [])) for t in meta.get("shared", [])}
                node["tables"] = [{"name": t.split(".", 1)[-1], "columns": len(meta.get("tables", {}).get(t, [])),
                                   "protected": len(hidden.get(t, ())), "rows": (meta.get("rows") or {}).get(t)}
                                  for t in meta.get("shared", [])]
            nodes.append(node)
        return {"nodes": sorted(nodes, key=lambda n: (n["kind"], n["label"])), "links": self.links(who)}

    def overview(self, who: Who) -> dict:
        return {"links": self.links(who), "notes": self.notes(who),
                "sources": [{"id": s["id"], "label": s["label"]} for s in self.sources(who)]}
