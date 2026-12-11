"""What LinkIQ does, independent of HTTP: ask, conversations, semantic search, suggestions, saved tools."""
from __future__ import annotations

import json
import re
import threading
import time
import uuid

from .auth import Denied, Who, require
from .planner import Planner
from .query import compile_plan, run
from .sie import SIE
from .store import Store
from .workspaces import Workspaces


class Service:
    def __init__(self, store: Store, workspaces: Workspaces, sie: SIE):
        self.store, self.ws, self.sie = store, workspaces, sie
        from .memory import Memory
        self.memory = Memory(store, sie)
        self.planner = Planner(sie, self.memory)
        from .search import SearchIndex
        self.index = SearchIndex(store, workspaces, sie, mask=getattr(workspaces, "mask_values", None))
        self._search: dict[str, dict] = {}
        self._search_lock = threading.Lock()
        from .systems import Systems
        self.systems = Systems(store, workspaces, sie)
        from .router import Router
        self.router = Router(sie)

    # --- ask ------------------------------------------------------------------------------------------------------
    def _mask(self, ws: str, meta: dict, result: dict) -> dict:
        """Mask personal spans in columns LinkIQ found to carry them (F7), whatever path produced the rows."""
        masked = meta.get("mask", {})
        for label, origin in (result.pop("origins", None) or {}).items():
            if origin and origin[1] in masked.get(origin[0], []):
                vals = self.ws.mask_values(ws, origin[0], origin[1], [r.get(label) for r in result["rows"]])
                for r, v in zip(result["rows"], vals):
                    r[label] = v
                result.setdefault("masked", []).append(label)
        return result

    def ask_all(self, who: Who, question: str, conversation: str | None = None, workspace: str | None = None) -> dict:
        """F19: one question across every source the person can read. Follow-ups stay with their conversation's
        source; otherwise SIE routes, and an unclear route asks back with the candidate sources."""
        question = (question or "").strip()
        require(0 < len(question) <= 500, 422, "invalid_question", "Ask a question of up to 500 characters.")
        from . import guard
        blocked, guard_step = guard.check(self.sie, question)  # F21: before routing reads the question
        if blocked:
            self.store.audit(None, who.id, "ask_all", "blocked", question=question[:200], via=who.via,
                             guard=guard_step.get("result"))
            return {"kind": "refusal", "question": question, "message": blocked["message"], "trace": [guard_step],
                    "planner": "guard", "interpreted": None}
        if conversation:
            conv = self.store.one("SELECT workspace FROM conversations WHERE id=? AND user_id=?", (conversation, who.id))
            require(conv, 404, "no_conversation", "That conversation isn't yours.")
            out = self.ask(who, conv["workspace"], question, conversation, guarded=guard_step)
            out["trace"].insert(0, {"step": "route", "how": "follow-up: same source as the conversation"})
            return out
        if workspace:
            out = self.ask(who, workspace, question, guarded=guard_step)
            out["trace"].insert(0, {"step": "route", "how": "your choice of source"})
            return out
        sources = {ws: info for ws in who.roles if (info := self.ws.get(ws))}
        require(sources, 404, "no_sources", "Connect a database or a system first.")
        from .router import describe_choices
        r = self.router.route(question, sources)
        if "workspace" in r:
            out = self.ask(who, r["workspace"], question, guarded=guard_step)
            out["trace"].insert(0, r["trace"])
            out["routed"] = {"workspace": r["workspace"], "label": sources[r["workspace"]]["label"]}
            return out
        choices = describe_choices(r["choices"], sources)
        self.store.audit(None, who.id, "ask_all", "clarify", question=question[:200], via=who.via)
        return {"kind": "clarify", "question": question, "message": "Which source should answer this? It could be "
                + " or ".join(c["label"] for c in choices) + ".", "sources": choices, "trace": [guard_step, r["trace"]],
                "planner": "router", "interpreted": None}

    def ask(self, who: Who, ws: str, question: str, conversation: str | None = None,
            choice: dict | None = None, guarded: dict | None = None) -> dict:
        require(who.can_read(ws), 403, "no_access", "You don't have access to that workspace.")
        question = (question or "").strip()
        require(0 < len(question) <= 500, 422, "invalid_question", "Ask a question of up to 500 characters.")
        if conversation:
            conv = self.store.one("SELECT * FROM conversations WHERE id=? AND user_id=?", (conversation, who.id))
            require(conv and conv["workspace"] == ws, 404, "no_conversation", "That conversation isn't yours or is in another workspace.")
        started = time.perf_counter()
        w = self.ws.get(ws)
        from . import guard
        blocked, guard_step = (None, guarded) if guarded else guard.check(self.sie, question)  # F21: first
        if blocked:
            out = {"question": question, "interpreted": None, "trace": [guard_step], "planner": "guard", "workspace": ws,
                   "workspace_label": w["label"], "kind": "refusal", "message": blocked["message"],
                   "ms": round((time.perf_counter() - started) * 1000)}
            out["conversation"] = self._save_turn(who, ws, conversation, question, out)
            self.store.audit(ws, who.id, "ask", "blocked", question=question[:200], planner="guard", via=who.via,
                             guard=guard_step.get("result"))
            return out
        if w["kind"] == "system":
            out = self._ask_system(who, ws, w, question, conversation, started)
            out["trace"].insert(0, guard_step)
            return out
        turns = self.store.all("SELECT question, response FROM turns WHERE conversation=? ORDER BY created DESC LIMIT 4",
                               (conversation,)) if conversation else []
        history = []
        for t in reversed(turns):  # oldest first; expand() uses the latest successful one
            r = json.loads(t["response"])
            history.append({"question": r.get("interpreted") or t["question"], "plan": r.get("plan"),
                            "status": "success" if r.get("kind") == "answer" else r.get("kind")})
        unlockable = self.ws.unlockable(ws) if who.role(ws) else []
        translated = None
        from .planner import PERSONAL_ASK, WRITE
        if not choice and not WRITE.search(question) and not PERSONAL_ASK.search(question):  # F13: other languages
            from .extras import translate
            names = sorted({v for cols in w["meta"].get("values", {}).values() for vals in cols.values() for v in vals})[:400]
            words = sorted({x.replace("_", " ") for t in w["meta"]["shared"] for x in [t.split(".")[-1]] +
                            [c["name"] for c in w["meta"]["tables"][t] if c["name"] not in w["meta"]["pii"].get(t, [])
                             and not c["name"].endswith("_id")]})
            values = [v for cols in w["meta"].get("values", {}).values() for vals in cols.values() for v in vals]
            known = {re.sub(r"\W", "", x.lower()) for v in values for x in v.split()} - {""}
            translated = self.sie.safe(translate, self.sie, question, names, words, known)
        if choice:  # F10: the person picked one of the offered readings: run exactly that plan, remember it
            from .planner import Result
            compile_plan(choice, w["meta"])
            res = Result(question=question, plan=choice, planner="choice",
                         trace=[{"step": "plan", "how": "your choice (remembered for next time)"}])
            self.memory.remember(ws, w["meta"], question, choice, verified=True, source="choice")
        else:
            if translated and not translated["english"]:
                from .planner import Result
                res = Result(question=question, clarify="I couldn't read that question reliably. Could you ask it in English, "
                             "or name the measure and grouping (for example “revenue by year”)?",
                             trace=[{"step": "translate", "how": translated["how"]}])
            else:
                res = self.planner.plan(ws, w["meta"], translated["english"] if translated else question, history, unlockable)
            if translated and translated["english"]:
                res.interpreted = res.interpreted or translated["english"]
                res.trace.insert(0, {"step": "translate", "how": translated["how"], "understood_as": translated["english"],
                                     "tables": translated["names"]})
        res.trace.insert(0, guard_step)
        out = {"question": question, "interpreted": res.interpreted, "trace": res.trace, "planner": res.planner,
               "workspace": ws, "workspace_label": w["label"]}
        if res.refusal:
            out |= {"kind": "refusal", "message": res.refusal}
        elif res.unlock:
            out |= {"kind": "unlock", "message": res.clarify, "table": res.unlock, "can_unlock": who.owns(ws)}
        elif res.clarify:
            out |= {"kind": "clarify", "message": res.clarify, "choices": res.choices}
        else:
            try:
                result = self._mask(ws, w["meta"], run(self.ws.url(ws), compile_plan(res.plan, w["meta"], who.scopes.get(ws))))
                if result.get("scope"):
                    res.trace.append({"step": "access", "how": "your row rules", "result": "; ".join(result["scope"])})
                if res.planner not in ("memory", "choice") and not translated:
                    self.memory.remember(ws, w["meta"], res.interpreted or question, res.plan)
                out |= {"kind": "answer", "plan": res.plan, **result,
                        "sources": [{"table": t, "rows": w["meta"]["rows"].get(t)} for t in result["tables"]],
                        "withheld": {t: c for t, c in w["meta"]["pii"].items() if t in result["tables"]}}
            except Denied as exc:
                out |= {"kind": "refusal" if exc.code == "personal_data" else "clarify", "message": exc.message}
            except Exception as exc:  # database problems are shown, never hidden
                out |= {"kind": "error", "message": f"The database couldn't run that: {str(exc).splitlines()[0][:200]}"}
        out["ms"] = round((time.perf_counter() - started) * 1000)
        conversation = self._save_turn(who, ws, conversation, question, out)
        out["conversation"] = conversation
        self.store.audit(ws, who.id, "ask", out["kind"], question=question[:200], planner=res.planner,
                         rows=len(out.get("rows", [])), ms=out["ms"], via=who.via)
        return out

    # --- company systems over HTTPS (systems.py) -----------------------------------------------------------------
    def _ask_system(self, who: Who, ws: str, w: dict, question: str, conversation: str | None, started: float) -> dict:
        from .planner import PERSONAL_ASK
        out = {"question": question, "interpreted": None, "trace": [], "planner": "tool", "workspace": ws, "workspace_label": w["label"]}
        if m := PERSONAL_ASK.search(question):
            out |= {"kind": "refusal", "message": f"{m.group(1).capitalize()} is personal data, so LinkIQ withholds it from every answer."}
            out["trace"].append({"step": "guard", "how": "rule", "result": "personal data refused"})
        else:
            p = self.systems.plan(w, question, out["trace"])
            if p["kind"] == "call":
                try:
                    out |= self._tool_answer(who, ws, w, p["tool"]["name"], p["arguments"], out["trace"])
                except Denied as exc:
                    out |= {"kind": "error" if exc.status >= 500 else "clarify", "message": exc.message}
            else:
                out |= p
        return self._finish_system_turn(who, ws, conversation, question, out, started)

    def _tool_answer(self, who: Who, ws: str, w: dict, name: str, args: dict, trace: list, confirmed: bool = False) -> dict:
        result = self.systems.call(who, ws, name, args, confirmed=confirmed)
        trace.append({"step": "call", "how": result["call"], "ms": result["call_ms"]})
        return {"kind": "answer", **result, "sql": None, "sources": [{"table": f"{w['label']} · {result['tool']['title']}", "rows": None}],
                "withheld": {result["tool"]["title"]: result["withheld_columns"]} if result["withheld_columns"] else {}}

    def _finish_system_turn(self, who, ws, conversation, question, out, started) -> dict:
        out["ms"] = round((time.perf_counter() - started) * 1000)
        if conversation:
            conv = self.store.one("SELECT * FROM conversations WHERE id=? AND user_id=?", (conversation, who.id))
            require(conv and conv["workspace"] == ws, 404, "no_conversation", "That conversation isn't yours or is in another workspace.")
        out["conversation"] = self._save_turn(who, ws, conversation, question, out)
        self.store.audit(ws, who.id, "ask", out["kind"], question=question[:200], planner="tool",
                         tool=(out.get("tool") or {}).get("name"), rows=len(out.get("rows", [])), ms=out["ms"], via=who.via)
        return out

    def call_tool(self, who: Who, ws: str, name: str, args: dict | None, question: str = "", conversation: str | None = None,
                  confirmed: bool = False) -> dict:
        """Run a system tool the person filled in or confirmed. With a question, the answer joins the conversation."""
        require(who.can_read(ws), 403, "no_access", "You don't have access to that workspace.")
        w = self.ws.get(ws)
        require(w["kind"] == "system", 404, "not_a_system", "That workspace isn't a connected system.")
        if conversation:
            conv = self.store.one("SELECT * FROM conversations WHERE id=? AND user_id=?", (conversation, who.id))
            require(conv and conv["workspace"] == ws, 404, "no_conversation", "That conversation isn't yours or is in another workspace.")
        started = time.perf_counter()
        trace = [{"step": "plan", "how": "inputs checked and confirmed by you" if confirmed else "inputs filled in by you"}]
        out = {"question": question or name, "interpreted": None, "trace": trace, "planner": "tool", "workspace": ws,
               "workspace_label": w["label"]}
        out |= self._tool_answer(who, ws, w, name, args or {}, trace, confirmed=confirmed)
        if not question:
            out["ms"] = round((time.perf_counter() - started) * 1000)
            return out
        return self._finish_system_turn(who, ws, conversation, question, out, started)

    def _save_turn(self, who: Who, ws: str, conversation: str | None, question: str, out: dict) -> str:
        now = time.time()
        stored = {k: v for k, v in out.items() if k != "rows"} | {"rows": out.get("rows", [])[:200]}
        with self.store.tx() as db:
            if not conversation:
                conversation = "c_" + uuid.uuid4().hex[:12]
                db.execute("INSERT INTO conversations VALUES (?,?,?,?,0,?,?)", (conversation, who.id, ws, question[:80], now, now))
            else:
                db.execute("UPDATE conversations SET updated=? WHERE id=?", (now, conversation))
            db.execute("INSERT INTO turns VALUES (?,?,?,?,?)", ("t_" + uuid.uuid4().hex[:12], conversation, question,
                                                                json.dumps(stored, default=str), now))
        return conversation

    def run_plan(self, who: Who, ws: str, plan: dict) -> dict:
        """Run a plan directly (saved tools, MCP `query`): the same checks as any question."""
        require(who.can_read(ws), 403, "no_access", "You don't have access to that workspace.")
        meta = self.ws.get(ws)["meta"]
        result = self._mask(ws, meta, run(self.ws.url(ws), compile_plan(plan, meta, who.scopes.get(ws))))
        self.store.audit(ws, who.id, "query", rows=len(result["rows"]), via=who.via)
        return result

    # --- conversations ----------------------------------------------------------------------------------------------
    def conversations(self, who: Who, ws: str | None = None) -> list[dict]:
        rows = self.store.all("SELECT c.*, (SELECT count(*) FROM turns t WHERE t.conversation=c.id) AS turns FROM conversations c "
                              "WHERE user_id=? ORDER BY pinned DESC, updated DESC LIMIT 200", (who.id,))
        return [r for r in rows if r["workspace"] in who.roles and (ws is None or r["workspace"] == ws)]

    def conversation(self, who: Who, cid: str) -> dict:
        conv = self.store.one("SELECT * FROM conversations WHERE id=? AND user_id=?", (cid, who.id))
        require(conv, 404, "no_conversation", "Conversation not found.")
        turns = [json.loads(t["response"]) | {"id": t["id"], "created": t["created"]} for t in self.store.all(
            "SELECT * FROM turns WHERE conversation=? ORDER BY created", (cid,))]
        return conv | {"turns": turns}

    def update_conversation(self, who: Who, cid: str, title: str | None = None, pinned: bool | None = None) -> None:
        self.conversation(who, cid)
        with self.store.tx() as db:
            if title is not None:
                require(0 < len(title.strip()) <= 80, 422, "invalid_title", "Use 1–80 characters.")
                db.execute("UPDATE conversations SET title=? WHERE id=?", (title.strip(), cid))
            if pinned is not None:
                db.execute("UPDATE conversations SET pinned=? WHERE id=?", (int(pinned), cid))

    def delete_conversation(self, who: Who, cid: str) -> None:
        self.conversation(who, cid)
        with self.store.tx() as db:
            db.execute("DELETE FROM turns WHERE conversation=?", (cid,))
            db.execute("DELETE FROM conversations WHERE id=?", (cid,))

    def summary(self, who: Who, cid: str) -> dict:
        """What was asked and found, built from the stored answers (no model call, so it never invents numbers)."""
        conv = self.conversation(who, cid)
        points = []
        for t in conv["turns"]:
            q = t.get("interpreted") or t["question"]
            if t.get("kind") == "answer" and t.get("rows"):
                cols, row = t["columns"], t["rows"][0]
                if len(t["rows"]) == 1 and len(cols) == 1:
                    found = f"{_fmt(row[cols[0]])}"
                else:
                    label = " ".join(str(row[c]) for c in cols[:-1]) or cols[-1]
                    found = f"{len(t['rows'])} row{'s' if len(t['rows']) != 1 else ''}; first: {label} ({_fmt(row[cols[-1]])})"
                points.append({"question": q, "found": found})
            elif t.get("kind") in ("refusal", "unlock", "clarify", "error"):
                points.append({"question": q, "found": t.get("message", "")[:160]})
        tables = sorted({s["table"] for t in conv["turns"] for s in t.get("sources", [])})
        return {"title": conv["title"], "questions": len(conv["turns"]), "points": points, "tables": tables}

    # --- search by meaning and exact words (search.py) ------------------------------------------------------------
    def search(self, who: Who, ws: str, query: str, limit: int = 10, mode: str = "hybrid") -> dict:
        require(not who.scopes.get(ws), 403, "scoped", "Your access covers only some rows here, so this is limited to "
                "questions, where your rules are applied. Ask a question instead.")
        require(who.can_read(ws), 403, "no_access", "You don't have access to that workspace.")
        query = (query or "").strip()
        require(0 < len(query) <= 200, 422, "invalid_query", "Search for up to 200 characters.")
        require(mode in ("hybrid", "dense", "sparse"), 422, "invalid_mode", "Mode is hybrid, dense or sparse.")
        require(self.ws.get(ws)["kind"] != "system", 422, "not_searchable", "Search covers databases and datasets. Ask a system instead.")
        require(self.sie.ready(), 503, "sie_down", "Search needs Superlinked SIE (set LINKIQ_SIE_API_KEY, or run make sie).")
        out = self.index.search(ws, query, limit, mode)
        self.store.audit(ws, who.id, "search", query=query[:120], hits=len(out["hits"]), via=who.via)
        return out

    # --- suggestions (SIE rerank) --------------------------------------------------------------------------------
    def suggestions(self, who: Who, ws: str, context: str = "") -> list[str]:
        require(who.can_read(ws), 403, "no_access", "You don't have access to that workspace.")
        w = self.ws.get(ws)
        meta = w["meta"]
        if w["kind"] == "system":  # a system's suggestions are its enabled tools
            return [t["title"] for t in meta.get("tools", []) if t.get("enabled")][:6]
        pool = list(dict.fromkeys(self._candidates(ws, meta) + [t["question"] for t in self.saved_tools(who, ws)]))
        if not context:
            last = self.store.one("SELECT t.question FROM turns t JOIN conversations c ON c.id=t.conversation "
                                  "WHERE c.user_id=? AND c.workspace=? ORDER BY t.created DESC LIMIT 1", (who.id, ws))
            context = last["question"] if last else "top revenue, totals and trends by category and year"
        if context and len(pool) > 4:
            scores = self.sie.safe(self.sie.rerank, context, pool)
            if scores:
                pool = [p for _, p in sorted(zip(scores, pool), key=lambda x: -x[0]) if p.lower() != context.lower()]
        return pool[:6]

    def _candidates(self, ws: str, meta: dict) -> list[str]:
        """Questions built from this schema, kept only if the rules plan them (so every chip answers)."""
        key = json.dumps([ws, meta["shared"]])
        if getattr(self, "_cand_key", {}).get(ws) == key:
            return self._cand[ws]
        num_types = {"smallint", "integer", "bigint", "numeric", "real", "double precision"}
        raw = []
        for t in meta["shared"]:
            name = t.split(".", 1)[1].replace("_", " ")
            name = name if name.endswith("s") else name[:-1] + "ies" if name.endswith("y") else name + "s"
            cols = meta["tables"][t]
            pii = set(meta["pii"].get(t, []))
            nums = [c["name"] for c in cols if c["type"] in num_types and c["name"] not in pii
                    and not c["name"].endswith(("_id", "_to", "_by", "_code")) and c["name"] not in ("id", "year")]
            rows = meta.get("rows", {}).get(t) or 0
            cats = [c for c, v in meta.get("values", {}).get(t, {}).items()
                    if c not in pii and 2 <= len(v) <= 40 and len(v) <= rows * 0.5]  # near-unique columns group nothing
            dates = [c["name"] for c in cols if c["type"].startswith(("date", "timestamp"))]
            measure = next((n for n in nums if n in ("total", "amount", "revenue", "sales", "value")), nums[0] if nums else None)
            mtext = "revenue" if measure in ("total", "amount", "revenue", "sales") else (measure or "").replace("_", " ")
            for cat in cats[:2]:
                raw.append(f"How many {name} per {cat.replace('_', ' ')}")
                if measure:
                    raw.append(f"Top 5 {cat.replace('_', ' ')} by {mtext}")
            if measure and dates:
                raw.append(f"{mtext.capitalize()} by year")
        money = any(c["name"] in ("total", "amount", "revenue", "sales") or c["name"] == "unit_price"
                    for t in meta["shared"] for c in meta["tables"][t])
        for t in meta["shared"]:  # small lookup tables with a name: "Top 5 genres by revenue"
            cols = {c["name"] for c in meta["tables"][t]}
            if money and cols & {"name", "title"} and 2 < (meta.get("rows", {}).get(t) or 0) <= 500 \
                    and t.split(".", 1)[1] not in ("employee", "customer", "user", "users"):
                n = t.split(".", 1)[1].replace("_", " ")
                raw.insert(0, f"Top 5 {n if n.endswith('s') else n + 's'} by revenue")
        out = []
        for q in dict.fromkeys(raw):
            plan = self.planner.rules(meta, meta["shared"], q, [])
            if plan:
                try:
                    compile_plan(plan, meta)
                    out.append(q)
                except Denied:
                    pass
        self._cand_key = getattr(self, "_cand_key", {}) | {ws: key}
        self._cand = getattr(self, "_cand", {}) | {ws: out}
        return out

    # --- saved tools -----------------------------------------------------------------------------------------------
    # --- Tier 3 features (extras.py) -------------------------------------------------------------------------------
    def feedback(self, who: Who, ws: str, question: str, plan: dict, helpful: bool) -> dict:
        """F6: a thumbs-up makes the plan a verified example (and reusable at once by the plan memory)."""
        require(who.can_read(ws), 403, "no_access", "You don't have access to that workspace.")
        meta = self.ws.get(ws)["meta"]
        compile_plan(plan, meta)
        if helpful:
            self.memory.remember(ws, meta, question, plan, verified=True, source="helpful")
        self.store.audit(ws, who.id, "feedback", helpful=helpful, question=question[:120])
        return {"ok": True, "verified": helpful}

    def insight(self, who: Who, ws: str, question: str, plan: dict) -> dict:
        """F12: one sentence from the small LLM, only if every number in it is in the rows."""
        from .extras import verified_insight
        result = self.run_plan(who, ws, plan)
        out = self.sie.safe(verified_insight, self.sie, question, result["rows"])
        return out or {"text": None, "verified": False, "dropped": "the generation model isn't running"}

    def insights(self, who: Who, ws: str) -> dict:
        """F11: what people ask in this workspace, grouped by meaning. Owners only (it shows everyone's questions)."""
        from .extras import insights
        require(who.owns(ws), 403, "owner_only", "Only the owner sees what the team asks.")
        rows = self.store.all("SELECT t.question, t.response FROM turns t JOIN conversations c ON c.id = t.conversation "
                              "WHERE c.workspace=? ORDER BY t.created DESC LIMIT 2000", (ws,))
        turns = [{"question": r["question"], "kind": json.loads(r["response"]).get("kind")} for r in rows]
        require(self.sie.ready(), 503, "sie_down", "Grouping questions needs Superlinked SIE (set LINKIQ_SIE_API_KEY, or run make sie).")
        return insights(self.sie, turns)

    def columns(self, who: Who, ws: str, text: str) -> list[dict]:
        from .extras import find_columns
        require(who.can_read(ws), 403, "no_access", "You don't have access to that workspace.")
        require(self.sie.ready(), 503, "sie_down", "Needs Superlinked SIE (set LINKIQ_SIE_API_KEY, or run make sie).")
        return find_columns(self.sie, self.ws.get(ws)["meta"], text)

    def values(self, who: Who, ws: str, text: str) -> list[dict]:
        require(not who.scopes.get(ws), 403, "scoped", "Your access covers only some rows here, so this is limited to "
                "questions, where your rules are applied. Ask a question instead.")
        from .extras import match_values
        require(who.can_read(ws), 403, "no_access", "You don't have access to that workspace.")
        require(self.sie.ready(), 503, "sie_down", "Needs Superlinked SIE (set LINKIQ_SIE_API_KEY, or run make sie).")
        return match_values(self.sie, self.ws.get(ws)["meta"], text)

    def joins(self, who: Who, left: dict, right: dict) -> list[dict]:
        """F9: which columns of two shared tables line up, and value pairs that match by meaning."""
        from .extras import join_suggestions
        sides = []
        for side in (left, right):
            ws, table = side.get("ws"), side.get("table")
            require(who.can_read(ws), 403, "no_access", "You don't have access to that workspace.")
            meta = self.ws.get(ws)["meta"]
            require(table in meta["shared"], 404, "no_table", f"{table} isn't shared in {ws}.")
            from .workspaces import hidden
            # masked columns are left out too: join suggestions show example values side by side
            sides.append({"url": self.ws.url(ws), "table": table, "pii": sorted(hidden(meta, table)),
                          "columns": [(c["name"], c["type"]) for c in meta["tables"][table]]})
        return join_suggestions(self.sie, *sides)

    def models(self) -> dict:
        """F14: what SIE serves and what LinkIQ uses it for."""
        from .sie import ROLES
        st = self.sie.status()
        try:
            catalogue = self.sie.catalogue()
        except Exception:
            catalogue = []
        return {**st, "roles": [{"role": r, "model": st["models"].get(r), "use": ROLES.get(r, "")} for r in st["models"]],
                "latency": self.sie.latency(), "available": len(catalogue),
                "loaded": [m["name"] for m in catalogue if m.get("loaded")]}

    def warm(self) -> dict:
        """F14: load every model LinkIQ uses now, so the first question isn't the slow one."""
        import time as _t
        done = {}
        for role, call in (("embed", lambda: self.sie.encode(["warm up"], is_query=True)),
                           ("sparse", lambda: self.sie.sparse(["warm up"], is_query=True)),
                           ("rerank", lambda: self.sie.rerank("warm", ["up"])),
                           ("entities", lambda: self.sie.entities("warm up in Brazil", ["country"])),
                           ("classify", lambda: self.sie.classify("warm up", ["a", "b"])),
                           ("pii", lambda: self.sie.entities("mail ana@example.com", ["email"], model=self.sie.models["pii"])),
                           # labels, not output_schema: loads the same model, and works on SIE Cloud too
                           ("slots", lambda: self.sie.entities("total revenue by genre", ["measure", "grouping"],
                                                               model=self.sie.models["slots"])),
                           *((("guard", lambda: self.sie.guard("total revenue by genre")),) if self.sie.models.get("guard") else ())):
            t = _t.perf_counter()
            try:
                call()
                done[role] = round((_t.perf_counter() - t) * 1000)
            except Exception as exc:
                done[role] = f"failed: {str(exc)[:80]}"
        return done

    def save_tool(self, who: Who, ws: str, name: str, question: str, plan: dict) -> dict:
        require(who.owns(ws), 403, "owner_only", "Only owners can save tools for the team.")
        require(re.fullmatch(r"[A-Za-z][A-Za-z0-9 _-]{1,48}", name or ""), 422, "invalid_name", "Name it with 2–49 letters, digits or spaces.")
        compile_plan(plan, self.ws.get(ws)["meta"])  # refuse anything that wouldn't run
        slug = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")
        require(not self.store.one("SELECT 1 FROM saved_tools WHERE workspace=? AND slug=?", (ws, slug)), 409, "exists",
                "A tool with that name already exists here.")
        with self.store.tx() as db:
            db.execute("INSERT INTO saved_tools VALUES (?,?,?,?,?,?,?)", (ws, slug, name, question, json.dumps(plan), who.id, time.time()))
        self.store.audit(ws, who.id, "tool.save", name=name)
        self.memory.remember(ws, self.ws.get(ws)["meta"], question, plan, verified=True, source="saved tool")
        return {"slug": slug, "name": name}

    def saved_tools(self, who: Who, ws: str) -> list[dict]:
        require(who.can_read(ws), 403, "no_access", "You don't have access to that workspace.")
        return [r | {"plan": json.loads(r["plan"])} for r in self.store.all(
            "SELECT s.*, u.name AS author FROM saved_tools s LEFT JOIN users u ON u.id=s.created_by WHERE workspace=? ORDER BY s.created DESC", (ws,))]

    def set_scope(self, who: Who, ws: str, email: str, rules: list | None) -> dict:
        """F20: an owner limits an analyst to some rows: [{"table", "column", "values"}]; empty clears it."""
        require(who.owns(ws), 403, "owner_only", "Only owners set access rules.")
        member = self.store.one("SELECT role FROM members WHERE workspace=? AND email=?", (ws, (email or "").lower()))
        require(member, 404, "no_member", "That person isn't a member here.")
        require(member["role"] != "owner", 422, "owner_scope", "Owners see every row. Make them an analyst first.")
        meta = self.ws.get(ws)["meta"]
        require(isinstance(rules, list) and len(rules) <= 10, 422, "invalid_scope", "Send up to 10 rules.")
        clean = []
        for r in rules:
            require(isinstance(r, dict), 422, "invalid_scope", "Each rule is {table, column, values}.")
            from .query import Schema
            sch = Schema(meta)
            table = sch.table(str(r.get("table") or ""))
            require(r.get("column") in sch.tables[table] and r.get("column") not in sch.pii.get(table, set()), 422,
                    "invalid_scope", f"{table} has no shared column {r.get('column')!r}.")
            vals = r.get("values")
            require(isinstance(vals, list) and 0 < len(vals) <= 50 and all(isinstance(v, (str, int, float)) for v in vals),
                    422, "invalid_scope", "values: a list of 1–50 plain values.")
            clean.append({"table": table, "column": str(r["column"]), "values": vals})
        with self.store.tx() as db:
            db.execute("UPDATE members SET scope=? WHERE workspace=? AND email=?",
                       (json.dumps(clean) if clean else None, ws, email.lower()))
        self.store.audit(ws, who.id, "member.scope", email=email.lower(), rules=clean)
        return {"email": email.lower(), "scope": clean}

    def run_tool(self, who: Who, ws: str, slug: str) -> dict:
        tool = next((t for t in self.saved_tools(who, ws) if t["slug"] == slug), None)
        require(tool, 404, "no_tool", "No saved tool with that name here.")
        return {"tool": tool["name"], "question": tool["question"], **self.run_plan(who, ws, tool["plan"])}

    def delete_tool(self, who: Who, ws: str, slug: str) -> None:
        require(who.owns(ws), 403, "owner_only", "Only owners can remove tools.")
        with self.store.tx() as db:
            db.execute("DELETE FROM saved_tools WHERE workspace=? AND slug=?", (ws, slug))
        self.store.audit(ws, who.id, "tool.delete", slug=slug)


def _fmt(v) -> str:
    if isinstance(v, float):
        return f"{v:,.2f}"
    if isinstance(v, int) and not (1900 <= v <= 2100):
        return f"{v:,}"
    return str(v)
