"""Alliances (F25): allied companies share one LinkIQ, each owning its sources and deciding what it shares.

    organization   a company: members with an org role (admin | member); a person is active in one org at most
    org source     a workspace the org owns (its per-person owner stays, for everything else in LinkIQ)
    alliance       a group of orgs; another org joins only when its admin opens a one-time link signed in as the
                   invited email (like workspace invitations)
    share          a sharing agreement on one org source, with the whole alliance or one org in it: which tables,
                   which columns (the rest withheld), row rules, aggregate_only (totals and groups of at least k rows,
                   no listings) and an optional expiry

Shares become `query.Policy` scopes in `Auth.who` (role `partner`), so the compiler enforces them on every path that
applies row rules, and paths that can't (search, value lookups, table export, join suggestions) refuse. No model is
involved anywhere here. Every change is audited; an org admin sees who, from which org, queried its sources, and the
SIE cost per org (billed per request by the app's middleware from the request's identity).
"""
from __future__ import annotations

import contextvars
import datetime as dt
import hashlib
import json
import re
import secrets
import time
import uuid

from .auth import Who, require
from .query import Policy, Schema
from .store import Store

EMAIL = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,190}\.[A-Za-z]{2,}$")
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9 &.,'_-]{1,59}")
SHAREABLE = ("database", "dataset")  # systems run their own tools: their rows can't be limited by these rules
QUERY_ACTIONS = ("ask", "query", "export.answer", "export", "search", "system.call")
# Per request: the org to bill SIE calls to and the source asked (set by the app's identity dependency).
BILL: contextvars.ContextVar[dict | None] = contextvars.ContextVar("linkiq_bill", default=None)


