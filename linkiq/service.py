"""What LinkIQ does, independent of HTTP: ask, conversations, semantic search, suggestions, saved tools."""
from __future__ import annotations

import contextvars
import json
import re
import threading
import time
import uuid

from .auth import Denied, Who, require
from .decisions import recorded
from .planner import Planner
from .query import Policy, compile_plan, run
from .sie import SIE
from .store import Store
from .workspaces import Workspaces


def _percentile(values: list[float], fraction: float) -> int:
    """Nearest-rank percentile for latency summaries; empty input stays at zero."""
    if not values:
        return 0
    index = max(0, min(len(values) - 1, round((len(values) - 1) * fraction)))
    return round(values[index])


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
        from .approvals import Approvals
        self.approvals = Approvals(store, self.systems)
        from .router import Router
        self.router = Router(sie)
        from .orchestrator import Orchestrator
        self.orchestrator = Orchestrator(self)
        from .adapt import SelfTest
        from .glossary import Glossary
        self.glossary = Glossary(store)
        self.planner.glossary = self._terms
        self.selftest = SelfTest(store, workspaces, self.planner, self.memory, sie, self.glossary)
        from .corrections import Corrections
        self.corrections = Corrections(store, self)
        from .knowledge import Knowledge
        self.knowledge = Knowledge(store, workspaces)
        from .policies import Policies
        self.policies = Policies(self)

    # --- ask ------------------------------------------------------------------------------------------------------
    @staticmethod
    def view(who: Who, ws: str, info: dict) -> dict:
        """F25: a source another org shares, as its agreement lets this person see it (tables, columns, values; for a
        system, only the shared read-only tools, without the inputs the agreement fixes)."""
        p = who.scopes.get(ws)
        if not isinstance(p, Policy):
            return info
        return info | {"meta": p.system_view(info["meta"]) if info.get("kind") == "system" else p.view(info["meta"])}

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

    @recorded("ask_all")  # F38: one decision record per outermost call
    def ask_all(self, who: Who, question: str, conversation: str | None = None, workspace: str | None = None) -> dict:
        """F19: one question across every source the person can read. Follow-ups stay with their conversation's
        source; otherwise SIE routes, and an unclear route asks back with the candidate sources."""
        question = (question or "").strip()
        require(0 < len(question) <= 500, 422, "invalid_question", "Ask a question of up to 500 characters.")
        from . import guard
        sources = {ws: self.view(who, ws, info) for ws in who.roles if (info := self.ws.get(ws))}
        routing = None
        from .orchestrator import named
        if not conversation and not workspace and len(sources) > 1 and not named(question, sources):
            # The guard and the router run side by side (both are SIE calls; routing only embeds and ranks the
            # question, it never acts on it). Nothing reads the question further unless the guard passes. The
            # router's evidence also tells the orchestrator which sources a question that names none needs (F26).
            # A question that names a source skips this: the orchestrator may answer it without any routing.
            import contextvars
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(2) as pool:
                g = pool.submit(contextvars.copy_context().run, guard.check, self.sie, question)
                routing = pool.submit(contextvars.copy_context().run, self.router.route, question, sources)
                blocked, guard_step = g.result()
                routing = None if blocked else routing.result()
        else:
            blocked, guard_step = guard.check(self.sie, question)  # F21: before anything reads the question
        if blocked:
            self.store.audit(None, who.id, "ask_all", "blocked", question=question[:200], via=who.via,
                             guard=guard_step.get("result"))
            return {"kind": "refusal", "question": question, "message": blocked["message"], "trace": [guard_step],
                    "planner": "guard", "interpreted": None}
        if conversation:
            conv = self.store.one("SELECT workspace FROM conversations WHERE id=? AND user_id=?", (conversation, who.id))
            require(conv, 404, "no_conversation", "That conversation isn't yours.")
            last = self._last_answer(conversation)
            if not workspace and len(named(question, sources)) >= 2:  # F26 across sources, kept in this conversation
                multi = self.orchestrator.answer(who, question, sources, guard_step, None, conversation=conversation)
                if multi is not None:
                    return multi
            if workspace:  # a source picked for this question: answered there, kept in the same conversation
                out = self.ask(who, workspace, question, conversation, guarded=guard_step)
                out["trace"].insert(0, {"step": "route", "how": "your choice of source, in this conversation"})
                return out
            if last and last.get("dag"):  # F26: a follow-up on a cross-source answer changes its steps, not one source
                out = self.orchestrator.follow_up(who, question, conversation, last, sources, guard_step)
                if out is not None:
                    return out
                conversation = None  # a question of its own: answered afresh below, in a new conversation
            else:  # a follow-up goes to the source of the latest answer (a conversation may move between sources)
                home = (last or {}).get("workspace") or conv["workspace"]
                how = "follow-up: same source as the latest answer"
                from .followup import expand
                if len(sources) > 1 and (not last or expand(question, [{"question": (last or {}).get("interpreted") or (last or {}).get("question"),
                                                                     "status": "success"}]) is None):
                    # a question of its own (not "only Porto" / "by year"): SIE routes it as if fresh, in this conversation
                    r = self.router.route(question, sources)
                    if not r.get("workspace"):
                        from .router import describe_choices
                        choices = describe_choices(r["choices"], sources)
                        return {"kind": "clarify", "question": question, "conversation": conversation, "sources": choices,
                                "message": "Which source should answer this? It could be " + " or ".join(c["label"] for c in choices) + ".",
                                "trace": [guard_step, r["trace"]], "planner": "router", "interpreted": None}
                    home, how = r["workspace"], "a question of its own: routed by SIE, kept in this conversation"
                out = self.ask(who, home if home in sources else conv["workspace"], question, conversation, guarded=guard_step)
                out["trace"].insert(0, {"step": "route", "how": how})
                return out
        if workspace:
            out = self.ask(who, workspace, question, guarded=guard_step)
            out["trace"].insert(0, {"step": "route", "how": "your choice of source"})
            return out
        require(sources, 404, "no_sources", "Connect a database or a system first.")
        if len(sources) > 1:  # F26: a question that needs several sources at once gets checked steps and combines
            multi = self.orchestrator.answer(who, question, sources, guard_step, (routing or {}).get("evidence"))
            if multi is not None:
                return multi
        from .router import describe_choices
        r = routing or self.router.route(question, sources)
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

    @recorded("ask")  # F38: one decision record per outermost call
    def ask(self, who: Who, ws: str, question: str, conversation: str | None = None,
            choice: dict | None = None, guarded: dict | None = None) -> dict:
        require(who.can_read(ws), 403, "no_access", "You don't have access to that workspace.")
        question = (question or "").strip()
        require(0 < len(question) <= 500, 422, "invalid_question", "Ask a question of up to 500 characters.")
        if conversation:
            conv = self.store.one("SELECT * FROM conversations WHERE id=? AND user_id=?", (conversation, who.id))
            require(conv, 404, "no_conversation", "That conversation isn't yours.")
        started = time.perf_counter()
        from .alliance import BILL
        if (bill := BILL.get()) is not None:
            bill["ws"] = ws  # F37: this source's budget (and its owner's caps on this member) apply from here on
        w = self.view(who, ws, self.ws.get(ws))
        from . import guard
        blocked, guard_step = (None, guarded) if guarded else (None, None)
        if guard_step is None and (w["kind"] == "system" or choice or guard.INJECTION.search(question)):
            blocked, guard_step = guard.check(self.sie, question)  # F21: first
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
            return self.budget_note(out)
        turns = self.store.all("SELECT question, response FROM turns WHERE conversation=? ORDER BY created DESC LIMIT 4",
                               (conversation,)) if conversation else []
        # a conversation may move between sources: only this source's own turns can be followed up here
        turns = [t for t in turns if json.loads(t["response"]).get("workspace") == ws]
        history = []
        for t in reversed(turns):  # oldest first; expand() uses the latest successful one
            r = json.loads(t["response"])
            history.append({"question": r.get("interpreted") or t["question"], "plan": r.get("plan"),
                            "status": "success" if r.get("kind") == "answer" else r.get("kind")})
        unlockable = self.ws.unlockable(ws) if who.role(ws) not in (None, "partner") else []
        defined = self._definition_reply(w, turns, question) if conversation and not choice else None  # F27
        fast = None
        if not choice and not defined:  # cost: a question the rules place word for word needs no model call at all
            fast = self.planner.fast(ws, w["meta"], question, history, unlockable)
        if guard_step is None:
            if fast:
                guard_step = {"step": "guard", "how": "rules", "result": "passed: every word is a table, column, stored "
                              "value or analysis word, so no guard model call was needed"}
            else:
                # F21 + latency: the guard model and routing side by side (routing only embeds and ranks the question;
                # nothing acts on it, and the planner uses the route only if the guard passes)
                from concurrent.futures import ThreadPoolExecutor
                with ThreadPoolExecutor(1) as pool:
                    g = pool.submit(contextvars.copy_context().run, guard.check, self.sie, question)
                    if not choice and not defined:
                        try:
                            self.planner.prefetch_route(ws, w["meta"], question)
                        except Exception:  # noqa: BLE001 - routing again later is the fallback
                            pass
                    blocked, guard_step = g.result()
                if blocked:
                    out = {"question": question, "interpreted": None, "trace": [guard_step], "planner": "guard",
                           "workspace": ws, "workspace_label": w["label"], "kind": "refusal", "message": blocked["message"],
                           "ms": round((time.perf_counter() - started) * 1000)}
                    out["conversation"] = self._save_turn(who, ws, conversation, question, out)
                    self.store.audit(ws, who.id, "ask", "blocked", question=question[:200], planner="guard", via=who.via,
                                     guard=guard_step.get("result"))
                    return out
        translated = None
        from .planner import PERSONAL_ASK, WRITE
        if not fast and not choice and not defined and not WRITE.search(question) and not PERSONAL_ASK.search(question):  # F13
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
            self.memory.remember(ws, w["meta"], question, choice, verified=True, source="choice", by=who.id)
        elif fast:
            res = fast
        else:
            if defined:  # F27: "long = milliseconds > 300000" answers the question asked back, with that definition
                from .glossary import describe
                e = defined["entry"]
                res = self.planner.plan(ws, w["meta"], defined["question"], [], unlockable, extra_terms=[e])
                res.interpreted = defined["question"]
                res.trace.insert(0, {"step": "glossary", "how": "your definition, for this answer",
                                     "result": f"{e['term']} = {describe(e)}"})
            elif translated and not translated["english"]:
                from .planner import Result
                res = Result(question=question, clarify="I couldn't read that question reliably. Could you ask it in English, "
                             "or name the measure and grouping (for example “revenue by year”)?",
                             trace=[{"step": "translate", "how": translated["how"]}])
            elif named := withheld_named(translated["english"] if translated else question, self.ws.get(ws)["meta"], w["meta"]):
                from .planner import Result  # F25: never answer with the nearest visible column instead
                res = Result(question=question, refusal=withheld_message(named),
                             trace=[{"step": "guard", "how": "rule", "result": "names a column or table not shared with you"}])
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
            if res.define:  # F27: a word nothing placed; a reply defining it answers this question
                out["define"] = res.define | {"can_save": who.owns(ws)}
        else:
            try:
                result = self._mask(ws, w["meta"], run(self.ws.url(ws), compile_plan(res.plan, w["meta"], who.scopes.get(ws))))
                if result.get("scope"):
                    res.trace.append({"step": "access", "how": "your row rules", "result": "; ".join(result["scope"])})
                if res.planner not in ("memory", "choice") and not fast and not translated and not defined:
                    self.memory.remember(ws, w["meta"], res.interpreted or question, res.plan)
                out |= {"kind": "answer", "plan": res.plan, **result,
                        "sources": [{"table": t, "rows": w["meta"]["rows"].get(t)} for t in result["tables"]],
                        "withheld": {t: c for t, c in w["meta"]["pii"].items() if t in result["tables"]}}
                if notes := self.knowledge.for_tables(who, ws, result["tables"]):
                    out["notes"] = notes  # F30: what people noted about these tables ("a June 2014 snapshot")
            except Denied as exc:
                out |= {"kind": "refusal" if exc.code in ("personal_data", "aggregate_only", "small_group", "not_shared") else "clarify", "message": exc.message}
            except Exception as exc:  # database problems are shown, never hidden
                out |= {"kind": "error", "message": f"The database couldn't run that: {str(exc).splitlines()[0][:200]}"}
        if defined:  # offer to keep it: owners save the term, everyone else suggests it to the owners
            from .glossary import describe
            e = defined["entry"]
            have = next((x for x in self.glossary.entries(ws) if x["term"] == e["term"]), None)
            out["definition"] = {"entry": e, "meaning": describe(e), "can_save": who.owns(ws),
                                 "exists": bool(have and have.get("source") != "suggested")}
        out["ms"] = round((time.perf_counter() - started) * 1000)
        self.budget_note(out)  # F37: kept with the turn, so a reloaded conversation still says so
        conversation = self._save_turn(who, ws, conversation, question, out)
        out["conversation"] = conversation
        self.store.audit(ws, who.id, "ask", out["kind"], question=question[:200], planner=res.planner,
                         rows=len(out.get("rows", [])), ms=out["ms"], via=who.via)
        return out

    def budget_note(self, out: dict) -> dict:
        """F37: when this request's daily model budget is reached, say the answer was made without models."""
        from .alliance import BILL
        from .budgets import NOTE
        bill = BILL.get()
        if "budget" not in out and self.sie.budget is not None and ((bill or {}).get("budget") or self.sie.budget.over()):
            out["budget"] = NOTE
            out.setdefault("trace", []).append({"step": "budget", "how": "daily model budget reached", "result": NOTE})
        return out

    # --- company systems over HTTPS (systems.py) -----------------------------------------------------------------
    def _ask_system(self, who: Who, ws: str, w: dict, question: str, conversation: str | None, started: float) -> dict:
        from .planner import PERSONAL_ASK
        out = {"question": question, "interpreted": None, "trace": [], "planner": "tool", "workspace": ws, "workspace_label": w["label"]}
        if m := PERSONAL_ASK.search(question):
            out |= {"kind": "refusal", "message": f"{m.group(1).capitalize()} is personal data, so LinkIQ withholds it from every answer."}
            out["trace"].append({"step": "guard", "how": "rule", "result": "personal data refused"})
        else:
            fixed = self.corrections.route(ws, question)
            tool = next((t for t in w["meta"]["tools"] if fixed and t["name"] == fixed["tool"] and t.get("enabled") and t.get("read_only")), None)
            if tool:  # F29: an owner applied a tested correction for this very question: its tool and inputs, no model call
                out["trace"].append({"step": "plan", "how": "a correction an owner applied for this question (tested, no model call)",
                                     "result": f"{tool['title']}: {fixed.get('note') or ''}"})
                p = {"kind": "call", "tool": tool, "arguments": fixed["arguments"]}
            else:
                p = self.systems.plan(w, question, out["trace"],
                                      places=lambda q: self.knowledge.places(who, q, lambda s, pl: self.run_plan(who, s, pl)["rows"]))
            if p["kind"] == "call":
                try:
                    out |= self._tool_answer(who, ws, w, p["tool"]["name"], p["arguments"], out["trace"])
                    from .systems import summarise
                    if (sm := summarise(question, out["columns"], out["rows"], bool(out.get("capped")))) and "clarify" in sm:
                        out |= {"kind": "clarify", "message": sm["clarify"], "rows": [], "columns": []}
                    elif sm:  # "how many open tickets per team": counted in Python from the tool's rows, never by a model
                        out |= {"columns": sm["columns"], "rows": sm["rows"]}
                        out["trace"].append({"step": "count", "how": "Python over the tool's rows", "result": sm["note"]})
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
            require(conv, 404, "no_conversation", "That conversation isn't yours.")
        out["conversation"] = self._save_turn(who, ws, conversation, question, out)
        self.store.audit(ws, who.id, "ask", out["kind"], question=question[:200], planner="tool",
                         tool=(out.get("tool") or {}).get("name"), rows=len(out.get("rows", [])), ms=out["ms"], via=who.via)
        return out

    @recorded("tool")  # F38: one decision record per outermost call
    def call_tool(self, who: Who, ws: str, name: str, args: dict | None, question: str = "", conversation: str | None = None,
                  confirmed: bool = False) -> dict:
        """Run a system tool the person filled in or confirmed. With a question, the answer joins the conversation."""
        require(who.can_read(ws), 403, "no_access", "You don't have access to that workspace.")
        w = self.ws.get(ws)
        require(w["kind"] == "system", 404, "not_a_system", "That workspace isn't a connected system.")
        if conversation:
            conv = self.store.one("SELECT * FROM conversations WHERE id=? AND user_id=?", (conversation, who.id))
            require(conv, 404, "no_conversation", "That conversation isn't yours.")
        tool = next((t for t in w["meta"]["tools"] if t["name"] == name), None)
        if tool and not tool.get("read_only") and not who.owns(ws) and (confirmed or who.via != "session"):
            return self.approvals.request(who, ws, name, args or {}, question)  # F35: to the owners' approval inbox
        started = time.perf_counter()
        trace = [{"step": "plan", "how": "inputs checked and confirmed by you" if confirmed else "inputs filled in by you"}]
        out = {"question": question or name, "interpreted": None, "trace": trace, "planner": "tool", "workspace": ws,
               "workspace_label": w["label"]}
        out |= self._tool_answer(who, ws, w, name, args or {}, trace, confirmed=confirmed)
        if not question:
            out["ms"] = round((time.perf_counter() - started) * 1000)
            return out
        return self._finish_system_turn(who, ws, conversation, question, out, started)

    def _last_answer(self, conversation: str) -> dict | None:
        """The latest answer in a conversation (stored response), if its latest turns hold one."""
        for t in self.store.all("SELECT question, response FROM turns WHERE conversation=? ORDER BY created DESC LIMIT 4",
                                (conversation,)):
            r = json.loads(t["response"])
            if r.get("kind") == "answer":
                return r | {"question": t["question"]}
        return None

    def _save_turn(self, who: Who, ws: str, conversation: str | None, question: str, out: dict) -> str:
        now = time.time()
        stored = {k: v for k, v in out.items() if k != "rows"} | {"rows": out.get("rows", [])[:200]}
        with self.store.tx() as db:
            if not conversation:
                conversation = "c_" + uuid.uuid4().hex[:12]
                db.execute("INSERT INTO conversations VALUES (?,?,?,?,0,?,?)", (conversation, who.id, ws, question[:80], now, now))
            else:
                db.execute("UPDATE conversations SET updated=? WHERE id=?", (now, conversation))
            turn = "t_" + uuid.uuid4().hex[:12]
            db.execute("INSERT INTO turns VALUES (?,?,?,?,?)", (turn, conversation, question, json.dumps(stored, default=str), now))
        out["turn"] = turn  # export it later: /api/turns/{turn}/export
        return conversation

    # --- export -------------------------------------------------------------------------------------------------
    def turn_rows(self, who: Who, turn: str) -> dict:
        """A stored answer, with its rows recomputed in full (up to 1,000) under the person's current access: row rules,
        personal columns and masking apply at export time, not as they were when the answer was given."""
        row = self.store.one("SELECT t.question, t.response, t.created, c.workspace FROM turns t JOIN conversations c "
                             "ON c.id=t.conversation WHERE t.id=? AND c.user_id=?", (turn, who.id))
        require(row, 404, "no_turn", "That answer isn't yours or doesn't exist.")
        require(who.can_read(row["workspace"]), 403, "no_access", "You no longer have access to that workspace.")
        r = json.loads(row["response"])
        require(r.get("kind") == "answer", 422, "not_an_answer", "Only answers can be exported.")
        if r.get("dag"):  # F26: every step again (stored plans and calls, no model), under today's access
            fresh = self.orchestrator.rerun(who, r | {"question": row["question"]})
            r |= {k: fresh[k] for k in ("rows", "columns", "capped", "scope", "steps", "combine", "combines", "masked", "withheld")}
        elif r.get("plan") and self.ws.get(row["workspace"])["kind"] != "system":
            fresh = self.run_plan(who, row["workspace"], dict(r["plan"], limit=1000))
            r |= {k: fresh[k] for k in ("rows", "columns", "sql", "capped", "scope") if k in fresh}
        return r | {"question": row["question"], "created": row["created"], "workspace": row["workspace"]}

    def export_turn(self, who: Who, turn: str, fmt: str) -> tuple[str, str, str]:
        """(body, media type, filename) as csv, json or md."""
        r = self.turn_rows(who, turn)
        self.store.audit(r["workspace"], who.id, "export.answer", format=fmt, rows=len(r.get("rows", [])), via=who.via)
        name = re.sub(r"[^a-z0-9]+", "_", r["question"].lower()).strip("_")[:40] or "answer"
        if fmt == "csv":
            return rows_csv(r.get("columns") or [], r.get("rows") or []), "text/csv", f"{name}.csv"
        if fmt == "json":
            keep = ("question", "interpreted", "workspace", "workspace_label", "columns", "rows", "sql", "call", "sources",
                    "withheld", "masked", "scope", "capped", "created", "steps", "combine", "combines")
            return json.dumps({k: r.get(k) for k in keep}, indent=2, default=str), "application/json", f"{name}.json"
        require(fmt == "md", 422, "bad_format", "Export as csv, json or md.")
        return turn_markdown(r), "text/markdown", f"{name}.md"

    def export_conversation(self, who: Who, cid: str, fmt: str) -> tuple[str, str, str]:
        conv = self.conversation(who, cid)
        self.store.audit(conv["workspace"], who.id, "export.conversation", format=fmt, via=who.via)
        name = re.sub(r"[^a-z0-9]+", "_", conv["title"].lower()).strip("_")[:40] or "conversation"
        if fmt == "json":
            return json.dumps(conv, indent=2, default=str), "application/json", f"{name}.json"
        require(fmt == "md", 422, "bad_format", "Export a conversation as md or json.")
        parts = [f"# {conv['title']}\n"] + [turn_markdown(t | {"question": t.get("question")}, level=2)
                                              for t in conv["turns"]]
        return "\n".join(parts), "text/markdown", f"{name}.md"

    @recorded("query")  # F38: one decision record per outermost call
    def run_plan(self, who: Who, ws: str, plan: dict) -> dict:
        """Run a plan directly (saved tools, MCP `query`): the same checks as any question."""
        require(who.can_read(ws), 403, "no_access", "You don't have access to that workspace.")
        meta = self.ws.get(ws)["meta"]
        result = self._mask(ws, meta, run(self.ws.url(ws), compile_plan(plan, meta, who.scopes.get(ws))))
        self.store.audit(ws, who.id, "query", rows=len(result["rows"]), via=who.via)
        return result

    # --- conversations ----------------------------------------------------------------------------------------------
    CARDS = {"map", "policy", "costs", "sources", "summary", "help"}

    def save_card(self, who: Who, ws: str, conversation: str | None, question: str, card: str, message: str, data) -> dict:
        """An in-chat card (source map, policy answer, costs, sources, summary) kept as a turn, so a conversation replays
        whole. Only plain text in a fixed shape is stored; the map is fetched again on display, under current access."""
        require(who.can_read(ws), 403, "no_access", "You don't have access to that workspace.")
        require(card in self.CARDS, 422, "bad_card", "Unknown card.")
        if conversation:
            conv = self.conversation(who, conversation, current=False)
            ws = conv["workspace"]
        text = lambda v, n=600: str(v or "")[:n]
        data = data if isinstance(data, (dict, list)) else {}
        if card == "policy":
            data = {"citations": [{"title": text(c.get("title"), 200), "label": text(c.get("label"), 200), "text": text(c.get("text"), 2000)}
                                  for c in (data.get("citations") or [])[:8] if isinstance(c, dict)]}
        elif card == "costs":
            try:
                data = {"rows": [[text(r[0], 120), float(r[1]), float(r[2]), float(r[3])] for r in (data.get("rows") or [])[:12]
                                 if isinstance(r, list) and len(r) == 4]}
            except (TypeError, ValueError):
                require(False, 422, "bad_card", "Cost rows must be numbers.")
        elif card == "sources":
            data = {"sources": [{"id": text(x.get("id"), 80), "label": text(x.get("label"), 120), "kind": text(x.get("kind"), 20)}
                                for x in (data.get("sources") or [])[:60] if isinstance(x, dict)]}
        elif card == "summary":
            data = {"points": [{"question": text(x.get("question"), 300), "found": text(x.get("found"), 300)}
                               for x in (data.get("points") or [])[:40] if isinstance(x, dict)]}
        else:
            data = {}
        out = {"kind": "command", "card": card, "question": text(question, 500), "message": text(message, 2000), "data": data}
        cid = self._save_turn(who, ws, conversation, text(question, 500), out)
        return {"conversation": cid, "turn": out["turn"]}

    def conversations(self, who: Who, ws: str | None = None) -> list[dict]:
        rows = self.store.all("SELECT c.*, (SELECT count(*) FROM turns t WHERE t.conversation=c.id) AS turns FROM conversations c "
                              "WHERE user_id=? ORDER BY pinned DESC, updated DESC LIMIT 200", (who.id,))
        return [r for r in rows if r["workspace"] in who.roles and (ws is None or r["workspace"] == ws)]

    def conversation(self, who: Who, cid: str, current: bool = True) -> dict:
        """`current`: the person must still be able to read the conversation's source, because its turns hold rows
        (a revoked share, a removed member or a deleted source ends access to earlier answers too)."""
        conv = self.store.one("SELECT * FROM conversations WHERE id=? AND user_id=?", (cid, who.id))
        require(conv, 404, "no_conversation", "Conversation not found.")
        require(not current or who.can_read(conv["workspace"]), 403, "no_access",
                "You no longer have access to the source of that conversation.")
        turns = [json.loads(t["response"]) | {"id": t["id"], "created": t["created"]} for t in self.store.all(
            "SELECT * FROM turns WHERE conversation=? ORDER BY created", (cid,))]
        if current:  # F26: a cross-source turn holds rows of every source it read, not only the home one
            others = ({s.get("workspace") for t in turns for s in t.get("steps") or [] if isinstance(s, dict)}
                      | {t.get("workspace") for t in turns}) - {None}  # every source its turns read
            require(all(who.can_read(w) for w in others), 403, "no_access",
                    "You no longer have access to one of the sources this conversation read.")
        return conv | {"turns": turns}

    def update_conversation(self, who: Who, cid: str, title: str | None = None, pinned: bool | None = None) -> None:
        self.conversation(who, cid, current=False)
        with self.store.tx() as db:
            if title is not None:
                require(0 < len(title.strip()) <= 80, 422, "invalid_title", "Use 1–80 characters.")
                db.execute("UPDATE conversations SET title=? WHERE id=?", (title.strip(), cid))
            if pinned is not None:
                db.execute("UPDATE conversations SET pinned=? WHERE id=?", (int(pinned), cid))

    def delete_conversation(self, who: Who, cid: str) -> None:
        self.conversation(who, cid, current=False)
        with self.store.tx() as db:
            db.execute("DELETE FROM turns WHERE conversation=?", (cid,))
            db.execute("DELETE FROM conversations WHERE id=?", (cid,))

    def summary(self, who: Who, cid: str) -> dict:
        """What was asked and found, built from the stored answers (no model call, so it never invents numbers)."""
        conv = self.conversation(who, cid)
        points = []
        for t in conv["turns"]:
            q = t.get("interpreted") or t.get("question", "")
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
            elif t.get("kind") == "command" and t.get("card") not in (None, "summary"):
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
    def suggestions(self, who: Who, ws: str, context: str = "", detail: bool = False):
        require(who.can_read(ws), 403, "no_access", "You don't have access to that workspace.")
        w = self.view(who, ws, self.ws.get(ws))
        meta = w["meta"]
        if w["kind"] == "system":  # a system's suggestions are its enabled tools
            return [t["title"] for t in meta.get("tools", []) if t.get("enabled")][:6]
        checked = self.checked_starters(ws, meta)  # F43: proven by the self-test, so they lead
        pool = list(dict.fromkeys(self._candidates(ws, meta) + [t["question"] for t in self.saved_tools(who, ws)]))
        if checked:
            seen: set[str] = set()
            out = [q for q in checked + pool if not (q.lower() in seen or seen.add(q.lower()))][:6]
            return {"questions": out, "checked": checked} if detail else out
        if not context:
            last = self.store.one("SELECT t.question FROM turns t JOIN conversations c ON c.id=t.conversation "
                                  "WHERE c.user_id=? AND c.workspace=? ORDER BY t.created DESC LIMIT 1", (who.id, ws))
            context = last["question"] if last else "top revenue, totals and trends by category and year"
        if context and len(pool) > 4:
            scores = self.sie.safe(self.sie.rerank, context, pool)
            if scores:
                pool = [p for _, p in sorted(zip(scores, pool), key=lambda x: -x[0]) if p.lower() != context.lower()]
        return {"questions": pool[:6], "checked": []} if detail else pool[:6]

    def checked_starters(self, ws: str, meta: dict, limit: int = 4) -> list[str]:
        """F43: self-test questions whose planner rows matched the constructed plan's, one per kind for variety,
        kept only if their plan still compiles under this person's view (no withheld or partner-hidden columns)."""
        results = self.selftest.report(ws).get("results") or []
        out, kinds = [], set()
        for r in results:
            if len(out) >= limit or r.get("outcome") != "right" or r.get("kind") in kinds:
                continue
            try:
                compile_plan(r["plan"], meta)
            except Exception:  # noqa: BLE001 - not answerable in this view: not offered
                continue
            out.append(r["question"])
            kinds.add(r.get("kind"))
        return out

    def _candidates(self, ws: str, meta: dict) -> list[str]:
        """Questions built from this schema, kept only if the rules plan them (so every chip answers)."""
        key = json.dumps([ws, meta["shared"], meta.get("pii", {})], sort_keys=True)  # a partner's view hides columns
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
        meta = self.view(who, ws, self.ws.get(ws))["meta"]
        compile_plan(plan, meta, who.scopes.get(ws))
        if helpful:
            self.memory.remember(ws, meta, question, plan, verified=True, source="helpful", by=who.id)
        self.store.audit(ws, who.id, "feedback", helpful=helpful, question=question[:120])
        return {"ok": True, "verified": helpful}

    def insight(self, who: Who, ws: str, question: str, plan: dict) -> dict:
        """F12: one sentence from the small LLM, only if every number in it is in the rows."""
        from .extras import verified_insight
        result = self.run_plan(who, ws, plan)
        trace: list = []
        out = self.sie.safe(verified_insight, self.sie, question, result["rows"], trace)
        return (out or {"text": None, "verified": False, "dropped": "the generation model isn't running"}) | {"trace": trace}

    def insights(self, who: Who, ws: str) -> dict:
        """F11: what people ask in this workspace, grouped by meaning. Owners only (it shows everyone's questions)."""
        from .extras import insights
        require(who.owns(ws), 403, "owner_only", "Only the owner sees what the team asks.")
        rows = self.store.all("SELECT t.question, t.response FROM turns t JOIN conversations c ON c.id = t.conversation "
                              "WHERE c.workspace=? ORDER BY t.created DESC LIMIT 2000", (ws,))
        turns = [{"question": r["question"], "kind": json.loads(r["response"]).get("kind")} for r in rows]
        require(self.sie.ready(), 503, "sie_down", "Grouping questions needs Superlinked SIE (set LINKIQ_SIE_API_KEY, or run make sie).")
        return insights(self.sie, turns)

    def analytics(self, who: Who, ws: str, days: int = 14) -> dict:
        """Private, deterministic usage analytics for the dashboard (no model calls, no personal columns).

        Owners see the whole workspace; everyone else sees only their own conversations. Questions are counted from
        stored turns, so the answer/asked-back/refusal figures describe real interactions rather than sampled events.
        """
        from collections import Counter
        require(who.can_read(ws), 403, "no_access", "You don't have access to that workspace.")
        require(days in (7, 14, 30, 90), 422, "invalid_window", "Choose a 7, 14, 30 or 90 day window.")
        now, since = time.time(), time.time() - days * 86400
        owner = who.owns(ws)
        turn_filter = "" if owner else " AND c.user_id=?"
        args = (ws, since) if owner else (ws, since, who.id)
        rows = self.store.all(
            "SELECT t.response, t.created FROM turns t JOIN conversations c ON c.id=t.conversation "
            f"WHERE c.workspace=? AND t.created>=?{turn_filter} ORDER BY t.created", args)
        kinds = Counter()
        sources: Counter[str] = Counter()
        planners: Counter[str] = Counter()
        latencies: list[float] = []
        by_day: dict[str, dict] = {}
        for row in rows:
            try:
                out = json.loads(row["response"] or "{}")
            except (TypeError, ValueError):
                out = {}
            kind = str(out.get("kind") or "unknown")
            kinds[kind] += 1
            day = time.strftime("%Y-%m-%d", time.gmtime(row["created"]))
            bucket = by_day.setdefault(day, {"questions": 0, "answered": 0, "latencies": []})
            bucket["questions"] += 1
            if kind == "answer":
                bucket["answered"] += 1
                for source in out.get("sources") or []:
                    if isinstance(source, dict) and source.get("table"):
                        sources[str(source["table"])] += 1
                planners[str(out.get("planner") or "rules")] += 1
                if isinstance(out.get("ms"), (int, float)) and out["ms"] >= 0:
                    latencies.append(float(out["ms"]))
                    bucket["latencies"].append(float(out["ms"]))
        daily = []
        for offset in range(days - 1, -1, -1):
            stamp = now - offset * 86400
            key = time.strftime("%Y-%m-%d", time.gmtime(stamp))
            bucket = by_day.get(key, {"questions": 0, "answered": 0, "latencies": []})
            daily.append({"date": key, "label": time.strftime("%b %d", time.gmtime(stamp)).replace(" 0", " "),
                          "questions": bucket["questions"], "answered": bucket["answered"],
                          "other": bucket["questions"] - bucket["answered"],
                          "median_ms": _percentile(sorted(bucket["latencies"]), 0.5)})
        questions = len(rows)
        answered = kinds["answer"]
        outcome_labels = {"answer": "Answered", "clarify": "Asked back", "refusal": "Refused",
                          "confirm": "Needs confirmation", "unlock": "Not shared", "error": "Couldn't run"}
        outcomes = [{"key": key, "label": label, "value": kinds[key]} for key, label in outcome_labels.items()]
        known = set(outcome_labels)
        if any(k not in known for k in kinds):
            outcomes.append({"key": "other", "label": "Other", "value": sum(v for k, v in kinds.items() if k not in known)})
        action_filter = "" if owner else " AND actor=?"
        action_args = (ws, since) if owner else (ws, since, who.id)
        action_rows = self.store.all(
            f"SELECT action FROM audit WHERE workspace=? AND created>=?{action_filter}", action_args)
        actions = Counter(r["action"] for r in action_rows)
        lat = sorted(latencies)
        return {
            "workspace": ws, "days": days, "scope": "workspace" if owner else "personal",
            "from": since, "to": now,
            "totals": {"questions": questions, "answered": answered, "asked_back": kinds["clarify"],
                       "refused": kinds["refusal"], "errors": kinds["error"],
                       "confirmations": kinds["confirm"], "answer_rate": round(100 * answered / questions) if questions else 0,
                       "median_ms": _percentile(lat, 0.5), "p95_ms": _percentile(lat, 0.95)},
            "daily": daily,
            "outcomes": outcomes,
            "sources": [{"label": label, "value": value} for label, value in sources.most_common(8)],
            "planners": [{"label": label, "value": value} for label, value in planners.most_common(8)],
            "actions": [{"label": label, "value": value} for label, value in actions.most_common(8)],
        }

    def columns(self, who: Who, ws: str, text: str) -> list[dict]:
        from .extras import find_columns
        require(who.can_read(ws), 403, "no_access", "You don't have access to that workspace.")
        require(self.sie.ready(), 503, "sie_down", "Needs Superlinked SIE (set LINKIQ_SIE_API_KEY, or run make sie).")
        return find_columns(self.sie, self.view(who, ws, self.ws.get(ws))["meta"], text)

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
            require(not who.scopes.get(ws), 403, "scoped", "Your access covers only some rows or columns there, so join "
                    "suggestions (which show example values) are off. Ask a question instead.")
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

    def _check_tool(self, w: dict, name: str, plan: dict) -> None:
        """A saved tool must be well named and must run: a checked plan, or an enabled read-only system tool."""
        require(re.fullmatch(r"[A-Za-z][A-Za-z0-9 _-]{1,48}", name or ""), 422, "invalid_name", "Name it with 2–49 letters, digits or spaces.")
        require(isinstance(plan, dict), 422, "invalid_plan", "The plan must be an object.")
        if w["kind"] == "system":  # a system call: {"system_tool": name, "arguments": {...}}, read-only tools only
            from .systems import check_arguments
            tool = next((t for t in w["meta"].get("tools", []) if t["name"] == plan.get("system_tool")), None)
            require(tool and tool.get("enabled") and tool.get("read_only"), 422, "invalid_plan",
                    "Only enabled read-only tools can be saved.")
            problems = check_arguments(tool, plan.get("arguments") or {})
            require(not problems, 422, "invalid_input", "Those inputs don't fit the tool: " + "; ".join(problems))
        else:
            compile_plan(plan, w["meta"])  # refuse anything that wouldn't run

    def save_tool(self, who: Who, ws: str, name: str, question: str, plan: dict) -> dict:
        require(who.owns(ws), 403, "owner_only", "Only owners can save tools for the team.")
        w = self.ws.get(ws)
        self._check_tool(w, name, plan)
        slug = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")
        require(not self.store.one("SELECT 1 FROM saved_tools WHERE workspace=? AND slug=?", (ws, slug)), 409, "exists",
                "A tool with that name already exists here.")
        with self.store.tx() as db:
            db.execute("INSERT INTO saved_tools VALUES (?,?,?,?,?,?,?)", (ws, slug, name, question, json.dumps(plan), who.id, time.time()))
        self.store.audit(ws, who.id, "tool.save", name=name)
        if w["kind"] != "system":
            self.memory.remember(ws, w["meta"], question, plan, verified=True, source="saved tool", by=who.id)
        return {"slug": slug, "name": name}

    SUGGEST_AFTER = 3  # the same plan asked this often becomes a suggested tool

    def suggested_tools(self, who: Who, ws: str) -> list[dict]:
        """Tools from usage: a plan (or a system call) that the workspace's people got answers from at least
        SUGGEST_AFTER times and nobody saved yet, with the questions that led to it. Saving one (an owner, one click)
        makes it a saved tool and an MCP tool for everyone who can see the source (F18)."""
        require(who.can_read(ws), 403, "no_access", "You don't have access to that workspace.")
        saved = {json.dumps(json.loads(r["plan"]), sort_keys=True) for r in self.store.all(
            "SELECT plan FROM saved_tools WHERE workspace=?", (ws,))}
        groups: dict[str, dict] = {}
        for r in self.store.all("SELECT t.question, t.response, t.created FROM turns t JOIN conversations c ON c.id=t.conversation "
                                "WHERE c.workspace=? ORDER BY t.created DESC LIMIT 2000", (ws,)):
            try:
                out = json.loads(r["response"])
            except ValueError:
                continue
            if out.get("kind") != "answer" or out.get("feedback") == "down":
                continue
            if out.get("tool") and out["tool"].get("read_only"):
                plan = {"system_tool": out["tool"]["name"], "arguments": out["tool"].get("arguments") or {}}
            elif isinstance(out.get("plan"), dict):
                plan = {k: v for k, v in out["plan"].items() if not k.startswith("_")}
            else:
                continue
            key = json.dumps(plan, sort_keys=True)
            if key in saved:
                continue
            g = groups.setdefault(key, {"plan": plan, "questions": [], "asked": 0, "last": r["created"]})
            g["asked"] += 1
            if r["question"] not in g["questions"] and len(g["questions"]) < 5:
                g["questions"].append(r["question"])
        out = [g | {"name": re.sub(r"[^A-Za-z0-9 _-]+", "", g["questions"][0])[:48].strip().capitalize() or "Tool",
                    "question": g["questions"][0]} for g in groups.values() if g["asked"] >= self.SUGGEST_AFTER]
        return sorted(out, key=lambda g: (-g["asked"], -g["last"]))[:10]

    def saved_tools(self, who: Who, ws: str) -> list[dict]:
        require(who.can_read(ws), 403, "no_access", "You don't have access to that workspace.")
        tools = [r | {"plan": json.loads(r["plan"])} for r in self.store.all(
            "SELECT s.*, u.name AS author FROM saved_tools s LEFT JOIN users u ON u.id=s.created_by WHERE workspace=? ORDER BY s.created DESC", (ws,))]
        if isinstance(who.scopes.get(ws), Policy):  # F25: only the tools the sharing agreement lets this org run
            tools = [t for t in tools if self.ws.get(ws)["kind"] != "system" and allowed(t["plan"], self.ws.get(ws)["meta"], who.scopes[ws])]
        return tools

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
        if "system_tool" in tool["plan"]:  # a saved system call: same checks as any call, never a data-changing tool
            out = self.call_tool(who, ws, tool["plan"]["system_tool"], tool["plan"].get("arguments") or {})
            return {"tool": tool["name"], "question": tool["question"],
                    **{k: out[k] for k in ("columns", "rows", "capped", "call", "withheld_columns", "masked") if k in out}}
        return {"tool": tool["name"], "question": tool["question"], **self.run_plan(who, ws, tool["plan"])}

    def update_tool(self, who: Who, ws: str, slug: str, name: str | None = None, question: str | None = None,
                    plan: dict | None = None) -> dict:
        """An owner edits a saved tool. The slug (its MCP name and URL) stays, so Claude and Cursor keep finding it.
        A changed plan or set of inputs goes through the same checks as a new tool: it must compile, read-only."""
        require(who.owns(ws), 403, "owner_only", "Only owners can change tools.")
        row = self.store.one("SELECT * FROM saved_tools WHERE workspace=? AND slug=?", (ws, slug))
        require(row, 404, "no_tool", "That tool doesn't exist here.")
        name = row["name"] if name is None else str(name).strip()
        question = row["question"] if question is None else str(question).strip()
        require(0 < len(question) <= 500, 422, "invalid_question", "Describe the question in up to 500 characters.")
        new_plan = json.loads(row["plan"]) if plan is None else plan
        w = self.ws.get(ws)
        self._check_tool(w, name, new_plan)
        with self.store.tx() as db:
            db.execute("UPDATE saved_tools SET name=?, question=?, plan=? WHERE workspace=? AND slug=?",
                       (name, question, json.dumps(new_plan), ws, slug))
        self.store.audit(ws, who.id, "tool.edit", slug=slug, name=name, plan_changed=plan is not None)
        if plan is not None and w["kind"] != "system":
            self.memory.remember(ws, w["meta"], question, new_plan, verified=True, source="saved tool", by=who.id)
        return {"slug": slug, "name": name, "question": question, "plan": new_plan}

    def delete_tool(self, who: Who, ws: str, slug: str) -> None:
        require(who.owns(ws), 403, "owner_only", "Only owners can remove tools.")
        with self.store.tx() as db:
            db.execute("DELETE FROM saved_tools WHERE workspace=? AND slug=?", (ws, slug))
        self.store.audit(ws, who.id, "tool.delete", slug=slug)

    # --- F27: LinkIQ adapts to each source (adapt.py, glossary.py) ------------------------------------------------------
    def _terms(self, ws: str) -> list[dict]:
        """Active glossary entries for the planner, seeded from the schema the first time a source is asked."""
        if not self.glossary.seeded(ws):
            try:
                w = self.ws.get(ws)
                if w["kind"] != "system":
                    self.glossary.seed(ws, w["meta"], self.ws.url(ws))
            except Exception:  # noqa: BLE001 - seeding is a nicety; asking must not fail on it
                return []
        return self.glossary.entries(ws, active_only=True)

    def start_selftest(self, ws: str) -> bool:
        """After a database or dataset connects (or an owner asks): run the self-test in the background."""
        w = self.ws.get(ws)
        if w["kind"] == "system" or not self.selftest.enabled():
            return False
        return self.selftest.run_async(ws)

    def selftest_report(self, who: Who, ws: str) -> dict:
        """The score for everyone who can read the source; the questions and plans behind it for owners."""
        require(who.can_read(ws), 403, "no_access", "You don't have access to that workspace.")
        out = dict(self.selftest.report(ws))
        if not who.owns(ws):
            out.pop("results", None)
        return out

    def rerun_selftest(self, who: Who, ws: str) -> dict:
        require(who.owns(ws), 403, "owner_only", "Only the owner runs the self-test.")
        require(self.ws.get(ws)["kind"] != "system", 422, "not_applicable", "Self-tests cover databases and datasets.")
        started = self.selftest.run_async(ws)
        self.store.audit(ws, who.id, "selftest.start")
        return {"started": started, "state": "running"}

    def glossary_list(self, who: Who, ws: str) -> list[dict]:
        from .glossary import describe
        require(who.can_read(ws), 403, "no_access", "You don't have access to that workspace.")
        w = self.ws.get(ws)
        require(w["kind"] != "system", 422, "not_applicable", "A glossary belongs to a database or dataset.")
        self._terms(ws)
        entries = self.glossary.entries(ws)
        if isinstance(who.scopes.get(ws), Policy):  # F25: terms on tables or columns outside the agreement stay hidden
            from .glossary import probe
            entries = [e for e in entries if allowed(probe(e), w["meta"], who.scopes[ws])]
        return [e | {"meaning": describe(e)} for e in entries]

    def glossary_put(self, who: Who, ws: str, data: dict) -> list[dict]:
        """Owner edits: {"entry": {...}} adds or replaces one term, {"remove": "term"} drops one, {"entries": [...]}
        replaces the whole glossary. Every entry is compiled first; plans remembered for changed words are dropped."""
        from .glossary import phrases, validate
        require(who.owns(ws), 403, "owner_only", "Only owners edit the glossary.")
        w = self.ws.get(ws)
        require(w["kind"] != "system", 422, "not_applicable", "A glossary belongs to a database or dataset.")
        self._terms(ws)
        old = {e["term"]: e for e in self.glossary.entries(ws)}
        if isinstance(data.get("entries"), list):
            require(len(data["entries"]) <= 100, 422, "invalid_term", "Up to 100 terms.")
            new = [validate(w["meta"], e) for e in data["entries"]]
            require(len({e["term"] for e in new}) == len(new), 422, "invalid_term", "Each term appears once.")
            for t in old:
                self.glossary.remove(ws, t)
            changed = list(old.values()) + new
        elif data.get("remove"):
            gone = old.get(str(data["remove"]).strip().lower())
            require(gone, 404, "no_term", "That term isn't in the glossary.")
            self.glossary.remove(ws, gone["term"])
            new, changed = [], [gone]
        else:
            entry = validate(w["meta"], data.get("entry") or {})
            new, changed = [entry], [entry] + ([old[entry["term"]]] if entry["term"] in old else [])
        for e in new:
            self.glossary.put(ws, e, "owner", who.id)
        dropped = self.memory.forget(ws, phrases=sorted({p for e in changed for p in phrases(e)}))
        self.store.audit(ws, who.id, "glossary.edit", terms=[e["term"] for e in changed], forgot=dropped)
        return self.glossary_list(who, ws)

    def _definition_reply(self, w: dict, turns: list, question: str) -> dict | None:
        """The latest turn asked what a word means (F27) and this reply defines it: {entry, question}."""
        if not turns:
            return None
        last = json.loads(turns[0]["response"])
        ask = last.get("define") if last.get("kind") == "clarify" else None
        if not ask:
            return None
        from .glossary import parse_definition
        entry = parse_definition(w["meta"], question, ask)
        return {"entry": entry, "question": ask.get("question") or last.get("interpreted") or turns[0]["question"]} if entry else None

    # --- F44: industry starter packs (packs.py) ----------------------------------------------------------------------------
    def packs_list(self, who: Who, ws: str) -> list[dict]:
        """Every pack with the terms it would bind on this person's view, best fit first."""
        from .glossary import describe
        from .packs import PACKS, bind, questions
        require(who.can_read(ws), 403, "no_access", "You don't have access to that workspace.")
        w = self.view(who, ws, self.ws.get(ws))
        require(w["kind"] != "system", 422, "not_applicable", "Starter packs fit databases and datasets.")
        out = []
        for key, p in PACKS.items():
            entries = bind(w["meta"], key)
            out.append({"pack": key, "label": p["label"], "fit": f"{len(entries)}/{len(p['terms'])}", "matched": len(entries),
                        "terms": [{"term": e["term"], "meaning": describe(e)} for e in entries], "questions": questions(entries)})
        return sorted(out, key=lambda p: -p["matched"])

    def pack_apply(self, who: Who, ws: str, pack: str) -> dict:
        """Owner only: add the pack's bound terms to the glossary. A term the glossary already has is kept as it is."""
        from .packs import PACKS, bind, questions
        require(who.owns(ws), 403, "owner_only", "Only owners add starter packs.")
        require(pack in PACKS, 404, "no_pack", "There's no starter pack by that name.")
        w = self.ws.get(ws)
        require(w["kind"] != "system", 422, "not_applicable", "Starter packs fit databases and datasets.")
        self._terms(ws)
        have = {e["term"] for e in self.glossary.entries(ws)}
        entries = bind(w["meta"], pack)
        added = [e for e in entries if e["term"] not in have]
        for e in added:
            self.glossary_put(who, ws, {"entry": e})
        self.store.audit(ws, who.id, "pack.apply", "ok", pack=pack, added=len(added))
        return {"pack": pack, "added": [e["term"] for e in added], "kept": sorted({e["term"] for e in entries} & have),
                "questions": questions(entries)}

    def glossary_suggest(self, who: Who, ws: str, data: dict) -> dict:
        """F27: keep a definition given in a clarification. An owner's is saved as a term at once; anyone else's is
        stored as a suggestion (inactive) that an owner turns on, edits or removes in the glossary."""
        from .glossary import describe, probe, validate
        require(who.can_read(ws), 403, "no_access", "You don't have access to that workspace.")
        w = self.view(who, ws, self.ws.get(ws))
        require(w["kind"] != "system", 422, "not_applicable", "A glossary belongs to a database or dataset.")
        entry = validate(w["meta"], data.get("entry") or {})
        require(allowed(probe(entry), w["meta"], who.scopes.get(ws)), 403, "no_access",
                "That definition uses data outside your access.")
        if who.owns(ws):
            self.glossary_put(who, ws, {"entry": entry | {"active": True}})
            return {"status": "saved", "term": entry["term"], "meaning": describe(entry)}
        self._terms(ws)
        have = next((x for x in self.glossary.entries(ws) if x["term"] == entry["term"]), None)
        require(not have or have.get("source") == "suggested", 409, "term_exists",
                f"The glossary already has “{entry['term']}”. Ask an owner to change it.")
        note = f"Suggested by {who.name}" + (f": {entry['note']}" if entry.get("note") else "")
        self.glossary.put(ws, entry | {"active": False, "note": note[:200]}, "suggested", who.id)
        self.store.audit(ws, who.id, "glossary.suggest", term=entry["term"])
        return {"status": "suggested", "term": entry["term"], "meaning": describe(entry)}

    def learned(self, who: Who, ws: str) -> list[dict]:
        """What LinkIQ learned here: clarification choices, helpful answers, saved tools, self-test pairs, reuses."""
        require(who.owns(ws), 403, "owner_only", "Only the owner sees what LinkIQ learned (it shows everyone's questions).")
        return self.memory.learned(ws, self.ws.get(ws)["meta"])

    def forget_learned(self, who: Who, ws: str, item: int) -> None:
        require(who.owns(ws), 403, "owner_only", "Only the owner removes what LinkIQ learned.")
        require(self.memory.forget(ws, ids=[item]) == 1, 404, "not_found", "That item isn't in this workspace.")
        self.store.audit(ws, who.id, "learned.remove", item=item)

    def drop_adaptation(self, ws: str) -> None:
        """A removed workspace takes its glossary and self-test report with it."""
        self.glossary.drop(ws)
        with self.store.tx() as db:
            db.execute("DELETE FROM selftest WHERE ws=?", (ws,))


