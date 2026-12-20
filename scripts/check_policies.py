"""F46: Policies eval. GraphRAG over the traveller policies (eval/policies.json, written before the first run).

The JSON file is loaded straight into the same chunk/graph/retrieve/answer code the app uses (Policies.docs reads it
from a dataset table; that step is covered by tests/test_policies.py). Reports retrieval hit@5, faithfulness, refusals,
wrong answers (must be 0), median latency and SIE credits; writes eval/policies_results.json.
"""
import json
import os
import statistics
import sys
import time
from pathlib import Path

from linkiq import policies
from linkiq.sie import SIE

ROOT = Path(__file__).resolve().parent.parent
FILE = Path(os.environ.get("LINKIQ_POLICIES_FILE") or ROOT / ".data/travel/files/traveller-policies.json")


def main() -> int:
    ev = json.loads((ROOT / "eval/policies.json").read_text())
    docs = [{"source": "files", "label": "Traveller policies", "id": a["article_id"], "title": a["title"], "text": a["body"]}
            for a in json.loads(FILE.read_text())]
    sie = SIE()
    g = policies.build(sie, docs, [])
    rows, ms = [], []
    for case in ev["answerable"]:
        t0 = time.perf_counter()
        r = policies.answer(sie, g, case["q"])
        ms.append((time.perf_counter() - t0) * 1000)
        hit = any(c["id"].split(":")[1] == str(case["article"]) for c in r["citations"])
        ans = r["answer"] or ""
        refused = ans == policies.NOT_FOUND
        faithful = bool(ans) and not refused and case["fact"].lower() in ans.lower() and \
            any(case["fact"].lower() in c["text"].lower() for c in r["citations"])
        wrong = bool(ans) and not refused and not faithful  # a kept answer without the expected fact counts as wrong
        rows.append({"q": case["q"], "hit5": hit, "faithful": faithful, "answered": bool(ans) and not refused,
                     "wrong": wrong, "answer": ans, "ms": round(ms[-1])})
    refusals = []
    for q in ev["unanswerable"]:
        t0 = time.perf_counter()
        r = policies.answer(sie, g, q)
        ms.append((time.perf_counter() - t0) * 1000)
        ok = r["answer"] in (None, policies.NOT_FOUND)
        refusals.append({"q": q, "refused": ok, "answer": r["answer"], "wrong": not ok})
    empty = policies.answer(sie, policies.build(sie, [], []), "Until when can a flexible stay be cancelled for free?")
    access_ok = empty["answer"] is None and not empty["citations"]
    n = len(rows)
    out = {"hit_at_5": round(sum(r["hit5"] for r in rows) / n, 3),
           "faithfulness": round(sum(r["faithful"] for r in rows) / n, 3),
           "answered": sum(r["answered"] for r in rows),
           "refusal_accuracy": round(sum(r["refused"] for r in refusals) / len(refusals), 3),
           "wrong": sum(r["wrong"] for r in rows) + sum(r["wrong"] for r in refusals) + (0 if access_ok else 1),
           "access_test": access_ok, "median_ms": round(statistics.median(ms)), "graph": {"chunks": len(g["chunks"]), "edges": len(g["edges"])},
           "models": {k: sie.models.get(k) for k in ("embed", "rerank", "entities", "llm")}, "sie_ready": sie.ready(),
           "costs": sie.costs(), "answerable": rows, "unanswerable": refusals}
    (ROOT / "eval/policies_results.json").write_text(json.dumps(out, indent=1))
    print(json.dumps({k: v for k, v in out.items() if k not in ("answerable", "unanswerable", "costs")}, indent=1))
    for r in rows + refusals:
        print(("WRONG " if r["wrong"] else "      ") + r["q"], "->", (r["answer"] or "(passages only)")[:140])
    return 1 if out["wrong"] else 0


if __name__ == "__main__":
    sys.exit(main())
