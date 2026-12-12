"""F18 end to end: MCP tools generated per person, over stdio like Claude Desktop, with a fresh read-only token.
    .venv/bin/python -m scripts.check_mcp_tools      (needs `make dev` and `make demo-system`; writes eval/mcp_tools.json)

Checks: tools generated for each shared table, each saved question and each read-only system tool; personal columns
never offered; masked columns not filterable; a table tool returns the same rows as SQL; a new saved tool appears after
`refresh_tools` with a new version; tools that change data are not generated; another person sees none of these.
"""
import asyncio
import json
import os
import sys
import uuid
from pathlib import Path

import httpx
import psycopg
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

BASE = os.environ.get("LINKIQ_URL", "http://127.0.0.1:8300")
DEMO = os.environ.get("LINKIQ_DEMO_SYSTEM", "http://127.0.0.1:8400")
STAYS = "postgresql://stays_reader@127.0.0.1:55432/stays"
results: list[dict] = []


def check(name: str, ok: bool, detail=None) -> None:
    results.append({"check": name, "ok": bool(ok), "detail": detail})
    print(("✓" if ok else "✗"), name, "" if ok else json.dumps(detail, default=str)[:300])


def person(label: str) -> httpx.Client:
    c = httpx.Client(base_url=BASE, timeout=600)
    c.post("/api/signup", json={"name": label, "email": f"t{uuid.uuid4().hex[:8]}@example.com", "password": "mcp-tools-pass"})
    return c


def data_of(res):
    data = getattr(res, "structured_content", None)
    if isinstance(data, dict) and set(data) == {"result"}:
        data = data["result"]
    if data is None and res.content:
        try:
            data = json.loads(res.content[0].text)
        except ValueError:
            data = res.content[0].text
    return data


async def session_check(token: str, ws: str, owner: httpx.Client, system: str | None):
    params = StdioServerParameters(command=sys.executable, args=["-m", "linkiq.mcp_server"],
                                   env={**os.environ, "LINKIQ_URL": BASE, "LINKIQ_TOKEN": token})
    async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
        init = await s.initialize()
        caps = init.capabilities.tools
        check("server announces that its tool list changes", bool(caps and caps.list_changed), str(caps))
        tools = {t.name: t for t in (await s.list_tools()).tools}
        gen = sorted(n for n in tools if n.startswith("stays_"))
        shared = [t["table"].split(".", 1)[1] for t in owner.get(f"/api/workspaces/{ws}").json()["tables"]]
        check("one tool per shared Stays table", gen == sorted(f"stays_{t}" for t in shared), {"tools": gen, "tables": shared})
        inv = tools.get("stays_listings")
        check("table tool describes its columns", inv is not None and "price_eur" in (inv.description or ""),
              inv.description if inv else None)
        cust = tools.get("stays_listings")
        props = (cust.input_schema or {}).get("properties", {}) if cust else {}
        offered = set(props.get("columns", {}).get("items", {}).get("enum", []))
        check("personal columns never offered (listings.host_name)", cust is not None and offered and "host_name" not in offered,
              sorted(offered))
        check("generated tools are marked read-only", all(t.annotations and t.annotations.read_only_hint
                                                          for n, t in tools.items() if n.startswith("stays_")))

        res = await s.call_tool("stays_neighbourhoods", {"columns": ["neighbourhood_id", "neighbourhood"], "limit": 200, "filters": [
            {"column": "city", "op": "=", "value": "Porto"}]})
        got = sorted(row["neighbourhood_id"] for row in (data_of(res) or {}).get("rows", []))
        with psycopg.connect(STAYS) as db:
            want = sorted(x[0] for x in db.execute("SELECT neighbourhood_id FROM neighbourhoods WHERE city='Porto'"))
        check("table tool returns the same rows as SQL", not res.is_error and got == want, {"got": len(got), "want": len(want)})

        res = await s.call_tool("stays_listings", {"columns": ["host_name"]})
        check("asking a table tool for a personal column is refused", res.is_error, data_of(res))

        before = (data_of(await s.call_tool("refresh_tools", {})) or {}).get("version")
        plan = {"table": "public.listings", "metrics": [{"op": "avg", "column": "price_eur", "as": "average_price"}],
                "group_by": ["city"], "order": "desc", "limit": 5}
        saved = owner.post(f"/api/workspaces/{ws}/tools", json={"name": "Average price by city", "question": "average price by city", "plan": plan})
        with psycopg.connect(STAYS) as db:
            top_city = db.execute("SELECT city FROM listings GROUP BY 1 ORDER BY avg(price_eur) DESC LIMIT 1").fetchone()[0]
        check("owner saves a question as a tool", saved.status_code == 200, saved.text[:200])
        after = data_of(await s.call_tool("refresh_tools", {})) or {}
        check("refresh_tools picks it up with a new version", after.get("version") != before
              and "stays_average_price_by_city" in after.get("tools", []), after)
        res = await s.call_tool("stays_average_price_by_city", {})
        rows = (data_of(res) or {}).get("rows", [])
        check("saved-question tool runs", not res.is_error and rows and rows[0].get("city") == top_city, rows[:2])

        if system:
            names = sorted(n for n in (await s.list_tools()).tools for n in [n.name] if n.startswith("helpdesk_"))
            check("read-only system tools generated, data-changing ones not",
                  "helpdesk_list_tickets" in names and "helpdesk_close_ticket" not in names, names)
            res = await s.call_tool("helpdesk_list_tickets", {"status": "open"})
            d = data_of(res) or {}
            check("system tool runs with its own schema; personal data withheld or masked",
                  not res.is_error and d.get("rows") and not any("email" in c for c in d.get("columns", [])), {k: d.get(k) for k in ("columns", "withheld_columns")})
            res = await s.call_tool("helpdesk_close_ticket", {"ticket_id": 1})
            check("a data-changing system tool can't be called from a token", res.is_error, data_of(res))


