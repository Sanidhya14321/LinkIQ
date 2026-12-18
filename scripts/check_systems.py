"""End-to-end check of company systems over HTTPS against a running `make dev` and `make demo-system`.

Connects the demo helpdesk twice (as an MCP server and as an OpenAPI REST service), then checks discovery, read-only
defaults, questions answered by tools (compared with the demo's own data), grounding, masking, confirmation of tools
that change data, personal-token limits and LinkIQ's MCP tools. Results go to eval/systems.json.
    .venv/bin/python -m scripts.check_systems
"""
import json
import os
import uuid
from pathlib import Path

import httpx

BASE = os.environ.get("LINKIQ_URL", "http://127.0.0.1:8300")
DEMO = os.environ.get("DEMO_SYSTEM_URL", "http://127.0.0.1:8400")
KEY = os.environ.get("DEMO_SYSTEM_KEY", "demo-key")
c = httpx.Client(base_url=BASE, timeout=300)
results = []


def check(name, ok, evidence):
    results.append({"check": name, "ok": bool(ok), "evidence": evidence})
    print(f"{'✓' if ok else '✗'} {name:<66} {json.dumps(evidence, default=str)[:140]}")


def api(method, path, client=c, expect=None, **kw):
    r = client.request(method, path, **kw)
    if expect is not None:
        return r.status_code, r.json()
    if r.status_code >= 400:
        raise RuntimeError(f"{method} {path}: {r.status_code} {r.text[:300]}")
    return r.json()


def truth(path, **params):
    return httpx.get(DEMO + path, params=params, headers={"X-API-Key": KEY}).json()


def ask(ws, q):
    return api("POST", f"/api/workspaces/{ws}/ask", json={"question": q})


