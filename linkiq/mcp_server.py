"""LinkIQ for Claude Desktop, Claude Code and Cursor: an MCP server over stdio.

It calls the LinkIQ API with one person's read-only personal token, so an AI client gets exactly what that person can
see: the same shared tables, the same withheld personal columns, the same audit trail. Nothing is cached here.

Besides the eleven fixed tools, it serves tools generated for that person (F18, `linkiq/mcp_tools.py`): one per shared
table, one per saved question and one per read-only system tool. The list is re-read from LinkIQ on every tools/list,
and clients are told when it changed (after a connect, unlock, refresh or new saved tool). `refresh_tools` forces it.

    LINKIQ_URL=http://127.0.0.1:8300 LINKIQ_TOKEN=liq_pat_... python -m linkiq.mcp_server
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from typing import Any
from urllib.parse import quote

import httpx
import mcp.types as mt
from mcp.server.lowlevel.server import NotificationOptions
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.stdio import stdio_server

log = logging.getLogger("linkiq.mcp")

URL = os.environ.get("LINKIQ_URL", "http://127.0.0.1:8300").rstrip("/")
TOKEN = os.environ.get("LINKIQ_TOKEN") or (open(os.environ["LINKIQ_TOKEN_FILE"]).read().strip()
                                           if os.environ.get("LINKIQ_TOKEN_FILE") else "")


class LinkIQServer(MCPServer):
    """MCPServer plus tools generated per person, re-read from LinkIQ's manifest."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.generated: dict[str, dict] = {}
        self.tools_version: str | None = None

    def load_manifest(self) -> bool:
        """Fetch the manifest; True when the generated tools changed since the last fetch."""
        try:
            data = _call("GET", "/api/mcp/manifest")
        except Exception as exc:  # noqa: BLE001 - LinkIQ down or token revoked: keep the fixed tools working
            log.warning("manifest unavailable: %s", exc)
            return False
        changed = self.tools_version is not None and data["version"] != self.tools_version
        self.tools_version = data["version"]
        self.generated = {t["name"]: t for t in data["tools"]}
        return changed

    async def list_tools(self) -> list[mt.Tool]:
        await asyncio.to_thread(self.load_manifest)
        fixed = await super().list_tools()
        names = {t.name for t in fixed}
        return fixed + [mt.Tool(name=t["name"], title=t["title"], description=t["description"],
                                input_schema=t["input_schema"],
                                annotations=mt.ToolAnnotations(read_only_hint=True, open_world_hint=t["source"] == "system"))
                        for t in self.generated.values() if t["name"] not in names]

    async def call_tool(self, name: str, arguments: dict[str, Any], context: Context | None = None):
        if name != "refresh_tools" and await asyncio.to_thread(self.load_manifest) and context is not None:
            await _announce(context)  # something was connected, unlocked or saved since the client last listed
        if name in self._tool_manager._tools:
            return await super().call_tool(name, arguments, context)
        try:
            out = await asyncio.to_thread(_call, "POST", f"/api/mcp/tools/{name}/call", json={"arguments": arguments})
        except ValueError as exc:
            return mt.CallToolResult(content=[mt.TextContent(type="text", text=str(exc))], is_error=True)
        keep = ("tool", "question", "columns", "rows", "sql", "capped", "call", "withheld_columns", "masked", "message")
        out = {k: out[k] for k in keep if k in out}
        return mt.CallToolResult(content=[mt.TextContent(type="text", text=json.dumps(out, default=str))],
                                 structured_content=out)

    async def run_stdio_async(self) -> None:
        async with stdio_server() as (read_stream, write_stream):
            await self._lowlevel_server.run(read_stream, write_stream, self._lowlevel_server.create_initialization_options(
                NotificationOptions(tools_changed=True)))


mcp = LinkIQServer("linkiq", instructions=(
    "LinkIQ answers questions about the user's connected databases and datasets, read-only. Call `workspaces` first, "
    "then `ask` with a plain-English question. Personal columns (emails, phones, addresses) are always withheld. "
    "`search` finds rows by meaning; `describe` lists tables and columns; `saved_tools`/`run_saved_tool` run the "
    "team's saved questions. Workspaces of kind `system` are company systems (MCP servers or REST APIs) connected over "
    "HTTPS: `system_tools` lists their enabled tools and `call_system_tool` runs a read-only one. Tools named "
    "`<workspace>_<table>`, `<workspace>_<saved tool>` and `<system>_<tool>` are generated for you from what you can "
    "see; call `refresh_tools` after connecting or changing something."))