def _digest(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


def _code(kind: str) -> tuple[str, str]:
    code = f"liq_{kind}_" + secrets.token_urlsafe(24)
    return code, _digest(code)


def org_of(store: Store, email: str) -> dict | None:
    return store.one("SELECT o.id, o.name, m.role FROM org_members m JOIN orgs o ON o.id=m.org "
                     "WHERE m.email=? AND m.status='active'", (email,))


def partner_access(store: Store, email: str) -> tuple[str | None, str | None, dict[str, Policy]]:
    """(org, org role, {workspace: Policy}) for one person. A share counts while it is not revoked or expired, both
    orgs are still in its alliance, the owning org still owns the source and the source still exists. With several
    shares of one source, the one made for this org beats an alliance-wide one, then the newest wins."""
    me = org_of(store, email)
    if not me:
        return None, None, {}
    rows = store.all(
        "SELECT s.id, s.workspace, s.org, s.rules, o.name AS org_name FROM shares s "
        "JOIN alliance_orgs mine ON mine.alliance=s.alliance AND mine.org=? "
        "JOIN alliance_orgs theirs ON theirs.alliance=s.alliance AND theirs.org=s.org "
        "JOIN org_sources src ON src.workspace=s.workspace AND src.org=s.org "
        "JOIN workspaces w ON w.id=s.workspace AND w.removed=0 JOIN orgs o ON o.id=s.org "
        "WHERE s.revoked=0 AND s.org<>? AND (s.target_org IS NULL OR s.target_org=?) AND (s.expires IS NULL OR s.expires>?) "
        "ORDER BY s.target_org IS NULL, s.created DESC", (me["id"], me["id"], me["id"], time.time()))
    out: dict[str, Policy] = {}
    for r in rows:
        if r["workspace"] not in out:
            out[r["workspace"]] = policy_of(json.loads(r["rules"]), r["id"], r["org"], r["org_name"])
    return me["id"], me["role"], out


def policy_of(rules: dict, share: str = "", org: str = "", org_name: str = "") -> Policy:
    return Policy(rules.get("rows"), rules.get("tables"), rules.get("columns"), rules.get("aggregate_only"),
                  rules.get("k", 5), share, org, org_name)


def check_rules(meta: dict, data: dict) -> dict:
    """A sharing agreement, checked against the workspace: {tables, columns, rows, aggregate_only, k}."""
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
    out = {"tables": tables, "columns": clean_cols, "rows": clean_rows, "aggregate_only": bool(data.get("aggregate_only")), "k": k}
    require(policy_of(out).view(meta)["shared"], 422, "invalid_share", "That shares no table.")
    return out


def parse_expiry(value) -> float | None:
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
    return when


class Alliances:
    def __init__(self, store: Store, workspaces):
        self.store, self.ws = store, workspaces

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
            db.execute("INSERT INTO orgs VALUES (?,?,?,?)", (oid, name, who.id, now))
            db.execute("INSERT INTO org_members (org, email, role, status, invited_by, created) VALUES (?,?,'admin','active',?,?)",
                       (oid, who.email, who.id, now))
        self.store.audit(None, who.id, "org.create", org=oid, name=name)
        return {"id": oid, "name": name, "role": "admin"}

    def invite_member(self, who: Who, email: str, role: str) -> dict:
        me = self._admin(who)
        email = (email or "").strip().lower()
        require(EMAIL.match(email), 422, "invalid_email", "Use a valid email.")
        require(role in ("admin", "member"), 422, "invalid_role", "Invite as admin or member.")
        current = self.store.one("SELECT status FROM org_members WHERE org=? AND email=?", (me["id"], email))
        if current and current["status"] == "active":
            require(email != who.email, 422, "self", "You can't change your own role.")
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
        with self.store.tx() as db:
            db.execute("DELETE FROM org_members WHERE org=? AND email=?", (me["id"], email))
        self.store.audit(None, who.id, "org.remove", org=me["id"], email=email)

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
            db.execute("INSERT OR IGNORE INTO alliance_orgs VALUES (?,?,?)", (row["alliance"], me["id"], time.time()))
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

    def create_alliance(self, who: Who, name: str) -> dict:
        me = self._admin(who)
        name = (name or "").strip()
        require(NAME.fullmatch(name), 422, "invalid_name", "Name it with 2–60 letters, digits, spaces or & . , ' - _.")
        aid, now = "a_" + uuid.uuid4().hex[:12], time.time()
        with self.store.tx() as db:
            db.execute("INSERT INTO alliances VALUES (?,?,?,?)", (aid, name, me["id"], now))
            db.execute("INSERT INTO alliance_orgs VALUES (?,?,?)", (aid, me["id"], now))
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
        with self.store.tx() as db:
            db.execute("DELETE FROM alliance_orgs WHERE alliance=? AND org=?", (alliance, org))
        self.store.audit(None, who.id, "alliance.leave" if org == me["id"] else "alliance.remove", alliance=alliance, org=org)

    # --- sharing agreements -----------------------------------------------------------------------------------------
    def share(self, who: Who, data: dict) -> dict:
        me = self._admin(who)
        ws = str(data.get("workspace") or "")
        require(who.owns(ws), 403, "owner_only", "Share sources you own.")
        w = self.ws.get(ws)
        require(w["kind"] in SHAREABLE, 422, "not_shareable", "Databases and datasets can be shared with an alliance.")
        self.add_source(who, ws)
        alliance = str(data.get("alliance") or "")
        self._member_of(me["id"], alliance)
        target = data.get("org") or None
        if target:
            require(target != me["id"], 422, "same_org", "Share with another organization.")
            self._member_of(str(target), alliance)
        rules = check_rules(w["meta"], data)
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
        if any(k in data for k in ("tables", "columns", "rows", "aggregate_only", "k")):
            rules = check_rules(self.ws.get(row["workspace"])["meta"], {**rules, **data})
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
            return {"org": None}
        admin = me["role"] == "admin"
        now = time.time()
        members = self.store.all("SELECT m.email, m.role, m.status, m.created, u.name FROM org_members m LEFT JOIN users u "
                                 "ON u.email=m.email WHERE m.org=?" + ("" if admin else " AND m.status='active'") +
                                 " ORDER BY m.role, m.email", (me["id"],))
        sources = self.store.all("SELECT s.workspace, w.label, w.kind, u.name AS owner FROM org_sources s JOIN workspaces w "
                                 "ON w.id=s.workspace AND w.removed=0 LEFT JOIN users u ON u.id=w.owner WHERE s.org=? "
                                 "ORDER BY w.label", (me["id"],))
        alliances = []
        for a in self.store.all("SELECT a.* FROM alliances a JOIN alliance_orgs m ON m.alliance=a.id AND m.org=? "
                                "ORDER BY a.created", (me["id"],)):
            orgs = self.store.all("SELECT o.id, o.name, m.joined FROM alliance_orgs m JOIN orgs o ON o.id=m.org "
                                  "WHERE m.alliance=? ORDER BY m.joined", (a["id"],))
            invites = self.store.all("SELECT email, created FROM alliance_invites WHERE alliance=? ORDER BY created",
                                     (a["id"],)) if admin else []
            alliances.append({"id": a["id"], "name": a["name"], "created_by_org": a["created_by_org"], "orgs": orgs,
                              "invites": invites})
        out = []
        for s in self.store.all("SELECT s.*, w.label, a.name AS alliance_name, t.name AS target_name FROM shares s "
                                "JOIN workspaces w ON w.id=s.workspace JOIN alliances a ON a.id=s.alliance "
                                "LEFT JOIN orgs t ON t.id=s.target_org WHERE s.org=? ORDER BY s.created DESC", (me["id"],)):
            status = "revoked" if s["revoked"] else "expired" if s["expires"] and s["expires"] <= now else "active"
            out.append({"id": s["id"], "workspace": s["workspace"], "label": s["label"], "alliance": s["alliance"],
                        "alliance_name": s["alliance_name"], "org": s["target_org"], "org_name": s["target_name"],
                        "rules": json.loads(s["rules"]), "expires": s["expires"], "created": s["created"], "status": status})
        incoming = []
        for ws, p in partner_access(self.store, who.email)[2].items():
            w = self.ws.get(ws)
            incoming.append({"workspace": ws, "label": w["label"], "kind": w["kind"], "from": p.org_name, "share": p.share,
                             "tables": p.tables, "columns": p.columns, "rows": list(p), "aggregate_only": p.aggregate_only,
                             "k": p.k, "can_read": who.can_read(ws)})
        return {"org": me, "members": members, "sources": sources, "alliances": alliances, "shares": out if admin else [],
                "incoming": incoming}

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
            e |= {"question": d.get("question") or d.get("query"), "rows": d.get("rows"), "via": d.get("via"),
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
