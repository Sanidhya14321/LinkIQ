"""F25 end to end: three companies on one LinkIQ, real Postgres data, sharing agreements enforced on every path.
    .venv/bin/python -m scripts.check_alliance      (needs `make dev` and Postgres with Chinook + Northwind)

Acme owns Chinook and Beta owns Northwind; both are in one alliance. Gamma is a third company outside it.
Acme shares Chinook with the alliance minus two invoice columns; Beta shares Northwind as totals only (groups of at
least 5 rows). Ground truth is SQL on the same databases. Writes eval/alliance.json.
"""
import json
import os
import sys
import time
import uuid
from pathlib import Path

import httpx
import psycopg

BASE = os.environ.get("LINKIQ_URL", "http://127.0.0.1:8300")
CH = "postgresql://chinook_reader@127.0.0.1:55432/chinook"
NW = "postgresql://northwind_reader@127.0.0.1:55432/northwind"
HIDDEN = {"billing_city", "billing_state"}  # invoice columns Acme keeps to itself
results: list[dict] = []


def check(name, ok, detail=None):
    results.append({"check": name, "ok": bool(ok), "detail": detail})
    print(("✓" if ok else "✗"), name, "" if ok else json.dumps(detail, default=str)[:500])


def api(c, method, path, expect=False, **kw):
    r = c.request(method, path, **kw)
    body = r.json() if "json" in r.headers.get("content-type", "") else r.text
    if expect:
        return r.status_code, body
    if r.status_code >= 400:
        raise RuntimeError(f"{method} {path}: {r.status_code} {str(body)[:300]}")
    return body


def person(name, tag):
    c = httpx.Client(base_url=BASE, timeout=600)
    email = f"{name.lower()}-{tag}@{name.lower()}.example.com"
    api(c, "POST", "/api/signup", json={"name": name, "email": email, "password": "alliance-pass-1"})
    return c, email


def sql(url, q):
    with psycopg.connect(url) as db:
        return db.execute(q).fetchall()


def cols_seen(out) -> set:
    return set(out.get("columns") or []) | {k for r in out.get("rows") or [] for k in r}


