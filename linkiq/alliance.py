"""Alliances (F25): allied companies share one LinkIQ, each owning its sources and deciding what it shares.

    organization   a company: members with an org role (admin | member); a person is active in one org at most
    org source     a workspace the org owns (its per-person owner stays, for everything else in LinkIQ)
    alliance       a group of orgs. The org that creates it is its admin org; that org's admins are alliance admins
    share          a sharing agreement on one org source, with the whole alliance or one org in it. For a database or
                   dataset: which tables, which columns (the rest withheld), row rules, aggregate_only (totals and
                   groups of at least k rows, no listings, filters only by named values on the agreement's
                   dimensions) and an optional expiry. For a company system: which read-only tools, and argument
                   values LinkIQ always sends (region=EU), whatever the partner asks for

Joining, four ways (each audited):
    email invitation   a one-time link, accepted only when signed in as the invited email (liq_org_…, liq_ally_…)
    join key           liq_key_…: made by an org admin (joins that org as a member) or an alliance admin (another
                       org's admin pastes it to bring that org in). Shown once, stored as SHA-256, with an expiry, a
                       use limit and an optional email domain; revocable; every use (and refusal) in key_uses;
                       attempts rate limited per person and per address
    email domain       an alliance admin registers a partner org's verified domains; people signing in with one join
                       that org, pending until an org admin approves, or at once if the org's admins chose auto
    operator config    LINKIQ_ALLIANCE_CONFIG (a JSON or TOML file) and/or LINKIQ_ALLIANCE_JSON declare orgs, admin
                       emails, domains and alliances; applied idempotently at startup and marked managed (read-only
                       in the app)

Overlapping agreements on one source for one org: the agreements made for that org replace the alliance-wide ones
(the owner chose that org's terms on purpose); several at the same level are combined by `query.combine`, which keeps
every restriction of every one (the intersection). Never the union: an agreement can only take away.

Shares become `query.Policy` scopes in `Auth.who` (role `partner`), so the compiler enforces them on every path that
applies row rules, and paths that can't (search, value lookups, table export, join suggestions) refuse. System shares
are enforced in `Systems.call`. No model is involved anywhere here. Every change is audited; an org admin sees who,
from which org, queried its sources, and the SIE cost per org (billed per request by the app's middleware).
"""
from __future__ import annotations

import contextvars
import datetime as dt
import hashlib
import json
import logging
import os
import re
import secrets
import time
import tomllib
import uuid
from pathlib import Path

import jsonschema

from .auth import Denied, Limiter, Who, require
from .query import Policy, Schema, combine
from .store import Store

