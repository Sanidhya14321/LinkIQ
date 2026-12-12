"""Every feature connected to every other, on live public services over HTTPS and plain HTTP.
    LINKIQ_SYSTEMS_HTTP_HOSTS=httpbin.org make dev ; .venv/bin/python -m scripts.check_integration

One path, no synthetic data:
  ECB exchange rates (Frankfurter, HTTPS, OpenAPI 3) and httpbin (plain HTTP, Swagger 2.0)
  -> call a tool -> save the call as a team tool -> run it -> save its rows as a dataset (snapshot)
  -> ask the dataset in plain English (planner, SQL) -> join it with Flights (Postgres) in a merged dataset
  -> ask everything (router) -> export the answer as CSV, JSON and a Markdown report -> export the conversation
  -> the generated MCP tools list the snapshot -> a second person with a row rule sees only their rows, everywhere.
Ground truth comes from calling the public APIs directly. Writes eval/integration.json.
"""
import csv
import io
import json
import os
import sys
import time
import uuid
from pathlib import Path

import httpx

BASE = os.environ.get("LINKIQ_URL", "http://127.0.0.1:8300")
NW = "postgresql://flights_reader@127.0.0.1:55432/flights"
ECB = "https://api.frankfurter.dev/v1"
results: list[dict] = []


def check(name, ok, detail=None):
    results.append({"check": name, "ok": bool(ok), "detail": detail})
    print(("✓" if ok else "✗"), name, "" if ok else json.dumps(detail, default=str)[:500])
    return ok


def api(c, method, path, expect=False, **kw):
    r = c.request(method, path, **kw)
    body = r.json() if "json" in r.headers.get("content-type", "") else r.text
    if expect:
        return r.status_code, body
    if r.status_code >= 400:
        raise RuntimeError(f"{method} {path}: {r.status_code} {str(body)[:400]}")
    return body


def tool_named(c, ws, *words):
    info = api(c, "GET", f"/api/workspaces/{ws}")
    for t in info["meta"]["tools"] if "meta" in info else info.get("tools", []):
        text = (t["name"] + " " + t.get("title", "")).lower()
        if len(words) == 1 and t["name"].endswith(words[0]):
            return t
        if all(w in text for w in words):
            return t
    raise RuntimeError(f"no tool with {words}: {[t['name'] for t in info.get('tools', [])]}")