def _phrase(name: str) -> str:
    return name.split(".")[-1].replace("_", " ").lower().strip()


def _form(phrase: str) -> str:
    """A name as words, with its plural (city -> city|cities, order -> order|orders)."""
    stem = re.escape(phrase)
    plural = re.escape(phrase[:-1]) + "ies" if phrase.endswith("y") else stem + "(?:e?s)?"
    return rf"\b(?:{plural}|{stem})\b"


def withheld_named(question: str, full: dict, view: dict) -> list[str]:
    """F25: the words of a question that name a column or table of the source that this person's agreement holds
    back (and that name nothing they can see). The planner only sees the agreement's view, so without this it would
    map "ship city" to the nearest visible column (ship name) and answer the wrong question. Returns the words as the
    person typed them, so the refusal reveals nothing more."""
    if view is full or not (view.get("unshared") or set(full.get("shared", [])) - set(view.get("shared", []))):
        return []
    hidden = {_phrase(c) for cols in view.get("unshared", {}).values() for c in cols}
    for t in set(full.get("shared", [])) - set(view.get("shared", [])):
        hidden.add(_phrase(t))
        hidden |= {_phrase(c["name"]) for c in full["tables"].get(t, [])}
    visible = {_phrase(t) for t in view.get("shared", [])}
    for t in view.get("shared", []):
        gone = set(view.get("unshared", {}).get(t, []))
        visible |= {_phrase(c["name"]) for c in view["tables"][t] if c["name"] not in gone}
    hidden = {h for h in hidden - visible if len(h) >= 3}
    text = question.lower()
    # "billing city" is visible even if a hidden "city" exists: a hidden name inside a visible one doesn't count
    seen = [m.span() for v in visible for m in re.finditer(_form(v), text)]
    found, taken = [], []
    for h in sorted(hidden, key=len, reverse=True):
        for m in re.finditer(_form(h), text):
            a, b = m.span()
            if any(x <= a and b <= y for x, y in seen + taken):
                continue
            found.append(m.group(0))
            taken.append((a, b))
            break
    return found


