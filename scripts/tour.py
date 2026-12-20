"""One conversation that walks through LinkIQ end to end, kept in the demo account under one name.

Every step runs live through the same API the app uses (SIE Cloud when LINKIQ_SIE_API_KEY is set), and each turn is
stored in order, so the conversation replays from Conversations: sources, the source map, questions on a database, a
follow-up that remembers the last answer, personal data refused, a question across sources with a live exchange rate,
a live API, a policy answer with citations, costs and a summary built from the stored answers.

Needs `make dev` and `make demo` first. Run: `make tour` (or .venv/bin/python -m scripts.tour). Prints each step's result.
"""
import os
import sys

import httpx

BASE = os.environ.get("LINKIQ_URL", "http://127.0.0.1:8300")
TITLE = "LinkIQ tour: every feature in one conversation"


def main():
    c = httpx.Client(base_url=BASE, timeout=300)
    r = c.post("/api/login", json={"email": "demo@linkiq.local", "password": "linkiq-demo"})
    r.raise_for_status()
    me = c.get("/api/me").json()
    ids = {w["label"]: w["id"] for w in me["workspaces"]}
    home = ids["Flights"]
    for old in c.get("/api/conversations").json():  # one tour, not a pile of them
        if old["title"] == TITLE:
            c.delete(f"/api/conversations/{old['id']}")
    conv, bad = None, 0

    def card(question, kind, message, data=None):
        nonlocal conv
        r = c.post("/api/conversations/cards", json={"workspace": home, "conversation": conv, "question": question, "card": kind,
                                                     "message": message, "data": data or {}})
        r.raise_for_status()
        conv = r.json()["conversation"]
        print(f"✓ {question:<66} [{kind}] {message[:90]}")

    def ask(question, source=None, expect="answer"):
        nonlocal conv, bad
        r = c.post("/api/ask", json={"question": question, "conversation": conv, "workspace": ids.get(source) if source else None})
        r.raise_for_status()
        out = r.json()
        conv = out.get("conversation") or conv
        ok = out["kind"] == expect
        bad += not ok
        shown = out.get("message") or f"{len(out.get('rows', []))} rows {out.get('rows', [])[:3]}"
        print(f"{'✓' if ok else '✗'} {question:<66} [{out['kind']}] {str(shown)[:110]}")
        return out

    srcs = [{"id": w["id"], "label": w["label"], "kind": w["kind"]} for w in me["workspaces"]]
    card("what sources do I have", "sources", f"{len(srcs)} sources you can open. Pick one to ask it:", {"sources": srcs})
    g = c.get("/api/knowledge/graph").json()
    card("show the source map", "map", f"{len(g['nodes'])} sources, {len(g['links'])} links between them. Select a source to see what it offers.")
    ask("top 5 airlines by number of routes", "Flights")
    ask("average price by city", "Stays")
    ask("only Porto")  # a follow-up: remembers the last answer's source and plan
    ask("show host names", "Stays", expect="refusal")  # personal data is withheld
    ask("Stays average price by city converted from EUR to USD at the latest ECB exchange rate")  # across sources, live rate
    ask("weather forecast for Lisbon", "Weather")  # a live public API
    p = c.post("/api/policies/ask", json={"question": "how much compensation do I get for a delayed flight?"}).json()
    card("policy: how much compensation do I get for a delayed flight?", "policy", p.get("answer") or p.get("message", ""),
         {"citations": p.get("citations", [])})
    costs = c.get("/api/costs").json()
    top = sorted(costs["by_feature"].items(), key=lambda kv: -kv[1]["usd"])[:6]
    card("show costs", "costs", f"Superlinked SIE (SIE Cloud): {costs['calls']} model calls so far, ${costs['usd']:.4f} in all.",
         {"rows": [[f, v["calls"], v["usd_per_call"], v["usd"]] for f, v in top]})
    s = c.get(f"/api/conversations/{conv}/summary").json()
    card("summarize this conversation", "summary", f"{s['questions']} questions so far:", {"points": s["points"]})
    c.patch(f"/api/conversations/{conv}", json={"title": TITLE, "pinned": True})
    print(f"\n{TITLE}: {BASE}/#/convs (pinned) · {bad} unexpected")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
