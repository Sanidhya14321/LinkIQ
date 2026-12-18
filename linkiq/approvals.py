"""F35: approval inbox. A data-changing system tool call from someone who can't approve it (a member who isn't the
source's owner, a personal token, a WhatsApp number) becomes a pending action: the tool and its arguments frozen as
they will run. Only an owner of that source, signed in to the web app, approves (the frozen call runs once) or rejects
it. Tokens and channels never decide. Every step is audited."""
from __future__ import annotations

import json
import logging
import secrets
import time

from . import decisions
from .auth import Denied, Who, require
from .sie import CALLS

log = logging.getLogger("linkiq.approvals")
TTL = 24 * 3600
KEPT_ROWS = 50  # rows of a result kept with the request (already protected by systems.call)


class Approvals:
    def __init__(self, store, systems):
        self.store, self.systems = store, systems
        self.notify = None  # set by app.py: notify(user_id, text) tells a WhatsApp asker the outcome
        self.notify_slack = None  # F39: the same for a Slack asker

    def request(self, who: Who, ws: str, name: str, args: dict | None, question: str = "", ttl: float = TTL) -> dict:
        """Freeze the call and put it in the owners' inbox. Returns {"kind": "pending", "approval", "message"}."""
        from .systems import grounded
        w, tool, args = self.systems.freeze(who, ws, name, args)
        props = (tool.get("input_schema") or {}).get("properties") or {}
        said = sorted(k for k, v in args.items() if question and grounded(v, question, props.get(k)))
        aid, now = secrets.token_urlsafe(9), time.time()
        with self.store.tx() as db:
            db.execute("INSERT INTO pending_actions (id, ws, tool, title, arguments, grounded, question, asked_by, via, status,"
                       " created, expires) VALUES (?,?,?,?,?,?,?,?,?,'pending',?,?)",
                       (aid, ws, name, tool["title"], json.dumps(args), json.dumps(said), (question or "")[:500], who.id,
                        who.via, now, now + ttl))
        self.store.audit(ws, who.id, "approval.request", tool=name, id=aid, via=who.via, inputs=sorted(args))
        if CALLS.get() is None:  # F38: outside Service.call_tool (WhatsApp), which records it otherwise
            decisions.record(self.store, ws, who.id, who.via, "tool", "pending", question=decisions.clean_question(question),
                             tool=name, arguments=decisions.tool_arguments(args), approval=aid)
        return {"kind": "pending", "approval": self.get(who, aid), "workspace": ws, "workspace_label": w["label"],
                "message": f"“{tool['title']}” may change data in {w['label']}, so the request went to its owner for "
                           "approval. You'll see the outcome on the Approvals page."}

    # --- reading ---------------------------------------------------------------------------------------------------
    def _expire(self) -> None:
        with self.store.tx() as db:
            db.execute("UPDATE pending_actions SET status='expired' WHERE status='pending' AND expires<=?", (time.time(),))

    def _item(self, who: Who, r: dict) -> dict:
        names = {u["id"]: u["name"] for u in self.store.all(
            "SELECT id, name FROM users WHERE id IN (?,?)", (r["asked_by"], r["decided_by"] or ""))}
        return {"id": r["id"], "workspace": r["ws"], "tool": r["tool"], "title": r["title"],
                "arguments": json.loads(r["arguments"]), "grounded": json.loads(r["grounded"]), "question": r["question"],
                "asked_by": names.get(r["asked_by"], ""), "mine": r["asked_by"] == who.id, "via": r["via"],
                "status": r["status"], "reason": r["reason"], "error": r["error"],
                "result": json.loads(r["result"]) if r["result"] else None, "created": r["created"], "expires": r["expires"],
                "decided_by": names.get(r["decided_by"]) if r["decided_by"] else None, "decided": r["decided"],
                "can_decide": r["status"] == "pending" and who.owns(r["ws"])}

    def get(self, who: Who, aid: str) -> dict:
        r = self.store.one("SELECT * FROM pending_actions WHERE id=?", (aid,))
        require(r and (r["asked_by"] == who.id or who.owns(r["ws"])), 404, "no_approval", "There's no such request.")
        return self._item(who, r)

    def listing(self, who: Who) -> dict:
        """Requests in sources the person owns (from the web app) and their own, newest first."""
        self._expire()
        owned = [ws for ws in who.roles if who.owns(ws)]
        rows = self.store.all(f"SELECT * FROM pending_actions WHERE asked_by=? OR ws IN ({','.join('?' * len(owned))})"
                              " ORDER BY created DESC LIMIT 500", (who.id, *owned))
        items = [self._item(who, r) for r in rows]
        return {"pending": sum(i["can_decide"] for i in items), "items": items}

    def pending_count(self, who: Who) -> int:
        owned = [ws for ws in who.roles if who.owns(ws)]
        if not owned:
            return 0
        return self.store.one(f"SELECT COUNT(*) AS n FROM pending_actions WHERE status='pending' AND expires>? AND ws IN "
                              f"({','.join('?' * len(owned))})", (time.time(), *owned))["n"]

    # --- deciding --------------------------------------------------------------------------------------------------
    def _claim(self, who: Who, aid: str, status: str, reason: str | None) -> dict:
        """Move one pending request to `status` atomically: of two clicks only one wins."""
        r = self.store.one("SELECT * FROM pending_actions WHERE id=?", (aid,))
        require(r and (r["asked_by"] == who.id or who.can_read(r["ws"])), 404, "no_approval",
                "There's no such request.")
        require(who.via == "session", 403, "session_only", "Approve or reject requests from the LinkIQ web app.")
        require(who.owns(r["ws"]), 403, "owner_only", "Only an owner of this source can approve or reject its requests.")
        now = time.time()
        with self.store.tx() as db:
            won = db.execute("UPDATE pending_actions SET status=?, reason=?, decided_by=?, decided=? WHERE id=? AND "
                             "status='pending' AND expires>?", (status, reason, who.id, now, aid, now)).rowcount == 1
        if not won:
            self._expire()
            r = self.store.one("SELECT * FROM pending_actions WHERE id=?", (aid,))
            self.store.audit(r["ws"], who.id, f"approval.{'approve' if status == 'approved' else 'reject'}", "refused",
                             id=aid, status=r["status"])
            raise Denied(409, "expired" if r["status"] == "expired" else "already_decided",
                         "This request expired: ask again for a new one." if r["status"] == "expired"
                         else f"This request was already {r['status']}.")
        return r

    def approve(self, who: Who, aid: str) -> dict:
        r = self._claim(who, aid, "approved", None)
        try:  # the frozen arguments, exactly as requested; systems.call protects the result as for every call
            result = self.systems.call(who, r["ws"], r["tool"], json.loads(r["arguments"]), confirmed=True)
        except Exception as exc:  # noqa: BLE001 - the failure is recorded and shown; nothing runs again
            msg = exc.message if isinstance(exc, Denied) else "The system couldn't run the call."
            if not isinstance(exc, Denied):
                log.exception("approved call failed")
            with self.store.tx() as db:
                db.execute("UPDATE pending_actions SET status='failed', error=? WHERE id=?", (msg[:500], aid))
            self.store.audit(r["ws"], who.id, "approval.approve", "failed", id=aid, tool=r["tool"])
            self._decided(who, r, "failed", code=getattr(exc, "code", None))
            self._tell(r, f"Your request “{r['title']}” was approved but failed: {msg}")
            return self.get(who, aid)
        kept = {k: result[k] for k in ("columns", "capped", "withheld_columns", "masked", "call")}
        kept["rows"] = result["rows"][:KEPT_ROWS]
        with self.store.tx() as db:
            db.execute("UPDATE pending_actions SET result=? WHERE id=?", (json.dumps(kept, default=str), aid))
        self.store.audit(r["ws"], who.id, "approval.approve", id=aid, tool=r["tool"], rows=len(result["rows"]))
        self._decided(who, r, "approved", **decisions.fields({}, result))
        self._tell(r, f"Your request “{r['title']}” was approved and ran.")
        return self.get(who, aid)

    def reject(self, who: Who, aid: str, reason: str = "") -> dict:
        reason = (reason or "").strip()[:500]
        r = self._claim(who, aid, "rejected", reason or None)
        self.store.audit(r["ws"], who.id, "approval.reject", id=aid, tool=r["tool"])
        self._decided(who, r, "rejected")
        self._tell(r, f"Your request “{r['title']}” was rejected" + (f": {reason}" if reason else "."))
        return self.get(who, aid)

    def _decided(self, who: Who, r: dict, kind: str, **data) -> None:
        """F38: the decision on the frozen call (argument names; values only where they don't look personal)."""
        data = {"tool": r["tool"], "arguments": decisions.tool_arguments(json.loads(r["arguments"]))} | data
        decisions.record(self.store, r["ws"], who.id, who.via, "approval", kind, approval=r["id"], asked_by=r["asked_by"],
                         question=decisions.clean_question(r["question"]), **data)

    def _tell(self, r: dict, text: str) -> None:
        notify = {"whatsapp": self.notify, "slack": self.notify_slack}.get(r["via"])
        if notify:
            try:
                notify(r["asked_by"], text)
            except Exception:  # noqa: BLE001 - the outcome is on the Approvals page either way
                log.warning("approval notice not sent")
