"""Workspaces: a connected PostgreSQL database, or a dataset LinkIQ built. Each one is read-only to LinkIQ.

Connecting inspects the schema, withholds personal columns (by name, and by what a sample of the values looks like,
using a GLiNER entity model on Superlinked SIE when it's running), profiles short text columns so the planner can
match "Brazil" to `billing_country`, and stores the URL encrypted (Fernet, key in the state folder).
Tables added to the database later are *unlockable*: an owner shares them explicitly.
"""
from __future__ import annotations

import json
import re
import sqlite3
import time
from pathlib import Path

import psycopg
from cryptography.fernet import Fernet

from .auth import Denied, Who, require
from .profiling import PERSON_ROLES
from .query import is_sqlite, lite_inspect, lite_profile
from .store import Store

SYSTEM = ("pg_catalog", "information_schema", "pg_toast")
PII = re.compile(r"(^|_)(e?mail|email_address|phone|mobile|tel|fax|postal|postal_code|ssn|social_security|passport|"
                 r"national_id|tax_id|address|street|address_line\d?|postcode|post_code|zip|zipcode|birth|dob|"
                 r"date_of_birth|first_name|last_name|full_name|surname|ip|ip_address|iban|account_number|card|"
                 r"card_number|password|secret|token|license_number|" + PERSON_ROLES + r"_?name|username)($|_)", re.I)
MAX_SOURCES = 10
PROFILE_DISTINCT = 6000  # text columns with at most this many values are profiled for filter matching


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")[:30] or "workspace"


def personal(column: str) -> bool:
    return bool(PII.search(column))


def inspect(url: str, schemas: list[str] | None = None) -> dict:
    """Tables and columns the login can see, plus whether it could write (it shouldn't)."""
    if is_sqlite(url):  # a SQLite file (F28): opened read-only
        return lite_inspect(url)
    with psycopg.connect(url, connect_timeout=8) as conn:
        conn.execute("SET TRANSACTION READ ONLY")
        rows = conn.execute(
            "SELECT c.table_schema, c.table_name, c.column_name, c.data_type FROM information_schema.columns c "
            "JOIN information_schema.tables t ON t.table_schema=c.table_schema AND t.table_name=c.table_name "
            "WHERE c.table_schema <> ALL(%s) AND c.table_schema NOT LIKE 'pg_temp%%' AND (%s::text[] IS NULL OR c.table_schema = ANY(%s)) "
            "AND has_table_privilege(quote_ident(c.table_schema)||'.'||quote_ident(c.table_name), 'SELECT') "
            "ORDER BY c.table_schema, c.table_name, c.ordinal_position", (list(SYSTEM), schemas, schemas)).fetchall()
        tables: dict[str, list[dict]] = {}
        for schema, table, column, kind in rows:
            tables.setdefault(f"{schema}.{table}", []).append({"name": column, "type": kind})
        # pg_catalog, not information_schema: constraint_column_usage only lists tables the login *owns*, so a proper
        # read-only login would see no keys at all
        fks = [list(r) for r in conn.execute(
            "SELECT cn.nspname||'.'||cl.relname, a.attname, fn.nspname||'.'||fc.relname, fa.attname "
            "FROM pg_constraint c JOIN pg_class cl ON cl.oid=c.conrelid JOIN pg_namespace cn ON cn.oid=cl.relnamespace "
            "JOIN pg_class fc ON fc.oid=c.confrelid JOIN pg_namespace fn ON fn.oid=fc.relnamespace "
            "CROSS JOIN LATERAL unnest(c.conkey, c.confkey) AS k(col, fcol) "
            "JOIN pg_attribute a ON a.attrelid=c.conrelid AND a.attnum=k.col "
            "JOIN pg_attribute fa ON fa.attrelid=c.confrelid AND fa.attnum=k.fcol "
            "WHERE c.contype='f' ORDER BY 1, 2").fetchall()]
        fks = [f for f in fks if f[0] in tables and f[2] in tables]
        if not fks:  # no declared keys: infer <name>_id -> <name>.<name>_id
            bykey = {cols[0]["name"]: t for t, cols in tables.items() if cols and cols[0]["name"].endswith("_id")}
            fks = [[t, c["name"], bykey[c["name"]], c["name"]] for t, cols in tables.items() for c in cols[1:]
                   if c["name"] in bykey and bykey[c["name"]] != t]
        writable = [t for t in tables if conn.execute(
            "SELECT has_table_privilege(%s,'INSERT') OR has_table_privilege(%s,'UPDATE') OR has_table_privilege(%s,'DELETE')",
            (t, t, t)).fetchone()[0]]
    return {"tables": tables, "writable": writable, "fks": fks}