def main() -> int:
    tag = uuid.uuid4().hex[:6]
    acme, acme_email = person("Acme", tag)
    beta, beta_email = person("Beta", tag)
    gamma, gamma_email = person("Gamma", tag)
    bob, bob_email = person("Bob", tag)

    ch = api(acme, "POST", "/api/workspaces", json={"label": f"Chinook {tag}", "url": CH})["id"]
    nw = api(beta, "POST", "/api/workspaces", json={"label": f"Northwind {tag}", "url": NW})["id"]
    for c, name in ((acme, "Acme"), (beta, "Beta"), (gamma, "Gamma")):
        api(c, "POST", "/api/orgs", json={"name": f"{name} {tag}"})
    check("three organizations, each with its own source", ch and nw)

    # Beta brings Bob in as a member through a one-time link only his email can use
    code = api(beta, "POST", "/api/org/members", json={"email": bob_email, "role": "member"})["code"]
    status, _ = api(gamma, "POST", "/api/invites/accept", expect=True, json={"code": code})
    check("an org invite link doesn't work for another email", status == 403, status)
    api(bob, "POST", "/api/invites/accept", json={"code": code})

    alliance = api(acme, "POST", "/api/alliances", json={"name": f"Retail {tag}"})["id"]
    code = api(acme, "POST", f"/api/alliances/{alliance}/invites", json={"email": beta_email})["code"]
    status, _ = api(gamma, "POST", "/api/invites/accept", expect=True, json={"code": code})
    check("an alliance invite link doesn't work for another org's admin", status == 403, status)
    joined = api(beta, "POST", "/api/invites/accept", json={"code": code})
    check("Beta joins the alliance through its admin's link", joined.get("kind") == "alliance", joined)

    invoice_cols = [c for c in ("invoice_id", "customer_id", "invoice_date", "billing_country", "total")]
    s_ch = api(acme, "POST", "/api/shares", json={
        "workspace": ch, "alliance": alliance, "tables": ["invoice", "invoice_line", "track", "genre"],
        "columns": {"invoice": invoice_cols}})
    s_nw = api(beta, "POST", "/api/shares", json={
        "workspace": nw, "alliance": alliance, "tables": ["orders", "order_details", "products", "categories"],
        "aggregate_only": True})
    check("sharing agreements created (columns limited; totals only)", s_ch["id"] and s_nw["rules"]["k"] == 5, [s_ch, s_nw])

    # --- visibility: only alliance members --------------------------------------------------------------------------
    seen = {n: {w["id"]: w["role"] for w in api(c, "GET", "/api/me")["workspaces"]}
            for n, c in (("acme", acme), ("beta", beta), ("bob", bob), ("gamma", gamma))}
    check("Beta and its member Bob see Chinook as partners", seen["beta"].get(ch) == "partner" and seen["bob"].get(ch) == "partner", seen)
    check("Acme sees Northwind as a partner", seen["acme"].get(nw) == "partner", seen["acme"])
    check("Gamma (outside the alliance) sees neither", ch not in seen["gamma"] and nw not in seen["gamma"], seen["gamma"])
    st = [api(gamma, m, p, expect=True, **kw)[0] for m, p, kw in (
        ("GET", f"/api/workspaces/{ch}", {}), ("POST", f"/api/workspaces/{ch}/query", {"json": {"plan": {"table": "invoice"}}}),
        ("POST", f"/api/workspaces/{nw}/ask", {"json": {"question": "How many orders per ship country"}}))]
    check("Gamma is refused on every path", all(s == 403 for s in st), st)

    # --- withheld columns never returned ----------------------------------------------------------------------------
    info = api(beta, "GET", f"/api/workspaces/{ch}")
    inv = next(t for t in info["tables"] if t["table"] == "public.invoice")
    shown = {c["name"] for c in inv["columns"] if not c["withheld"]}
    check("Data page: only shared tables, unshared columns marked withheld",
          {t["table"] for t in info["tables"]} == {"public.invoice", "public.invoice_line", "public.track", "public.genre"}
          and not (shown & HIDDEN) and info["share"]["from"].startswith("Acme"), {"tables": [t["table"] for t in info["tables"]], "shown": sorted(shown)})
    listing = api(beta, "POST", f"/api/workspaces/{ch}/query", json={"plan": {"table": "invoice", "limit": 20}})
    check("listing invoices leaves the unshared columns out", listing["rows"] and not (cols_seen(listing) & HIDDEN), listing["columns"])
    status, out = api(beta, "POST", f"/api/workspaces/{ch}/query", expect=True,
                      json={"plan": {"table": "invoice", "columns": ["invoice_id", "billing_city"]}})
    check("asking for an unshared column is refused", status == 403, out)
    status, out = api(beta, "POST", f"/api/workspaces/{ch}/query", expect=True, json={"plan": {
        "table": "invoice", "metrics": [{"op": "count", "column": "*"}], "group_by": ["billing_state"]}})
    check("grouping by an unshared column is refused", status == 403, out)
    truth = {r[0]: float(r[1]) for r in sql(CH, "SELECT billing_country, round(sum(total), 2) FROM invoice GROUP BY 1")}
    ans = api(beta, "POST", f"/api/workspaces/{ch}/ask", json={"question": "Total revenue by billing country"})
    got = {r.get("billing_country"): next(v for k, v in r.items() if k != "billing_country") for r in ans.get("rows", [])}
    check("Beta asks Chinook: revenue by billing country equals SQL", ans.get("kind") == "answer" and got and
          all(abs(truth[k] - float(v)) < 0.01 for k, v in got.items()), {"kind": ans.get("kind"), "message": ans.get("message")})
    ans2 = api(beta, "POST", f"/api/workspaces/{ch}/ask", json={"question": "List the billing cities of invoices"})
    check("a question about an unshared column returns none of it", not (cols_seen(ans2) & HIDDEN),
          {"kind": ans2.get("kind"), "columns": ans2.get("columns")})
    listed = api(beta, "POST", f"/api/workspaces/{ch}/ask", json={"question": "List invoices"})
    if listed.get("turn"):
        csv_text = beta.get(f"/api/turns/{listed['turn']}/export", params={"format": "csv"}).text
        check("export of a partner answer has no unshared column", not (set(csv_text.splitlines()[0].split(",")) & HIDDEN),
              csv_text.splitlines()[:1])
    man = api(beta, "GET", "/api/mcp/manifest")
    tool = next((t for t in man["tools"] if t["workspace"] == ch and t["title"].endswith(": invoice")), None)
    enum = set(tool["input_schema"]["properties"]["columns"]["items"]["enum"]) if tool else set()
    check("MCP: Chinook's invoice tool offers only shared columns", tool and not (enum & HIDDEN), sorted(enum))
    if tool:
        status, out = api(beta, "POST", f"/api/mcp/tools/{tool['name']}/call", expect=True, json={"arguments": {"columns": ["billing_city"]}})
        check("MCP: calling it for an unshared column is refused", status == 422, out)
        out = api(beta, "POST", f"/api/mcp/tools/{tool['name']}/call", json={"arguments": {"limit": 5}})
        check("MCP: a call returns rows without unshared columns", out["rows"] and not (cols_seen(out) & HIDDEN), out["columns"])
    st = [api(beta, "GET", p, expect=True, params=q)[0] for p, q in (
        (f"/api/workspaces/{ch}/search", {"q": "Brazil"}), (f"/api/workspaces/{ch}/values", {"q": "Brazil"}),
        (f"/api/workspaces/{ch}/export", {"table": "public.invoice"}))]
    check("search, value lookups and whole-table export are refused for partners", all(s == 403 for s in st), st)
    api(acme, "PUT", f"/api/workspaces/{ch}/glossary", json={"entry": {"term": "paris sales", "kind": "filter", "definition": {
        "table": "invoice", "column": "billing_city", "op": "=", "value": "Paris"}}})
    terms = {e["term"] for e in api(beta, "GET", f"/api/workspaces/{ch}/glossary")}
    check("glossary: a term on an unshared column isn't shown to partners", "paris sales" not in terms, sorted(terms))
    first_conv = api(beta, "POST", f"/api/workspaces/{ch}/ask", json={"question": "Total revenue by billing country"})["conversation"]

    # --- aggregate_only ---------------------------------------------------------------------------------------------
    status, out = api(acme, "POST", f"/api/workspaces/{nw}/query", expect=True, json={"plan": {"table": "orders", "limit": 5}})
    check("totals-only share: a row listing is refused", status == 403 and out["error"]["code"] == "aggregate_only", out)
    status, out = api(acme, "POST", f"/api/workspaces/{nw}/query", expect=True,
                      json={"plan": {"table": "order_details", "metrics": [{"op": "max", "column": "unit_price"}]}})
    check("totals-only share: max (a single row's value) is refused", status == 403, out)
    ans = api(acme, "POST", f"/api/workspaces/{nw}/ask", json={"question": "List all products"})
    check("totals-only share: asking for a list is refused in plain words", ans.get("kind") == "refusal", ans.get("message"))
    truth = dict(sql(NW, "SELECT ship_city, count(*) FROM orders GROUP BY 1"))
    out = api(acme, "POST", f"/api/workspaces/{nw}/query", json={"plan": {
        "table": "orders", "metrics": [{"op": "count", "column": "*", "as": "n"}], "group_by": ["ship_city"], "limit": 1000}})
    got = {r["ship_city"]: r["n"] for r in out["rows"]}
    small = sorted(k for k, v in truth.items() if v < 5)
    check("totals-only share: groups under 5 rows are left out (SQL HAVING), the rest equal SQL",
          small and not (set(got) & set(small)) and got == {k: v for k, v in truth.items() if v >= 5} and "HAVING count(*) >= 5" in out["sql"],
          {"left_out": len(small), "returned": len(got)})
    ans = api(acme, "POST", f"/api/workspaces/{nw}/ask", json={"question": "How many orders per ship country"})
    truth_c = dict(sql(NW, "SELECT ship_country, count(*) FROM orders GROUP BY 1 HAVING count(*) >= 5"))
    gotc = {r.get("ship_country"): next(v for k, v in r.items() if k != "ship_country") for r in ans.get("rows", [])}
    check("totals-only share: Acme asks Northwind in plain English, equal to SQL", ans.get("kind") == "answer" and gotc == truth_c,
          {"kind": ans.get("kind"), "message": ans.get("message"), "got": len(gotc)})
    man = api(acme, "GET", "/api/mcp/manifest")
    check("totals-only share: no row-listing MCP tools are generated", not any(t["workspace"] == nw and t["source"] == "table"
                                                                              for t in man["tools"]), [t["name"] for t in man["tools"]])

    # --- ask everything routes to partner sources too -----------------------------------------------------------------
    out = api(beta, "POST", "/api/ask", json={"question": "Total invoice revenue by billing country in Chinook"})
    names = [s.get("workspace") or s.get("id") for s in out.get("sources") or []] if out.get("kind") == "clarify" else []
    check("ask everything reaches the partner source (answer or offered)", out.get("workspace") == ch or ch in names,
          {"kind": out.get("kind"), "workspace": out.get("workspace"), "message": out.get("message")})

    # --- audit -------------------------------------------------------------------------------------------------------
    aud = api(acme, "GET", "/api/org/audit")
    beta_events = [e for e in aud["events"] if e["email"] == beta_email and e["workspace"] == ch]
    check("Acme's audit shows Beta's queries on Chinook, with Beta's org", beta_events and all(
        e["org_name"].startswith("Beta") and e["partner"] for e in beta_events), {"events": len(aud["events"])})
    check("Acme's audit counts queries per org", any(b["org_name"].startswith("Beta") and b["queries"] >= 5 for b in aud["by_org"]), aud["by_org"])
    aud_b = api(beta, "GET", "/api/org/audit")
    check("Beta's audit shows Acme's questions on Northwind", any(e["email"] == acme_email for e in aud_b["events"]), len(aud_b["events"]))
    status, _ = api(bob, "GET", "/api/org/audit", expect=True)
    check("a member who isn't an admin can't open the audit", status == 403, status)
    priced = any(c["calls"] for c in aud["costs"])
    check("SIE cost per org (when SIE ran)", priced or not api(acme, "GET", "/api/costs")["calls"],
          {"costs": aud["costs"], "on_sources": aud["costs_on_sources"]})

    # --- expiry ------------------------------------------------------------------------------------------------------
    api(acme, "PATCH", f"/api/shares/{s_ch['id']}", json={"expires": time.time() + 3})
    before = ch in {w["id"] for w in api(beta, "GET", "/api/me")["workspaces"]}
    time.sleep(4)
    after = ch in {w["id"] for w in api(beta, "GET", "/api/me")["workspaces"]}
    status, _ = api(beta, "POST", f"/api/workspaces/{ch}/query", expect=True, json={"plan": {
        "table": "invoice", "metrics": [{"op": "count", "column": "*"}]}})
    ov = api(acme, "GET", "/api/org")
    check("expiry: the share works until it expires, then access stops everywhere",
          before and not after and status == 403 and any(s["id"] == s_ch["id"] and s["status"] == "expired" for s in ov["shares"]),
          {"before": before, "after": after, "status": status})
    st = [api(beta, "GET", p, expect=True)[0] for p in (f"/api/conversations/{first_conv}",
                                                         f"/api/conversations/{first_conv}/export?format=json")]
    check("expiry: earlier answers (stored rows) can't be reread or exported either", st == [403, 403], st)
    api(beta, "DELETE", f"/api/shares/{s_nw['id']}")
    check("revoking: Northwind leaves Acme's sources", nw not in {w["id"] for w in api(acme, "GET", "/api/me")["workspaces"]})

    passed = sum(r["ok"] for r in results)
    out_path = Path("eval/alliance.json")
    out_path.write_text(json.dumps({"passed": passed, "total": len(results), "checks": results, "ran": time.strftime("%Y-%m-%d %H:%M")},
                                   indent=2, default=str))
    print(f"\n{passed}/{len(results)} checks passed -> {out_path}")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