def withheld_message(named: list[str]) -> str:
    words = " and ".join(f"“{n}”" for n in named)
    return (f"{words} {'is' if len(named) == 1 else 'are'}n't shared with you, so LinkIQ won't answer with "
            f"{'it' if len(named) == 1 else 'them'} or swap in something similar. Ask about what the source shares with you.")


def allowed(plan: dict, meta: dict, scope) -> bool:
    try:
        compile_plan(plan, meta, scope)
        return True
    except Denied:
        return False


def _cell(v) -> str:
    v = "" if v is None else (json.dumps(v, default=str) if isinstance(v, (dict, list)) else str(v))
    return "'" + v if v[:1] in ("=", "+", "-", "@", "\t", "\r") and not re.fullmatch(r"-?\d+(\.\d+)?", v) else v  # no formulas


def rows_csv(columns: list[str], rows: list[dict]) -> str:
    import csv
    import io
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([_cell(c) for c in columns])  # column names can come from a system's JSON keys
    w.writerows([[_cell(r.get(c)) for c in columns] for r in rows])
    return buf.getvalue()


def turn_markdown(r: dict, level: int = 1) -> str:
    """A readable report of one answer: the question, the rows (first 200), and how it was answered."""
    h = "#" * level
    out = [f"{h} {r.get('question')}", ""]
    if r.get("kind", "answer") != "answer":
        return "\n".join(out + [f"_{r.get('kind')}:_ {r.get('message') or ''}", ""])
    if r.get("interpreted"):
        out += [f"Understood as: {r['interpreted']}", ""]
    cols, rows = r.get("columns") or [], (r.get("rows") or [])[:200]
    if cols:
        esc = lambda v: _cell(v).replace("|", "\\|").replace("\n", " ")  # noqa: E731
        out += ["| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]
        out += ["| " + " | ".join(esc(x.get(c)) for c in cols) + " |" for x in rows]
        if len(r.get("rows") or []) > 200:
            out.append(f"\n_{len(r['rows'])} rows; the first 200 are shown. Export as CSV for all of them._")
    src = ", ".join(s.get("table", "") for s in r.get("sources") or [])
    out += ["", f"**Source:** {r.get('workspace_label') or r.get('workspace')}" + (f" ({src})" if src else "")]
    if r.get("scope"):
        out.append(f"**Your row rules:** {'; '.join(r['scope'])}")
    for s in r.get("steps") or []:  # F26: an answer from several sources lists every step
        out += ["", f"**Step {s.get('id')} · {s.get('label')}:** {s.get('question')}"]
        out += ["", "```sql", s["sql"], "```"] if s.get("sql") else ["", "```", str(s.get("call") or ""), "```"]
    for c in r.get("combines") or ([r["combine"]] if r.get("combine") else []):  # F26: in order
        out += ["", f"**Combined:** {c.get('op')} of {c.get('target')} with {c.get('using') or 'every step'}"
                + (f" on {' = '.join(c['key'])}" if c.get("key") else "")
                + (f" at {c['rate']:g} ({c.get('from')} → {c.get('to')})" if c.get("rate") else "")]
    if r.get("sql"):
        out += ["", "```sql", r["sql"], "```"]
    elif r.get("call"):
        out += ["", "```", str(r["call"]), "```"]
    out += ["", "_Read-only. Personal columns withheld; personal details inside text masked. Exported from LinkIQ._", ""]
    return "\n".join(out)


def _fmt(v) -> str:
    if isinstance(v, float):
        return f"{v:,.2f}"
    if isinstance(v, int) and not (1900 <= v <= 2100):
        return f"{v:,}"
    return str(v)
