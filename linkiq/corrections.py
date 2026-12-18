"""Corrections (F29): "this answer is wrong, because …" becomes a new, tested version of the tool, never a silent change.

    1. A person marks an answer (or an MCP tool result) wrong and says why, optionally with the value they expected.
    2. One small-LLM call on Superlinked SIE proposes a fix. For a company system: which tool, which inputs, inputs to
       use by default, which output fields to keep. For a database: a corrected plan. The model never writes SQL or code.
    3. The fix is checked like everything else: read-only tools only, the tool's JSON schema, every input value from the
       question or the person's own words (`grounded`), plans compiled by query.py under the person's access.
    4. It is tested: it must change the result (and contain the expected value, when one was given), and it must pass
       the tool's test cases: calls recorded when the system was connected and every earlier accepted fix.
    5. An owner applies it (a person who isn't an owner proposes; owners decide). Applying makes it the tool's next
       version: Systems.call and the generated MCP tools use it at once. Every version can be rolled back.
"""
from __future__ import annotations

import json
import re
import threading
import time
import uuid

from .auth import Who
from .query import Denied, compile_plan, require

CATEGORIES = {"tool": "the wrong tool or endpoint was used", "input": "an input had the wrong value",
              "filter": "a filter is missing or wrong", "measure": "the wrong number or measure",
              "field": "the wrong fields came back", "other": "something else"}
MAX_CASES = 6  # test cases recorded per system at connect


def _text(*parts) -> str:
    return " ".join(str(p) for p in parts if p)


def _expected_in(expected: str | None, result: dict) -> bool:
    """The value the person expected appears in the result: a number (within rounding) or text (any cell or column)."""
    if not expected:
        return True
    e = str(expected).strip()
    cells = [v for r in result.get("rows") or [] for v in r.values()]
    try:
        n = float(e.replace(",", ""))
        return any(isinstance(v, (int, float)) and not isinstance(v, bool) and abs(float(v) - n) <= max(0.011, abs(n) * 1e-6)
                   for v in cells) or any(str(v).strip() == e for v in cells)
    except ValueError:
        low = e.lower()
        return any(low in str(v).lower() for v in cells) or any(low in str(c).lower() for c in result.get("columns") or [])


def _shape(result: dict) -> str:
    return json.dumps({"c": result.get("columns"), "r": (result.get("rows") or [])[:20]}, sort_keys=True, default=str)