def _call(method: str, path: str, **kw):
    r = httpx.request(method, f"{URL}{path}", headers={"Authorization": f"Bearer {TOKEN}"}, timeout=180, **kw)
    data = r.json()
    if r.status_code >= 400:
        err = data.get("error", {})
        raise ValueError(f"{err.get('code', r.status_code)}: {err.get('message', 'request failed')}")
    return data


@mcp.tool()
def workspaces() -> list[dict]:
    """Databases and datasets you can ask about, with your role in each."""
    return _call("GET", "/api/me")["workspaces"]


@mcp.tool()
def ask_anything(question: str, conversation: str | None = None, workspace: str | None = None) -> dict:
    """Ask across every database, dataset and company system you can read: LinkIQ picks the source. If it isn't
    clear, the answer lists `sources`; call again with `workspace` set to one of them. Pass `conversation` for
    follow-ups. A question that needs several sources (“Northwind revenue by country converted from USD to EUR at the
    latest ECB rate”) is answered in checked steps, listed in `steps`, with the way they were combined in `combine`."""
    out = _call("POST", "/api/ask", json={"question": question, "conversation": conversation, "workspace": workspace})
    keep = ("kind", "message", "interpreted", "columns", "rows", "sql", "sources", "capped", "conversation", "routed",
            "workspace_label", "turn", "combine", "combines")
    res = {k: out[k] for k in keep if k in out}
    if out.get("steps"):  # F26: a question that needed several sources: each step, what ran, and how it was combined
        res["steps"] = [{k: s.get(k) for k in ("id", "label", "question", "sql", "call", "rows")} for s in out["steps"]]
    return res


@mcp.tool()
def export_answer(turn: str, format: str = "md") -> str:
    """Export an answer (the `turn` from ask or ask_anything) as `md` (a report with the table, SQL and sources),
    `csv` or `json`. Rows are recomputed in full (up to 1,000) under your access."""
    r = httpx.get(f"{URL}/api/turns/{quote(str(turn), safe='')}/export",  # an id from the client, never a path params={"format": format},
                  headers={"Authorization": f"Bearer {TOKEN}"}, timeout=180)
    if r.status_code >= 400:
        err = r.json().get("error", {}) if "json" in r.headers.get("content-type", "") else {}
        raise ValueError(f"{err.get('code', r.status_code)}: {err.get('message', 'export failed')}")
    return r.text


@mcp.tool()
def describe(workspace: str) -> dict:
    """Tables, columns (withheld ones marked) and row counts in a workspace; for a system, its tools."""
    info = _call("GET", f"/api/workspaces/{workspace}")
    if info.get("kind") == "system":
        return {"label": info["label"], "kind": "system", "system": info["system"],
                "tools": [t for t in info["tools"] if t["enabled"]]}
    return {"label": info["label"], "tables": info["tables"]}


@mcp.tool()
def ask(workspace: str, question: str, conversation: str | None = None) -> dict:
    """Answer a question about a workspace's data in plain English, e.g. "top 5 genres by revenue". Returns rows,
    the SQL that ran and the tables used. Pass `conversation` from a previous answer for follow-ups ("only Brazil")."""
    out = _call("POST", f"/api/workspaces/{workspace}/ask", json={"question": question, "conversation": conversation})
    keep = ("kind", "message", "interpreted", "columns", "rows", "sql", "sources", "capped", "conversation", "planner", "turn")
    return {k: out[k] for k in keep if k in out}


@mcp.tool()
def search(workspace: str, query: str) -> dict:
    """Find rows by meaning and by exact words, fused (e.g. "songs about love", "AC/DC"). Each hit says how it matched."""
    out = _call("GET", f"/api/workspaces/{workspace}/search", params={"q": query})
    return {"hits": out["hits"], "indexed": out.get("indexed")}


@mcp.tool()
def find_columns(workspace: str, text: str) -> list[dict]:
    """Columns whose meaning matches the text (e.g. "money", "where the customer lives"), with LinkIQ's column type.
    Personal-data columns are never listed. Use before asking, to learn the right names."""
    return _call("GET", f"/api/workspaces/{workspace}/columns", params={"q": text})


