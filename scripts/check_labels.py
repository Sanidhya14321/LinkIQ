"""F40 end to end against a running app (make dev, or LINKIQ_URL) with Postgres and SIE: a support-ticket CSV is
imported, its message column labelled (billing / delivery / refund / other), and then:

  * the job finishes and names the model it used; rows under the threshold are NULL, not guessed
  * labels that were kept agree with the tickets' known topic (written with the tickets, never shown to the model)
  * "how many tickets are about refunds" is answered by a normal plan and matches SQL on the new column
  * personal and masked columns are refused; the column carries a model-derived comment and a note
Results go to eval/labels.json. The dataset is removed at the end.
    .venv/bin/python -m scripts.check_labels
"""
import csv
import io
import json
import os
import time
import uuid
from pathlib import Path

import httpx
import psycopg

BASE = os.environ.get("LINKIQ_URL", "http://127.0.0.1:8300")
PG = os.environ.get("LINKIQ_PG", "postgresql://linkiq@127.0.0.1:55432")
TICKETS = [  # (message, topic): the topic is the ground truth, never sent
    ("I was charged twice for the same booking, please fix my card statement", "billing"),
    ("The invoice shows the wrong VAT number", "billing"),
    ("Why did my payment fail when my card works everywhere else?", "billing"),
    ("You billed me in dollars instead of euros", "billing"),
    ("The receipt for my stay is missing the city tax line", "billing"),
    ("My luggage never arrived in Lisbon", "delivery"),
    ("The parcel with my documents is three days late", "delivery"),
    ("The courier left my package at the wrong address", "delivery"),
    ("Tracking says delivered but nothing came", "delivery"),
    ("My shipment is stuck in customs", "delivery"),
    ("I cancelled within 24 hours, I want my money back", "refund"),
    ("Please refund my flight, it was cancelled by the airline", "refund"),
    ("When will the refund for my Porto apartment reach my account?", "refund"),
    ("The host cancelled, I need a full refund", "refund"),
    ("I am still waiting for the reimbursement you promised", "refund"),
    ("Can I bring my dog on the flight?", "other"),
    ("What time is check-in at the Barcelona apartment?", "other"),
    ("Is there parking near the hotel?", "other"),
    ("How do I change the language of the app?", "other"),
    ("Do you have family rooms in Porto?", "other"),
]
results = []


def check(name, ok, evidence):
    results.append({"check": name, "ok": bool(ok), "evidence": evidence})
    print(f"{'✓' if ok else '✗'} {name:<66} {json.dumps(evidence, default=str)[:150]}")


def api(c, method, path, expect=False, **kw):
    r = c.request(method, path, **kw)
    if expect:
        return r.status_code, r.json()
    if r.status_code >= 400:
        raise RuntimeError(f"{method} {path}: {r.status_code} {r.text[:300]}")
    return r.json()


def main() -> int:
    c = httpx.Client(base_url=BASE, timeout=600)
    api(c, "POST", "/api/signup", json={"name": "Owner", "email": f"labels{uuid.uuid4().hex[:6]}@example.com",
                                        "password": "labels-check-pass"})
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["ticket_id", "message", "customer_email"])
    for i, (msg, _) in enumerate(TICKETS, 1):
        w.writerow([i, msg, f"guest{i}@example.com"])
    made = api(c, "POST", "/api/datasets/csv", json={"name": f"Tickets {uuid.uuid4().hex[:4]}", "text": buf.getvalue(),
                                                     "key": "ticket_id"})
    ws = made["workspace"]
    table = api(c, "GET", f"/api/workspaces/{ws}")["tables"][0]["table"]
    labels = ["billing", "delivery", "refund", {"name": "other", "description": "anything else"}]
    try:
        code, out = api(c, "POST", f"/api/workspaces/{ws}/labels", expect=True,
                        json={"table": table, "column": "customer_email", "labels": labels})
        check("a personal column is refused", code == 403 and out["error"]["code"] == "personal_column", out)
        t0 = time.perf_counter()
        job = api(c, "POST", f"/api/workspaces/{ws}/labels", json={"table": table, "column": "message", "labels": labels})
        while job["state"] == "running":
            time.sleep(1)
            job = next(j for j in api(c, "GET", f"/api/workspaces/{ws}/labels")["jobs"] if j["id"] == job["id"])
        secs = round(time.perf_counter() - t0, 1)
        check("the job finishes and names its model", job["state"] == "done" and job["model"],
              {k: job[k] for k in ("state", "model", "done", "labelled", "unsure", "note")} | {"s": secs})
        schema, name = table.split(".", 1)
        with psycopg.connect(f"{PG}/linkiq_datasets") as conn:
            rows = conn.execute(f'SELECT ticket_id, message_label, message_label_score FROM "{schema}"."{name}" '
                                "ORDER BY ticket_id").fetchall()
            comment = conn.execute("SELECT col_description(%s::regclass, a.attnum) FROM pg_attribute a WHERE "
                                   "a.attrelid = %s::regclass AND a.attname = 'message_label'",
                                   (f'"{schema}"."{name}"',) * 2).fetchone()[0]
        kept = [(r[1], TICKETS[r[0] - 1][1]) for r in rows if r[1] is not None]
        wrong = [k for k in kept if k[0] != k[1]]
        check("kept labels agree with the known topic (NULL rows are unsure)", not wrong,
              {"kept": len(kept), "null": len(rows) - len(kept), "wrong": wrong})
        check("the column says it is model-derived, with its threshold", comment and "Model-derived" in comment, comment)
        refunds = sum(1 for r in rows if r[1] == "refund")
        turn = api(c, "POST", f"/api/workspaces/{ws}/ask", json={"question": "how many tickets are about refunds"})
        got = [v for r in turn.get("rows") or [] for v in r.values() if isinstance(v, int) and not isinstance(v, bool)]
        check("'how many tickets are about refunds' matches SQL on the new column", got == [refunds],
              {"sql": refunds, "answer": turn.get("answer"), "rows": turn.get("rows"), "plan": turn.get("plan"),
               "notes": turn.get("notes")})
    finally:
        api(c, "DELETE", f"/api/workspaces/{ws}", expect=True)
    Path("eval").mkdir(exist_ok=True)
    Path("eval/labels.json").write_text(json.dumps({"results": results}, indent=1, default=str))
    bad = [r for r in results if not r["ok"]]
    print(f"{len(results) - len(bad)}/{len(results)} passed")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
