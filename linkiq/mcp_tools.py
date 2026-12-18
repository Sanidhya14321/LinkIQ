"""MCP tools generated from what each person can see, rebuilt whenever that changes (F18).

For every workspace a person can read, LinkIQ generates MCP tools next to the eleven fixed ones:

    database / dataset   one tool per shared table: list rows, choose columns, filter, limit (a checked plan, no model)
    saved questions      one tool per saved tool: runs the team's verified query
    company system       one tool per enabled read-only system tool, with that tool's own input schema

The manifest carries a version hash of everything the tools are built from (tables, columns, personal/masked columns,
saved tools, system tools, descriptions). The MCP server re-reads it on every tools/list and tells clients when the
list changed. Calls go back through `call()`, which checks the arguments against the manifest: personal columns are
never offered, masked columns can be returned (masked) but never filtered on, and system tools must be read-only.

Descriptions: a plain template straight away; Superlinked SIE (the small LLM) then writes a one-sentence description of
what each table answers, in the background, cached by schema. The sentence is only kept if it names no column the
table doesn't have, so a model can't advertise data that isn't there.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import threading

from .auth import Denied, Who, require

log = logging.getLogger("linkiq.mcp_tools")

FIXED = {"workspaces", "describe", "ask", "ask_anything", "export_answer", "search", "find_columns", "match_values", "suggest_questions", "saved_tools",
         "run_saved_tool", "system_tools", "call_system_tool", "refresh_tools", "report_wrong"}
FILTER_OPS = ["=", "!=", ">", ">=", "<", "<=", "in", "contains", "year", "between"]
MAX_ROWS = 200
MAX_TOOLS = 120  # per person: keeps an AI client's tool list usable; the generic tools cover the rest
DESC_KIND = "mcp_desc"


def slug(text: str, n: int = 24) -> str:
    return re.sub(r"[^a-z0-9]+", "_", (text or "").lower()).strip("_")[:n].strip("_") or "x"


class McpTools:
    def __init__(self, store, workspaces, service, sie):
        self.store, self.ws, self.service, self.sie = store, workspaces, service, sie
        self._pending: set[str] = set()
        self._lock = threading.Lock()

    # --- building ---------------------------------------------------------------------------------------------------
    def manifest(self, who: Who) -> dict:
        tools: list[dict] = []
        used = set(FIXED)
        for w in sorted(who.roles):
            info = self.ws.get(w)
            if not info:
                continue
            prefix = slug(info["label"], 16)
            policy = who.scopes.get(w) if getattr(who.scopes.get(w), "view", None) else None
            if info["kind"] == "system":  # F25: a partner gets the agreement's tools, without the inputs it fixes
                tools += self._system_tools(w, info | {"meta": policy.system_view(info["meta"])} if policy else info, prefix)
            elif policy:  # F25: another org's source: its agreement's tables and columns; no listings if totals-only
                viewed = info | {"meta": policy.view(info["meta"])}
                tools += [] if policy.aggregate_only else self._table_tools(w, viewed, prefix)
                tools += self._saved_tools(w, info, prefix, policy)
            else:
                tools += self._table_tools(w, info, prefix)
                tools += self._saved_tools(w, info, prefix)
        out = []
        for t in tools:  # unique, valid names (MCP: [A-Za-z0-9_.-], at most 64)
            name = t["name"][:60]
            base, i = name, 2
            while name in used:
                name, i = f"{base[:57]}_{i}", i + 1
            used.add(name)
            out.append(t | {"name": name})
        out = out[:MAX_TOOLS]
        public = [{k: t[k] for k in ("name", "title", "description", "input_schema", "read_only", "workspace", "source")}
                  for t in out]
        version = hashlib.sha256(json.dumps(out, sort_keys=True, default=str).encode()).hexdigest()[:16]
        return {"version": version, "tools": public, "_targets": {t["name"]: t["target"] for t in out}}

    def _table_tools(self, w: str, info: dict, prefix: str) -> list[dict]:
        meta = info["meta"]
        out = []
        for table in meta.get("shared", []):
            pii = set(meta.get("pii", {}).get(table, []))
            masked = set(meta.get("mask", {}).get(table, []))
            cols = [c for c in meta["tables"].get(table, []) if c["name"] not in pii]
            if not cols:
                continue
            names = [c["name"] for c in cols]
            filterable = [n for n in names if n not in masked]
            short = table.split(".", 1)[-1]
            schema = {"type": "object", "properties": {
                "columns": {"type": "array", "items": {"type": "string", "enum": names},
                            "description": "Columns to return (default: the first 12)."},
                "filters": {"type": "array", "description": "All must hold. `year` takes a year; `in`/`between` a list.",
                            "items": {"type": "object", "required": ["column", "op", "value"], "properties": {
                                "column": {"type": "string", "enum": filterable},
                                "op": {"type": "string", "enum": FILTER_OPS},
                                "value": {}}}},
                "limit": {"type": "integer", "minimum": 1, "maximum": MAX_ROWS, "default": 20}},
                "additionalProperties": False}
            out.append({"name": f"{prefix}_{slug(short, 40)}", "title": f"{info['label']}: {short}",
                        "description": self._describe(w, info, table, cols, masked, meta.get("rows", {}).get(table)),
                        "input_schema": schema, "read_only": True, "workspace": w, "source": "table",
                        "target": {"kind": "table", "ws": w, "table": table, "columns": names, "filterable": filterable}})
        return out

    def _saved_tools(self, w: str, info: dict, prefix: str, policy=None) -> list[dict]:
        rows = self.store.all("SELECT slug, name, question, plan FROM saved_tools WHERE workspace=? ORDER BY created", (w,))
        if policy is not None:
            from .service import allowed
            rows = [r for r in rows if allowed(json.loads(r["plan"]), info["meta"], policy)]
        return [{"name": f"{prefix}_{r['slug']}", "title": f"{info['label']}: {r['name']}",
                 "description": f"Saved by the {info['label']} team: \"{r['question']}\". Runs that checked query; "
                                "personal columns withheld.",
                 "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
                 "read_only": True, "workspace": w, "source": "saved",
                 "target": {"kind": "saved", "ws": w, "slug": r["slug"]}} for r in rows]

    def _system_tools(self, w: str, info: dict, prefix: str) -> list[dict]:
        out = []
        for t in info["meta"].get("tools", []):
            if not (t.get("enabled") and t.get("read_only")):
                continue  # tools that change data never run from tokens, so they are not generated
            schema = t.get("input_schema") or {"type": "object", "properties": {}}
            if not isinstance(schema, dict) or schema.get("type") not in (None, "object"):
                schema = {"type": "object", "properties": {}}
            desc = (t.get("description") or t.get("title") or t["name"]).strip()
            fix = t.get("fix") or {}
            fixed = f" Corrected (version {fix['version']}): {fix.get('note') or 'tested defaults'}." if fix.get("version") else ""
            out.append({"name": f"{prefix}_{slug(t['name'], 40)}", "title": f"{info['label']}: {t.get('title') or t['name']}",
                        "description": f"{desc[:400]} (from {info['label']}, read-only; personal data withheld or masked){fixed}",
                        "input_schema": schema, "read_only": True, "workspace": w, "source": "system",
                        "target": {"kind": "system", "ws": w, "tool": t["name"]}})
        return out

    # --- descriptions (Superlinked SIE) -----------------------------------------------------------------------------
    def _describe(self, w: str, info: dict, table: str, cols: list[dict], masked: set, rows: int | None) -> str:
        short = table.split(".", 1)[-1]
        names = [c["name"] for c in cols]
        shown = ", ".join(names[:14]) + (f" and {len(names) - 14} more" if len(names) > 14 else "")
        tail = (f" Columns: {shown}." + (f" Masked: {', '.join(sorted(masked))}." if masked else "")
                + (f" About {rows:,} rows." if isinstance(rows, int) else "")
                + " Filter, choose columns and limit; personal columns are withheld.")
        key = hashlib.sha256(json.dumps([w, table, names], sort_keys=True).encode()).hexdigest()[:24]
        cached = self.store.get(DESC_KIND, key)
        if cached and cached.get("text"):
            return cached["text"] + tail
        self._queue(key, info["label"], short, cols, w)
        return f"Rows of `{short}` in {info['label']}." + tail

    def _queue(self, key: str, label: str, table: str, cols: list[dict], ws: str = "") -> None:
        with self._lock:
            if key in self._pending:
                return
            self._pending.add(key)
        threading.Thread(target=self._write_desc, args=(key, label, table, cols, ws), daemon=True).start()

    def _write_desc(self, key: str, label: str, table: str, cols: list[dict], ws: str = "") -> None:
        from .alliance import BILL
        from .sie import FEATURE
        FEATURE.set("MCP tool descriptions (background)")
        BILL.set({"ws": ws})  # F37: the workspace's daily budget
        try:
            if not self.sie.gen_ready():
                return
            cards = ", ".join(f"{c['name']} ({c['type']})" for c in cols[:30])
            text = self.sie.safe(self.sie.chat_text,
                                 "You describe a database table for an AI assistant choosing tools. One sentence, at most "
                                 "30 words, saying what questions the table can answer. Mention only the given columns. "
                                 "No numbers, no markdown.",
                                 f"Database: {label}\nTable: {table}\nColumns: {cards}", 80)
            text = clean_description(text, table, [c["name"] for c in cols])
            if text:
                self.store.put(DESC_KIND, key, {"text": text, "by": self.sie.models["llm"]})
        except Exception:  # noqa: BLE001 - a description is optional; the template stays
            log.warning("tool description failed for %s", table, exc_info=True)
        finally:
            with self._lock:
                self._pending.discard(key)

    # --- calling ----------------------------------------------------------------------------------------------------
    def call(self, who: Who, name: str, args: dict | None) -> dict:
        target = self.manifest(who)["_targets"].get(name)
        require(target, 404, "no_tool", f"No generated tool called {name!r} for you. Call refresh_tools to see the list.")
        args = args or {}
        require(isinstance(args, dict), 422, "invalid_input", "Inputs must be an object.")
        ws = target["ws"]
        if target["kind"] == "saved":
            return self.service.run_tool(who, ws, target["slug"])
        if target["kind"] == "system":
            return self.service.call_tool(who, ws, target["tool"], args)
        return self.service.run_plan(who, ws, table_plan(target, args))

    def wrong(self, who: Who, name: str, args: dict | None, reason: str, expected: str | None = None,
              category: str | None = None) -> dict:
        """F29: a generated tool gave a wrong result. LinkIQ re-runs it (the result is never taken from the caller),
        then proposes a tested fix; an owner applies it from the web app and the tool is regenerated as a new version."""
        target = self.manifest(who)["_targets"].get(name)
        require(target, 404, "no_tool", f"No generated tool called {name!r} for you.")
        args = args or {}
        require(isinstance(args, dict), 422, "invalid_input", "Inputs must be an object.")
        ws, fixes = target["ws"], self.service.corrections
        if target["kind"] == "system" or (target["kind"] == "saved" and "system_tool" in self._saved_plan(who, ws, target["slug"])):
            if target["kind"] == "saved":
                plan = self._saved_plan(who, ws, target["slug"])
                tool, args = plan["system_tool"], plan.get("arguments") or {}
            else:
                tool = target["tool"]
            got = self.service.call_tool(who, ws, tool, args)
            before = {"tool": tool, "arguments": got["tool"]["arguments"], "columns": got["columns"], "rows": got["rows"][:20]}
            return fixes.propose_call(who, ws, None, before, reason, expected, category)
        plan = self._saved_plan(who, ws, target["slug"]) if target["kind"] == "saved" else table_plan(target, args)
        got = self.service.run_plan(who, ws, plan)
        return fixes._propose_plan(who, ws, target.get("question") or name.replace("_", " "), plan, got, reason, expected,
                                   category, False)

    def _saved_plan(self, who: Who, ws: str, slug_: str) -> dict:
        tool = next((t for t in self.service.saved_tools(who, ws) if t["slug"] == slug_), None)
        require(tool, 404, "no_tool", "No saved tool with that name here.")
        return tool["plan"]


def table_plan(target: dict, args: dict) -> dict:
    """Arguments of a table tool -> a plan for query.py. Only offered columns; masked columns are never filtered on."""
    unknown = set(args) - {"columns", "filters", "limit"}
    require(not unknown, 422, "invalid_input", f"Unknown inputs: {', '.join(sorted(unknown))}.")
    columns = args.get("columns") or target["columns"][:12]
    require(isinstance(columns, list) and all(c in target["columns"] for c in columns), 422, "invalid_input",
            "Choose columns from the tool's list.")
    filters = args.get("filters") or []
    require(isinstance(filters, list), 422, "invalid_input", "filters must be a list.")
    for f in filters:
        require(isinstance(f, dict) and f.get("column") in target["filterable"] and f.get("op") in FILTER_OPS
                and "value" in f, 422, "invalid_input",
                "Each filter needs a column from the tool's list, an op and a value (masked columns can't be filtered).")
    limit = args.get("limit", 20)
    require(isinstance(limit, int) and not isinstance(limit, bool) and 1 <= limit <= MAX_ROWS, 422, "invalid_input",
            f"limit must be 1–{MAX_ROWS}.")
    return {"table": target["table"], "columns": list(dict.fromkeys(columns)),
            "filters": [{"column": f["column"], "op": f["op"], "value": f["value"]} for f in filters], "limit": limit}


def clean_description(text: str | None, table: str, columns: list[str]) -> str | None:
    """Keep a model-written description only if it is one short plain sentence naming no column the table lacks."""
    if not text:
        return None
    text = re.sub(r"\s+", " ", text.replace("*", "").replace("`", "")).strip().strip('"')
    if not 15 <= len(text) <= 240 or re.search(r"\d", text):
        return None
    known = {c.lower() for c in columns} | {table.lower()}
    for word in re.findall(r"\b[a-z]+_[a-z0-9_]+\b", text.lower()):  # snake_case identifiers must be real columns
        if word not in known:
            return None
    return text if text.endswith(".") else text + "."


__all__ = ["McpTools", "table_plan", "clean_description", "FIXED", "Denied"]