@mcp.tool()
def match_values(workspace: str, text: str) -> list[dict]:
    """Stored values close to the text, by meaning or spelling (e.g. "Deutschland" -> Germany, "rock music" -> Rock).
    Use to turn a user's wording into the exact value before asking."""
    return _call("GET", f"/api/workspaces/{workspace}/values", params={"q": text})


@mcp.tool()
def suggest_questions(workspace: str, context: str = "") -> list[str]:
    """Questions this workspace is known to answer, ranked by relevance to the context (e.g. the user's last question)."""
    return _call("GET", f"/api/workspaces/{workspace}/suggestions", params={"context": context})


@mcp.tool()
def saved_tools(workspace: str) -> list[dict]:
    """Questions the workspace owner saved for the team."""
    return [{"slug": t["slug"], "name": t["name"], "question": t["question"]} for t in _call("GET", f"/api/workspaces/{workspace}/tools")]


@mcp.tool()
def run_saved_tool(workspace: str, slug: str) -> dict:
    """Run one of the team's saved questions."""
    out = _call("POST", f"/api/workspaces/{workspace}/tools/{slug}/run")
    return {k: out[k] for k in ("tool", "question", "columns", "rows", "sql") if k in out}


@mcp.tool()
def system_tools(workspace: str) -> list[dict]:
    """Enabled tools of a connected company system (kind `system`), with their input schemas. `read_only: false`
    tools change data: calling one sends the request to an owner's approval inbox in the LinkIQ web app."""
    info = _call("GET", f"/api/workspaces/{workspace}")
    return [t for t in info.get("tools", []) if t["enabled"]]


@mcp.tool()
def call_system_tool(workspace: str, tool: str, arguments: dict | None = None) -> dict:
    """Run one tool of a connected company system. Arguments are checked against the tool's schema; personal columns
    are withheld and emails/phones inside text are masked. A tool that changes data doesn't run: the request (frozen
    tool and arguments) goes to an owner, who approves or rejects it in the LinkIQ web app (`kind: "pending"`)."""
    out = _call("POST", f"/api/workspaces/{workspace}/system/call", json={"tool": tool, "arguments": arguments or {}})
    if out.get("kind") == "pending":
        a = out["approval"]
        return {"kind": "pending", "message": out["message"],
                "approval": {k: a[k] for k in ("id", "title", "arguments", "status", "expires")}}
    return {k: out[k] for k in ("columns", "rows", "capped", "call", "tool", "withheld_columns", "masked") if k in out}


@mcp.tool()
def report_wrong(tool: str, reason: str, arguments: dict | None = None, expected: str | None = None) -> dict:
    """Say that a generated tool (`<workspace>_<table>`, `<system>_<tool>`, ...) gave a wrong result, and why. LinkIQ
    re-runs it, proposes a fix with one small-LLM call on Superlinked SIE, and tests it against the tool's recorded test
    cases. An owner applies a passing fix in the web app; the tool is then regenerated as a new version (call
    `refresh_tools`). Nothing changes until then."""
    out = _call("POST", f"/api/mcp/tools/{tool}/wrong", json={"arguments": arguments or {}, "reason": reason, "expected": expected})
    return {k: out.get(k) for k in ("id", "status", "proposal", "tests", "reason")}


@mcp.tool()
async def refresh_tools(ctx: Context) -> dict:
    """Rebuild the generated tools now (after a connect, unlock, refresh or a new saved tool) and tell the client."""
    await asyncio.to_thread(mcp.load_manifest)
    await _announce(ctx)
    by: dict[str, int] = {}
    for t in mcp.generated.values():
        by[t["source"]] = by.get(t["source"], 0) + 1
    return {"version": mcp.tools_version, "generated": len(mcp.generated), "by_source": by,
            "tools": sorted(mcp.generated)}


async def _announce(ctx: Context) -> None:
    for send in (lambda: ctx.session.send_tool_list_changed(), ctx.notify_tools_changed):
        try:
            await send()
        except Exception:  # noqa: BLE001 - older or newer clients support one of the two
            pass


if __name__ == "__main__":
    mcp.run()
