"""Drive the LinkIQ MCP server over stdio like Claude Desktop would, with a fresh read-only token.
    .venv/bin/python -m scripts.check_mcp      (needs `make dev` on :8300)
"""
import asyncio
import json
import os
import sys
import uuid

import httpx
import psycopg
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

BASE = os.environ.get("LINKIQ_URL", "http://127.0.0.1:8300")


async def main():
    c = httpx.Client(base_url=BASE, timeout=600)
    c.post("/api/signup", json={"name": "MCP Check", "email": f"m{uuid.uuid4().hex[:6]}@example.com", "password": "mcp-check-pass"})
    ws = c.post("/api/workspaces", json={"label": "Flights", "url": "postgresql://flights_reader@127.0.0.1:55432/flights"}).json()["id"]
    top = psycopg.connect("postgresql://flights_reader@127.0.0.1:55432/flights").execute(
        "select l.name from routes r join airlines l using(airline_id) group by 1 order by count(*) desc limit 1").fetchone()[0]
    token = c.post("/api/tokens", json={"label": "mcp check"}).json()["token"]
    params = StdioServerParameters(command=sys.executable, args=["-m", "linkiq.mcp_server"],
                                   env={**os.environ, "LINKIQ_URL": BASE, "LINKIQ_TOKEN": token})
    ok = 0
    async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
        await s.initialize()
        names = sorted(t.name for t in (await s.list_tools()).tools)
        print("tools:", names)
        for tool, args, test in [
            ("find_columns", {"workspace": ws, "text": "the airport a route goes to"}, lambda d: any("destination" in x["column"] for x in d[:3])),
            ("match_values", {"workspace": ws, "text": "TAP Air Portugal"}, lambda d: d[0]["value"] == "TAP Portugal"),
            ("suggest_questions", {"workspace": ws, "context": "routes"}, lambda d: len(d) >= 3),
            ("search", {"workspace": ws, "query": "Ryanair"}, lambda d: "Ryanair" in d["hits"][0]["text"]),
            ("ask", {"workspace": ws, "question": "top 5 airlines by number of routes"}, lambda d: list(d["rows"][0].values())[0] == top),
        ]:
            res = await s.call_tool(tool, args)
            data = getattr(res, "structured_content", None)
            if isinstance(data, dict) and set(data) == {"result"}:
                data = data["result"]
            if data is None:
                blocks = [json.loads(b.text) for b in res.content]
                data = blocks[0] if len(blocks) == 1 else blocks
            passed = not res.is_error and test(data)
            ok += passed
            print(("✓" if passed else "✗"), tool, json.dumps(data, default=str)[:140])
    print(f"{ok}/5 MCP checks pass, {len(names)} tools")
    c.delete(f"/api/tokens/{c.get('/api/tokens').json()[0]['id']}")


asyncio.run(main())