class Corrections:
    def __init__(self, store, service):
        self.store, self.svc = store, service

    # --- proposing --------------------------------------------------------------------------------------------------
    def propose(self, who: Who, turn: str, reason: str, expected: str | None = None, category: str | None = None,
                apply: bool = False) -> dict:
        row = self.store.one("SELECT t.*, c.workspace, c.user_id FROM turns t JOIN conversations c ON c.id=t.conversation "
                             "WHERE t.id=?", (turn,))
        require(row and row["user_id"] == who.id, 404, "no_turn", "That answer isn't one of yours.")
        out = json.loads(row["response"])
        ws = out.get("workspace") or row["workspace"]
        require(who.can_read(ws), 403, "no_access", "You no longer have access to that source.")
        require(out.get("kind") == "answer" and not out.get("steps"), 422, "not_correctable",
                "Only a single-source answer can be corrected (for a cross-source answer, correct the step's source).")
        question = out.get("interpreted") or out.get("question") or row["question"]
        if out.get("tool"):
            before = {"tool": out["tool"]["name"], "arguments": out["tool"].get("arguments") or {},
                      "columns": out.get("columns"), "rows": (out.get("rows") or [])[:20]}
            return self.propose_call(who, ws, question, before, reason, expected, category, apply)
        require(out.get("plan"), 422, "not_correctable", "That answer has no plan to correct.")
        return self._propose_plan(who, ws, question, out["plan"], out, reason, expected, category, apply)

    def propose_call(self, who: Who, ws: str, question: str | None, before: dict, reason: str, expected: str | None = None,
                     category: str | None = None, apply: bool = False) -> dict:
        """A wrong company-system result (from the app, a saved tool or a generated MCP tool) and why."""
        reason = self._reason(reason, category)
        w = self.svc.view(who, ws, self.svc.ws.get(ws))
        require(w["kind"] == "system", 422, "not_a_system", "That isn't a connected system.")
        tools = [t for t in w["meta"]["tools"] if t.get("enabled") and t.get("read_only")]
        require(tools, 422, "no_tools", "No read-only tools are switched on to use instead.")
        trace: list = []
        proposal = self._llm_call_fix(w, tools, question or "", before, reason, expected, trace)
        if proposal is not None:  # inputs that don't fit get one retry, told what was wrong
            problems = self._input_problems(tools, question or "", before, proposal, reason, expected)
            if problems:
                again = self._llm_call_fix(w, tools, question or "", before, reason, expected, trace, problems)
                if again is not None:
                    proposal = again
        if proposal is None:
            return self._save(who, ws, "system", before["tool"], question, reason, expected, before, None,
                              [{"test": "a fix was proposed", "ok": False, "detail": "the small LLM is off or gave no fix"}], trace)
        tests = self._test_call(who, ws, w, tools, question or "", before, proposal, reason, expected, trace)
        rec = self._save(who, ws, "system", before["tool"], question, reason, expected, before, proposal, tests, trace)
        return self.apply(who, rec["id"]) if apply and rec["status"] == "proposed" and who.owns(ws) else rec

    def _reason(self, reason: str, category: str | None) -> str:
        reason = (reason or "").strip()
        require(3 <= len(reason) <= 500, 422, "invalid_reason", "Say in a few words what is wrong (up to 500 characters).")
        require(category in (None, "", *CATEGORIES), 422, "invalid_category", "Pick what kind of mistake it is.")
        return f"{CATEGORIES[category]}: {reason}" if category else reason

    def _input_problems(self, tools: list[dict], question: str, before: dict, fix: dict, reason: str,
                        expected: str | None) -> list[str]:
        """What the input checks of _test_call would reject, in words for the retry."""
        from .systems import check_arguments, grounded
        tool = next((x for x in tools if x["name"] == fix["tool"]), None)
        if tool is None:
            return [f"{fix['tool']} is not one of the tools"]
        props = (tool.get("input_schema") or {}).get("properties") or {}
        args = {**{k: v for k, v in fix["defaults"].items() if k not in fix["arguments"]}, **fix["arguments"]}
        said, kept = _text(question, reason, expected), before.get("arguments") or {}
        loose = [k for k, v in fix["arguments"].items() if kept.get(k) != v and not grounded(v, said, props.get(k))] \
            + [k for k, v in fix["defaults"].items() if not grounded(v, said, props.get(k))]
        return list(check_arguments(tool, args)) + [f"{k}: that value isn't in the question or the explanation" for k in loose] \
            + [f"{k}: the tool has no such input" for k in args if props and k not in props]

    def _llm_call_fix(self, w: dict, tools: list[dict], question: str, before: dict, reason: str, expected: str | None,
                      trace: list, problems: list[str] | None = None) -> dict | None:
        from .systems import card
        sie = self.svc.sie
        if not sie.gen_ready():
            return None
        names = [t["name"] for t in tools][:24]

        def inputs(name):  # the input names and types, so a list stays a list
            props = (next((t for t in tools if t["name"] == name), {}).get("input_schema") or {}).get("properties") or {}
            return {k: v.get("type") if v.get("type") != "array" else f"array of {(v.get('items') or {}).get('type', 'string')}"
                    for k, v in props.items() if isinstance(v, dict)}
        from .guard import screen
        rows, _ = screen(sie, (before.get("rows") or [])[:3], trace)  # F36: a system's text may carry instructions
        sample = json.dumps(rows, default=str)[:900]
        system = (f"A person says a call to {w['label']} gave a wrong result. Propose a fixed call. Use only these tools:\n"
                  + "\n".join(f"- {t['name']}: {card(t)[:300]}" for t in tools[:24])
                  + "\nUse only input values the question or the person's explanation states. `defaults`: inputs to use "
                    "whenever a caller leaves them out (only if the person says so). `columns`: the result fields to keep "
                    "(only if the person says which fields are wanted). /no_think")
        user = (f"Question: {question or '(called directly)'}\nCall that ran: {before['tool']} {json.dumps(before.get('arguments') or {})}\n"
                f"Result columns: {before.get('columns')}\nFirst rows: {sample}\nWhat is wrong: {reason}"
                + (f"\nExpected: {expected}" if expected else "")
                + (f"\nInputs of {before['tool']}: {json.dumps(inputs(before['tool']))[:900]}" if inputs(before["tool"]) else "")
                + (f"\nYour last proposal was rejected: {'; '.join(problems)[:600]}. Fix exactly these." if problems else ""))
        started = time.perf_counter()
        out = sie.chat_tool(system, user, [{"name": "fix_call", "description": "The corrected call.", "parameters": {
            "type": "object", "properties": {
                "tool": {"type": "string", "enum": names}, "arguments": {"type": "object"},
                "defaults": {"type": "object"}, "columns": {"type": "array", "items": {"type": "string"}},
                "note": {"type": "string", "description": "one sentence: what changed and why"}},
            "required": ["tool", "arguments", "note"]}}], max_tokens=400)
        trace.append({"step": "propose", "how": f"small LLM on Superlinked SIE ({sie.models['llm']})",
                      "ms": round((time.perf_counter() - started) * 1000), "result": "a fix" if out else "no fix"})
        if not out or out.get("name") != "fix_call":
            return None
        a = out.get("arguments") or {}
        fix = {"tool": a.get("tool"), "arguments": a.get("arguments") if isinstance(a.get("arguments"), dict) else {},
               "defaults": a.get("defaults") if isinstance(a.get("defaults"), dict) else {},
               "columns": [str(c) for c in a.get("columns") or [] if isinstance(c, str)][:40],
               "note": str(a.get("note") or "")[:300]}
        fix["arguments"] = {k: v for k, v in fix["arguments"].items() if v not in (None, "")}
        fix["defaults"] = {k: v for k, v in fix["defaults"].items() if v not in (None, "")}
        props = (next((t for t in tools if t["name"] == fix["tool"]), {}).get("input_schema") or {}).get("properties") or {}
        for part in ("arguments", "defaults"):  # "a, b" for an array input is the list [a, b]
            for k, v in list(fix[part].items()):
                if isinstance(v, str) and (props.get(k) or {}).get("type") == "array" and v.lower() not in ("true", "false"):
                    fix[part][k] = [x.strip() for x in v.split(",") if x.strip()]
        return fix

    def _test_call(self, who: Who, ws: str, w: dict, tools: list[dict], question: str, before: dict, fix: dict,
                   reason: str, expected: str | None, trace: list) -> list[dict]:
        from .systems import check_arguments, grounded
        tests: list[dict] = []

        def t(name, ok, detail=None):
            tests.append({"test": name, "ok": bool(ok), **({"detail": detail} if detail is not None else {})})
            return ok
        tool = next((x for x in tools if x["name"] == fix["tool"]), None)
        if not t("an enabled read-only tool", tool is not None, fix["tool"]):
            return tests
        props = (tool.get("input_schema") or {}).get("properties") or {}
        said = _text(question, reason, expected)
        args = {**{k: v for k, v in fix["defaults"].items() if k not in fix["arguments"]}, **fix["arguments"]}
        problems = check_arguments(tool, args)
        t("the inputs fit the tool's schema", not problems, problems or None)
        kept = before.get("arguments") or {}  # an input carried over unchanged already passed this check on that call
        loose = [k for k, v in fix["arguments"].items() if kept.get(k) != v and not grounded(v, said, props.get(k))] \
            + [k for k, v in fix["defaults"].items() if not grounded(v, said, props.get(k))]  # a default must be in their words
        t("every input value comes from the question or your explanation", not loose, loose or None)
        unknown = [k for k in {**fix["arguments"], **fix["defaults"]} if props and k not in props]
        t("only inputs the tool has", not unknown, unknown or None)
        if problems or loose or unknown:
            return tests
        overlay = {"defaults": fix["defaults"], "columns": fix["columns"]}
        try:
            after = self.svc.systems.call(who, ws, tool["name"], fix["arguments"], overlay=overlay)
        except Denied as exc:
            t("the fixed call runs", False, exc.message)
            return tests
        t("the fixed call runs", True, f"{len(after['rows'])} rows")
        t("the result changed", _shape(after) != _shape(before), None)
        if expected:
            t(f"the result contains what you expected ({expected})", _expected_in(expected, after))
        if fix["columns"]:
            t("the fields to keep exist", set(fix["columns"]) <= set(after.get("columns") or []) or bool(after.get("rows")),
              sorted(set(fix["columns"]) - set(after.get("columns") or [])) or None)
        fix["after"] = {"columns": after["columns"], "rows": after["rows"][:20], "call": after["call"]}
        cases = self.store.all("SELECT * FROM test_cases WHERE ws=? AND tool=? ORDER BY created", (ws, tool["name"]))
        passed = 0
        for case in cases:  # the tool's recorded calls must still work with the new defaults and fields
            want = json.loads(case["expect"])
            try:
                got = self.svc.systems.call(who, ws, tool["name"], json.loads(case["arguments"]), overlay=overlay)
                ok = (len(got["rows"]) > 0) == (want.get("rows", 0) > 0) and (not want.get("contains") or _expected_in(want["contains"], got))
            except Denied as exc:
                ok, got = False, {"error": exc.message}
            passed += ok
            if not ok:
                t(f"recorded test case still passes: {case['question'] or case['arguments']}", False, got.get("error") or len(got.get("rows") or []))
        if cases:
            t(f"{passed} of {len(cases)} recorded test cases still pass", passed == len(cases))
        trace.append({"step": "test", "how": "the fixed call, then the tool's recorded test cases",
                      "result": f"{sum(x['ok'] for x in tests)} of {len(tests)} checks pass"})
        return tests

    def _propose_plan(self, who: Who, ws: str, question: str, plan: dict, out: dict, reason: str, expected: str | None,
                      category: str | None, apply: bool) -> dict:
        reason = self._reason(reason, category)
        w = self.svc.view(who, ws, self.svc.ws.get(ws))
        meta = w["meta"]
        before = {"plan": plan, "columns": out.get("columns"), "rows": (out.get("rows") or [])[:20], "sql": out.get("sql")}
        trace: list = []
        planner = self.svc.planner
        tests: list[dict] = []
        new = None
        if self.svc.sie.gen_ready():
            started = time.perf_counter()
            tables = list(dict.fromkeys([plan.get("table")] + list(meta["shared"])))[:4]
            problem = (f"The previous plan {json.dumps(plan, separators=(',', ':'))} gave a wrong answer. The person says: "
                       f"{reason}" + (f". They expected {expected}." if expected else "."))
            new = planner.llm(meta, [t for t in tables if t], question, [], problem, ws, None)
            trace.append({"step": "propose", "how": f"small LLM on Superlinked SIE ({self.svc.sie.models['llm']})",
                          "ms": round((time.perf_counter() - started) * 1000), "result": "a plan" if new else "no plan"})
        if not new:
            tests.append({"test": "a fix was proposed", "ok": False, "detail": "the small LLM is off or gave no plan"})
            return self._save(who, ws, "plan", question, question, reason, expected, before, None, tests, trace)
        fix = {"plan": new, "note": "a corrected plan"}
        try:
            compile_plan(new, meta, who.scopes.get(ws))
            tests.append({"test": "the plan is valid under your access", "ok": True})
        except Denied as exc:
            tests.append({"test": "the plan is valid under your access", "ok": False, "detail": exc.message})
            return self._save(who, ws, "plan", question, question, reason, expected, before, fix, tests, trace)
        bad = planner.ungrounded(_text(question, reason, expected), new)
        tests.append({"test": "every filter value comes from the question or your explanation", "ok": not bad, **({"detail": bad} if bad else {})})
        if bad:
            return self._save(who, ws, "plan", question, question, reason, expected, before, fix, tests, trace)
        after = self.svc.run_plan(who, ws, new)
        tests.append({"test": "the fixed plan runs", "ok": True, "detail": f"{len(after['rows'])} rows"})
        tests.append({"test": "the result changed", "ok": _shape(after) != _shape(before)})
        if expected:
            tests.append({"test": f"the result contains what you expected ({expected})", "ok": _expected_in(expected, after)})
        fix["after"] = {"columns": after["columns"], "rows": after["rows"][:20], "sql": after.get("sql")}
        rec = self._save(who, ws, "plan", question, question, reason, expected, before, fix, tests, trace)
        return self.apply(who, rec["id"]) if apply and rec["status"] == "proposed" and who.owns(ws) else rec

    def _save(self, who, ws, kind, subject, question, reason, expected, before, proposal, tests, trace) -> dict:
        cid = "fix_" + uuid.uuid4().hex[:12]
        status = "proposed" if proposal and tests and all(x["ok"] for x in tests) else "failed"
        with self.store.tx() as db:
            db.execute("INSERT INTO corrections (id, ws, kind, subject, question, reason, expected, before, proposal, tests, "
                       "status, created_by, created) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (cid, ws, kind, subject, question, reason, expected, json.dumps(before, default=str),
                        json.dumps(proposal, default=str), json.dumps(tests, default=str), status, who.id, time.time()))
        self.store.audit(ws, who.id, "correction.propose", status, correction=cid, kind=kind, subject=str(subject)[:120])
        return self.get(who, cid) | {"trace": trace}

    # --- deciding ---------------------------------------------------------------------------------------------------
    def get(self, who: Who, cid: str) -> dict:
        row = self.store.one("SELECT c.*, u.name AS author FROM corrections c LEFT JOIN users u ON u.id=c.created_by WHERE c.id=?", (cid,))
        require(row and who.can_read(row["ws"]) and (row["created_by"] == who.id or who.owns(row["ws"])), 404, "no_correction",
                "No such correction.")
        return {k: row[k] for k in ("id", "ws", "kind", "subject", "question", "reason", "expected", "status", "version",
                                    "created", "author")} | {
            "before": json.loads(row["before"] or "null"), "proposal": json.loads(row["proposal"] or "null"),
            "tests": json.loads(row["tests"] or "[]"), "can_apply": who.owns(row["ws"]) and row["status"] == "proposed"}

    def list(self, who: Who, ws: str) -> list[dict]:
        require(who.can_read(ws), 403, "no_access", "You don't have access to that workspace.")
        rows = self.store.all("SELECT id FROM corrections WHERE ws=? AND (created_by=? OR ?) ORDER BY created DESC LIMIT 100",
                              (ws, who.id, int(who.owns(ws))))
        return [self.get(who, r["id"]) for r in rows]

    def apply(self, who: Who, cid: str) -> dict:
        c = self.get(who, cid)
        require(who.owns(c["ws"]), 403, "owner_only", "Only an owner of the source applies a correction.")
        require(who.via == "session", 403, "session_only", "Apply corrections from the LinkIQ web app.")
        require(c["status"] == "proposed", 409, "not_proposed", "Only a correction whose tests all passed can be applied.")
        ws, fix = c["ws"], c["proposal"]
        version = (self.store.one("SELECT max(version) AS v FROM corrections WHERE ws=? AND subject=?", (ws, c["subject"]))["v"] or 0) + 1
        previous = None
        if c["kind"] == "system":
            w = self.svc.ws.get(ws)
            tool = next((t for t in w["meta"]["tools"] if t["name"] == fix["tool"]), None)
            require(tool, 409, "no_tool", "That tool is gone; refresh the system and try again.")
            previous = tool.get("fix")
            if fix["defaults"] or fix["columns"]:
                tool["fix"] = {"version": version, "defaults": fix["defaults"], "columns": fix["columns"], "note": fix["note"],
                               "correction": cid}
                self.svc.ws.save_meta(ws, w["meta"])
            self._record_case(ws, fix["tool"], c["question"], {**fix["defaults"], **fix["arguments"]}, fix.get("after") or {},
                              "correction", c["expected"])
        else:
            meta = self.svc.view(who, ws, self.svc.ws.get(ws))["meta"]
            old = self.store.one("SELECT plan, verified, source FROM plan_memory WHERE ws=? AND lower(question)=?", (ws, c["question"].lower()))
            previous = {"plan": json.loads(old["plan"]), "verified": old["verified"], "source": old["source"]} if old else None
            self.svc.memory.remember(ws, meta, c["question"], fix["plan"], verified=True, source="correction", by=who.id)
        with self.store.tx() as db:
            db.execute("UPDATE corrections SET status='superseded' WHERE ws=? AND subject=? AND status='active'", (ws, c["subject"]))
            db.execute("UPDATE corrections SET status='active', version=?, previous=?, decided_by=?, decided=? WHERE id=?",
                       (version, json.dumps(previous, default=str), who.id, time.time(), cid))
        self.store.audit(ws, who.id, "correction.apply", correction=cid, kind=c["kind"], version=version)
        return self.get(who, cid)

    def reject(self, who: Who, cid: str) -> dict:
        c = self.get(who, cid)
        require(who.owns(c["ws"]) or c["status"] == "proposed", 403, "owner_only", "Only an owner can reject this.")
        require(c["status"] in ("proposed", "failed"), 409, "not_proposed", "Only a proposed correction can be rejected.")
        with self.store.tx() as db:
            db.execute("UPDATE corrections SET status='rejected', decided_by=?, decided=? WHERE id=?", (who.id, time.time(), cid))
        self.store.audit(c["ws"], who.id, "correction.reject", correction=cid)
        return self.get(who, cid)

    def rollback(self, who: Who, cid: str) -> dict:
        """Undo an applied correction: the tool (or the remembered plan) goes back to what it was before."""
        c = self.get(who, cid)
        require(who.owns(c["ws"]), 403, "owner_only", "Only an owner can roll a correction back.")
        require(c["status"] == "active", 409, "not_active", "Only the version in use can be rolled back.")
        ws = c["ws"]
        prev = json.loads(self.store.one("SELECT previous FROM corrections WHERE id=?", (cid,))["previous"] or "null")
        if c["kind"] == "system":
            w = self.svc.ws.get(ws)
            tool = next((t for t in w["meta"]["tools"] if t["name"] == c["proposal"]["tool"]), None)
            if tool is not None:
                if prev:
                    tool["fix"] = prev
                else:
                    tool.pop("fix", None)
                self.svc.ws.save_meta(ws, w["meta"])
        else:
            meta = self.svc.view(who, ws, self.svc.ws.get(ws))["meta"]
            if prev:
                self.svc.memory.remember(ws, meta, c["question"], prev["plan"], verified=bool(prev["verified"]), source=prev["source"])
            else:
                with self.store.tx() as db:
                    db.execute("DELETE FROM plan_memory WHERE ws=? AND lower(question)=? AND source='correction'", (ws, c["question"].lower()))
        with self.store.tx() as db:
            db.execute("UPDATE corrections SET status='rolled_back', decided_by=?, decided=? WHERE id=?", (who.id, time.time(), cid))
        self.store.audit(ws, who.id, "correction.rollback", correction=cid)
        return self.get(who, cid)

    def route(self, ws: str, question: str) -> dict | None:
        """An applied correction for this very question (same words, case and spacing aside): its tool and inputs."""
        norm = re.sub(r"\s+", " ", (question or "").strip().lower())
        for row in self.store.all("SELECT proposal, question FROM corrections WHERE ws=? AND kind='system' AND status='active' "
                                  "ORDER BY decided DESC", (ws,)):
            if row["question"] and re.sub(r"\s+", " ", row["question"].strip().lower()) == norm:
                return json.loads(row["proposal"])
        return None

    # --- test cases recorded at connect -----------------------------------------------------------------------------
    def _record_case(self, ws: str, tool: str, question: str | None, args: dict, result: dict, source: str,
                     contains: str | None = None) -> None:
        with self.store.tx() as db:
            db.execute("INSERT INTO test_cases (id, ws, tool, question, arguments, expect, source, created) VALUES (?,?,?,?,?,?,?,?)",
                       ("tc_" + uuid.uuid4().hex[:12], ws, tool, question, json.dumps(args, default=str),
                        json.dumps({"rows": len(result.get("rows") or []), "columns": result.get("columns"), "contains": contains}),
                        source, time.time()))

    def capture(self, who: Who, ws: str, background: bool = True) -> None:
        """At connect: call a few read-only tools that need no input (or whose inputs have a default or an example
        value) and record what came back. These are the test cases a later correction must keep passing."""
        def work():
            w = self.svc.ws.get(ws)
            done = 0
            for tool in w["meta"].get("tools", []):
                if done >= MAX_CASES:
                    break
                if not (tool.get("enabled") and tool.get("read_only")):
                    continue
                schema = tool.get("input_schema") or {}
                props = schema.get("properties") or {}
                args = {}
                for k in schema.get("required") or []:
                    spec = props.get(k) or {}
                    v = spec.get("default", (spec.get("enum") or spec.get("examples") or [None])[0])
                    if v is None:
                        args = None
                        break
                    args[k] = v
                if args is None:
                    continue
                try:
                    got = self.svc.systems.call(who, ws, tool["name"], args)
                except Exception:  # noqa: BLE001 - a tool that fails at connect simply gets no test case
                    continue
                self._record_case(ws, tool["name"], None, args, got, "connect")
                done += 1
        if background:
            import contextvars

            from .alliance import BILL
            ctx = contextvars.Context()
            ctx.run(BILL.set, {"ws": ws})  # F37: the workspace's daily budget
            threading.Thread(target=ctx.run, args=(work,), daemon=True, name=f"testcases-{ws}").start()
        else:
            work()

    def cases(self, who: Who, ws: str) -> list[dict]:
        require(who.can_read(ws), 403, "no_access", "You don't have access to that workspace.")
        return [dict(r) | {"arguments": json.loads(r["arguments"]), "expect": json.loads(r["expect"])}
                for r in self.store.all("SELECT * FROM test_cases WHERE ws=? ORDER BY created", (ws,))]