def hidden(meta: dict, table: str) -> set[str]:
    """Columns whose raw values never leave LinkIQ: withheld (personal) and masked (personal spans inside text)."""
    return set(meta.get("pii", {}).get(table, [])) | set(meta.get("mask", {}).get(table, []))


def profile(url: str, tables: dict, pii: dict, mask: dict | None = None) -> dict:
    """Row counts and, for short text columns, their distinct values (planner filter matching). Withheld and masked
    columns are never profiled: their values would otherwise sit in LinkIQ's store and reach value lookups."""
    if is_sqlite(url):
        return lite_profile(url, tables, pii, mask, PROFILE_DISTINCT)
    out: dict = {"rows": {}, "values": {}}
    with psycopg.connect(url, connect_timeout=8) as conn:
        conn.execute("SET TRANSACTION READ ONLY")
        conn.execute("SET LOCAL statement_timeout = 8000")
        for table, cols in tables.items():
            schema, name = table.split(".", 1)
            rel = psycopg.sql.SQL("{}.{}").format(psycopg.sql.Identifier(schema), psycopg.sql.Identifier(name))
            out["rows"][table] = conn.execute(psycopg.sql.SQL("SELECT count(*) FROM {}").format(rel)).fetchone()[0]
            for c in cols:
                if c["name"] in pii.get(table, []) or c["name"] in (mask or {}).get(table, []) \
                        or c["type"] not in ("text", "character varying", "character"):
                    continue
                ident = psycopg.sql.Identifier(c["name"])
                values = conn.execute(psycopg.sql.SQL("SELECT DISTINCT {} FROM {} WHERE {} IS NOT NULL LIMIT %s").format(
                    ident, rel, ident), (PROFILE_DISTINCT + 1,)).fetchall()
                if 0 < len(values) <= PROFILE_DISTINCT:
                    out["values"].setdefault(table, {})[c["name"]] = sorted(str(v[0]) for v in values)
    return out


