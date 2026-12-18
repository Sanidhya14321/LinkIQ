"""Search by meaning and by exact words, over every non-personal text column (F2 hybrid search, F3 persistent index).

Index: each row's non-personal text is embedded twice with Superlinked SIE (dense MiniLM vectors for meaning; sparse
granite vectors for exact words and names) and stored in SQLite with a hash of its text, so a restart costs nothing
and a refresh re-encodes only rows that changed. Each distinct text is embedded once (`embeddings`), whichever and
however many workspaces hold it. Building runs in a background thread with progress.

Query: dense top 50 and sparse top 50 are fused by reciprocal rank, then the cross-encoder reranks the best 30. Each
hit says whether it matched by meaning, by exact words, or both. Without a sparse model, BM25 stands in.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import threading
import time
from collections import Counter

import httpx
import numpy as np
import psycopg
from psycopg import sql as S

from .query import is_sqlite, lite_rows

MAX_ROWS = 20000
DENSE_BATCH, SPARSE_BATCH = 256, 64
RRF_K = 60


def _tokens(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", text.lower())


class SearchIndex:
    def __init__(self, store, workspaces, sie, mask=None):
        self.store, self.ws, self.sie = store, workspaces, sie
        self.mask = mask  # callable(ws, table, column, values) -> values, for columns with personal data inside text
        self.status: dict[str, dict] = {}
        self._cache: dict[str, dict] = {}
        self._lock = threading.Lock()

    # --- building --------------------------------------------------------------------------------------------------
    def _rows(self, ws: str):
        meta = self.ws.get(ws)["meta"]
        url = self.ws.url(ws)
        if is_sqlite(url):  # a SQLite file (F28)
            for t in meta["shared"]:
                cols = [c["name"] for c in meta["tables"][t] if c["type"] in ("text", "character varying")
                        and c["name"] not in meta["pii"].get(t, [])]
                if cols:
                    key_col, rows = lite_rows(url, t, cols, MAX_ROWS)
                    yield from self._yield(ws, t, cols, key_col, rows)
            return
        with psycopg.connect(self.ws.url(ws), connect_timeout=8) as conn:
            conn.execute("SET TRANSACTION READ ONLY")
            conn.execute("SET LOCAL statement_timeout = 30000")
            for t in meta["shared"]:
                cols = [c["name"] for c in meta["tables"][t] if c["type"] in ("text", "character varying")
                        and c["name"] not in meta["pii"].get(t, [])]
                if not cols:
                    continue
                schema, name = t.split(".", 1)
                # the row's identity: its primary key (all parts), or its physical location when it has none.
                # The first column isn't enough: when it repeats, rows overwrite each other in the index.
                pk = [r[0] for r in conn.execute(
                    "SELECT a.attname FROM pg_index i JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY(i.indkey) "
                    "WHERE i.indrelid = %s::regclass AND i.indisprimary ORDER BY array_position(i.indkey, a.attnum)",
                    (S.SQL("{}.{}").format(S.Identifier(schema), S.Identifier(name)).as_string(conn),)).fetchall()]
                key_sql = (S.SQL(" || '|' || ").join(S.SQL("{}::text").format(S.Identifier(k)) for k in pk) if pk
                           else S.SQL("ctid::text"))
                key_col = ",".join(pk) if pk else "row"
                rows = conn.execute(S.SQL("SELECT {}, {} FROM {}.{} LIMIT {}").format(
                    key_sql, S.SQL(", ").join(S.Identifier(c) for c in cols),
                    S.Identifier(schema), S.Identifier(name), S.Literal(MAX_ROWS))).fetchall()
                yield from self._yield(ws, t, cols, key_col, rows)

    def _yield(self, ws: str, t: str, cols: list[str], key_col: str, rows: list):
        name = t.split(".", 1)[1]
        columns = {c: [r[i + 1] for r in rows] for i, c in enumerate(cols)}
        if self.mask:
            columns = {c: self.mask(ws, t, c, v) for c, v in columns.items()}
        for j, r in enumerate(rows):
            parts = {c: columns[c][j] for c in cols}
            text = " · ".join(str(v) for v in parts.values() if v)
            if text:
                yield t, str(r[0]), f"{name.replace('_', ' ')}: {text}", {"table": t, "key": key_col, "id": r[0], **parts}

    def build(self, ws: str) -> dict:
        """(Re)index a workspace: encode only new or changed rows; drop rows that disappeared."""
        if not self.sie.ready():
            self.status[ws] = {"state": "waiting", "note": "SIE is down"}
            return self.status[ws]
        started = time.perf_counter()
        self.status[ws] = {"state": "reading", "done": 0, "total": 0}
        model = self.sie.models["embed"]
        have = {(r["tbl"], r["row_key"]): (r["text_hash"], r["model"]) for r in
                self.store.all("SELECT tbl, row_key, text_hash, model FROM vectors WHERE ws=?", (ws,))}
        rows = list(self._rows(ws))
        seen, todo = set(), []
        for t, k, text, ref in rows:
            h = hashlib.sha1(text.encode()).hexdigest()[:16]
            seen.add((t, k))
            if have.get((t, k)) != (h, model):
                todo.append((t, k, text, ref, h))
        gone = [k for k in have if k not in seen]
        self.status[ws] = {"state": "encoding", "done": 0, "total": len(todo), "unchanged": len(rows) - len(todo)}
        # Each distinct text is encoded once, ever: texts this or any workspace already has vectors for (the same
        # source connected again, a refresh, repeated values) are linked, not encoded. A vector is a function of the
        # text and the model alone, so sharing one reveals nothing a workspace doesn't already hold.
        known = set()
        hashes = sorted({h for *_, h in todo})
        for i in range(0, len(hashes), 900):
            part = hashes[i:i + 900]
            known |= {r["text_hash"] for r in self.store.all(
                f"SELECT text_hash FROM embeddings WHERE model=? AND text_hash IN ({','.join('?' * len(part))})", (model, *part))}
        if todo:
            with self.store.tx() as db:  # rows whose text is already embedded: linked at once
                db.executemany("INSERT OR REPLACE INTO vectors VALUES (?,?,?,?,?,?)", [
                    (ws, t, k, h, json.dumps(ref, default=str), model) for t, k, text, ref, h in todo if h in known])
        rows_by_hash: dict[str, list] = {}
        for item in todo:
            if item[4] not in known:
                rows_by_hash.setdefault(item[4], []).append(item)
        unique = [group[0] for group in rows_by_hash.values()]
        self.status[ws]["reused"] = len(todo) - sum(len(g) for g in rows_by_hash.values())
        self.status[ws]["total"] = len(unique)
        sparse_ok = True
        # SIE Cloud: smaller batches, each retried once, so one slow call can't stall the build (rows already encoded
        # are stored per batch, so a failed build resumes where it stopped)
        batch = 64 if getattr(self.sie, "cloud", False) else DENSE_BATCH
        for i in range(0, len(unique), batch):
            chunk = unique[i:i + batch]
            texts = [c[2] for c in chunk]
            try:
                dense = self.sie.encode(texts, is_query=False)
            except httpx.TimeoutException:
                dense = self.sie.encode(texts, is_query=False)
            sparse: list = [None] * len(chunk)
            if sparse_ok:
                try:
                    sparse = []
                    for j in range(0, len(texts), SPARSE_BATCH):
                        sparse += self.sie.sparse(texts[j:j + SPARSE_BATCH], is_query=False)
                except Exception:  # no sparse model on this server: BM25 stands in
                    sparse_ok, sparse = False, [None] * len(chunk)
            with self.store.tx() as db:
                db.executemany("INSERT OR REPLACE INTO embeddings VALUES (?,?,?,?,?)", [
                    (h, model, text, d.astype(np.float16).tobytes(), json.dumps(sp) if sp is not None else None)
                    for (t, k, text, ref, h), d, sp in zip(chunk, dense, sparse)])
                db.executemany("INSERT OR REPLACE INTO vectors VALUES (?,?,?,?,?,?)", [
                    (ws, t, k, h, json.dumps(ref, default=str), model)
                    for c in chunk for t, k, text, ref, h in rows_by_hash[c[4]]])
            self.status[ws]["done"] = min(i + batch, len(unique))
        if gone:
            with self.store.tx() as db:
                db.executemany("DELETE FROM vectors WHERE ws=? AND tbl=? AND row_key=?", [(ws, t, k) for t, k in gone])
        with self._lock:
            self._cache.pop(ws, None)
        self.status[ws] = {"state": "ready", "rows": len(rows), "encoded": len(unique), "linked": len(todo) - len(unique), "removed": len(gone),
                           "seconds": round(time.perf_counter() - started, 1), "sparse": sparse_ok}
        return self.status[ws]

    def build_async(self, ws: str) -> None:
        if self.status.get(ws, {}).get("state") in ("reading", "encoding"):
            return
        threading.Thread(target=self._safe_build, args=(ws,), daemon=True,
                         name="search-index").start()

    def _safe_build(self, ws):
        from .sie import FEATURE
        FEATURE.set("search index (background)")
        from .alliance import BILL
        BILL.set({"ws": ws})  # F37: counts against the workspace's daily budget, and stops spending at its cap
        try:
            self.build(ws)
        except Exception as exc:  # shown on the Search page
            self.status[ws] = {"state": "failed", "note": str(exc)[:200]}

    # --- querying ------------------------------------------------------------------------------------------------------
    def _load(self, ws: str) -> dict | None:
        with self._lock:
            if ws in self._cache:
                return self._cache[ws]
        rows = self.store.all("SELECT e.text, v.ref, e.dense, e.sparse FROM vectors v JOIN embeddings e "
                              "ON e.text_hash=v.text_hash AND e.model=v.model WHERE v.ws=?", (ws,))
        if not rows:
            return None
        idx = {"texts": [r["text"] for r in rows], "refs": [json.loads(r["ref"]) for r in rows],
               "dense": np.vstack([np.frombuffer(r["dense"], dtype=np.float16) for r in rows]).astype(np.float32),
               "sparse": [{int(k): v for k, v in json.loads(r["sparse"]).items()} if r["sparse"] else None for r in rows]}
        if any(s is None for s in idx["sparse"]):  # BM25 fallback
            docs = [_tokens(t) for t in idx["texts"]]
            df = Counter(w for d in docs for w in set(d))
            idx["bm25"] = {"docs": [Counter(d) for d in docs], "len": [len(d) for d in docs], "df": df, "n": len(docs),
                           "avg": sum(len(d) for d in docs) / max(len(docs), 1)}
        with self._lock:
            self._cache[ws] = idx
        return idx

    def _lexical(self, idx: dict, query: str) -> np.ndarray:
        if "bm25" not in idx:
            qs = self.sie.safe(self.sie.sparse, [query], is_query=True)
            if qs:
                q = qs[0]
                return np.array([sum(w * d.get(t, 0.0) for t, w in q.items()) for d in idx["sparse"]])
        b = idx.get("bm25")
        if not b:
            return np.zeros(len(idx["texts"]))
        scores = np.zeros(b["n"])
        for w in set(_tokens(query)):
            n = b["df"].get(w)
            if not n:
                continue
            idf = math.log(1 + (b["n"] - n + 0.5) / (n + 0.5))
            for i, d in enumerate(b["docs"]):
                f = d.get(w)
                if f:
                    scores[i] += idf * f * 2.2 / (f + 1.2 * (0.25 + 0.75 * b["len"][i] / b["avg"]))
        return scores

    def search(self, ws: str, query: str, limit: int = 10, mode: str = "hybrid") -> dict:
        started = time.perf_counter()
        idx = self._load(ws)
        if idx is None:
            self.build(ws)
            idx = self._load(ws)
            if idx is None:
                return {"hits": [], "indexed": 0, "ms": 0}
        n = len(idx["texts"])
        ranks: dict[int, float] = {}
        dense_top, lex_top = [], []
        if mode in ("hybrid", "dense"):
            qv = self.sie.encode([query], is_query=True)[0]
            dense_top = list(np.argsort(-(idx["dense"] @ qv))[:50])
        if mode in ("hybrid", "sparse"):
            lex = self._lexical(idx, query)
            lex_top = [i for i in np.argsort(-lex)[:50] if lex[i] > 0]
        for r, i in enumerate(dense_top):
            ranks[int(i)] = ranks.get(int(i), 0) + 1 / (RRF_K + r + 1)
        for r, i in enumerate(lex_top):
            ranks[int(i)] = ranks.get(int(i), 0) + 1 / (RRF_K + r + 1)
        fused = sorted(ranks, key=lambda i: -ranks[i])[:30]
        scores = self.sie.safe(self.sie.rerank, query, [idx["texts"][i] for i in fused]) if mode == "hybrid" else None
        order = [fused[k] for k in sorted(range(len(fused)), key=lambda k: -(scores[k] if scores else ranks[fused[k]]))][:limit]
        dset, lset = {int(i) for i in dense_top[:30]}, {int(i) for i in lex_top[:30]}
        hits = [{**idx["refs"][i], "text": idx["texts"][i],
                 "score": round(float(scores[fused.index(i)]) if scores else ranks[i], 3),
                 "matched_by": "both" if i in dset and i in lset else "meaning" if i in dset else "exact words"} for i in order]
        return {"hits": hits, "indexed": n, "ms": round((time.perf_counter() - started) * 1000), "mode": mode,
                "lexical": "sparse (SIE)" if "bm25" not in idx else "BM25",
                "how": "dense + sparse vectors fused by rank, reranked by the cross-encoder"}

    def forget(self, ws: str) -> None:
        with self.store.tx() as db:
            gone = db.execute("SELECT DISTINCT text_hash, model FROM vectors WHERE ws=?", (ws,)).fetchall()
            db.execute("DELETE FROM vectors WHERE ws=?", (ws,))
            # embeddings no other workspace links to go with it (a workspace's texts don't outlive it)
            db.executemany("DELETE FROM embeddings WHERE text_hash=? AND model=? AND NOT EXISTS "
                           "(SELECT 1 FROM vectors v WHERE v.text_hash=embeddings.text_hash AND v.model=embeddings.model)",
                           [tuple(r) for r in gone])
        with self._lock:
            self._cache.pop(ws, None)