log = logging.getLogger("linkiq")
EMAIL = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,190}\.[A-Za-z]{2,}$")
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9 &.,'_-]{1,59}")
DOMAIN = re.compile(r"^(?=.{4,190}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
# Anyone can have an address at these: they never identify a company, so they can't be an org's domain.
PUBLIC_MAIL = {"gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "live.com", "msn.com", "yahoo.com", "ymail.com",
               "icloud.com", "me.com", "mac.com", "aol.com", "proton.me", "protonmail.com", "gmx.com", "gmx.net", "mail.com",
               "yandex.com", "zoho.com", "fastmail.com", "hey.com", "qq.com", "163.com", "example.com"}
JOIN_POLICIES = ("off", "pending", "auto")
SHAREABLE = ("database", "dataset", "system")
QUERY_ACTIONS = ("ask", "query", "export.answer", "export", "search", "system.call")
KEY_DAYS, KEY_MAX_DAYS, KEY_MAX_USES = 7, 90, 500
KEY_ATTEMPTS = int(os.environ.get("LINKIQ_KEY_ATTEMPTS", "10"))  # failed key uses per person and per address, 15 min
# Per request: the org to bill SIE calls to and the source asked (set by the app's identity dependency).
BILL: contextvars.ContextVar[dict | None] = contextvars.ContextVar("linkiq_bill", default=None)


def _digest(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


def _code(kind: str) -> tuple[str, str]:
    code = f"liq_{kind}_" + secrets.token_urlsafe(24)
    return code, _digest(code)


def domain_of(email: str) -> str:
    return email.rsplit("@", 1)[-1].lower()


def check_domain(domain: str) -> str:
    domain = (domain or "").strip().lower().lstrip("@")
    require(DOMAIN.match(domain), 422, "invalid_domain", "Use a domain like partner-company.com.")
    require(domain not in PUBLIC_MAIL, 422, "public_domain",
            f"Anyone can have an address at {domain}, so it can't identify an organization.")
    return domain


def org_of(store: Store, email: str) -> dict | None:
    return store.one("SELECT o.id, o.name, m.role, o.managed FROM org_members m JOIN orgs o ON o.id=m.org "
                     "WHERE m.email=? AND m.status='active'", (email,))


def partner_access(store: Store, email: str) -> tuple[str | None, str | None, dict[str, Policy]]:
    """(org, org role, {workspace: Policy}) for one person. A share counts while it is not revoked or expired, both
    orgs are still in its alliance, the owning org still owns the source and the source still exists.

    Several shares of one source: the ones made for this org replace the alliance-wide ones; the shares at that
    level are combined so that every restriction of every one applies (`query.combine`)."""
    me = org_of(store, email)
    if not me:
        return None, None, {}
    rows = store.all(
        "SELECT s.id, s.workspace, s.org, s.target_org, s.rules, o.name AS org_name FROM shares s "
        "JOIN alliance_orgs mine ON mine.alliance=s.alliance AND mine.org=? "
        "JOIN alliance_orgs theirs ON theirs.alliance=s.alliance AND theirs.org=s.org "
        "JOIN org_sources src ON src.workspace=s.workspace AND src.org=s.org "
        "JOIN workspaces w ON w.id=s.workspace AND w.removed=0 JOIN orgs o ON o.id=s.org "
        "WHERE s.revoked=0 AND s.org<>? AND (s.target_org IS NULL OR s.target_org=?) AND (s.expires IS NULL OR s.expires>?) "
        "ORDER BY s.created", (me["id"], me["id"], me["id"], time.time()))
    by_ws: dict[str, dict[bool, list]] = {}
    for r in rows:
        by_ws.setdefault(r["workspace"], {True: [], False: []})[r["target_org"] is not None].append(r)
    out: dict[str, Policy] = {}
    for ws, levels in by_ws.items():
        chosen = levels[True] or levels[False]
        p = combine([policy_of(json.loads(r["rules"]), r["id"], r["org"], r["org_name"]) for r in chosen])
        if p.tables == [] or p.tools == []:
            continue  # the agreements have nothing in common: nothing is shared
        out[ws] = p
    return me["id"], me["role"], out


def policy_of(rules: dict, share: str = "", org: str = "", org_name: str = "") -> Policy:
    return Policy(rules.get("rows"), rules.get("tables"), rules.get("columns"), rules.get("aggregate_only"),
                  rules.get("k", 5), share, org, org_name, rules.get("dimensions"),
                  rules.get("tools") if "tools" in rules else None, rules.get("fixed"))


def check_rules(meta: dict, data: dict) -> dict:
    """A sharing agreement on a database or dataset, checked against the workspace:
    {tables, columns, rows, aggregate_only, k, dimensions}."""
    sch = Schema(meta)
    tables = data.get("tables")
    if tables in (None, [], ""):
        tables = None
    else:
        require(isinstance(tables, list) and len(tables) <= 200, 422, "invalid_share", "tables: a list of shared tables.")
        tables = sorted({sch.table(str(t)) for t in tables})
    columns = data.get("columns") or {}
    require(isinstance(columns, dict), 422, "invalid_share", "columns: {table: [column, ...]}.")
    clean_cols = {}
    for t, cols in columns.items():
        t = sch.table(str(t))
        require(tables is None or t in tables, 422, "invalid_share", f"{t} isn't one of the shared tables.")
        require(isinstance(cols, list) and cols, 422, "invalid_share", f"columns of {t}: a non-empty list.")
        for c in cols:
            require(c in sch.tables[t], 422, "invalid_share", f"{t} has no column {c!r}.")
            require(c not in sch.pii.get(t, set()), 422, "invalid_share",
                    f"{t}.{c} is personal data: LinkIQ withholds it from everyone, so it can't be shared.")
        clean_cols[t] = sorted(set(map(str, cols)))
    rows = data.get("rows") or []
    require(isinstance(rows, list) and len(rows) <= 10, 422, "invalid_share", "rows: up to 10 rules.")
    clean_rows = []
    for r in rows:
        require(isinstance(r, dict), 422, "invalid_share", "Each row rule is {table, column, values}.")
        t = sch.table(str(r.get("table") or ""))
        require(tables is None or t in tables, 422, "invalid_share", f"Row rule on {t}, which isn't shared.")
        require(r.get("column") in sch.tables[t], 422, "invalid_share", f"{t} has no column {r.get('column')!r}.")
        vals = r.get("values")
        require(isinstance(vals, list) and 0 < len(vals) <= 50 and all(isinstance(v, (str, int, float)) for v in vals),
                422, "invalid_share", "values: a list of 1–50 plain values.")
        clean_rows.append({"table": t, "column": str(r["column"]), "values": vals})
    k = data.get("k", 5)
    require(isinstance(k, int) and not isinstance(k, bool) and 2 <= k <= 1000, 422, "invalid_share", "k: a whole number, 2–1000.")
    dims = data.get("dimensions")
    if dims in (None, ""):
        dims = None
    else:  # totals only: the columns partners may group and filter by, "table.column"
        require(isinstance(dims, list) and len(dims) <= 50, 422, "invalid_share", "dimensions: a list of table.column.")
        clean = set()
        for d in dims:
            parts = str(d).split(".")
            require(len(parts) >= 2, 422, "invalid_share", f"{d!r}: write it as table.column.")
            t, c = sch.table(".".join(parts[:-1])), parts[-1]
            require(tables is None or t in tables, 422, "invalid_share", f"Dimension on {t}, which isn't shared.")
            require(c in sch.tables[t] and c not in sch.pii.get(t, set()), 422, "invalid_share", f"{t} has no shared column {c!r}.")
            require(t not in clean_cols or c in clean_cols[t], 422, "invalid_share", f"{t}.{c} isn't one of the shared columns.")
            clean.add(f"{t}.{c}")
        dims = sorted(clean)
    out = {"tables": tables, "columns": clean_cols, "rows": clean_rows, "aggregate_only": bool(data.get("aggregate_only")),
           "k": k, "dimensions": dims}
    require(policy_of(out).view(meta)["shared"], 422, "invalid_share", "That shares no table.")
    return out


def check_system_rules(meta: dict, data: dict) -> dict:
    """A sharing agreement on a company system: {tools: [name, ...], fixed: {tool: {argument: value}}}. Only enabled
    read-only tools can be shared; tools that may change data never are. A fixed value must fit the tool's schema."""
    by_name = {t["name"]: t for t in meta.get("tools", [])}
    tools = data.get("tools")
    require(isinstance(tools, list) and 0 < len(tools) <= 100, 422, "invalid_share",
            "tools: name the read-only tools to share (a system is never shared whole).")
    clean = []
    for name in tools:
        t = by_name.get(str(name))
        require(t, 422, "invalid_share", f"The system has no tool {name!r}.")
        require(t.get("read_only"), 422, "not_shareable",
                f"{t.get('title') or name} may change data, so it can never be shared with another organization.")
        require(t.get("enabled"), 422, "invalid_share", f"Switch {t.get('title') or name} on first.")
        clean.append(t["name"])
    fixed = data.get("fixed") or {}
    require(isinstance(fixed, dict), 422, "invalid_share", "fixed: {tool: {argument: value}}.")
    clean_fixed: dict[str, dict] = {}
    for name, args in fixed.items():
        require(name in clean, 422, "invalid_share", f"Fixed values for {name!r}, which isn't shared.")
        require(isinstance(args, dict) and 0 < len(args) <= 20, 422, "invalid_share", f"fixed values of {name}: {{argument: value}}.")
        props = (by_name[name].get("input_schema") or {}).get("properties") or {}
        for arg, value in args.items():
            require(arg in props, 422, "invalid_share", f"{name} has no input {arg!r}.")
            require(isinstance(value, (str, int, float, bool)), 422, "invalid_share", f"{name}.{arg}: a plain value.")
            try:
                jsonschema.validate(value, props[arg] if isinstance(props[arg], dict) else {})
            except jsonschema.ValidationError as exc:
                raise Denied(422, "invalid_share", f"{name}.{arg}: {exc.message[:160]}") from None
            except jsonschema.SchemaError:
                pass  # the system's own schema is broken: the system judges the value
        clean_fixed[name] = {str(a): v for a, v in args.items()}
    return {"tools": sorted(set(clean)), "fixed": clean_fixed}


def parse_expiry(value, limit_days: float | None = None) -> float | None:
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        when = float(value)
    else:
        try:
            parsed = dt.datetime.fromisoformat(str(value))
        except ValueError:
            require(False, 422, "invalid_expiry", "expires: a date (2027-03-31), a date and time, or epoch seconds.")
        when = (parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.UTC)).timestamp()
    require(when > time.time(), 422, "invalid_expiry", "The expiry is already past.")
    if limit_days:
        require(when <= time.time() + limit_days * 86400, 422, "invalid_expiry", f"Keys last at most {limit_days:g} days.")
    return when


class _Refused(Exception):
    pass


class Alliances:
    def __init__(self, store: Store, workspaces):
        self.store, self.ws = store, workspaces
        self.limiter = Limiter(limit=KEY_ATTEMPTS)  # failed join-key attempts, per person and per address

    # --- organizations ----------------------------------------------------------------------------------------------
    def _admin(self, who: Who) -> dict:
        require(who.via == "session", 403, "session_only", "Manage your organization from the web app.")
        me = org_of(self.store, who.email)
        require(me, 404, "no_org", "You aren't in an organization yet. Create one first.")
        require(me["role"] == "admin", 403, "org_admin_only", "Only your organization's admins can do that.")
        return me

    def create_org(self, who: Who, name: str) -> dict:
        require(who.via == "session", 403, "session_only", "Create an organization from the web app.")
        name = (name or "").strip()
        require(NAME.fullmatch(name), 422, "invalid_name", "Name it with 2–60 letters, digits, spaces or & . , ' - _.")
        require(not org_of(self.store, who.email), 409, "has_org", "You're already in an organization.")
        require(not self.store.one("SELECT 1 FROM orgs WHERE name=?", (name,)), 409, "name_taken", "An organization has that name.")
        oid, now = "o_" + uuid.uuid4().hex[:12], time.time()
        with self.store.tx() as db:
            db.execute("INSERT INTO orgs (id, name, created_by, created) VALUES (?,?,?,?)", (oid, name, who.id, now))
            db.execute("INSERT INTO org_members (org, email, role, status, invited_by, created) VALUES (?,?,'admin','active',?,?)",
                       (oid, who.email, who.id, now))
        self.store.audit(None, who.id, "org.create", org=oid, name=name)
        return {"id": oid, "name": name, "role": "admin"}

    def _not_managed_member(self, org: str, email: str) -> None:
        row = self.store.one("SELECT managed FROM org_members WHERE org=? AND email=?", (org, email))
        require(not (row and row["managed"]), 409, "managed",
                "Your operator's configuration sets this person's role. Change it there.")

    def invite_member(self, who: Who, email: str, role: str) -> dict:
        me = self._admin(who)
        email = (email or "").strip().lower()
        require(EMAIL.match(email), 422, "invalid_email", "Use a valid email.")
        require(role in ("admin", "member"), 422, "invalid_role", "Invite as admin or member.")
        current = self.store.one("SELECT status FROM org_members WHERE org=? AND email=?", (me["id"], email))
        if current and current["status"] == "active":
            require(email != who.email, 422, "self", "You can't change your own role.")
            self._not_managed_member(me["id"], email)
            with self.store.tx() as db:
                db.execute("UPDATE org_members SET role=? WHERE org=? AND email=?", (role, me["id"], email))
            self.store.audit(None, who.id, "org.role", org=me["id"], email=email, role=role)
            return {"email": email, "role": role, "status": "active"}
        code, digest = _code("org")
        with self.store.tx() as db:
            db.execute("INSERT INTO org_members (org, email, role, status, code, invited_by, created) VALUES (?,?,?,'pending',?,?,?) "
                       "ON CONFLICT(org, email) DO UPDATE SET role=excluded.role, code=excluded.code, status='pending'",
                       (me["id"], email, role, digest, who.id, time.time()))
        self.store.audit(None, who.id, "org.invite", org=me["id"], email=email, role=role)
        return {"email": email, "role": role, "status": "pending", "code": code}

    def remove_member(self, who: Who, email: str) -> None:
        me = self._admin(who)
        email = (email or "").strip().lower()
        require(email != who.email, 422, "self", "You can't remove yourself.")
        self._not_managed_member(me["id"], email)
        with self.store.tx() as db:
            db.execute("DELETE FROM org_members WHERE org=? AND email=?", (me["id"], email))
        self.store.audit(None, who.id, "org.remove", org=me["id"], email=email)

    def approve(self, who: Who, email: str) -> dict:
        """An org admin lets in someone who asked to join through the org's email domain."""
        me = self._admin(who)
        email = (email or "").strip().lower()
        row = self.store.one("SELECT role FROM org_members WHERE org=? AND email=? AND status='requested'", (me["id"], email))
        require(row, 404, "no_request", "That person hasn't asked to join.")
        require(not org_of(self.store, email), 409, "has_org", "That person is already in an organization.")
        with self.store.tx() as db:
            db.execute("UPDATE org_members SET status='active' WHERE org=? AND email=?", (me["id"], email))
        self.store.audit(None, who.id, "org.approve", org=me["id"], email=email)
        return {"email": email, "role": row["role"], "status": "active"}

    def accept(self, who: Who, code: str) -> dict:
        """A one-time link: joining an org (liq_org_…) or bringing your org into an alliance (liq_ally_…). Only the
        person signed in with the invited email can use it."""
        require(who.via == "session", 403, "session_only", "Accept invitations in the web app.")
        code = code or ""
        if code.startswith("liq_org_"):
            row = self.store.one("SELECT m.org, m.email, m.role, o.name FROM org_members m JOIN orgs o ON o.id=m.org "
                                 "WHERE m.code=? AND m.status='pending'", (_digest(code),))
            require(row, 404, "no_invite", "That invitation isn't valid any more. Ask for a new link.")
            require(row["email"] == who.email, 403, "wrong_account",
                    "This invitation is for another email address. Sign in as that person to accept it.")
            require(not org_of(self.store, who.email), 409, "has_org", "You're already in an organization. Leave it first.")
            with self.store.tx() as db:
                db.execute("UPDATE org_members SET status='active', code=NULL WHERE org=? AND email=?", (row["org"], row["email"]))
            self.store.audit(None, who.id, "org.accept", org=row["org"], role=row["role"])
            return {"kind": "org", "org": row["org"], "label": row["name"], "role": row["role"]}
        row = self.store.one("SELECT i.alliance, i.email, a.name FROM alliance_invites i JOIN alliances a ON a.id=i.alliance "
                             "WHERE i.code=?", (_digest(code),))
        require(row, 404, "no_invite", "That invitation isn't valid any more. Ask for a new link.")
        require(row["email"] == who.email, 403, "wrong_account",
                "This invitation is for another email address. Sign in as that person to accept it.")
        me = org_of(self.store, who.email)
        require(me and me["role"] == "admin", 403, "org_admin_only",
                "An organization joins an alliance through one of its admins. Create your organization first.")
        with self.store.tx() as db:
            db.execute("INSERT OR IGNORE INTO alliance_orgs (alliance, org, joined) VALUES (?,?,?)", (row["alliance"], me["id"], time.time()))
            db.execute("DELETE FROM alliance_invites WHERE alliance=? AND email=?", (row["alliance"], row["email"]))
        self.store.audit(None, who.id, "alliance.join", alliance=row["alliance"], org=me["id"])
        return {"kind": "alliance", "alliance": row["alliance"], "label": row["name"], "role": f"member ({me['name']})"}

    def add_source(self, who: Who, ws: str) -> dict:
        """The org takes ownership of a source its admin owns (the person stays its owner in LinkIQ)."""
        me = self._admin(who)
        require(who.owns(ws), 403, "owner_only", "Add sources you own.")
        held = self.store.one("SELECT org FROM org_sources WHERE workspace=?", (ws,))
        require(not held or held["org"] == me["id"], 409, "other_org", "Another organization owns that source.")
        if not held:
            with self.store.tx() as db:
                db.execute("INSERT INTO org_sources VALUES (?,?,?,?)", (ws, me["id"], who.id, time.time()))
            self.store.audit(ws, who.id, "org.source", org=me["id"])
        return {"workspace": ws, "org": me["id"]}

    # --- alliances --------------------------------------------------------------------------------------------------
    def _member_of(self, org: str, alliance: str) -> None:
        require(self.store.one("SELECT 1 FROM alliance_orgs WHERE alliance=? AND org=?", (alliance, org)), 404,
                "no_alliance", "Your organization isn't in that alliance.")

    def _alliance_admin(self, who: Who, alliance: str) -> dict:
        """An admin of the org that created the alliance (its admin org)."""
        me = self._admin(who)
        self._member_of(me["id"], alliance)
        row = self.store.one("SELECT created_by_org FROM alliances WHERE id=?", (alliance,))
        require(row and row["created_by_org"] == me["id"], 403, "alliance_admin_only",
                "Only admins of the organization that runs the alliance can do that.")
        return me

    def create_alliance(self, who: Who, name: str) -> dict:
        me = self._admin(who)
        name = (name or "").strip()
        require(NAME.fullmatch(name), 422, "invalid_name", "Name it with 2–60 letters, digits, spaces or & . , ' - _.")
        aid, now = "a_" + uuid.uuid4().hex[:12], time.time()
        with self.store.tx() as db:
            db.execute("INSERT INTO alliances (id, name, created_by_org, created) VALUES (?,?,?,?)", (aid, name, me["id"], now))
            db.execute("INSERT INTO alliance_orgs (alliance, org, joined) VALUES (?,?,?)", (aid, me["id"], now))
        self.store.audit(None, who.id, "alliance.create", alliance=aid, name=name)
        return {"id": aid, "name": name}

    def invite_org(self, who: Who, alliance: str, email: str) -> dict:
        me = self._admin(who)
        self._member_of(me["id"], alliance)
        email = (email or "").strip().lower()
        require(EMAIL.match(email), 422, "invalid_email", "Use a valid email.")
        other = org_of(self.store, email)
        require(not other or other["id"] != me["id"], 422, "same_org", "That person is in your own organization.")
        code, digest = _code("ally")
        with self.store.tx() as db:
            db.execute("INSERT INTO alliance_invites VALUES (?,?,?,?,?) ON CONFLICT(alliance, email) DO UPDATE SET "
                       "code=excluded.code, created=excluded.created", (alliance, email, digest, who.id, time.time()))
        self.store.audit(None, who.id, "alliance.invite", alliance=alliance, email=email)
        return {"alliance": alliance, "email": email, "status": "pending", "code": code}

    def remove_org(self, who: Who, alliance: str, org: str) -> None:
        """An org leaves an alliance, or the org that created it removes another. Its shares there stop at once."""
        me = self._admin(who)
        self._member_of(me["id"], alliance)
        made_by = self.store.one("SELECT created_by_org FROM alliances WHERE id=?", (alliance,))["created_by_org"]
        require(org == me["id"] or made_by == me["id"], 403, "not_allowed",
                "Only the organization that created the alliance can remove others.")
        row = self.store.one("SELECT managed FROM alliance_orgs WHERE alliance=? AND org=?", (alliance, org))
        require(not (row and row["managed"]), 409, "managed",
                "Your operator's configuration puts this organization in the alliance. Change it there.")
        with self.store.tx() as db:
            db.execute("DELETE FROM alliance_orgs WHERE alliance=? AND org=?", (alliance, org))
        self.store.audit(None, who.id, "alliance.leave" if org == me["id"] else "alliance.remove", alliance=alliance, org=org)

    # --- alliance settings: partner organizations and their email domains ------------------------------------------
    def register_org(self, who: Who, alliance: str, data: dict) -> dict:
        """An alliance admin registers a partner organization that isn't on LinkIQ yet: its name, verified email
        domains, join policy and (optionally) admin emails. Admins become the org's admins when they sign in with that
        email; people with one of the domains join as the policy says. An org that already exists joins only with a
        key or an invitation its own admin accepts."""
        me = self._alliance_admin(who, alliance)
        name = str(data.get("name") or "").strip()
        require(NAME.fullmatch(name), 422, "invalid_name", "Name it with 2–60 letters, digits, spaces or & . , ' - _.")
        require(not self.store.one("SELECT 1 FROM orgs WHERE name=?", (name,)), 409, "name_taken",
                "An organization has that name. It joins with a join key or an invitation its own admin accepts.")
        join = str(data.get("join") or "pending")
        require(join in JOIN_POLICIES, 422, "invalid_join", "join: off, pending or auto.")
        domains = [check_domain(d) for d in (data.get("domains") or [])]
        require(len(domains) <= 10, 422, "invalid_domain", "Up to 10 domains.")
        for d in domains:
            require(not self.store.one("SELECT 1 FROM org_domains WHERE domain=?", (d,)), 409, "domain_taken",
                    f"{d} already belongs to an organization.")
        admins = [(e or "").strip().lower() for e in (data.get("admins") or [])]
        require(len(admins) <= 10 and all(EMAIL.match(e) for e in admins), 422, "invalid_email", "admins: up to 10 emails.")
        oid, now = "o_" + uuid.uuid4().hex[:12], time.time()
        with self.store.tx() as db:
            db.execute("INSERT INTO orgs (id, name, created_by, created) VALUES (?,?,?,?)", (oid, name, who.id, now))
            db.execute("INSERT INTO alliance_orgs (alliance, org, joined) VALUES (?,?,?)", (alliance, oid, now))
            for d in domains:
                db.execute("INSERT INTO org_domains (domain, org, alliance, join_policy, added_by, created) VALUES (?,?,?,?,?,?)",
                           (d, oid, alliance, join, who.id, now))
            for e in admins:  # declared: becomes active when that person signs in (if they're in no other org)
                db.execute("INSERT INTO org_members (org, email, role, status, invited_by, created) VALUES (?,?,'admin','declared',?,?)",
                           (oid, e, who.id, now))
        self.store.audit(None, who.id, "alliance.register_org", alliance=alliance, org=oid, name=name, domains=domains,
                         admins=admins, join=join, by_org=me["id"])
        for e in admins:  # people who already have an account join now
            if self.store.one("SELECT 1 FROM users WHERE email=?", (e,)):
                self.claim(e)
        return {"id": oid, "name": name, "domains": domains, "admins": admins, "join": join}

    def add_domain(self, who: Who, alliance: str, org: str, domain: str, join: str = "pending") -> dict:
        me = self._alliance_admin(who, alliance)
        self._member_of(org, alliance)
        domain = check_domain(domain)
        require(join in JOIN_POLICIES, 422, "invalid_join", "join: off, pending or auto.")
        require(not self.store.one("SELECT 1 FROM org_domains WHERE domain=?", (domain,)), 409, "domain_taken",
                f"{domain} already belongs to an organization.")
        with self.store.tx() as db:
            db.execute("INSERT INTO org_domains (domain, org, alliance, join_policy, added_by, created) VALUES (?,?,?,?,?,?)",
                       (domain, org, alliance, join, who.id, time.time()))
        self.store.audit(None, who.id, "alliance.domain", alliance=alliance, org=org, domain=domain, join=join, by_org=me["id"])
        return {"domain": domain, "org": org, "join": join}

    def _domain(self, domain: str) -> dict:
        row = self.store.one("SELECT * FROM org_domains WHERE domain=?", ((domain or "").strip().lower(),))
        require(row, 404, "no_domain", "No organization has that domain.")
        require(not row["managed"], 409, "managed", "Your operator's configuration sets this domain. Change it there.")
        return row

    def remove_domain(self, who: Who, alliance: str, domain: str) -> None:
        self._alliance_admin(who, alliance)
        row = self._domain(domain)
        self._member_of(row["org"], alliance)
        with self.store.tx() as db:
            db.execute("DELETE FROM org_domains WHERE domain=?", (row["domain"],))
        self.store.audit(None, who.id, "alliance.domain_remove", alliance=alliance, org=row["org"], domain=row["domain"])

    def set_join(self, who: Who, domain: str, join: str) -> dict:
        """The org's own admins choose how people with its domain join: off, pending (an admin approves) or auto."""
        me = self._admin(who)
        row = self._domain(domain)
        require(row["org"] == me["id"], 403, "not_allowed", "That domain belongs to another organization.")
        require(join in JOIN_POLICIES, 422, "invalid_join", "join: off, pending or auto.")
        with self.store.tx() as db:
            db.execute("UPDATE org_domains SET join_policy=? WHERE domain=?", (join, row["domain"]))
        self.store.audit(None, who.id, "org.join_policy", org=me["id"], domain=row["domain"], join=join)
        return {"domain": row["domain"], "join": join}

    def claim(self, email: str) -> dict | None:
        """At sign-up and sign-in: an admin email declared for an org becomes active; otherwise a registered email
        domain lets the person in (auto) or records a request an org admin approves (pending). Nothing changes for
        someone already in an organization."""
        email = (email or "").strip().lower()
        if not email or org_of(self.store, email):
            return None
        declared = self.store.one("SELECT m.org, m.role FROM org_members m WHERE m.email=? AND m.status='declared' "
                                  "ORDER BY m.created LIMIT 1", (email,))
        now = time.time()
        if declared:
            with self.store.tx() as db:
                db.execute("UPDATE org_members SET status='active' WHERE org=? AND email=?", (declared["org"], email))
            self.store.audit(None, None, "org.join", org=declared["org"], email=email, via="declared admin", role=declared["role"])
            return {"org": declared["org"], "status": "active", "role": declared["role"]}
        d = self.store.one("SELECT org, join_policy FROM org_domains WHERE domain=?", (domain_of(email),))
        if not d or d["join_policy"] == "off":
            return None
        if self.store.one("SELECT 1 FROM org_members WHERE org=? AND email=?", (d["org"], email)):
            return None  # an invitation, a request or a removal decision already stands
        status = "active" if d["join_policy"] == "auto" else "requested"
        with self.store.tx() as db:
            db.execute("INSERT INTO org_members (org, email, role, status, created) VALUES (?,?,'member',?,?)",
                       (d["org"], email, status, now))
        self.store.audit(None, None, "org.join", status, org=d["org"], email=email, via="email domain")
        return {"org": d["org"], "status": status, "role": "member"}

    # --- join keys --------------------------------------------------------------------------------------------------
    def create_key(self, who: Who, data: dict) -> dict:
        """{kind: org | alliance, alliance?, expires?, max_uses?, domain?, label?}. The key is returned once."""
        kind = str(data.get("kind") or "org")
        require(kind in ("org", "alliance"), 422, "invalid_key", "kind: org (join your organization) or alliance.")
        if kind == "alliance":
            alliance = str(data.get("alliance") or "")
            me = self._alliance_admin(who, alliance)
        else:
            alliance, me = None, self._admin(who)
        expires = parse_expiry(data.get("expires"), KEY_MAX_DAYS) or time.time() + KEY_DAYS * 86400
        uses = data.get("max_uses", 1)
        require(isinstance(uses, int) and not isinstance(uses, bool) and 1 <= uses <= KEY_MAX_USES, 422, "invalid_key",
                f"max_uses: a whole number, 1–{KEY_MAX_USES}.")
        domain = check_domain(data["domain"]) if data.get("domain") else None
        label = str(data.get("label") or "").strip()[:60] or None
        code, digest = _code("key")
        kid = "k_" + uuid.uuid4().hex[:12]
        with self.store.tx() as db:
            db.execute("INSERT INTO join_keys (id, hash, kind, org, alliance, label, domain, max_uses, expires, created_by, created) "
                       "VALUES (?,?,?,?,?,?,?,?,?,?,?)", (kid, digest, kind, me["id"], alliance, label, domain, uses, expires,
                                                          who.id, time.time()))
        self.store.audit(None, who.id, "key.create", key=kid, kind=kind, org=me["id"], alliance=alliance, domain=domain,
                         max_uses=uses, expires=expires)
        return {"id": kid, "key": code, "kind": kind, "alliance": alliance, "label": label, "domain": domain,
                "max_uses": uses, "expires": expires}

    def revoke_key(self, who: Who, kid: str) -> None:
        me = self._admin(who)
        row = self.store.one("SELECT * FROM join_keys WHERE id=? AND org=?", (kid, me["id"]))
        require(row, 404, "no_key", "No such key of your organization.")
        with self.store.tx() as db:
            db.execute("UPDATE join_keys SET revoked=1 WHERE id=?", (kid,))
        self.store.audit(None, who.id, "key.revoke", key=kid)

    def use_key(self, who: Who, key: str, ip: str = "") -> dict:
        """Paste a join key: an org key makes you a member of that org; an alliance key brings your org (you must be
        its admin) into the alliance. Every attempt is recorded; failures are rate limited per person and address."""
        require(who.via == "session", 403, "session_only", "Use join keys in the web app.")
        marks = (f"user:{who.id}", f"ip:{ip}")
        require(not self.limiter.blocked(*marks), 429, "slow_down", "Too many key attempts. Try again in a few minutes.")
        row = self.store.one("SELECT k.*, o.name AS org_name, a.name AS alliance_name FROM join_keys k JOIN orgs o ON o.id=k.org "
                             "LEFT JOIN alliances a ON a.id=k.alliance WHERE k.hash=?", (_digest((key or "").strip()),))
        me = org_of(self.store, who.email)

        def refuse(outcome: str, status: int, code: str, message: str):
            self.limiter.fail(*marks)
            if row:
                with self.store.tx() as db:
                    db.execute("INSERT INTO key_uses (key, email, org, outcome, created) VALUES (?,?,?,?,?)",
                               (row["id"], who.email, me["id"] if me else None, outcome, time.time()))
            self.store.audit(None, who.id, "key.use", outcome, key=row["id"] if row else None)
            raise Denied(status, code, message)

        if not row:
            refuse("unknown", 404, "no_key", "That key isn't valid. Check it, or ask for a new one.")
        if row["revoked"]:
            refuse("revoked", 410, "key_revoked", "That key was revoked. Ask for a new one.")
        if row["expires"] <= time.time():
            refuse("expired", 410, "key_expired", "That key has expired. Ask for a new one.")
        if row["uses"] >= row["max_uses"]:
            refuse("used_up", 410, "key_used_up", "That key has been used as many times as it allows.")
        if row["domain"] and domain_of(who.email) != row["domain"]:
            refuse("wrong_domain", 403, "wrong_domain", f"That key is for people with an @{row['domain']} email.")
        if row["kind"] == "org":
            if me:
                refuse("has_org", 409, "has_org", "You're already in an organization. Leave it first.")
        else:
            if not (me and me["role"] == "admin"):
                refuse("not_admin", 403, "org_admin_only",
                       "An organization joins an alliance through one of its admins. Create your organization first.")
            if not row["alliance_name"]:
                refuse("gone", 410, "no_alliance", "That alliance no longer exists.")
            if self.store.one("SELECT 1 FROM alliance_orgs WHERE alliance=? AND org=?", (row["alliance"], me["id"])):
                refuse("already", 409, "already_member", "Your organization is already in that alliance.")
        now = time.time()
        try:
            with self.store.tx() as db:
                taken = db.execute("UPDATE join_keys SET uses=uses+1 WHERE id=? AND revoked=0 AND uses<max_uses AND expires>?",
                                   (row["id"], now)).rowcount
                if not taken:
                    raise _Refused()
                if row["kind"] == "org":
                    db.execute("INSERT INTO org_members (org, email, role, status, invited_by, created) VALUES (?,?,'member','active',?,?) "
                               "ON CONFLICT(org, email) DO UPDATE SET status='active', code=NULL", (row["org"], who.email,
                                                                                                    row["created_by"], now))
                else:
                    db.execute("INSERT INTO alliance_orgs (alliance, org, joined) VALUES (?,?,?)", (row["alliance"], me["id"], now))
                db.execute("INSERT INTO key_uses (key, email, org, outcome, created) VALUES (?,?,?,'ok',?)",
                           (row["id"], who.email, row["org"] if row["kind"] == "org" else me["id"], now))
        except _Refused:
            refuse("used_up", 410, "key_used_up", "That key has been used as many times as it allows.")
        if row["kind"] == "org":
            self.store.audit(None, who.id, "key.use", key=row["id"], org=row["org"], joined="org")
            return {"kind": "org", "org": row["org"], "label": row["org_name"], "role": "member"}
        self.store.audit(None, who.id, "key.use", key=row["id"], org=me["id"], alliance=row["alliance"], joined="alliance")
        self.store.audit(None, who.id, "alliance.join", alliance=row["alliance"], org=me["id"], via="key")
        return {"kind": "alliance", "alliance": row["alliance"], "label": row["alliance_name"], "role": f"member ({me['name']})"}

    def _keys(self, where: str, args: tuple) -> list[dict]:
        now = time.time()
        out = []
        for k in self.store.all(f"SELECT id, kind, alliance, label, domain, max_uses, uses, expires, revoked, created FROM join_keys "
                                f"WHERE {where} ORDER BY created DESC LIMIT 50", args):
            k["status"] = ("revoked" if k["revoked"] else "expired" if k["expires"] <= now else
                           "used up" if k["uses"] >= k["max_uses"] else "active")
            k["recent"] = self.store.all("SELECT email, outcome, created FROM key_uses WHERE key=? ORDER BY seq DESC LIMIT 10", (k["id"],))
            out.append(k)
        return out

    # --- sharing agreements -----------------------------------------------------------------------------------------
    def _rules(self, w: dict, data: dict) -> dict:
        if w["kind"] == "system":
            return check_system_rules(w["meta"], data)
        return check_rules(w["meta"], data)

    def share(self, who: Who, data: dict) -> dict:
        me = self._admin(who)
        ws = str(data.get("workspace") or "")
        require(who.owns(ws), 403, "owner_only", "Share sources you own.")
        w = self.ws.get(ws)
        require(w["kind"] in SHAREABLE, 422, "not_shareable", "Databases, datasets and systems can be shared with an alliance.")
        self.add_source(who, ws)
        alliance = str(data.get("alliance") or "")
        self._member_of(me["id"], alliance)
        target = data.get("org") or None
        if target:
            require(target != me["id"], 422, "same_org", "Share with another organization.")
            self._member_of(str(target), alliance)
        rules = self._rules(w, data)
        expires = parse_expiry(data.get("expires"))
        sid = "s_" + uuid.uuid4().hex[:12]
        with self.store.tx() as db:
            db.execute("INSERT INTO shares VALUES (?,?,?,?,?,?,?,?,?,0)",
                       (sid, ws, me["id"], alliance, target, json.dumps(rules), expires, who.id, time.time()))
        self.store.audit(ws, who.id, "share.create", share=sid, alliance=alliance, org=target, rules=rules, expires=expires)
        return {"id": sid, "workspace": ws, "alliance": alliance, "org": target, "rules": rules, "expires": expires}

    def update_share(self, who: Who, sid: str, data: dict) -> dict:
        """Change an agreement's rules or expiry (it applies to the next request of every partner)."""
        me = self._admin(who)
        row = self.store.one("SELECT * FROM shares WHERE id=? AND org=? AND revoked=0", (sid, me["id"]))
        require(row, 404, "no_share", "No such sharing agreement of your organization.")
        rules = json.loads(row["rules"])
        if any(k in data for k in ("tables", "columns", "rows", "aggregate_only", "k", "dimensions", "tools", "fixed")):
            rules = self._rules(self.ws.get(row["workspace"]), {**rules, **data})
        expires = parse_expiry(data["expires"]) if "expires" in data else row["expires"]
        with self.store.tx() as db:
            db.execute("UPDATE shares SET rules=?, expires=? WHERE id=?", (json.dumps(rules), expires, sid))
        self.store.audit(row["workspace"], who.id, "share.update", share=sid, rules=rules, expires=expires)
        return {"id": sid, "rules": rules, "expires": expires}

    def revoke(self, who: Who, sid: str) -> None:
        me = self._admin(who)
        row = self.store.one("SELECT workspace FROM shares WHERE id=? AND org=?", (sid, me["id"]))
        require(row, 404, "no_share", "No such sharing agreement of your organization.")
        with self.store.tx() as db:
            db.execute("UPDATE shares SET revoked=1 WHERE id=?", (sid,))
        self.store.audit(row["workspace"], who.id, "share.revoke", share=sid)

    # --- reading ----------------------------------------------------------------------------------------------------
    def overview(self, who: Who) -> dict:
        me = org_of(self.store, who.email)
        if not me:
            return {"org": None, "requested": self.store.all(
                "SELECT o.name, m.created FROM org_members m JOIN orgs o ON o.id=m.org WHERE m.email=? AND m.status='requested'",
                (who.email,))}
        admin = me["role"] == "admin"
        now = time.time()
        members = self.store.all("SELECT m.email, m.role, m.status, m.created, m.managed, u.name FROM org_members m LEFT JOIN users u "
                                 "ON u.email=m.email WHERE m.org=?" + ("" if admin else " AND m.status='active'") +
                                 " ORDER BY m.status='requested' DESC, m.role, m.email", (me["id"],))
        sources = self.store.all("SELECT s.workspace, w.label, w.kind, u.name AS owner FROM org_sources s JOIN workspaces w "
                                 "ON w.id=s.workspace AND w.removed=0 LEFT JOIN users u ON u.id=w.owner WHERE s.org=? "
                                 "ORDER BY w.label", (me["id"],))
        domains = self.store.all("SELECT domain, join_policy AS \"join\", managed FROM org_domains WHERE org=? ORDER BY domain", (me["id"],))
        alliances = []
        for a in self.store.all("SELECT a.* FROM alliances a JOIN alliance_orgs m ON m.alliance=a.id AND m.org=? "
                                "ORDER BY a.created", (me["id"],)):
            runs = admin and a["created_by_org"] == me["id"]
            orgs = self.store.all("SELECT o.id, o.name, m.joined, m.managed FROM alliance_orgs m JOIN orgs o ON o.id=m.org "
                                  "WHERE m.alliance=? ORDER BY m.joined", (a["id"],))
            if runs:
                for o in orgs:
                    o["domains"] = self.store.all("SELECT domain, join_policy AS \"join\", managed FROM org_domains WHERE org=? "
                                                  "ORDER BY domain", (o["id"],))
            invites = self.store.all("SELECT email, created FROM alliance_invites WHERE alliance=? ORDER BY created",
                                     (a["id"],)) if admin else []
            alliances.append({"id": a["id"], "name": a["name"], "created_by_org": a["created_by_org"], "orgs": orgs,
                              "invites": invites, "managed": bool(a["managed"]), "admin": runs,
                              "keys": self._keys("kind='alliance' AND alliance=? AND org=?", (a["id"], me["id"])) if runs else []})
        out = []
        for s in self.store.all("SELECT s.*, w.label, w.kind, a.name AS alliance_name, t.name AS target_name FROM shares s "
                                "JOIN workspaces w ON w.id=s.workspace JOIN alliances a ON a.id=s.alliance "
                                "LEFT JOIN orgs t ON t.id=s.target_org WHERE s.org=? ORDER BY s.created DESC", (me["id"],)):
            status = "revoked" if s["revoked"] else "expired" if s["expires"] and s["expires"] <= now else "active"
            out.append({"id": s["id"], "workspace": s["workspace"], "label": s["label"], "kind": s["kind"], "alliance": s["alliance"],
                        "alliance_name": s["alliance_name"], "org": s["target_org"], "org_name": s["target_name"],
                        "rules": json.loads(s["rules"]), "expires": s["expires"], "created": s["created"], "status": status})
        incoming = []
        for ws, p in partner_access(self.store, who.email)[2].items():
            w = self.ws.get(ws)
            incoming.append({"workspace": ws, "label": w["label"], "kind": w["kind"], "from": p.org_name, "share": p.share,
                             "tables": p.tables, "columns": p.columns, "rows": list(p), "aggregate_only": p.aggregate_only,
                             "k": p.k, "dimensions": p.dimensions, "tools": p.tools, "fixed": p.fixed,
                             "combined": "+" in p.share, "can_read": who.can_read(ws)})
        return {"org": me | {"managed": bool(me["managed"])}, "members": members, "sources": sources, "alliances": alliances,
                "shares": out if admin else [], "incoming": incoming, "domains": domains,
                "keys": self._keys("kind='org' AND org=?", (me["id"],)) if admin else [], "config": config_source()}

    def audit(self, who: Who) -> dict:
        """Who (from which org) queried this org's sources, and SIE cost per org: its own requests, and other orgs'
        requests on its sources."""
        me = self._admin(who)
        marks = ",".join("?" * len(QUERY_ACTIONS))
        events = self.store.all(
            "SELECT a.seq, a.workspace, w.label, a.action, a.outcome, a.detail, a.created, u.name, u.email, "
            "o.id AS org, o.name AS org_name FROM audit a JOIN org_sources s ON s.workspace=a.workspace AND s.org=? "
            "JOIN workspaces w ON w.id=a.workspace LEFT JOIN users u ON u.id=a.actor "
            "LEFT JOIN org_members m ON m.email=u.email AND m.status='active' LEFT JOIN orgs o ON o.id=m.org "
            f"WHERE a.action IN ({marks}) ORDER BY a.seq DESC LIMIT 500", (me["id"], *QUERY_ACTIONS))
        by_org: dict[str, dict] = {}
        for e in events:
            d = json.loads(e.pop("detail") or "{}")
            e |= {"question": d.get("question") or d.get("query") or d.get("tool"), "rows": d.get("rows"), "via": d.get("via"),
                  "partner": e["org"] != me["id"]}
            key = e["org_name"] or "(no organization)"
            b = by_org.setdefault(key, {"org": e["org"], "org_name": key, "queries": 0, "refused": 0, "people": set()})
            b["queries"] += 1
            b["refused"] += e["outcome"] not in ("ok", "answer")
            b["people"].add(e["email"])
        costs = self.store.all(
            "SELECT c.org, o.name AS org_name, sum(c.calls) AS calls, round(sum(c.credits), 3) AS credits FROM org_costs c "
            "LEFT JOIN orgs o ON o.id=c.org WHERE c.org=? OR c.workspace IN (SELECT workspace FROM org_sources WHERE org=?) "
            "GROUP BY c.org ORDER BY credits DESC, calls DESC", (me["id"], me["id"]))
        on_mine = self.store.all(
            "SELECT c.org, o.name AS org_name, c.workspace, sum(c.calls) AS calls, round(sum(c.credits), 3) AS credits "
            "FROM org_costs c LEFT JOIN orgs o ON o.id=c.org WHERE c.workspace IN (SELECT workspace FROM org_sources WHERE org=?) "
            "GROUP BY c.org, c.workspace ORDER BY credits DESC", (me["id"],))
        features = self.store.all("SELECT feature, sum(calls) AS calls, round(sum(credits), 3) AS credits FROM org_costs "
                                  "WHERE org=? GROUP BY feature ORDER BY credits DESC, calls DESC", (me["id"],))
        from .sie import CREDIT_USD
        for row in costs + on_mine + features:
            row["usd"] = round((row["credits"] or 0) * CREDIT_USD, 6)
        return {"org": me, "events": events,
                "by_org": [b | {"people": len(b["people"])} for b in sorted(by_org.values(), key=lambda b: -b["queries"])],
                "costs": costs, "costs_on_sources": on_mine, "my_features": features, "credit_usd": CREDIT_USD}

    def bill(self, org: str, workspace: str, feature: str, calls: int, credits: float) -> None:
        with self.store.tx() as db:
            db.execute("INSERT INTO org_costs VALUES (?,?,?,?,?) ON CONFLICT(org, workspace, feature) DO UPDATE SET "
                       "calls=calls+excluded.calls, credits=credits+excluded.credits",
                       (org, workspace or "", feature, calls, credits))


# --- operator configuration ----------------------------------------------------------------------------------------------
def config_source() -> str | None:
    """Where managed settings come from (shown in the app), without reading anything secret."""
    parts = []
    if os.environ.get("LINKIQ_ALLIANCE_CONFIG"):
        parts.append(Path(os.environ["LINKIQ_ALLIANCE_CONFIG"]).name)
    if os.environ.get("LINKIQ_ALLIANCE_JSON"):
        parts.append("LINKIQ_ALLIANCE_JSON")
    return " + ".join(parts) or None


def load_config() -> dict | None:
    """LINKIQ_ALLIANCE_CONFIG (a .json or .toml file) and/or LINKIQ_ALLIANCE_JSON (the same, inline). Both: their orgs
    and alliances are added together."""
    merged: dict = {"orgs": [], "alliances": []}
    found = False
    path = os.environ.get("LINKIQ_ALLIANCE_CONFIG")
    if path:
        p = Path(path)
        data = tomllib.loads(p.read_text()) if p.suffix.lower() == ".toml" else json.loads(p.read_text())
        merged["orgs"] += data.get("orgs") or []
        merged["alliances"] += data.get("alliances") or []
        found = True
    inline = os.environ.get("LINKIQ_ALLIANCE_JSON")
    if inline:
        data = json.loads(inline)
        merged["orgs"] += data.get("orgs") or []
        merged["alliances"] += data.get("alliances") or []
        found = True
    return merged if found else None


def apply_config(store: Store, cfg: dict) -> dict:
    """Make the store match the operator's declaration, idempotently (run at every start). Declared orgs, admins,
    domains, alliances and alliance members are created or updated and marked managed; rows that were managed but are
    no longer declared stay, unmanaged (editable in the app). Nothing is deleted. Invalid entries are refused whole:
    the app doesn't start with a half-applied configuration.

        {"orgs": [{"name": "Acme", "admins": ["ops@acme.com"], "domains": ["acme.com"], "join": "pending"}],
         "alliances": [{"name": "Retail Alliance", "admin_org": "Acme", "orgs": ["Acme", "Beta"]}]}"""
    orgs = cfg.get("orgs") or []
    alliances = cfg.get("alliances") or []
    if not isinstance(orgs, list) or not isinstance(alliances, list):
        raise ValueError("alliance config: orgs and alliances are lists")
    names = set()
    for o in orgs:
        if not (isinstance(o, dict) and NAME.fullmatch(str(o.get("name") or ""))):
            raise ValueError(f"alliance config: invalid org {o!r}")
        if (o.get("join") or "pending") not in JOIN_POLICIES:
            raise ValueError(f"alliance config: join for {o['name']} is off, pending or auto")
        for e in o.get("admins") or []:
            if not EMAIL.match(str(e)):
                raise ValueError(f"alliance config: invalid admin email for {o['name']}")
        try:
            o["domains"] = [check_domain(str(d)) for d in o.get("domains") or []]
        except Denied as exc:
            raise ValueError(f"alliance config: {o['name']}: {exc.message}") from None
        names.add(str(o["name"]).lower())
    for a in alliances:
        if not (isinstance(a, dict) and NAME.fullmatch(str(a.get("name") or "")) and a.get("orgs")):
            raise ValueError(f"alliance config: invalid alliance {a!r}")
    now = time.time()
    summary = {"orgs": 0, "admins": 0, "domains": 0, "alliances": 0, "skipped": []}
    with store.tx() as db:
        for table in ("orgs", "org_members", "alliances", "alliance_orgs", "org_domains"):
            db.execute(f"UPDATE {table} SET managed=0 WHERE managed=1")
        ids: dict[str, str] = {}
        for o in orgs:
            row = db.execute("SELECT id FROM orgs WHERE name=?", (o["name"],)).fetchone()
            oid = row[0] if row else "o_" + uuid.uuid4().hex[:12]
            if not row:
                db.execute("INSERT INTO orgs (id, name, created_by, created, managed) VALUES (?,?,'config',?,1)", (oid, o["name"], now))
            db.execute("UPDATE orgs SET managed=1 WHERE id=?", (oid,))
            ids[o["name"].lower()] = oid
            summary["orgs"] += 1
            for e in o.get("admins") or []:
                e = str(e).strip().lower()
                other = db.execute("SELECT org FROM org_members WHERE email=? AND status='active' AND org<>?", (e, oid)).fetchone()
                if other:  # one org per person: an admin already active elsewhere is left where they are
                    summary["skipped"].append(f"{e}: already in another organization")
                    continue
                db.execute("INSERT INTO org_members (org, email, role, status, invited_by, created, managed) "
                           "VALUES (?,?,'admin','active','config',?,1) ON CONFLICT(org, email) DO UPDATE SET role='admin', "
                           "status='active', code=NULL, managed=1", (oid, e, now))
                summary["admins"] += 1
            for d in o["domains"]:
                db.execute("INSERT INTO org_domains (domain, org, alliance, join_policy, managed, added_by, created) "
                           "VALUES (?,?,NULL,?,1,'config',?) ON CONFLICT(domain) DO UPDATE SET org=excluded.org, "
                           "join_policy=excluded.join_policy, managed=1", (d, oid, o.get("join") or "pending", now))
                summary["domains"] += 1
        for a in alliances:
            members = []
            for n in a["orgs"]:
                oid = ids.get(str(n).lower())
                if not oid:
                    row = db.execute("SELECT id FROM orgs WHERE name=?", (str(n),)).fetchone()
                    oid = row[0] if row else None
                if not oid:
                    raise ValueError(f"alliance config: {a['name']} names an unknown organization {n!r}")
                members.append(oid)
            admin = ids.get(str(a.get("admin_org") or a["orgs"][0]).lower()) or members[0]
            row = db.execute("SELECT id FROM alliances WHERE name=? AND created_by_org=?", (a["name"], admin)).fetchone()
            aid = row[0] if row else "a_" + uuid.uuid4().hex[:12]
            if not row:
                db.execute("INSERT INTO alliances (id, name, created_by_org, created, managed) VALUES (?,?,?,?,1)", (aid, a["name"], admin, now))
            db.execute("UPDATE alliances SET managed=1 WHERE id=?", (aid,))
            for oid in members:
                db.execute("INSERT INTO alliance_orgs (alliance, org, joined, managed) VALUES (?,?,?,1) "
                           "ON CONFLICT(alliance, org) DO UPDATE SET managed=1", (aid, oid, now))
            summary["alliances"] += 1
    store.audit(None, None, "config.apply", **{k: v for k, v in summary.items() if k != "skipped"}, skipped=len(summary["skipped"]))
    for s in summary["skipped"]:
        log.warning("alliance config: %s", s)
    return summary