class Workspaces:
    def __init__(self, store: Store, state_dir: Path, sie=None):
        self.store, self.sie = store, sie
        key_file = Path(state_dir) / "data.key"
        if not key_file.exists():
            key_file.write_bytes(Fernet.generate_key())
            key_file.chmod(0o600)
        self.fernet = Fernet(key_file.read_bytes())
        self._purge_masked_values()

    def _purge_masked_values(self) -> None:
        """Older versions profiled masked columns: drop those stored values (once; a no-op afterwards)."""
        for row in self.store.all("SELECT id, meta FROM workspaces"):
            meta = json.loads(row["meta"])
            if _strip_masked(meta):
                with self.store.tx() as db:
                    db.execute("UPDATE workspaces SET meta=? WHERE id=?", (json.dumps(meta), row["id"]))

    # --- reading -------------------------------------------------------------------------------------------
    def get(self, ws: str) -> dict:
        row = self.store.one("SELECT * FROM workspaces WHERE id=? AND removed=0", (ws,))
        require(row, 404, "no_workspace", "That workspace doesn't exist (or was removed).")
        return {**row, "meta": json.loads(row["meta"])}

    def url(self, ws: str) -> str:
        """The decrypted connection secret: a postgresql:// URL, or for a system the JSON of its URL and auth."""
        return self.fernet.decrypt(self.get(ws)["url"].encode()).decode()

    def encrypt(self, secret: str) -> str:
        return self.fernet.encrypt(secret.encode()).decode()

    def listing(self, who: Who) -> list[dict]:
        out = []
        for ws, role in who.roles.items():
            w = self.get(ws)
            out.append({"id": ws, "label": w["label"], "kind": w["kind"], "role": role,
                        "tables": len(w["meta"].get("shared", [])), "tools": sum(1 for t in w["meta"].get("tools", []) if t.get("enabled")),
                        "owner": w["owner"] == who.id})
        return sorted(out, key=lambda w: (w["kind"] != "database", w["label"].lower()))

    def columns(self, ws: str) -> dict[str, list[tuple[str, str]]]:
        """Shared tables -> [(column, type)], personal columns included (callers withhold them)."""
        meta = self.get(ws)["meta"]
        return {t: [(c["name"], c["type"]) for c in meta["tables"][t]] for t in meta["shared"]}

    def withheld(self, ws: str) -> dict[str, list[str]]:
        return self.get(ws)["meta"]["pii"]

    def members(self, ws: str) -> list[dict]:
        return self.store.all("SELECT m.email, m.role, m.status, m.created, m.scope, u.name, u.id AS user_id FROM members m "
                              "LEFT JOIN users u ON u.email=m.email WHERE m.workspace=? ORDER BY m.role DESC, m.email", (ws,))

    # --- connecting ------------------------------------------------------------------------------------------
    def connect(self, who: Who, label: str, url: str, kind: str = "database", lineage: dict | None = None,
                schemas: list[str] | None = None, ws_id: str | None = None, file: dict | None = None) -> dict:
        """`file`: a SQLite file LinkIQ stored itself (F28); a sqlite URL is never accepted from a person."""
        require(who.via == "session", 403, "session_only", "Connect databases from the web app.")
        self.check_label(label)
        require(url.startswith(("postgresql://", "postgres://")) or (file and is_sqlite(url)), 422, "invalid_url",
                "Paste a postgresql:// URL.")
        if kind == "database":
            require(self.count_owned(who, "database") < MAX_SOURCES, 409, "too_many", f"Up to {MAX_SOURCES} databases per person.")
        try:
            found = inspect(url, schemas)
        except (psycopg.Error, sqlite3.Error) as exc:
            raise_unreachable(exc)
        require(found["tables"], 422, "no_tables", "That login can't read any tables.")
        pii = {t: [c["name"] for c in cols if personal(c["name"])] for t, cols in found["tables"].items()}
        understood = self._understand(url, found["tables"], pii)
        for t, cols in understood["withhold"].items():
            pii[t] = pii.get(t, []) + cols
        pii = {t: sorted(set(c)) for t, c in pii.items() if c}
        prof = profile(url, found["tables"], pii, understood["mask"])
        meta = {"tables": found["tables"], "shared": sorted(found["tables"]), "pii": pii, "writable": found["writable"], "fks": found["fks"],
                "rows": prof["rows"], "values": prof["values"], "lineage": lineage, "schemas": schemas,
                "types": understood["types"], "mask": understood["mask"], "kinds": understood["kinds"]}
        if file:
            meta |= {"engine": found.get("engine", "sqlite"), "file": file, "views": found.get("views", [])}
        ws = self.create(who, label, kind, url, meta, ws_id)
        self.store.audit(ws, who.id, f"{kind}.connect", tables=len(meta["shared"]), withheld=sum(map(len, pii.values())),
                         writable=len(found["writable"]))
        return {"id": ws, "label": label.strip(), "tables": len(meta["shared"]), "withheld": pii, "masked": meta["mask"],
                "warning": "This login can change data; LinkIQ only reads, but a read-only login is safer." if found["writable"] else None}

    def check_label(self, label: str) -> None:
        require(re.fullmatch(r"[A-Za-z][A-Za-z0-9 _-]{1,39}", label.strip() or ""), 422, "invalid_name",
                "Name it with 2–40 letters, digits, spaces or dashes.")

    def count_owned(self, who: Who, kind: str) -> int:
        return self.store.one("SELECT count(*) n FROM workspaces WHERE owner=? AND kind=? AND removed=0", (who.id, kind))["n"]

    def create(self, who: Who, label: str, kind: str, secret: str, meta: dict, ws_id: str | None = None) -> str:
        """Store a new workspace (secret encrypted) with its creator as the owner."""
        ws = self._free_id(ws_id or slug(label))
        with self.store.tx() as db:
            db.execute("INSERT INTO workspaces VALUES (?,?,?,?,?,?,?,0)", (ws, label.strip(), kind, self.encrypt(secret), who.id,
                                                                           json.dumps(meta), time.time()))
            db.execute("INSERT INTO members (workspace, email, role, invited_by, created, status) VALUES (?,?,?,?,?,'active')",
                       (ws, who.email, "owner", who.id, time.time()))
        who.roles[ws] = "owner"
        return ws

    def save_meta(self, ws: str, meta: dict) -> None:
        with self.store.tx() as db:
            db.execute("UPDATE workspaces SET meta=? WHERE id=?", (json.dumps(meta), ws))

    def _understand(self, url: str, tables: dict, pii: dict) -> dict:
        """Column types (F8) and personal data inside values (F7), with SIE; rules only when SIE is down."""
        from .profiling import analyse
        try:
            return analyse(url, tables, pii, self.sie)
        except (psycopg.Error, sqlite3.Error):
            return {"types": {}, "withhold": {}, "mask": {}, "kinds": {}}

    def _merge_understanding(self, meta: dict, url: str, new: dict) -> None:
        pii = {t: [c["name"] for c in cols if personal(c["name"])] for t, cols in new.items()}
        u = self._understand(url, new, pii)
        for t in new:
            cols = sorted(set(pii.get(t, []) + u["withhold"].get(t, [])))
            if cols:
                meta["pii"][t] = cols
            for key in ("types", "mask", "kinds"):
                if t in u[key]:
                    meta.setdefault(key, {})[t] = u[key][t]

    def mask_values(self, ws: str, table: str, column: str, values: list) -> list:
        """Mask personal spans inside a column LinkIQ marked as 'mixed' (F7). Other columns pass through."""
        if column not in self.get(ws)["meta"].get("mask", {}).get(table, []):
            return values
        from .profiling import mask_text, personal_spans
        texts = [str(v) if v is not None else "" for v in values]
        spans = personal_spans(self.sie, texts)
        return [mask_text(t, sp) if v is not None else None for v, t, sp in zip(values, texts, spans)]

    def _pii_from_values(self, url: str, tables: dict, known: dict) -> dict:
        """Personal data hiding behind a vague column name (`contact`, `notes`): ask GLiNER on a few sample values."""
        if not self.sie or not self.sie.ready():
            return {}
        found: dict[str, list[str]] = {}
        with psycopg.connect(url, connect_timeout=8) as conn:
            conn.execute("SET TRANSACTION READ ONLY")
            conn.execute("SET LOCAL statement_timeout = 5000")
            for table, cols in tables.items():
                schema, name = table.split(".", 1)
                for c in cols:
                    if c["name"] in known.get(table, []) or c["type"] not in ("text", "character varying"):
                        continue
                    ident = psycopg.sql.Identifier(c["name"])
                    sample = [r[0] for r in conn.execute(psycopg.sql.SQL("SELECT {} FROM {}.{} WHERE {} IS NOT NULL LIMIT 5").format(
                        ident, psycopg.sql.Identifier(schema), psycopg.sql.Identifier(name), ident)).fetchall()]
                    if sample and self.sie.looks_personal([str(v) for v in sample]):
                        found.setdefault(table, []).append(c["name"])
        return {t: known.get(t, []) + cols for t, cols in found.items()}

    def _free_id(self, base: str) -> str:
        ws, n = base, 2
        while self.store.one("SELECT 1 FROM workspaces WHERE id=?", (ws,)):
            ws, n = f"{base}_{n}", n + 1
        return ws

    def remove(self, who: Who, ws: str) -> None:
        require(who.owns(ws), 403, "owner_only", "Only the owner can remove it.")
        with self.store.tx() as db:
            db.execute("UPDATE workspaces SET removed=1 WHERE id=?", (ws,))
        self.store.audit(ws, who.id, "workspace.remove")

    # --- unlocking tables added later --------------------------------------------------------------------------
    def unlockable(self, ws: str) -> list[str]:
        w = self.get(ws)
        if w["kind"] != "database":
            return []
        try:
            live = inspect(self.url(ws), w["meta"].get("schemas"))["tables"]
        except (psycopg.Error, sqlite3.Error):
            return []
        return sorted(t for t in live if t not in w["meta"]["shared"])

    def unlock(self, who: Who, ws: str, table: str) -> dict:
        require(who.owns(ws), 403, "owner_only", "Only the owner can share another table.")
        require(table in self.unlockable(ws), 404, "not_unlockable", "That table isn't waiting to be shared.")
        w, url = self.get(ws), self.url(ws)
        cols = inspect(url)["tables"][table]
        meta = w["meta"]
        meta["tables"][table] = cols
        self._merge_understanding(meta, url, {table: cols})
        pii = meta["pii"].get(table, [])
        meta["fks"] = [f for f in inspect(url)["fks"] if f[0] in meta["shared"] + [table] and f[2] in meta["shared"] + [table]]
        meta["shared"] = sorted(meta["shared"] + [table])
        prof = profile(url, {table: cols}, meta["pii"], meta.get("mask"))
        meta["rows"].update(prof["rows"])
        meta["values"].update(prof["values"])
        with self.store.tx() as db:
            db.execute("UPDATE workspaces SET meta=? WHERE id=?", (json.dumps(meta), ws))
        self.store.audit(ws, who.id, "table.unlock", table=table)
        return {"table": table, "withheld": pii}

    def refresh(self, ws: str) -> None:
        """A dataset gained a table (ML prep writes `<table>_ml`): share it. Only for LinkIQ-built datasets."""
        w = self.get(ws)
        if w["kind"] != "dataset":
            return
        url = self.url(ws)
        found = inspect(url, w["meta"].get("schemas"))
        meta = w["meta"]
        new = {t: c for t, c in found["tables"].items() if t not in meta["shared"]}
        if not new:
            return
        for t, cols in new.items():
            meta["tables"][t] = cols
        self._merge_understanding(meta, url, new)
        meta["shared"] = sorted(meta["shared"] + list(new))
        prof = profile(url, new, meta["pii"], meta.get("mask"))
        meta["rows"].update(prof["rows"])
        meta["values"].update(prof["values"])
        with self.store.tx() as db:
            db.execute("UPDATE workspaces SET meta=? WHERE id=?", (json.dumps(meta), ws))

    def reload(self, ws: str) -> dict:
        """Read a workspace's tables again after its data was replaced (a refreshed file, URL or Sheet, F28): columns,
        keys, personal data, column types and profiles are all redone; members, row rules and the id stay."""
        w, url = self.get(ws), self.url(ws)
        found = inspect(url, w["meta"].get("schemas"))
        # tables that appear in the new copy aren't shared on their own: like any new table, an owner unlocks them
        # (members, row rules and alliance agreements that share "every table" would otherwise reach them at once)
        found["tables"] = {t: c for t, c in found["tables"].items() if t in w["meta"]["shared"]}
        found["fks"] = [f for f in found["fks"] if f[0] in found["tables"] and f[2] in found["tables"]]
        require(found["tables"], 422, "no_tables", "The refreshed source has none of the tables shared before.")
        pii = {t: [c["name"] for c in cols if personal(c["name"])] for t, cols in found["tables"].items()}
        understood = self._understand(url, found["tables"], pii)
        for t, cols in understood["withhold"].items():
            pii[t] = pii.get(t, []) + cols
        pii = {t: sorted(set(c)) for t, c in pii.items() if c}
        prof = profile(url, found["tables"], pii, understood["mask"])
        meta = w["meta"] | {"tables": found["tables"], "shared": sorted(found["tables"]), "pii": pii, "fks": found["fks"],
                            "rows": prof["rows"], "values": prof["values"], "types": understood["types"],
                            "mask": understood["mask"], "kinds": understood["kinds"]}
        if "views" in found:  # a database file (F28): its views are read-only tables
            meta["views"] = found["views"]  # all of them: one that waits to be shared is marked once unlocked
        self.save_meta(ws, meta)
        return {"id": ws, "tables": len(meta["shared"]), "withheld": pii, "masked": meta["mask"], "rows": prof["rows"]}

    # --- team ------------------------------------------------------------------------------------------------
    def invite(self, who: Who, ws: str, email: str, role: str) -> dict:
        """A pending membership plus a one-time link. A current member just gets the new role."""
        from .auth import Auth
        require(who.owns(ws), 403, "owner_only", "Only owners can invite people.")
        require(role in ("analyst", "owner"), 422, "invalid_role", "Invite as analyst or owner.")
        email = email.strip().lower()
        require(re.match(r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$", email), 422, "invalid_email", "Use a valid email.")
        current = self.store.one("SELECT status FROM members WHERE workspace=? AND email=?", (ws, email))
        if current and current["status"] == "active":
            with self.store.tx() as db:
                db.execute("UPDATE members SET role=? WHERE workspace=? AND email=?", (role, ws, email))
            self.store.audit(ws, who.id, "member.role", email=email, role=role)
            return {"email": email, "role": role, "status": "active"}
        code, digest = Auth.new_invite_code()
        with self.store.tx() as db:
            db.execute("INSERT INTO members (workspace, email, role, invited_by, created, status, code) VALUES (?,?,?,?,?,'pending',?) "
                       "ON CONFLICT(workspace,email) DO UPDATE SET role=excluded.role, code=excluded.code, status='pending'",
                       (ws, email, role, who.id, time.time(), digest))
        self.store.audit(ws, who.id, "member.invite", email=email, role=role)
        return {"email": email, "role": role, "status": "pending", "code": code}

    def remove_member(self, who: Who, ws: str, email: str) -> None:
        require(who.owns(ws), 403, "owner_only", "Only owners can remove people.")
        require(email != who.email, 422, "self", "You can't remove yourself.")
        with self.store.tx() as db:
            db.execute("DELETE FROM members WHERE workspace=? AND email=?", (ws, email))
        self.store.audit(ws, who.id, "member.remove", email=email)


def _strip_masked(meta: dict) -> bool:
    """Remove stored values of masked columns from a workspace's metadata. True if anything changed."""
    changed = False
    for table, cols in meta.get("mask", {}).items():
        stored = meta.get("values", {}).get(table, {})
        for c in cols:
            if c in stored:
                del stored[c]
                changed = True
    return changed


def raise_unreachable(exc: Exception):
    message = str(exc).strip().splitlines()[0] if str(exc).strip() else type(exc).__name__
    message = re.sub(r"password=\S+|://[^@/]*@", "://…@", message)  # never echo credentials
    raise Denied(422, "unreachable", f"Couldn't connect: {message}")
