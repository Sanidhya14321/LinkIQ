"""F37: daily SIE credit caps per workspace, per member of a workspace and per organization (UTC days).

Each request (and each background job) names who it is billed to in `alliance.BILL` ({ws, org, user}). Every SIE call
asks `over()` first: when any of those scopes has reached its cap today, the call is treated exactly as if SIE were
unreachable, so that request takes the SIE-off path (rules, plan memory, asking back) while other people's requests,
held in their own context, still use the models. `charge()` adds what SIE Cloud reported to every scope of the call and
alerts the owners once per day per scope at 80% and at 100% (audit, plus WhatsApp to linked owners).
"""
from __future__ import annotations

import threading
import time

from .alliance import BILL, org_of
from .auth import Denied, Who, require

NOTE = "answering without models (daily budget reached)"
LEVELS = (100, 80)


def today(now: float) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(now))


def scopes(bill: dict | None) -> list[str]:
    """The budget scopes one request or job is billed to."""
    if not bill:
        return []
    ws, org, user = bill.get("ws"), bill.get("org"), bill.get("user")
    return ([f"ws:{ws}"] if ws else []) + ([f"member:{ws}:{user}"] if ws and user else []) + ([f"org:{org}"] if org else [])


class Budgets:
    def __init__(self, store, clock=time.time):
        self.store, self.clock = store, clock
        self.notify = None  # set by app.py: notify(user_id, text), WhatsApp to a linked owner
        self._lock = threading.Lock()
        self._caps = {r["scope"]: r["cap"] for r in store.all("SELECT scope, cap FROM budgets")}
        self._day, self._spent = "", {}  # scope -> [credits, alerted level] for self._day

    def _get(self, scope: str, day: str) -> list:
        """Today's [credits, alerted] for a scope (from memory; read once per day from the store). Under the lock."""
        if day != self._day:
            self._day, self._spent = day, {}
        if scope not in self._spent:
            r = self.store.one("SELECT credits, alerted FROM budget_spend WHERE day=? AND scope=?", (day, scope))
            self._spent[scope] = [r["credits"], r["alerted"]] if r else [0.0, 0]
        return self._spent[scope]

    def over(self) -> bool:
        """Has any scope of the current request reached its cap today? Marks the request so its answer says so."""
        bill = BILL.get()
        capped = [s for s in scopes(bill) if s in self._caps]
        if not capped:
            return False
        day = today(self.clock())
        with self._lock:
            hit = any(self._get(s, day)[0] >= self._caps[s] for s in capped)
        if hit:
            bill["budget"] = True
        return hit

    def charge(self, credits: float) -> None:
        if credits <= 0:
            return
        day, alerts = today(self.clock()), []
        with self._lock:
            for s in scopes(BILL.get()):
                row = self._get(s, day)
                row[0] += credits
                cap = self._caps.get(s)
                level = next((lv for lv in LEVELS if cap is not None and row[0] >= cap * lv / 100), 0)
                if level > row[1]:
                    row[1] = level
                    alerts.append((s, level, row[0], cap))
                with self.store.tx() as db:
                    db.execute("INSERT INTO budget_spend (day, scope, credits, alerted) VALUES (?,?,?,?) ON CONFLICT(day, scope)"
                               " DO UPDATE SET credits=excluded.credits, alerted=excluded.alerted", (day, s, row[0], row[1]))
        for a in alerts:
            self._alert(*a)

    def _alert(self, scope: str, level: int, spent: float, cap: float) -> None:
        kind, _, rest = scope.partition(":")
        ws = rest.split(":")[0] if kind in ("ws", "member") else None
        what = {"ws": "this workspace", "member": f"{rest.split(':', 1)[-1]} in this workspace",
                "org": "your organization"}[kind]
        tail = " Models are off for it until midnight UTC; answers continue without them." if level == 100 else ""
        text = f"LinkIQ: {what} used {level}% of its daily model budget ({spent:,.0f} of {cap:,.0f} credits).{tail}"
        self.store.audit(ws, None, "budget.alert", f"{level}%", scope=scope, credits=round(spent, 3), cap=cap)
        if self.notify:
            for uid in self._owners(kind, rest):
                self.notify(uid, text)

    def _owners(self, kind: str, rest: str) -> list[str]:
        if kind == "org":
            rows = self.store.all("SELECT u.id FROM org_members m JOIN users u ON u.email=m.email WHERE m.org=? AND "
                                  "m.role='admin' AND m.status='active'", (rest,))
        else:
            ws = rest.split(":")[0]
            rows = self.store.all("SELECT owner AS id FROM workspaces WHERE id=? UNION SELECT u.id FROM members m JOIN "
                                  "users u ON u.email=m.email WHERE m.workspace=? AND m.role='owner'", (ws, ws))
        return [r["id"] for r in rows]

    # --- settings (owners and org admins, from the web app only) -----------------------------------------------------
    def _scope_for(self, who: Who, data: dict) -> str:
        require(who.via == "session", 403, "session_only", "Set budgets from the web app.")
        if data.get("org"):
            me = org_of(self.store, who.email)
            require(me and me["role"] == "admin", 403, "org_admin_only", "Only your organization's admins can do that.")
            return f"org:{me['id']}"
        ws, email = data.get("workspace"), data.get("email")
        require(isinstance(ws, str) and who.owns(ws), 403, "owner_only", "Only the workspace's owners can set its budget.")
        if email is None:
            return f"ws:{ws}"
        require(isinstance(email, str) and self.store.one("SELECT 1 FROM members WHERE workspace=? AND email=?",
                                                          (ws, email.strip().lower())),
                404, "no_member", "That person isn't a member of this workspace.")
        return f"member:{ws}:{email.strip().lower()}"

    def set(self, who: Who, data: dict) -> dict:
        """{workspace, email?, cap} or {org: true, cap}; cap null removes the cap."""
        scope, cap = self._scope_for(who, data), data.get("cap")
        if cap is not None and (isinstance(cap, bool) or not isinstance(cap, (int, float)) or not 0 <= cap <= 1e12):
            raise Denied(422, "invalid_cap", "The daily cap is a number of credits, 0 or more (or empty for no cap).")
        with self._lock, self.store.tx() as db:
            if cap is None:
                db.execute("DELETE FROM budgets WHERE scope=?", (scope,))
                self._caps.pop(scope, None)
            else:
                db.execute("INSERT INTO budgets (scope, cap, set_by, updated) VALUES (?,?,?,?) ON CONFLICT(scope) DO UPDATE"
                           " SET cap=excluded.cap, set_by=excluded.set_by, updated=excluded.updated",
                           (scope, float(cap), who.id, time.time()))
                self._caps[scope] = float(cap)
        self.store.audit(scope.split(":")[1] if not scope.startswith("org:") else None, who.id, "budget.set",
                         scope=scope, cap=cap)
        return self.overview(who)

    def _line(self, scope: str, day: str) -> dict:
        spent = round(self._get(scope, day)[0], 3)
        cap = self._caps.get(scope)
        return {"cap": cap, "spent": spent, "reached": cap is not None and spent >= cap}

    def overview(self, who: Who) -> dict:
        """Today's spend against the cap for every scope this person manages."""
        day = today(self.clock())
        owned = sorted(ws for ws, r in who.roles.items() if r == "owner")
        me = org_of(self.store, who.email) if who.org else None
        with self._lock:
            out = {"day": day, "workspaces": {}, "org": None}
            for ws in owned:
                emails = [r["email"] for r in self.store.all("SELECT email FROM members WHERE workspace=? ORDER BY email", (ws,))]
                out["workspaces"][ws] = self._line(f"ws:{ws}", day) | {
                    "members": {e: self._line(f"member:{ws}:{e}", day) for e in emails}}
            if me and me["role"] == "admin":
                out["org"] = self._line(f"org:{me['id']}", day) | {"id": me["id"], "name": me["name"]}
        return out
