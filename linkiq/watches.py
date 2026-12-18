"""F34: watches. A saved tool or stored plan, re-run on a schedule as its owner, with an alert when the number moves.

A run calls no model: the plan is fixed, so it is compiled by `query.compile_plan` with the owner's *current* row rules
and sharing agreements (the person is rebuilt from the store each run) and run read-only. Comparisons are plain Python.
Anything that would make the answer stale or unsafe pauses the watch with the reason (lost access, removed tool, a plan
the schema no longer accepts, a masked column, no longer one number) instead of sending a number. Alerts carry the
watch's name, its source and the number, never rows.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import threading
import time
import uuid

from . import decisions
from .auth import Denied, Who, require
from .query import compile_plan, run
from .systems import Http, check_url

log = logging.getLogger("linkiq.watches")
PERIODS = {"hourly": 3600, "daily": 86400, "weekly": 7 * 86400}
CONDITIONS = ("change", "above", "below", "change_pct")
MAX_PER_PERSON = 50
KEEP_RUNS = 5  # runs shown per watch in the list


def due(w: dict, now: float) -> bool:
    return bool(w["active"]) and w["next_run"] <= now


def scalar(result: dict) -> float | None:
    """The answer as one number (one row, one numeric column), else None."""
    rows, cols = result.get("rows") or [], result.get("columns") or []
    if len(rows) != 1 or len(cols) != 1:
        return None
    v = rows[0].get(cols[0])
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else None


def digest(result: dict) -> str:
    return hashlib.sha256(json.dumps([result.get("columns"), result.get("rows")], sort_keys=True, default=str).encode()).hexdigest()


def met(condition: str, threshold: float | None, value: float | None) -> bool:
    return value is not None and ((condition == "above" and value > threshold) or (condition == "below" and value < threshold))


def check(condition: str, threshold: float | None, ref: dict, firing: bool, value: float | None, dig: str) -> tuple[bool, dict, bool]:
    """(alert?, new reference, new firing). One alert per crossing: above/below alert when they become true; change
    conditions compare with the reference (the baseline or the value at the last alert), which moves only on an alert."""
    now = {"value": value, "digest": dig}
    if condition in ("above", "below"):
        on = met(condition, threshold, value)
        return on and not firing, ref, on
    if condition == "change":
        alert = dig != ref.get("digest")
    else:  # change_pct
        old = ref.get("value")
        alert = value is not None and old is not None and (
            value != 0 if old == 0 else abs(value - old) / abs(old) * 100 > threshold)
    return alert, (now if alert else ref), False


def _num(v: float | None) -> str:
    if v is None:
        return "–"
    return f"{int(v):,}" if float(v).is_integer() else f"{v:,.4f}".rstrip("0").rstrip(".")


def alert_text(w: dict, label: str, ref: dict, value: float | None, rows: int) -> str:
    head, old = f"{w['name']} ({label})", ref.get("value")
    c, t = w["condition"], w["threshold"]
    if c == "above":
        return f"{head}: {_num(value)} is above {_num(t)}."
    if c == "below":
        return f"{head}: {_num(value)} is below {_num(t)}."
    if c == "change_pct":
        pct = "from 0" if not old else f"{(value - old) / abs(old) * 100:+.1f}% from {_num(old)}"
        return f"{head}: {_num(value)}, {pct}."
    return f"{head}: {_num(value)} (was {_num(old)})." if value is not None else f"{head}: the answer changed ({rows} rows)."


class Watches:
    def __init__(self, store, auth, service, whatsapp=None, interval: float = 60):
        self.store, self.auth, self.service, self.whatsapp = store, auth, service, whatsapp
        self.interval = interval
        self.http = Http()  # checked and pinned to the vetted address, like every outbound call
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # --- a person's watches -----------------------------------------------------------------------------------------
    def create(self, who: Who, ws: str, data: dict) -> dict:
        require(who.via == "session", 403, "session_only", "Set up watches from the web app.")
        require(who.can_read(ws), 403, "no_access", "You don't have access to that workspace.")
        name = str(data.get("name") or "").strip()
        require(0 < len(name) <= 80, 422, "invalid_name", "Name the watch in up to 80 characters.")
        schedule, condition = data.get("schedule"), data.get("condition")
        require(schedule in PERIODS, 422, "invalid_schedule", "Run it hourly, daily or weekly.")
        require(condition in CONDITIONS, 422, "invalid_condition", "Alert on any change, above, below or a change by more than N%.")
        threshold = data.get("threshold")
        if condition == "change":
            threshold = None
        else:
            require(isinstance(threshold, (int, float)) and not isinstance(threshold, bool) and math.isfinite(threshold), 422,
                    "invalid_threshold", "Give the number to compare with.")
            require(condition != "change_pct" or threshold > 0, 422, "invalid_threshold", "The change must be more than 0%.")
        tool, plan = data.get("tool"), data.get("plan")
        require((tool is None) != (plan is None), 422, "invalid_watch", "Watch a saved tool or a plan, one of them.")
        require(tool is None or isinstance(tool, str), 422, "invalid_watch", "'tool' must be a saved tool's slug.")
        require(plan is None or isinstance(plan, dict), 422, "invalid_plan", "The plan must be an object.")
        webhook = str(data.get("webhook") or "").strip() or None
        if webhook:
            webhook = check_url(webhook)
        whatsapp = bool(data.get("whatsapp"))
        require(not whatsapp or self._phone(who.id), 422, "no_whatsapp", "Link a WhatsApp number first (Use in Claude / Cursor).")
        count = self.store.one("SELECT count(*) AS n FROM watches WHERE user_id=?", (who.id,))["n"]
        require(count < MAX_PER_PERSON, 422, "too_many", f"You can have up to {MAX_PER_PERSON} watches.")
        w = {"ws": ws, "tool": tool, "plan": json.dumps(plan) if plan is not None else None}
        try:
            result = self._execute(w, who)
        except Denied as exc:
            raise Denied(422, "cannot_watch", exc.message) from None
        except Exception:  # noqa: BLE001 - the source is down: say so, keep nothing
            log.exception("watch baseline failed")
            raise Denied(502, "source_unreachable", "Couldn't run it on the source just now. Try again in a moment.") from None
        value = scalar(result)
        require(condition == "change" or value is not None, 422, "not_a_number",
                "This answer isn't a single number. Watch it for any change instead.")
        now = time.time()
        wid = "wt_" + uuid.uuid4().hex[:12]
        firing = met(condition, threshold, value)  # already past the line: alert on the next crossing, not every run
        with self.store.tx() as db:
            db.execute("INSERT INTO watches (id, user_id, ws, name, tool, plan, schedule, condition, threshold, webhook, whatsapp,"
                       " ref, firing, last_value, last_run, next_run, created) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (wid, who.id, ws, name, tool, w["plan"], schedule, condition, threshold, webhook, int(whatsapp),
                        json.dumps({"value": value, "digest": digest(result)}), int(firing), json.dumps(value), now,
                        now + PERIODS[schedule], now))
            db.execute("INSERT INTO watch_runs (watch, created, status, value, message) VALUES (?,?,?,?,?)",
                       (wid, now, "ok", json.dumps(value), "Baseline"))
        self.store.audit(ws, who.id, "watch.create", watch=wid, schedule=schedule, condition=condition)
        return {"id": wid, "name": name, "value": value, "met": firing}

    def list(self, who: Who, ws: str | None = None) -> list[dict]:
        rows = self.store.all("SELECT w.*, s.label FROM watches w LEFT JOIN workspaces s ON s.id=w.ws WHERE w.user_id=?"
                              + (" AND w.ws=?" if ws else "") + " ORDER BY w.created DESC", (who.id, ws) if ws else (who.id,))
        out = []
        for r in rows:
            runs = self.store.all("SELECT created, status, value, message FROM watch_runs WHERE watch=? ORDER BY seq DESC LIMIT ?",
                                  (r["id"], KEEP_RUNS))
            out.append({k: r[k] for k in ("id", "ws", "label", "name", "tool", "schedule", "condition", "threshold", "webhook",
                                          "reason", "last_run", "next_run", "created")}
                       | {"active": bool(r["active"]), "whatsapp": bool(r["whatsapp"]), "plan": json.loads(r["plan"]) if r["plan"] else None,
                          "last_value": json.loads(r["last_value"]) if r["last_value"] else None,
                          "runs": [x | {"value": json.loads(x["value"]) if x["value"] else None} for x in runs]})
        return out

    def _own(self, who: Who, wid: str) -> dict:
        w = self.store.one("SELECT * FROM watches WHERE id=? AND user_id=?", (wid, who.id))
        require(w, 404, "no_watch", "That watch doesn't exist.")
        return w

    def set_active(self, who: Who, wid: str, active: bool) -> dict:
        require(who.via == "session", 403, "session_only", "Change watches from the web app.")
        w = self._own(who, wid)
        with self.store.tx() as db:  # resuming runs it at the next tick, with the checks of any run
            db.execute("UPDATE watches SET active=?, reason=?, next_run=? WHERE id=?",
                       (int(active), None if active else "Paused by you.", time.time() if active else w["next_run"], wid))
        self.store.audit(w["ws"], who.id, "watch.resume" if active else "watch.pause", watch=wid)
        return {"id": wid, "active": active}

    def delete(self, who: Who, wid: str) -> None:
        require(who.via == "session", 403, "session_only", "Change watches from the web app.")
        w = self._own(who, wid)
        with self.store.tx() as db:
            db.execute("DELETE FROM watch_runs WHERE watch=?", (wid,))
            db.execute("DELETE FROM watches WHERE id=?", (wid,))
        self.store.audit(w["ws"], who.id, "watch.delete", watch=wid)

    # --- running ----------------------------------------------------------------------------------------------------
    def _execute(self, w: dict, who: Who) -> dict:
        """The stored plan, compiled with the person's current scope and run read-only. Denied = the watch can't run."""
        ws = w["ws"]
        if w["tool"]:
            tool = next((t for t in self.service.saved_tools(who, ws) if t["slug"] == w["tool"]), None)
            require(tool, 404, "no_tool", "The saved tool was removed, or is no longer shared with you.")
            plan = tool["plan"]
        else:
            plan = json.loads(w["plan"])
        info = self.service.ws.get(ws)
        require(info["kind"] != "system" and "system_tool" not in plan, 422, "system_tool",
                "Watches run plans on databases and datasets, not system tools.")
        meta = info["meta"]
        compiled = compile_plan(plan, meta, who.scopes.get(ws))
        masked = meta.get("mask", {})
        require(not any(o and o[1] in masked.get(o[0], []) for o in compiled.origins.values()), 422, "masked_column",
                "The answer includes a column with personal details inside, which watches never send.")
        result = run(self.service.ws.url(ws), compiled)
        self.store.audit(ws, who.id, "query", rows=len(result["rows"]), via="watch")
        return result

    def tick(self, now: float | None = None) -> int:
        """Run every due watch once. Returns how many ran."""
        now = time.time() if now is None else now
        ran = 0
        for w in self.store.all("SELECT * FROM watches WHERE active=1 AND next_run<=? ORDER BY next_run", (now,)):
            try:
                self.run_one(w, now)
                ran += 1
            except Exception:  # noqa: BLE001 - one broken watch never stops the others
                log.exception("watch %s failed", w["id"])
        return ran

    def run_one(self, w: dict, now: float) -> str:
        from .alliance import BILL
        BILL.set({"ws": w["ws"]})  # F37: anything a run ever spends counts against the workspace's daily budget
        label = (self.store.one("SELECT label FROM workspaces WHERE id=?", (w["ws"],)) or {}).get("label") or "a source"
        who = self.auth.who_user(w["user_id"], "watch")
        if who is None or not who.can_read(w["ws"]):
            return self._pause(w, label, now, "You no longer have access to this source.")
        try:
            result = self._execute(w, who)
        except Denied as exc:
            return self._pause(w, label, now, exc.message)
        except Exception as exc:  # noqa: BLE001 - the source is down: try again at the next run, send nothing
            log.warning("watch %s run failed: %s", w["id"], type(exc).__name__)
            self._record(w, now, "error", None, f"Couldn't reach the source ({type(exc).__name__}). Will try again.",
                         next_run=now + PERIODS[w["schedule"]])
            return "error"
        value = scalar(result)
        if w["condition"] != "change" and value is None:
            return self._pause(w, label, now, "The answer is no longer a single number.")
        ref = json.loads(w["ref"] or "{}")
        alert, new_ref, firing = check(w["condition"], w["threshold"], ref, bool(w["firing"]), value, digest(result))
        text = alert_text(w, label, ref, value, len(result["rows"])) if alert else None
        problems = self._deliver(w, text, value, "alert") if alert else []
        self._record(w, now, "alert" if alert else "ok", value, " ".join([text or ""] + problems).strip() or None,
                     next_run=now + PERIODS[w["schedule"]], ref=new_ref, firing=firing)
        if alert:
            self.store.audit(w["ws"], w["user_id"], "watch.alert", watch=w["id"], value=value)
            meta = (self.service.ws.get(w["ws"]) or {}).get("meta") or {}
            decisions.record(self.store, w["ws"], w["user_id"], "watch", "alert", "alert", watch=w["id"], name=w["name"],
                             value=value, saved_tool=w["tool"], **decisions.fields(meta, result | {"plan": json.loads(w["plan"] or "null")}))
        return "alert" if alert else "ok"

    def _pause(self, w: dict, label: str, now: float, reason: str) -> str:
        with self.store.tx() as db:
            db.execute("UPDATE watches SET active=0, reason=? WHERE id=?", (reason, w["id"]))
        problems = self._deliver(w, f"Watch paused: {w['name']} ({label}). {reason}", None, "paused")
        self._record(w, now, "paused", None, " ".join([reason] + problems))
        self.store.audit(w["ws"], w["user_id"], "watch.paused", outcome="paused", watch=w["id"], reason=reason)
        return "paused"

    def _record(self, w: dict, now: float, status: str, value, message: str | None, next_run: float | None = None,
                ref: dict | None = None, firing: bool | None = None) -> None:
        with self.store.tx() as db:
            db.execute("UPDATE watches SET last_run=?, next_run=coalesce(?, next_run), ref=coalesce(?, ref), firing=coalesce(?, firing),"
                       " last_value=coalesce(?, last_value) WHERE id=?",
                       (now, next_run, json.dumps(ref) if ref is not None else None, None if firing is None else int(firing),
                        json.dumps(value) if value is not None else None, w["id"]))
            db.execute("INSERT INTO watch_runs (watch, created, status, value, message) VALUES (?,?,?,?,?)",
                       (w["id"], now, status, json.dumps(value) if value is not None else None, (message or "")[:1000] or None))
            db.execute("DELETE FROM watch_runs WHERE watch=? AND seq NOT IN (SELECT seq FROM watch_runs WHERE watch=? ORDER BY seq DESC LIMIT 200)",
                       (w["id"], w["id"]))

    # --- sending ----------------------------------------------------------------------------------------------------
    def _phone(self, uid: str) -> str | None:
        row = self.store.one("SELECT phone FROM wa_links WHERE user_id=? ORDER BY created DESC LIMIT 1", (uid,))
        return row["phone"] if row else None

    def _deliver(self, w: dict, text: str, value, status: str) -> list[str]:
        """In the app the run record is the notification; the webhook and WhatsApp are extra. Returns what failed."""
        problems = []
        if w["webhook"]:
            try:
                r = self.http.request("POST", w["webhook"], raw=True, timeout=10,
                                   json={"watch": w["id"], "name": w["name"], "status": status, "value": value, "text": text})
                if r.status >= 300:
                    problems.append(f"Webhook answered {r.status}.")
            except Denied as exc:
                problems.append(f"Webhook failed ({exc.message})" if exc.code == "system_unreachable"
                                else f"Webhook not called: {exc.message}")
        if w["whatsapp"] and self.whatsapp is not None and self.whatsapp.enabled and (phone := self._phone(w["user_id"])):
            from .whatsapp import clip
            self.whatsapp.send(phone, clip(text))
        return problems

    # --- the background thread (one per process) --------------------------------------------------------------------
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="linkiq-watches")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)

    def _loop(self) -> None:
        from .sie import FEATURE
        FEATURE.set("Watches (F34)")  # a run calls no model; anything that ever does is billed here
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:  # noqa: BLE001 - the store was busy: try again next round
                log.exception("watches tick failed")
            self._stop.wait(self.interval)