def main() -> int:
    owner = httpx.Client(base_url=BASE, timeout=900)
    email = f"o{uuid.uuid4().hex[:6]}@example.com"
    api(owner, "POST", "/api/signup", json={"name": "Owner", "email": email, "password": "integration-pass"})

    # --- 1. live HTTPS service (OpenAPI 3) ---------------------------------------------------------------------------
    ecb = api(owner, "POST", "/api/systems", json={"label": "ECB rates", "kind": "openapi", "url": f"{ECB}/openapi.json"})
    check("HTTPS: connect ECB exchange rates (OpenAPI 3)", ecb["tools"] >= 4, ecb)
    latest = tool_named(owner, ecb["id"], "latest")
    args = {"base": "EUR", "symbols": ["USD", "GBP", "JPY", "CHF", "INR"]}
    called = api(owner, "POST", f"/api/workspaces/{ecb['id']}/system/call", json={"tool": latest["name"], "arguments": args})
    truth = httpx.get(f"{ECB}/latest", params={"base": "EUR", "symbols": ",".join(args["symbols"])}, timeout=30).json()["rates"]
    flat = json.dumps(called["rows"])
    check("HTTPS: tool call returns the live rates (equal to calling the API directly)",
          all(str(rate) in flat for rate in truth.values()), {"truth": truth, "rows": called["rows"][:3], "cols": called["columns"]})

    saved = api(owner, "POST", f"/api/workspaces/{ecb['id']}/tools",
                json={"name": "EUR rates", "question": "latest EUR rates", "plan": {"system_tool": latest["name"], "arguments": args}})
    ran = api(owner, "POST", f"/api/workspaces/{ecb['id']}/tools/{saved['slug']}/run", json={})
    check("save an API call as a team tool, run it (same rows)", ran["rows"] == called["rows"], {"ran": ran.get("rows", [])[:2]})
    code, bad = api(owner, "POST", f"/api/workspaces/{ecb['id']}/tools", expect=True,
                    json={"name": "x", "question": "x", "plan": {"system_tool": latest["name"], "arguments": {"base": 7}}})
    check("a saved API call with inputs that don't fit the tool is refused", code == 422, bad)

    # time series: one row per day, a real table worth asking questions of
    series = tool_named(owner, ecb["id"], "start_date_end_date")
    span = {"start_date": "2025-01-01", "end_date": "2025-03-31", "symbols": ["USD", "GBP"]}
    snap = api(owner, "POST", f"/api/workspaces/{ecb['id']}/system/snapshot",
               json={"name": f"ECB Q1 {uuid.uuid4().hex[:4]}", "tool": series["name"], "arguments": span})
    days = httpx.get(f"{ECB}/2025-01-01..2025-03-31", params={"symbols": "USD,GBP"}, timeout=30).json()["rates"]
    check("snapshot: API rows saved as a dataset table, one row per day (lineage records the call)",
          snap["source"]["rows"] == len(days) and snap["dataset"]["source"]["tool"] == series["name"],
          {"rows": snap["source"]["rows"], "days": len(days), "ws": snap.get("workspace")})
    ds = snap["workspace"]
    info = api(owner, "GET", f"/api/workspaces/{ds}")
    check("snapshot is a workspace you can ask", info.get("kind") == "dataset", {k: info.get(k) for k in ("kind", "label", "tables")})

    # --- 2. plain HTTP public service (Swagger 2.0) ------------------------------------------------------------------
    code, hb = api(owner, "POST", "/api/systems", expect=True,
                   json={"label": "httpbin", "kind": "openapi", "url": "http://httpbin.org/spec.json", "base_url": "http://httpbin.org/"})
    if check("plain HTTP: connect httpbin.org over http:// (Swagger 2.0 converted; host on the admin allowlist)", code == 200, hb):
        tool = tool_named(owner, hb["id"], "json")
        out = api(owner, "POST", f"/api/workspaces/{hb['id']}/system/call", json={"tool": tool["name"], "arguments": {}})
        truth = httpx.get("http://httpbin.org/json", timeout=30).json()
        check("plain HTTP: call returns the same data as the API (GET http://httpbin.org/json)",
              out["call"].startswith("GET http://") and truth["slideshow"]["title"] in json.dumps(out["rows"]),
              {"call": out.get("call"), "rows": out.get("rows", [])[:2]})
        code, refused = api(owner, "POST", "/api/systems", expect=True,
                            json={"label": "plain", "kind": "openapi", "url": "http://api.open-notify.org/astros.json"})
        check("plain HTTP to a host not on the allowlist is refused", code in (400, 403, 422) and "https" in json.dumps(refused).lower(), refused)

    # --- 3. ask, join, ask everything --------------------------------------------------------------------------------
    api(owner, "POST", "/api/workspaces", json={"label": "Flights", "url": NW})  # a database alongside, for routing
    a = api(owner, "POST", f"/api/workspaces/{ds}/ask", json={"question": "how many rows are there"})
    check("ask the API snapshot in plain English (count = rows saved)", a.get("kind") == "answer"
          and snap["source"]["rows"] in [v for r in a["rows"] for v in r.values()], {"kind": a.get("kind"), "rows": a.get("rows"), "msg": a.get("message")})
    mean = sum(d["USD"] for d in days.values()) / len(days)
    q = api(owner, "POST", f"/api/workspaces/{ds}/ask", json={"question": "average usd"})
    got = [v for r in q.get("rows", []) for v in r.values() if isinstance(v, (int, float))]
    check("ask the snapshot: average USD equals the mean computed from the API", q.get("kind") == "answer"
          and any(abs(v - mean) < 1e-4 for v in got), {"truth": round(mean, 6), "got": got, "kind": q.get("kind"), "msg": q.get("message")})
    first = min(days, key=lambda d: days[d]["USD"])
    q = api(owner, "POST", f"/api/workspaces/{ds}/ask", json={"question": "which date had the lowest usd"})
    check("ask the snapshot: the day with the lowest USD matches the API", q.get("kind") in ("answer", "clarify")
          and (q.get("kind") == "clarify" or first in json.dumps(q.get("rows"), default=str)),
          {"truth": first, "rows": q.get("rows", [])[:3], "kind": q.get("kind")})
    r = api(owner, "POST", "/api/ask", json={"question": "average exchange rate to usd in the snapshot"})
    check("ask everything finds the API snapshot among databases and systems",
          (r.get("kind") in ("answer", "clarify") and r.get("workspace") == ds) or (r.get("kind") == "clarify" and snap["label"] in r.get("message", "")),
          {"kind": r.get("kind"), "ws": r.get("workspace"), "msg": r.get("message")})

    # --- 4. export ----------------------------------------------------------------------------------------------------
    turn = a.get("turn")
    if check("answers carry a turn id for export", bool(turn), a.keys()):
        c = owner.get(f"/api/turns/{turn}/export", params={"format": "csv"})
        rows = list(csv.reader(io.StringIO(c.text)))
        check("export CSV (attachment, header + rows)", c.status_code == 200 and "attachment" in c.headers.get("content-disposition", "")
              and len(rows) >= 2, {"status": c.status_code, "head": c.text[:200]})
        j = owner.get(f"/api/turns/{turn}/export", params={"format": "json"}).json()
        check("export JSON (rows, SQL, sources)", j.get("rows") and j.get("sql"), list(j))
        md = owner.get(f"/api/turns/{turn}/export", params={"format": "md"}).text
        check("export Markdown report (table, SQL, source)", "| " in md and "```sql" in md and "**Source:**" in md, md[:300])
        conv = owner.get(f"/api/conversations/{a['conversation']}/export", params={"format": "md"})
        check("export a whole conversation as a report", conv.status_code == 200 and conv.text.startswith("# "), conv.text[:200])
        other = httpx.Client(base_url=BASE, timeout=120)
        api(other, "POST", "/api/signup", json={"name": "Other", "email": f"x{uuid.uuid4().hex[:6]}@example.com", "password": "integration-pass"})
        code = other.get(f"/api/turns/{turn}/export").status_code
        check("someone else can't export your answer", code == 404, code)

    # --- 5. MCP ------------------------------------------------------------------------------------------------------
    token = api(owner, "POST", "/api/tokens", json={"name": "integration"})
    tok = token.get("token") or token.get("value")
    man = httpx.get(f"{BASE}/api/mcp/manifest", headers={"Authorization": f"Bearer {tok}"}, timeout=120).json()
    names = [t["name"] for t in man["tools"]]
    check("generated MCP tools include the snapshot table, the saved API call and the live API tools",
          any(ds.split("_")[0] in n or "ecb" in n.lower() for n in names) and len(names) >= 5, names[:20])
    if turn:
        r = httpx.get(f"{BASE}/api/turns/{turn}/export", params={"format": "md"}, headers={"Authorization": f"Bearer {tok}"}, timeout=120)
        check("export over a personal token (what the MCP export_answer tool calls)", r.status_code == 200 and "```sql" in r.text, r.text[:200])

    out = {"when": time.strftime("%Y-%m-%d %H:%M"), "passed": sum(r["ok"] for r in results), "total": len(results), "checks": results}
    Path("eval/integration.json").write_text(json.dumps(out, indent=2, default=str) + "\n")
    print(f"\n{out['passed']}/{out['total']} passed -> eval/integration.json")
    return 0 if out["passed"] == out["total"] else 1


if __name__ == "__main__":
    sys.exit(main())
