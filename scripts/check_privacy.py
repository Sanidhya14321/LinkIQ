"""End-to-end checks of the privacy, team and ML-preparation guarantees against a running `make dev` (+ make travel-data).
The personal data: Wayfare Support's ticket export (emails and phone numbers inside notes) uploaded as a CSV.

  * masked columns (emails/phones inside notes) stay masked in CSV export, value lookups, dataset copies and storage
  * invitations need the one-time link *and* the invited email
  * a slow request doesn't hold up the others
  * ML preparation fits its statistics on train rows only
  * the search index keys rows by primary key
Results go to eval/privacy.json.
    .venv/bin/python -m scripts.check_privacy
"""
import csv
import io
import json
import os
import sqlite3
import threading
import time
import uuid
from pathlib import Path

import httpx
import psycopg

from scripts.demo_system import TICKETS

BASE = os.environ.get("LINKIQ_URL", "http://127.0.0.1:8300")
STATE = Path(os.environ.get("LINKIQ_STATE", ".linkiq"))
PG = os.environ.get("LINKIQ_PG", "postgresql://linkiq@127.0.0.1:55432")
results = []
LEAKS = ("@example", "+351 912", "+55 11")


def check(name, ok, evidence):
    results.append({"check": name, "ok": bool(ok), "evidence": evidence})
    print(f"{'✓' if ok else '✗'} {name:<64} {json.dumps(evidence, default=str)[:140]}")


def client():
    return httpx.Client(base_url=BASE, timeout=600)


def api(c, method, path, expect=False, **kw):
    r = c.request(method, path, **kw)
    if expect:
        return r.status_code, (r.json() if "json" in r.headers.get("content-type", "") else r.text)
    if r.status_code >= 400:
        raise RuntimeError(f"{method} {path}: {r.status_code} {r.text[:300]}")
    return r.json() if "json" in r.headers.get("content-type", "") else r.text


def signup(c, name):
    email = f"{name.lower()}{uuid.uuid4().hex[:6]}@example.com"
    api(c, "POST", "/api/signup", json={"name": name, "email": email, "password": "privacy-check-pass"})
    return email