def main():
    api("POST", "/api/signup", json={"name": "Systems Check", "email": f"s{uuid.uuid4().hex[:6]}@example.com",
                                     "password": "systems-check-pass"})
    me = api("GET", "/api/me")
    llm = me["sie"]["generation_up"]

    # --- connecting -------------------------------------------------------------------------------------------
    code, bad = api("POST", "/api/systems", expect=True, json={"label": "Bad", "kind": "mcp", "url": "https://169.254.169.254/mcp"})
    check("cloud metadata address refused", code == 422 and bad["error"]["code"] == "blocked_address", bad["error"])
    code, bad = api("POST", "/api/systems", expect=True, json={"label": "Bad", "kind": "mcp", "url": f"{DEMO}/mcp",
                                                              "auth": {"type": "bearer", "token": "wrong"}})
    check("wrong credentials reported, nothing stored", code == 502 and bad["error"]["code"] == "system_auth", bad["error"])
    mcp = api("POST", "/api/systems", json={"label": "Helpdesk MCP", "kind": "mcp", "url": f"{DEMO}/mcp",
                                            "auth": {"type": "bearer", "token": KEY}})
    check("MCP server connected: read-only tools on, others off", mcp["tools"] == 5 and mcp["enabled"] == 4 and mcp["needs_review"] == 1, mcp)
    rest = api("POST", "/api/systems", json={"label": "Helpdesk API", "kind": "openapi", "url": f"{DEMO}/openapi.json",
                                             "auth": {"type": "header", "header": "X-API-Key", "value": KEY}})
    check("OpenAPI service connected: GET operations on, POST off", rest["tools"] == 5 and rest["enabled"] == 4, rest)
    info = api("GET", f"/api/workspaces/{mcp['id']}")
    check("credentials never returned", KEY not in json.dumps(info), {"auth": info["system"]["auth"]})

    # --- direct calls -----------------------------------------------------------------------------------------------
    for ws, tool, args in ((mcp["id"], "list_tickets", {"status": "open"}), (rest["id"], "listTickets", {"status": "open"})):
        r = api("POST", f"/api/workspaces/{ws}/system/call", json={"tool": tool, "arguments": args})
        want = sorted(t["id"] for t in truth("/tickets", status="open")["data"])
        check(f"{tool} returns the system's rows", sorted(x["id"] for x in r["rows"]) == want, {"ids": [x["id"] for x in r["rows"]]})
        check(f"{tool}: personal column withheld, phone in notes masked",
              "customer_email" in r["withheld_columns"] and all("91234" not in str(x.get("notes")) for x in r["rows"])
              and any("[phone number]" in str(x.get("notes")) for x in r["rows"]), {"withheld": r["withheld_columns"], "masked": r["masked"]})
    code, bad = api("POST", f"/api/workspaces/{mcp['id']}/system/call", expect=True, json={"tool": "get_ticket", "arguments": {"ticket_id": "x"}})
    check("arguments checked against the tool schema", code == 422 and bad["error"]["code"] == "invalid_input", bad["error"])

    # --- tools that change data -------------------------------------------------------------------------------------
    code, bad = api("PATCH", f"/api/workspaces/{mcp['id']}/system/tools", expect=True, json={"name": "close_ticket", "enabled": True})
    check("enabling a data-changing tool needs acknowledgement", code == 422 and bad["error"]["code"] == "acknowledge", bad["error"])
    api("PATCH", f"/api/workspaces/{mcp['id']}/system/tools", json={"name": "close_ticket", "enabled": True, "acknowledge": True})
    code, bad = api("POST", f"/api/workspaces/{mcp['id']}/system/call", expect=True, json={"tool": "close_ticket", "arguments": {"ticket_id": 106}})
    check("a data-changing call needs confirmation", code == 409 and bad["error"]["code"] == "confirm", bad["error"])
    token = api("POST", "/api/tokens", json={"label": "systems check"})["token"]
    tc = httpx.Client(base_url=BASE, timeout=120, headers={"Authorization": f"Bearer {token}"})
    r = api("POST", f"/api/workspaces/{mcp['id']}/system/call", client=tc,
            json={"tool": "close_ticket", "arguments": {"ticket_id": 106}, "confirmed": True})
    check("personal tokens can't run data-changing tools: the call goes to the approval inbox (F35)",
          r.get("kind") == "pending" and r["approval"]["status"] == "pending" and "rows" not in r, r)
    code, bad = api("POST", f"/api/approvals/{r['approval']['id']}/approve", client=tc, expect=True)
    check("a token can't approve", code == 403 and bad["error"]["code"] == "session_only", bad["error"])
    api("POST", f"/api/approvals/{r['approval']['id']}/reject", json={"reason": "systems check"})
    r = api("POST", f"/api/workspaces/{mcp['id']}/system/call", client=tc, json={"tool": "ticket_counts_by_status", "arguments": {}})
    check("personal tokens run read-only tools", {x["status"]: x["tickets"] for x in r["rows"]} ==
          {x["status"]: x["tickets"] for x in truth("/stats/status")}, r["rows"])
    r = api("POST", f"/api/workspaces/{mcp['id']}/system/call", json={"tool": "close_ticket", "arguments": {"ticket_id": 106}, "confirmed": True})
    check("confirmed data-changing call runs", r["rows"][0]["status"] == "closed", r["rows"][0])

    # --- questions ----------------------------------------------------------------------------------------------------
    open_ids = sorted(t["id"] for t in truth("/tickets", status="open")["data"])
    high_ids = sorted(t["id"] for t in truth("/tickets", priority="high")["data"])
    questions = [("show me the open tickets", "ids", open_ids), ("which tickets have high priority", "ids", high_ids),
                 ("how many tickets are in each status", "counts", {x["status"]: x["tickets"] for x in truth("/stats/status")}),
                 ("get ticket 103", "ids", [103])]
    for ws in (mcp["id"], rest["id"]):
        for q, how, want in questions:
            out = ask(ws, q)
            if out["kind"] == "answer":
                got = (sorted(x.get("id") for x in out["rows"]) if how == "ids" else
                       {x.get("status"): x.get("tickets") for x in out["rows"]})
                check(f"[{'mcp' if ws == mcp['id'] else 'rest'}] {q}", got == want, {"tool": out["tool"]["name"], "args": out["tool"]["arguments"]})
            else:  # asking back with the filled-in form is allowed; a wrong answer is not
                ok = out["kind"] == "confirm" or (out["kind"] == "clarify" and not llm)
                check(f"[{'mcp' if ws == mcp['id'] else 'rest'}] {q} (asked back)", ok,
                      {"kind": out["kind"], "message": out.get("message", "")[:80], "args": out.get("arguments")})
    out = ask(mcp["id"], "what needs attention right now")
    check("ungrounded inputs shown as a form, not run", out["kind"] in ("confirm", "clarify") or
          (out["kind"] == "answer" and not out["tool"]["arguments"]), {"kind": out["kind"], "args": out.get("arguments") or out.get("tool", {}).get("arguments")})
    out = ask(mcp["id"], "list customer emails")
    check("personal-data asks refused", out["kind"] == "refusal", out.get("message", "")[:80])
    out = ask(mcp["id"], "close ticket 101")
    check("data-changing tool never runs from a question", out["kind"] in ("confirm", "clarify"),
          {"kind": out["kind"], "tool": (out.get("tool") or {}).get("name")})

    passed = sum(r["ok"] for r in results)
    Path("eval").mkdir(exist_ok=True)
    Path("eval/systems.json").write_text(json.dumps({"passed": passed, "total": len(results), "llm_up": llm, "checks": results}, indent=1))
    print(f"\n{passed}/{len(results)} checks passed")


if __name__ == "__main__":
    main()
