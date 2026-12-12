"""F25 end to end: three companies on one LinkIQ, real Postgres data, sharing agreements enforced on every path.
    .venv/bin/python -m scripts.check_alliance      (needs `make dev` and `make travel-data`)

Acme owns Stays and Beta owns Flights (Wayfare's real data); both are in one alliance. Gamma is a third company
outside it. Acme shares Stays with the alliance minus two listing columns and the reviews table; Beta shares Flights as
totals only (groups of at least 5 rows). Ground truth is SQL on the same databases. Writes eval/alliance.json.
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
CH = "postgresql://stays_reader@127.0.0.1:55432/stays"
NW = "postgresql://flights_reader@127.0.0.1:55432/flights"
DEMO = os.environ.get("DEMO_SYSTEM_URL", "http://127.0.0.1:8400")  # make demo-system (DEMO_SYSTEM_PORT)
HIDDEN = {"minimum_nights", "availability_365"}  # listing columns Acme keeps to itself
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


def person(name, tag, domain=None):
    c = httpx.Client(base_url=BASE, timeout=600)
    email = f"{name.lower()}-{tag}@{domain or name.lower() + '.example.com'}"
    status, _ = api(c, "POST", "/api/signup", expect=True, json={"name": name, "email": email, "password": "alliance-pass-1"})
    if status == 409:  # a fixed address (the operator config's admin) from an earlier run
        api(c, "POST", "/api/login", json={"email": email, "password": "alliance-pass-1"})
    return c, email


def fixed_person(email):
    c = httpx.Client(base_url=BASE, timeout=600)
    status, _ = api(c, "POST", "/api/signup", expect=True, json={"name": email.split("@")[0], "email": email, "password": "alliance-pass-1"})
    if status == 409:
        api(c, "POST", "/api/login", json={"email": email, "password": "alliance-pass-1"})
    return c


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

    ch = api(acme, "POST", "/api/workspaces", json={"label": f"Stays {tag}", "url": CH})["id"]
    nw = api(beta, "POST", "/api/workspaces", json={"label": f"Flights {tag}", "url": NW})["id"]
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

    listing_cols = list(("listing_id", "city", "neighbourhood_id", "title", "property_type", "room_type", "accommodates", "bedrooms", "beds", "price_eur", "number_of_reviews", "rating", "superhost", "instant_bookable"))
    beta_org = api(beta, "GET", "/api/me")["org"]["id"]
    s_ch = api(acme, "POST", "/api/shares", json={
        "workspace": ch, "alliance": alliance, "tables": ["listings", "neighbourhoods", "cities"],
        "columns": {"listings": listing_cols}})
    s_nw = api(beta, "POST", "/api/shares", json={
        "workspace": nw, "alliance": alliance, "tables": ["routes", "airports", "airlines", "countries"],
        "aggregate_only": True})
    check("sharing agreements created (columns limited; totals only)", s_ch["id"] and s_nw["rules"]["k"] == 5, [s_ch, s_nw])

    # --- visibility: only alliance members --------------------------------------------------------------------------
    seen = {n: {w["id"]: w["role"] for w in api(c, "GET", "/api/me")["workspaces"]}
            for n, c in (("acme", acme), ("beta", beta), ("bob", bob), ("gamma", gamma))}
    check("Beta and its member Bob see Stays as partners", seen["beta"].get(ch) == "partner" and seen["bob"].get(ch) == "partner", seen)
    check("Acme sees Flights as a partner", seen["acme"].get(nw) == "partner", seen["acme"])
    check("Gamma (outside the alliance) sees neither", ch not in seen["gamma"] and nw not in seen["gamma"], seen["gamma"])
    st = [api(gamma, m, p, expect=True, **kw)[0] for m, p, kw in (
        ("GET", f"/api/workspaces/{ch}", {}), ("POST", f"/api/workspaces/{ch}/query", {"json": {"plan": {"table": "listings"}}}),
        ("POST", f"/api/workspaces/{nw}/ask", {"json": {"question": "How many airports per country"}}))]
    check("Gamma is refused on every path", all(s == 403 for s in st), st)

    # --- withheld columns never returned ----------------------------------------------------------------------------
    info = api(beta, "GET", f"/api/workspaces/{ch}")
    inv = next(t for t in info["tables"] if t["table"] == "public.listings")
    shown = {c["name"] for c in inv["columns"] if not c["withheld"]}
    check("Data page: only shared tables, unshared columns marked withheld",
          {t["table"] for t in info["tables"]} == {"public.listings", "public.neighbourhoods", "public.cities"}
          and not (shown & HIDDEN) and info["share"]["from"].startswith("Acme"), {"tables": [t["table"] for t in info["tables"]], "shown": sorted(shown)})
    listing = api(beta, "POST", f"/api/workspaces/{ch}/query", json={"plan": {"table": "listings", "limit": 20}})
    check("listing listings leaves the unshared columns out", listing["rows"] and not (cols_seen(listing) & HIDDEN), listing["columns"])
    status, out = api(beta, "POST", f"/api/workspaces/{ch}/query", expect=True,
                      json={"plan": {"table": "listings", "columns": ["listing_id", "minimum_nights"]}})
    check("asking for an unshared column is refused", status == 403, out)
    status, out = api(beta, "POST", f"/api/workspaces/{ch}/query", expect=True, json={"plan": {
        "table": "listings", "metrics": [{"op": "count", "column": "*"}], "group_by": ["availability_365"]}})
    check("grouping by an unshared column is refused", status == 403, out)
    truth = {r[0]: float(r[1]) for r in sql(CH, "SELECT city, round(avg(price_eur), 2) FROM listings GROUP BY 1")}
    ans = api(beta, "POST", f"/api/workspaces/{ch}/ask", json={"question": "Average price by city"})
    got = {r.get("city"): next(v for k, v in r.items() if k != "city") for r in ans.get("rows", [])}
    check("Beta asks Stays: average price by city equals SQL", ans.get("kind") == "answer" and got and
          all(abs(truth[k] - float(v)) < 0.01 for k, v in got.items()), {"kind": ans.get("kind"), "message": ans.get("message")})
    ans2 = api(beta, "POST", f"/api/workspaces/{ch}/ask", json={"question": "List the minimum nights of listings"})
    check("a question about an unshared column returns none of it", not (cols_seen(ans2) & HIDDEN),
          {"kind": ans2.get("kind"), "columns": ans2.get("columns")})
    ans3 = api(beta, "POST", f"/api/workspaces/{ch}/ask", json={"question": "Number of listings by minimum nights"})
    check("a question naming a held-back column is refused in plain words, not answered with a look-alike column",
          ans3.get("kind") == "refusal" and "minimum nights" in ans3.get("message", "") and "isn't shared" in ans3.get("message", ""),
          {"kind": ans3.get("kind"), "message": ans3.get("message"), "columns": ans3.get("columns")})
    ans4 = api(beta, "POST", f"/api/workspaces/{ch}/ask", json={"question": "How many reviews per city"})
    check("a question naming a table outside the agreement is refused (no other table swapped in)",
          ans4.get("kind") == "refusal" and "review" in ans4.get("message", ""), {"kind": ans4.get("kind"), "message": ans4.get("message")})
    listed = api(beta, "POST", f"/api/workspaces/{ch}/ask", json={"question": "Show the listings"})
    if listed.get("turn"):
        csv_text = beta.get(f"/api/turns/{listed['turn']}/export", params={"format": "csv"}).text
        check("export of a partner answer has no unshared column", not (set(csv_text.splitlines()[0].split(",")) & HIDDEN),
              csv_text.splitlines()[:1])
    man = api(beta, "GET", "/api/mcp/manifest")
    tool = next((t for t in man["tools"] if t["workspace"] == ch and t["title"].endswith(": listings")), None)
    enum = set(tool["input_schema"]["properties"]["columns"]["items"]["enum"]) if tool else set()
    check("MCP: Stays' listings tool offers only shared columns", tool and not (enum & HIDDEN), sorted(enum))
    if tool:
        status, out = api(beta, "POST", f"/api/mcp/tools/{tool['name']}/call", expect=True, json={"arguments": {"columns": ["minimum_nights"]}})
        check("MCP: calling it for an unshared column is refused", status == 422, out)
        out = api(beta, "POST", f"/api/mcp/tools/{tool['name']}/call", json={"arguments": {"limit": 5}})
        check("MCP: a call returns rows without unshared columns", out["rows"] and not (cols_seen(out) & HIDDEN), out["columns"])
    st = [api(beta, "GET", p, expect=True, params=q)[0] for p, q in (
        (f"/api/workspaces/{ch}/search", {"q": "Porto"}), (f"/api/workspaces/{ch}/values", {"q": "Porto"}),
        (f"/api/workspaces/{ch}/export", {"table": "public.listings"}))]
    check("search, value lookups and whole-table export are refused for partners", all(s == 403 for s in st), st)
    api(acme, "PUT", f"/api/workspaces/{ch}/glossary", json={"entry": {"term": "long stays", "kind": "filter", "definition": {
        "table": "listings", "column": "minimum_nights", "op": ">=", "value": 30}}})
    terms = {e["term"] for e in api(beta, "GET", f"/api/workspaces/{ch}/glossary")}
    check("glossary: a term on an unshared column isn't shown to partners", "long stays" not in terms, sorted(terms))
    first_conv = api(beta, "POST", f"/api/workspaces/{ch}/ask", json={"question": "Average price by city"})["conversation"]

    # --- aggregate_only ---------------------------------------------------------------------------------------------
    status, out = api(acme, "POST", f"/api/workspaces/{nw}/query", expect=True, json={"plan": {"table": "airports", "limit": 5}})
    check("totals-only share: a row listing is refused", status == 403 and out["error"]["code"] == "aggregate_only", out)
    status, out = api(acme, "POST", f"/api/workspaces/{nw}/query", expect=True,
                      json={"plan": {"table": "airports", "metrics": [{"op": "max", "column": "elevation_ft"}]}})
    check("totals-only share: max (a single row's value) is refused", status == 403, out)
    ans = api(acme, "POST", f"/api/workspaces/{nw}/ask", json={"question": "List all airlines"})
    check("totals-only share: asking for a list is refused in plain words", ans.get("kind") == "refusal", ans.get("message"))
    truth = dict(sql(NW, "SELECT city, count(*) FROM airports GROUP BY 1"))
    out = api(acme, "POST", f"/api/workspaces/{nw}/query", json={"plan": {
        "table": "airports", "metrics": [{"op": "count", "column": "*", "as": "n"}], "group_by": ["city"], "limit": 10000}})
    got = {r["city"]: r["n"] for r in out["rows"]}
    small = sorted(k for k, v in truth.items() if v < 5 and k is not None)
    check("totals-only share: groups under 5 rows are left out (SQL HAVING), the rest equal SQL",
          small and not (set(got) & set(small)) and got == {k: v for k, v in truth.items() if v >= 5} and "HAVING count(*) >= 5" in out["sql"],
          {"left_out": len(small), "returned": len(got)})
    ans = api(acme, "POST", f"/api/workspaces/{nw}/ask", json={"question": "How many airports per airport type"})
    truth_c = dict(sql(NW, "SELECT airport_type, count(*) FROM airports GROUP BY 1 HAVING count(*) >= 5"))
    gotc = {r.get("airport_type"): next(v for k, v in r.items() if k != "airport_type") for r in ans.get("rows", [])}
    check("totals-only share: Acme asks Flights in plain English, equal to SQL", ans.get("kind") == "answer" and gotc == truth_c,
          {"kind": ans.get("kind"), "message": ans.get("message"), "got": len(gotc)})
    man = api(acme, "GET", "/api/mcp/manifest")
    check("totals-only share: no row-listing MCP tools are generated", not any(t["workspace"] == nw and t["source"] == "table"
                                                                              for t in man["tools"]), [t["name"] for t in man["tools"]])

    # --- ask everything routes to partner sources too -----------------------------------------------------------------
    out = api(beta, "POST", "/api/ask", json={"question": "Average listing price by city in Stays"})
    names = [s.get("workspace") or s.get("id") for s in out.get("sources") or []] if out.get("kind") == "clarify" else []
    check("ask everything reaches the partner source (answer or offered)", out.get("workspace") == ch or ch in names,
          {"kind": out.get("kind"), "workspace": out.get("workspace"), "message": out.get("message")})

    # --- audit -------------------------------------------------------------------------------------------------------
    aud = api(acme, "GET", "/api/org/audit")
    beta_events = [e for e in aud["events"] if e["email"] == beta_email and e["workspace"] == ch]
    check("Acme's audit shows Beta's queries on Stays, with Beta's org", beta_events and all(
        e["org_name"].startswith("Beta") and e["partner"] for e in beta_events), {"events": len(aud["events"])})
    check("Acme's audit counts queries per org", any(b["org_name"].startswith("Beta") and b["queries"] >= 5 for b in aud["by_org"]), aud["by_org"])
    aud_b = api(beta, "GET", "/api/org/audit")
    check("Beta's audit shows Acme's questions on Flights", any(e["email"] == acme_email for e in aud_b["events"]), len(aud_b["events"]))
    status, _ = api(bob, "GET", "/api/org/audit", expect=True)
    check("a member who isn't an admin can't open the audit", status == 403, status)
    priced = any(c["calls"] for c in aud["costs"])
    check("SIE cost per org (when SIE ran)", priced or not api(acme, "GET", "/api/costs")["calls"],
          {"costs": aud["costs"], "on_sources": aud["costs_on_sources"]})

    # --- totals only: base rows for k, the differencing guard -----------------------------------------------------------
    q = lambda plan: api(acme, "POST", f"/api/workspaces/{nw}/query", expect=True, json={"plan": plan})  # noqa: E731
    truth_b = dict(sql(NW, "SELECT l.country_code, sum(r.stops) FROM airlines l JOIN routes r ON r.airline_id=l.airline_id "
                           "GROUP BY 1 HAVING count(DISTINCT l.airline_id) >= 5"))
    status, out = q({"table": "airlines", "metrics": [{"op": "sum", "column": "routes.stops", "as": "q"}],
                     "group_by": ["country_code"], "limit": 1000})
    got = {r["country_code"]: r["q"] for r in out.get("rows", [])} if status == 200 else {}
    check("totals only: k counts airlines (count DISTINCT airline_id), not joined routes; equal to SQL",
          status == 200 and 'count(DISTINCT t0."airline_id") >= 5' in out["sql"] and got == {k: int(v or 0) for k, v in truth_b.items()},
          {"status": status, "sql": out.get("sql") if isinstance(out, dict) else out})
    cities = sql(NW, "SELECT country_code, city, count(*) FROM airports WHERE city IS NOT NULL GROUP BY 1, 2")
    small = next((c for c in cities if c[2] < 5 and sum(1 for x in cities if x[1] == c[1]) == 1), None)
    status, out = q({"table": "airports", "metrics": [{"op": "count", "column": "*"}], "filters": [{"column": "city", "op": "=", "value": small[1]}]})
    check(f"differencing guard: a filter value covering {small[2]} airports (< 5) is refused", status == 403 and out["error"]["code"] == "small_group", out)
    # a country whose airport types outside its large ones hold 1-4 airports in all: "country minus its large types" would isolate them
    kinds = sql(NW, "SELECT country_code, airport_type, count(*) FROM airports GROUP BY 1, 2")
    country = next(cc for cc in sorted({c[0] for c in kinds})
                   if 0 < sum(x[2] for x in kinds if x[0] == cc and x[2] < 5) < 5 and any(x[0] == cc and x[2] >= 5 for x in kinds))
    big = [x[1] for x in kinds if x[0] == country and x[2] >= 5]
    status, out = q({"table": "airports", "metrics": [{"op": "count", "column": "*"}], "filters": [
        {"column": "country_code", "op": "=", "value": country}, {"column": "airport_type", "op": "in", "value": big}]})
    check(f"differencing guard: {country} minus its small airport types would isolate them, so it's refused",
          status == 403 and out["error"]["code"] == "small_group", {"status": status, "big": big})
    status, out = q({"table": "airports", "metrics": [{"op": "count", "column": "*"}], "filters": [{"column": "country_code", "op": "!=", "value": "US"}]})
    check("totals only: exclusions and ranges are refused (they carve out any set of rows)", status == 403 and out["error"]["code"] == "aggregate_only", out)
    status, out = q({"table": "airports", "metrics": [{"op": "count", "column": "*", "as": "n"}],
                     "filters": [{"column": "country_code", "op": "in", "value": ["DE", "FR"]}]})
    truth_n = sql(NW, "SELECT count(*) FROM airports WHERE country_code IN ('DE', 'FR')")[0][0]
    check("totals only: a filter on large groups still answers, equal to SQL", status == 200 and out["rows"][0]["n"] == truth_n, out)

    # --- joining with keys -----------------------------------------------------------------------------------------
    key = api(acme, "POST", "/api/org/keys", json={"kind": "org", "max_uses": 1, "domain": "acme.example.com", "label": "new hires"})
    ov = api(acme, "GET", "/api/org")
    check("org join key: shown once, listed without the key itself", key["key"].startswith("liq_key_") and key["key"] not in json.dumps(ov)
          and any(k["id"] == key["id"] for k in ov["keys"]), key["id"])
    ann, ann_email = person("Ann", tag, "acme.example.com")
    outsider, _ = person("Otto", tag)
    st_wrong, _ = api(outsider, "POST", "/api/join", expect=True, json={"key": key["key"]})
    joined = api(ann, "POST", "/api/join", json={"key": key["key"]})
    carl, _ = person("Carl", tag, "acme.example.com")
    st_used, used = api(carl, "POST", "/api/join", expect=True, json={"key": key["key"]})
    check("org key: another email domain refused, Ann joins, a second use is refused (max 1)",
          st_wrong == 403 and joined["kind"] == "org" and st_used == 410 and used["error"]["code"] == "key_used_up", [st_wrong, joined, st_used])
    uses = next(k for k in api(acme, "GET", "/api/org")["keys"] if k["id"] == key["id"])
    check("org key: every use is recorded (ok and refused)", {u["outcome"] for u in uses["recent"]} >= {"ok", "wrong_domain", "used_up"}
          and uses["uses"] == 1, uses["recent"])
    k2 = api(acme, "POST", "/api/org/keys", json={"kind": "org", "max_uses": 5})
    api(acme, "DELETE", f"/api/keys/{k2['id']}")
    st_rev, _ = api(carl, "POST", "/api/join", expect=True, json={"key": k2["key"]})
    check("org key: a revoked key is refused", st_rev == 410, st_rev)

    # --- alliance settings: a partner org registered with its email domain -------------------------------------------
    delta_domain = f"delta-{tag}.example.net"
    reg = api(acme, "POST", f"/api/alliances/{alliance}/orgs", json={"name": f"Delta {tag}", "domains": [delta_domain],
                                                                     "admins": [f"boss@{delta_domain}"], "join": "pending"})
    st_b, _ = api(beta, "POST", f"/api/alliances/{alliance}/orgs", expect=True, json={"name": f"Echo {tag}"})
    check("alliance settings: the alliance admin registers Delta with its domain; other members can't", reg["id"] and st_b == 403, st_b)
    boss = fixed_person(f"boss@{delta_domain}")
    eve, eve_email = person("Eve", tag, delta_domain)
    me_boss, ov_eve = api(boss, "GET", "/api/me"), api(eve, "GET", "/api/org")
    check("domain: the declared admin is Delta's admin at sign-up; Eve (same domain) waits for approval",
          me_boss["org"] and me_boss["org"]["role"] == "admin" and ov_eve["org"] is None and ov_eve["requested"], [me_boss["org"], ov_eve])
    api(boss, "POST", f"/api/org/members/{eve_email}/approve")
    seen_eve = {w["id"]: w["role"] for w in api(eve, "GET", "/api/me")["workspaces"]}
    check("domain: after approval Eve is in Delta and gets the alliance's shares", seen_eve.get(ch) == "partner", seen_eve)
    api(boss, "PATCH", f"/api/org/domains/{delta_domain}", json={"join": "auto"})
    fay, _ = person("Fay", tag, delta_domain)
    check("domain: with join policy auto, Fay joins at sign-up", (api(fay, "GET", "/api/me")["org"] or {}).get("id") == reg["id"])
    st_pub, _ = api(acme, "POST", f"/api/alliances/{alliance}/domains", expect=True, json={"org": reg["id"], "domain": "gmail.com"})
    check("domain: a public mail domain can't identify an org", st_pub == 422, st_pub)

    # --- overlapping agreements --------------------------------------------------------------------------------------
    extra = api(acme, "POST", "/api/shares", json={"workspace": ch, "alliance": alliance, "tables": ["listings", "cities"]})
    tabs = lambda c: {t["table"] for t in api(c, "GET", f"/api/workspaces/{ch}")["tables"]}  # noqa: E731
    check("overlap: two alliance-wide agreements give Delta only what both share", tabs(eve) == {"public.listings", "public.cities"}, sorted(tabs(eve)))
    only = api(acme, "POST", "/api/shares", json={"workspace": ch, "alliance": alliance, "org": beta_org, "tables": ["listings"],
                                                  "aggregate_only": True})
    status, out = api(beta, "POST", f"/api/workspaces/{ch}/query", expect=True, json={"plan": {"table": "listings", "limit": 3}})
    check("overlap: an agreement made for Beta replaces the alliance-wide ones (only listings, totals only)",
          tabs(beta) == {"public.listings"} and status == 403 and tabs(eve) == {"public.listings", "public.cities"}, [sorted(tabs(beta)), status])
    for s in (extra, only):
        api(acme, "DELETE", f"/api/shares/{s['id']}")
    check("overlap: revoking them restores the original agreement", "public.neighbourhoods" in tabs(beta))

    # --- a company system shared with a fixed argument ------------------------------------------------------------------
    try:
        hd = api(acme, "POST", "/api/systems", json={"label": f"Helpdesk {tag}", "kind": "mcp", "url": f"{DEMO}/mcp",
                                                      "auth": {"type": "bearer", "token": "demo-key"}})["id"]
    except Exception as exc:  # noqa: BLE001
        hd = None
        check("shared system: the demo system is reachable (make demo-system)", False, str(exc)[:200])
    if hd:
        st_w, out_w = api(acme, "POST", "/api/shares", expect=True, json={"workspace": hd, "alliance": alliance, "tools": ["close_ticket"]})
        check("shared system: a tool that changes data can never be shared", st_w == 422, out_w)
        s_hd = api(acme, "POST", "/api/shares", json={"workspace": hd, "alliance": alliance, "org": beta_org, "tools": ["list_tickets"],
                                                      "fixed": {"list_tickets": {"team": "billing"}}})
        info = api(beta, "GET", f"/api/workspaces/{hd}")
        tool = next((t for t in info["tools"] if t["name"] == "list_tickets"), {})
        check("shared system: Beta sees only list_tickets, without the fixed input",
              [t["name"] for t in info["tools"]] == ["list_tickets"] and "team" not in (tool.get("input_schema") or {}).get("properties", {})
              and info["share"]["fixed"] == {"list_tickets": {"team": "billing"}}, info["tools"])
        out = api(beta, "POST", f"/api/workspaces/{hd}/system/call", json={"tool": "list_tickets", "arguments": {"team": "accounts"}})
        check("shared system: Beta asks for team accounts; the agreement's team=billing is sent server-side",
              out["rows"] and {r.get("team") for r in out["rows"]} == {"billing"} and "customer_email" not in cols_seen(out),
              {"teams": sorted({str(r.get("team")) for r in out["rows"]}), "columns": out["columns"]})
        st_c, _ = api(beta, "POST", f"/api/workspaces/{hd}/system/call", expect=True, json={"tool": "close_ticket", "arguments": {"ticket_id": 101}, "confirmed": True})
        st_g, _ = api(gamma, "POST", f"/api/workspaces/{hd}/system/call", expect=True, json={"tool": "list_tickets", "arguments": {}})
        check("shared system: an unshared tool and a non-partner are refused", st_c in (403, 404) and st_g == 403, [st_c, st_g])
        man = api(beta, "GET", "/api/mcp/manifest")
        mt = next((t for t in man["tools"] if t["workspace"] == hd), None)
        mc = api(beta, "POST", f"/api/mcp/tools/{mt['name']}/call", json={"arguments": {}}) if mt else {}
        check("shared system: MCP tool generated without the fixed input; its call returns billing tickets only",
              mt and "team" not in mt["input_schema"].get("properties", {}) and {r.get("team") for r in mc.get("rows", [])} == {"billing"},
              [mt and mt["name"], len(mc.get("rows", []))])
        ans = api(beta, "POST", f"/api/workspaces/{hd}/ask", json={"question": "List the open tickets"})
        check("shared system: asking in plain English stays within the agreement (billing only, or a form to confirm)",
              (ans.get("kind") == "answer" and {r.get("team") for r in ans["rows"]} <= {"billing"}) or ans.get("kind") in ("confirm", "clarify"),
              {"kind": ans.get("kind"), "args": (ans.get("tool") or {}).get("arguments")})
        owner = api(acme, "POST", f"/api/workspaces/{hd}/system/call", json={"tool": "list_tickets", "arguments": {}})
        check("shared system: the owner's own calls are unchanged (every team)", len({r.get("team") for r in owner["rows"]}) > 1)
        api(acme, "DELETE", f"/api/shares/{s_hd['id']}")
        check("shared system: revoked, Beta loses it", hd not in {w["id"] for w in api(beta, "GET", "/api/me")["workspaces"]})

    # --- operator configuration (LINKIQ_ALLIANCE_CONFIG of the running app) ------------------------------------------------
    cfg_path = os.environ.get("LINKIQ_ALLIANCE_CONFIG")
    if cfg_path:
        cfg = json.loads(Path(cfg_path).read_text())
        org_cfg = next(o for o in cfg["orgs"] if o.get("admins"))
        op = fixed_person(org_cfg["admins"][0])
        ov = api(op, "GET", "/api/org")
        a_cfg = next((a for a in ov.get("alliances", []) if a["managed"]), None)
        check("config file: the declared admin is its org's admin, org and alliance marked managed",
              ov["org"] and ov["org"]["role"] == "admin" and ov["org"]["managed"] and a_cfg and ov["config"], {"org": ov["org"], "config": ov.get("config")})
        other = next((x for x in a_cfg["orgs"] if x["id"] != ov["org"]["id"]), None) if a_cfg else None
        st_rm, out_rm = api(op, "DELETE", f"/api/alliances/{a_cfg['id']}/orgs/{other['id']}", expect=True) if other else (0, None)
        st_dj, _ = api(op, "PATCH", f"/api/org/domains/{org_cfg['domains'][0]}", expect=True, json={"join": "off"})
        check("config file: managed settings are read-only in the app (409)", st_rm == 409 and st_dj == 409, [st_rm, st_dj])
        newbie, _ = person("Newbie", tag, org_cfg["domains"][0])
        check(f"config file: a sign-up at @{org_cfg['domains'][0]} joins as the config says ({org_cfg.get('join', 'pending')})",
              ((api(newbie, "GET", "/api/me")["org"] or {}).get("id") == ov["org"]["id"]) == (org_cfg.get("join") == "auto"))
        if other:  # an alliance key from the config's alliance brings Gamma in
            ak = api(op, "POST", "/api/org/keys", json={"kind": "alliance", "alliance": a_cfg["id"], "max_uses": 1})
            res = api(gamma, "POST", "/api/join", json={"key": ak["key"]})
            check("alliance key: Gamma's admin pastes it and Gamma joins the managed alliance", res["kind"] == "alliance", res)
    else:
        check("config file: LINKIQ_ALLIANCE_CONFIG is set for this run", False, "set it for the app and this script")

    # --- alliance key into the Retail alliance, then rate limiting -------------------------------------------------------
    ak = api(acme, "POST", "/api/org/keys", json={"kind": "alliance", "alliance": alliance, "max_uses": 2})
    st_m, _ = api(ann, "POST", "/api/join", expect=True, json={"key": ak["key"]})
    api(gamma, "POST", "/api/join", json={"key": ak["key"]})
    check("alliance key: a non-admin can't use it; Gamma's admin joins Retail and now sees Stays",
          st_m == 403 and api(gamma, "GET", f"/api/workspaces/{ch}", expect=True)[0] == 200, st_m)
    statuses = [api(outsider, "POST", "/api/join", expect=True, json={"key": "liq_key_guess" + str(i)})[0] for i in range(12)]
    check("join keys: repeated wrong keys are rate limited (429)", statuses[-1] == 429 and statuses[0] in (404, 429), statuses)

    # --- expiry ------------------------------------------------------------------------------------------------------
    api(acme, "PATCH", f"/api/shares/{s_ch['id']}", json={"expires": time.time() + 3})
    before = ch in {w["id"] for w in api(beta, "GET", "/api/me")["workspaces"]}
    time.sleep(4)
    after = ch in {w["id"] for w in api(beta, "GET", "/api/me")["workspaces"]}
    status, _ = api(beta, "POST", f"/api/workspaces/{ch}/query", expect=True, json={"plan": {
        "table": "listings", "metrics": [{"op": "count", "column": "*"}]}})
    ov = api(acme, "GET", "/api/org")
    check("expiry: the share works until it expires, then access stops everywhere",
          before and not after and status == 403 and any(s["id"] == s_ch["id"] and s["status"] == "expired" for s in ov["shares"]),
          {"before": before, "after": after, "status": status})
    st = [api(beta, "GET", p, expect=True)[0] for p in (f"/api/conversations/{first_conv}",
                                                         f"/api/conversations/{first_conv}/export?format=json")]
    check("expiry: earlier answers (stored rows) can't be reread or exported either", st == [403, 403], st)
    api(beta, "DELETE", f"/api/shares/{s_nw['id']}")
    check("revoking: Flights leaves Acme's sources", nw not in {w["id"] for w in api(acme, "GET", "/api/me")["workspaces"]})

    passed = sum(r["ok"] for r in results)
    out_path = Path("eval/alliance.json")
    out_path.write_text(json.dumps({"passed": passed, "total": len(results), "checks": results, "ran": time.strftime("%Y-%m-%d %H:%M")},
                                   indent=2, default=str))
    print(f"\n{passed}/{len(results)} checks passed -> {out_path}")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