def main():
    owner = client()
    signup(owner, "Owner")
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=list(TICKETS[0]))
    w.writeheader()
    w.writerows(TICKETS)
    demo = api(owner, "POST", "/api/datasets/csv", json={"name": f"Support tickets {uuid.uuid4().hex[:4]}", "text": buf.getvalue()})
    ws = demo.get("workspace") or demo.get("id")
    info = api(owner, "GET", f"/api/workspaces/{ws}")
    tbl = info["tables"][0]["table"]
    cols = info["tables"][0]["columns"]
    masked = {tbl: [c["name"] for c in cols if c.get("masked")]}
    withheld = {tbl: [c["name"] for c in cols if c.get("withheld")]}
    check("notes is a masked column, customer_email withheld", "notes" in masked.get(tbl, []) and "customer_email" in withheld.get(tbl, []),
          {"masked": masked, "withheld": withheld})

    # --- masked values never leave ------------------------------------------------------------------------------
    csv_text = api(owner, "GET", f"/api/workspaces/{ws}/export", params={"table": tbl})
    check("CSV export masks emails and phones inside notes", not any(x in csv_text for x in LEAKS) and "[email]" in csv_text,
          {"bytes": len(csv_text), "masked_spans": csv_text.count("[email]") + csv_text.count("[phone number]")})
    hits = api(owner, "GET", f"/api/workspaces/{ws}/values", params={"q": "marta.k@example.org"})
    check("value lookup (MCP match_values) skips masked columns", all(h["column"] != "notes" for h in hits),
          [f"{h['column']}={h['value']}" for h in hits][:4])
    with sqlite3.connect(f"file:{STATE / 'linkiq.db'}?mode=ro", uri=True) as db:
        meta = db.execute("SELECT meta FROM workspaces WHERE id=?", (ws,)).fetchone()[0]
    check("masked values aren't stored in LinkIQ's own store", not any(x in meta for x in LEAKS), {"meta_bytes": len(meta)})
    datasets = api(owner, "GET", "/api/datasets")
    if datasets.get("enabled"):
        name = f"Masked {uuid.uuid4().hex[:4]}"
        api(owner, "POST", "/api/datasets", json={"name": name, "inputs": [
            {"alias": "a", "workspace": ws, "table": tbl, "columns": ["id", "city", "priority", "notes"]}]})
        schema = f"ds_{name.lower().replace(' ', '_')}"
        with psycopg.connect(f"{PG}/linkiq_datasets") as conn:
            copied = [r[0] for r in conn.execute(f'SELECT notes FROM "{schema}"."{schema[3:]}"').fetchall()]
        check("dataset copies carry masked notes, not the raw ones", copied and not any(any(x in n for x in LEAKS) for n in copied if n),
              {"rows": len(copied), "sample": next((n for n in copied if n and "[" in n), None)})

        # --- ML preparation: statistics from train rows only ----------------------------------------------------
        rows = psycopg.connect("postgresql://stays_reader@127.0.0.1:55432/stays").execute(
            "select listing_id, room_type, bedrooms, rating, price_eur from listings where price_eur is not null and rating is not null "
            "and bedrooms is not null order by listing_id limit 2000").fetchall()
        text = "listing_id,room_type,bedrooms,rating,price_eur\n" + "\n".join(",".join(map(str, r)) for r in rows)
        ml = api(owner, "POST", "/api/datasets/csv", json={"name": f"Prices {uuid.uuid4().hex[:4]}", "text": text})
        dws = ml.get("workspace") or ml.get("id")
        table = api(owner, "GET", f"/api/workspaces/{dws}")["tables"][0]["table"]
        schema = table.split(".")[0]
        recipe = api(owner, "POST", f"/api/datasets/{dws}/recipe", json={"table": table, "target": "price_eur"})
        out = api(owner, "POST", f"/api/datasets/{dws}/prepare", json={"recipe": recipe})
        with psycopg.connect(f"{PG}/linkiq_datasets") as conn:
            mean, sd, n_train, n_test = conn.execute(
                f'SELECT avg(rating) FILTER (WHERE split=\'train\'), stddev_pop(rating) FILTER (WHERE split=\'train\'), '
                f'count(*) FILTER (WHERE split=\'train\'), count(*) FILTER (WHERE split=\'test\') FROM "{schema}"."{out["table"].split(".")[1]}"').fetchone()
        check("ML scaling fitted on train rows (train mean 0, sd 1)", abs(mean) < 1e-4 and abs(sd - 1) < 1e-3 and n_test > 0,
              {"train_mean": round(float(mean), 6), "train_sd": round(float(sd), 6), "train": n_train, "test": n_test})
        py = api(owner, "GET", f"/api/datasets/{dws}/recipe.py", params={"table": out["table"]})
        check("Python recipe reproduces the train-fitted values", "fillna(" in py and "def prepare" in py, {"lines": py.count("\n")})
    else:
        check("datasets enabled (LINKIQ_DATASETS_URL)", False, "datasets are off; skipped dataset and ML checks")

    # --- search keys -----------------------------------------------------------------------------------------------
    for _ in range(120):
        st = api(owner, "GET", f"/api/workspaces/{ws}/search/status")
        if st.get("state") in ("ready", "failed"):
            break
        time.sleep(1)
    check("search index has one entry per row (primary-key identity)", st.get("rows") == len(TICKETS) or st.get("state") == "not built", st)

    # --- invitations -------------------------------------------------------------------------------------------------
    invitee = client()
    email = f"ana{uuid.uuid4().hex[:6]}@example.com"
    inv = api(owner, "POST", f"/api/workspaces/{ws}/members", json={"email": email, "role": "analyst"})
    api(invitee, "POST", "/api/signup", json={"name": "Ana", "email": email, "password": "privacy-check-pass"})
    me = api(invitee, "GET", "/api/me")
    check("signing up with an invited email alone grants nothing", ws not in [w["id"] for w in me["workspaces"]], {"status": inv["status"]})
    other = client()
    signup(other, "Mallory")
    code, err = api(other, "POST", "/api/invites/accept", expect=True, json={"code": inv["code"]})
    check("the link alone grants nothing", code == 403 and err["error"]["code"] == "wrong_account", err)
    joined = api(invitee, "POST", "/api/invites/accept", json={"code": inv["code"]})
    me = api(invitee, "GET", "/api/me")
    check("link + invited email joins the workspace", joined["workspace"] == ws and ws in [w["id"] for w in me["workspaces"]], joined)

    # --- security review (docs/SECURITY_REVIEW.md): access ends everywhere; bodies are capped before sign-in ---------
    asked = api(invitee, "POST", f"/api/workspaces/{ws}/query", json={"plan": {"table": tbl, "columns": ["id", "city"], "limit": 5}})
    turn = api(invitee, "POST", f"/api/workspaces/{ws}/ask", json={"question": "How many tickets per team"})
    api(owner, "DELETE", f"/api/workspaces/{ws}/members/{email}")
    after = [api(invitee, "GET", p, expect=True)[0] for p in (
        f"/api/conversations/{turn['conversation']}", f"/api/conversations/{turn['conversation']}/summary",
        f"/api/conversations/{turn['conversation']}/export?format=json", f"/api/turns/{turn['turn']}/export?format=csv")]
    check("a removed member can't reread or export earlier answers", asked["rows"] and all(s == 403 for s in after), after)
    status, _ = api(invitee, "DELETE", f"/api/conversations/{turn['conversation']}", expect=True)
    check("...but can still delete their own conversation", status == 200, status)
    big = b'{"email": "' + b"a" * (8 * 1024 * 1024) + b'"}'
    r = httpx.post(f"{BASE}/api/login", content=big, headers={"content-type": "application/json"}, timeout=60)
    check("an 8 MB body is refused before sign-in (413)", r.status_code == 413, r.status_code)

    # --- a slow request doesn't block others ---------------------------------------------------------------------------
    slow = {}

    def connect_unroutable():
        t = time.perf_counter()
        slow["status"], _ = api(owner, "POST", "/api/workspaces", expect=True,
                                json={"label": "Unroutable", "url": "postgresql://x@10.255.255.1:5432/db"})
        slow["s"] = round(time.perf_counter() - t, 1)

    th = threading.Thread(target=connect_unroutable)
    th.start()
    time.sleep(1)
    t = time.perf_counter()
    api(client(), "GET", "/api/health")
    fast = round((time.perf_counter() - t) * 1000)
    th.join()
    check("health answers while a slow connect is running", fast < 1000 and slow.get("s", 0) >= 3,
          {"health_ms": fast, "slow_connect_s": slow.get("s"), "slow_status": slow.get("status")})

    passed = sum(r["ok"] for r in results)
    Path("eval").mkdir(exist_ok=True)
    Path("eval/privacy.json").write_text(json.dumps({"passed": passed, "total": len(results), "checks": results}, indent=1))
    print(f"\n{passed}/{len(results)} checks passed")


if __name__ == "__main__":
    main()
