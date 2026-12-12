"""Search quality on Wayfare's Flights database (airports, airlines): recall@5 for dense only, sparse only and hybrid (F2), and index timings (F3).

A query counts as found when any of the top 5 hits contains the expected text. Writes eval/search.json.
    .venv/bin/python -m scripts.eval_search
"""
import json
import tempfile
import time
from pathlib import Path

from linkiq.auth import Auth
from linkiq.search import SearchIndex
from linkiq.sie import SIE
from linkiq.store import Store
from linkiq.workspaces import Workspaces

FLIGHTS = "postgresql://flights_reader@127.0.0.1:55432/flights"
EXACT = [("Ryanair", "Ryanair"), ("TAP Portugal", "TAP Portugal"), ("Heathrow", "Heathrow"), ("Schiphol", "Schiphol"),
         ("Iberia Airlines", "Iberia"), ("easyJet", "easyJet"), ("Lufthansa", "Lufthansa"), ("Madeira", "Madeira"), ("Faro", "Faro"),
         ("Humberto Delgado", "Humberto Delgado"), ("Francisco Sá Carneiro", "Carneiro")]
MEANING = [("base for seaplanes", "seaplane"), ("helipad at a hospital", "Hospital"), ("military air base", "Air Base"),
           ("airport on an island", "Island"), ("main airport of Lisbon", "Lisbon"), ("airport in the mountains", "Mountain"),
           ("airline from Portugal", "Portugal"), ("airport near the beach", "Beach"), ("low cost airline", "Ryanair"),
           ("regional airport in Spain", "Spain")]


def main():
    d = Path(tempfile.mkdtemp())
    store, sie = Store(d / "s.db"), SIE()
    auth, ws = Auth(store), Workspaces(store, d, sie)
    who = auth.who(auth.signup("E", "e@example.com", "eval-search-pass"))
    wid = ws.connect(who, "Flights", FLIGHTS)["id"]
    index = SearchIndex(store, ws, sie)
    t = time.perf_counter(); built = index.build(wid); first = time.perf_counter() - t
    t = time.perf_counter(); again = index.build(wid); rebuild = time.perf_counter() - t
    index2 = SearchIndex(store, ws, sie)  # a "restart": new process memory, same SQLite
    t = time.perf_counter(); index2.search(wid, "warm up"); after_restart = (time.perf_counter() - t) * 1000
    results = {}
    for mode in ("dense", "sparse", "hybrid"):
        row = {}
        for kind, cases in (("exact", EXACT), ("meaning", MEANING)):
            hits = first = 0
            for q, want in cases:
                top = index2.search(wid, q, 5, mode)["hits"]
                hits += any(want.lower() in h["text"].lower() for h in top)
                first += bool(top) and want.lower() in top[0]["text"].lower()
            row[kind] = f"{hits}/{len(cases)}"
            row[kind + "_top1"] = f"{first}/{len(cases)}"
        results[mode] = row
        print(f"{mode:<7} exact {row['exact']} (top-1 {row['exact_top1']})  meaning {row['meaning']} (top-1 {row['meaning_top1']})")
    t = time.perf_counter(); n = 20
    for _ in range(n):
        index2.search(wid, "main airport of Lisbon", 10, "hybrid")
    per = (time.perf_counter() - t) * 1000 / n
    summary = {"build": built, "first_build_s": round(first, 1), "rebuild_unchanged_s": round(rebuild, 2),
               "rebuild": again, "first_search_after_restart_ms": round(after_restart), "hybrid_search_ms": round(per),
               "recall_at_5": results}
    print(json.dumps({k: v for k, v in summary.items() if k != "recall_at_5"}, indent=1))
    Path("eval").mkdir(exist_ok=True)
    Path("eval/search.json").write_text(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
