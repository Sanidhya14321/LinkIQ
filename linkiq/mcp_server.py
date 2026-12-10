"""LinkIQ for Claude Desktop, Claude Code and Cursor: an MCP server over stdio.

It calls the LinkIQ API with one person's read-only personal token, so an AI client gets exactly what that person can
see: the same shared tables, the same withheld personal columns, the same audit trail. Nothing is cached here.

    LINKIQ_URL=http://127.0.0.1:8300 LINKIQ_TOKEN=liq_pat_... python -m linkiq.mcp_server
"""
from __future__ import annotations

import os

import httpx
from mcp.server.mcpserver import MCPServer

URL = os.environ.get("LINKIQ_URL", "http://127.0.0.1:8300").rstrip("/")
TOKEN = os.environ.get("LINKIQ_TOKEN") or (open(os.environ["LINKIQ_TOKEN_FILE"]).read().strip()
                                           if os.environ.get("LINKIQ_TOKEN_FILE") else "")
mcp = MCPServer("linkiq", instructions=(
    "LinkIQ answers questions about the user's connected databases and datasets, read-only. Call `workspaces` first, "
    "then `ask` with a plain-English question. Personal columns (emails, phones, addresses) are always withheld. "
    "`search` finds rows by meaning; `describe` lists tables and columns; `saved_tools`/`run_saved_tool` run the "
    "team's saved questions. Workspaces of kind `system` are company systems (MCP servers or REST APIs) connected over "
    "HTTPS: `system_tools` lists their enabled tools and `call_system_tool` runs a read-only one."))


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
    keep = ("kind", "message", "interpreted", "columns", "rows", "sql", "sources", "capped", "conversation", "planner")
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
    tools change data and can only run from the LinkIQ web app, after a person confirms."""
    info = _call("GET", f"/api/workspaces/{workspace}")
    return [t for t in info.get("tools", []) if t["enabled"]]


@mcp.tool()
def call_system_tool(workspace: str, tool: str, arguments: dict | None = None) -> dict:
    """Run one read-only tool of a connected company system. Arguments are checked against the tool's schema;
    personal columns are withheld and emails/phones inside text are masked."""
    out = _call("POST", f"/api/workspaces/{workspace}/system/call", json={"tool": tool, "arguments": arguments or {}})
    return {k: out[k] for k in ("columns", "rows", "capped", "call", "tool", "withheld_columns", "masked") if k in out}


if __name__ == "__main__":
    mcp.run()