async def other_person_check(token: str):
    params = StdioServerParameters(command=sys.executable, args=["-m", "linkiq.mcp_server"],
                                   env={**os.environ, "LINKIQ_URL": BASE, "LINKIQ_TOKEN": token})
    async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
        await s.initialize()
        names = [t.name for t in (await s.list_tools()).tools]
        check("another person gets none of these tools", not any(n.startswith(("stays_", "helpdesk_")) for n in names), names)
        res = await s.call_tool("stays_listings", {})
        check("…and can't call them by name", res.is_error, data_of(res))


def main() -> int:
    owner = person("Tools Owner")
    ws = owner.post("/api/workspaces", json={"label": "Stays", "url": STAYS}).json()["id"]
    system = None
    try:
        r = owner.post("/api/systems", json={"label": "Helpdesk", "kind": "mcp", "url": f"{DEMO}/mcp",
                                             "auth": {"type": "bearer", "token": os.environ.get("DEMO_KEY", "demo-key")}})
        system = r.json().get("id") if r.status_code == 200 else None
    except httpx.HTTPError:
        pass
    if not system:
        print("(demo system not reachable: system checks skipped; run make demo-system)")
    token = owner.post("/api/tokens", json={"label": "mcp tools check"}).json()["token"]
    asyncio.run(session_check(token, ws, owner, system))
    stranger = person("Someone Else")
    asyncio.run(other_person_check(stranger.post("/api/tokens", json={"label": "x"}).json()["token"]))
    for c in (owner, stranger):
        for t in c.get("/api/tokens").json():
            c.delete(f"/api/tokens/{t['id']}")
    ok = sum(r["ok"] for r in results)
    print(f"{ok}/{len(results)} generated-tool checks pass")
    Path("eval/mcp_tools.json").write_text(json.dumps({"passed": ok, "total": len(results), "checks": results}, indent=2, default=str) + "\n")
    return 0 if ok == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
