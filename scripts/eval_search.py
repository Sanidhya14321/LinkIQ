"""Search quality on Chinook: recall@5 for dense only, sparse only and hybrid (F2), and index timings (F3).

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

CHINOOK = "postgresql://chinook_reader@127.0.0.1:55432/chinook"
EXACT = [("AC/DC", "AC/DC"), ("Q1 2009", "2009"), ("Vol. 2", "Vol. 2"), ("Op. 27", "Op. 27"), ("Metallica", "Metallica"), ("Bossa Nova", "Bossa Nova"), ("Enter Sandman", "Enter Sandman"),
         ("Smells Like Teen Spirit", "Smells Like Teen Spirit"), ("Protected AAC audio file", "Protected AAC"),
         ("Os Paralamas Do Sucesso", "Paralamas"), ("BackBeat Soundtrack", "BackBeat")]
MEANING = [("songs about love", "Love"), ("classical symphony", "Symphony"), ("christmas music", "Christmas"),
           ("songs about the rain", "Rain"), ("tracks about the night", "Night"), ("songs about the ocean and sea", "Sea"),
           ("music about angels and heaven", "Heaven"), ("opera", "Opera"),
           ("songs about being lonely", "Lonely"), ("a song about money", "Money")]


def main():
    d = Path(tempfile.mkdtemp())
    store, sie = Store(d / "s.db"), SIE()
    auth, ws = Auth(store), Workspaces(store, d, sie)
    who = auth.who(auth.signup("E", "e@example.com", "eval-search-pass"))
    wid = ws.connect(who, "Chinook", CHINOOK)["id"]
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
        index2.search(wid, "songs about love", 10, "hybrid")
    per = (time.perf_counter() - t) * 1000 / n
    summary = {"build": built, "first_build_s": round(first, 1), "rebuild_unchanged_s": round(rebuild, 2),
               "rebuild": again, "first_search_after_restart_ms": round(after_restart), "hybrid_search_ms": round(per),
               "recall_at_5": results}
    print(json.dumps({k: v for k, v in summary.items() if k != "recall_at_5"}, indent=1))
    Path("eval").mkdir(exist_ok=True)
    Path("eval/search.json").write_text(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
