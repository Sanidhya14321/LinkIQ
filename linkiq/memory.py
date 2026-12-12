"""What LinkIQ has learned per workspace: plans that worked, reused by meaning (F4), and verified examples (F6).

Every plan that produced an answer is remembered with its question vector (SIE encode, query mode) and a *signature*:
the filter values, numbers, time grain and measure words in the question. A new question reuses a plan only when it
is nearly the same question (cosine >= 0.95) AND has the same signature, so "revenue in Brazil" never reuses the plan
for "revenue in Peru", and "average price" never reuses "total price". Plans are tied to the workspace's schema, so
sharing a table invalidates them.

Verified plans (saved tools, answers marked helpful) are also the worked examples given to the small LLM: the nearest
three by meaning, reranked by the cross-encoder.
"""
from __future__ import annotations

import hashlib
import json
import re
import time

import numpy as np

from .store import Store

REUSE_AT = 0.95
OP_WORDS = re.compile(r"\b(total|sum|average|avg|mean|typical|max(?:imum)?|min(?:imum)?|highest|lowest|count|how many|number of|"
                      r"distinct|unique|top|bottom|best|worst|most|least|per|by|yearly|monthly|quarterly|weekly|daily|"
                      r"year|quarter|month|week|day|above|over|below|under|more than|less than|at least|at most)\b", re.I)


def schema_key(meta: dict) -> str:
    return hashlib.sha1(json.dumps([meta["shared"], meta.get("pii", {})], sort_keys=True).encode()).hexdigest()[:16]


def signature(meta: dict, question: str) -> str:
    """The parts of a question that must match exactly for a plan to be reused."""
    q = question.lower()
    values = sorted({v.lower() for vals in meta.get("values", {}).values() for col in vals.values() for v in col
                     if len(v) >= 2 and re.search(rf"(?<![a-z0-9]){re.escape(v.lower())}(?![a-z0-9])", q)})
    numbers = sorted(re.findall(r"\d+(?:\.\d+)?", q))
    ops = sorted({m.lower() for m in OP_WORDS.findall(q)} - {"by", "per"})
    return json.dumps([values, numbers, ops])


class Memory:
    def __init__(self, store: Store, sie):
        self.store, self.sie = store, sie

    def _vec(self, text: str) -> np.ndarray | None:
        v = self.sie.safe(self.sie.encode, [text], is_query=True)
        return None if v is None else v[0].astype(np.float32)

    def remember(self, ws: str, meta: dict, question: str, plan: dict, verified: bool = False, source: str = "answer",
                 by: str | None = None, vec: np.ndarray | None = None) -> bool:
        """`by`: who taught it (a clarification choice, a thumbs-up); `vec`: the question's vector if already encoded.
        A person's verified source (choice, helpful, saved tool) takes over a phrasing remembered another way.
        False when it couldn't be stored (no embedding: SIE is down)."""
        vec = self._vec(question) if vec is None else vec.astype(np.float32)
        if vec is None:
            return False
        key, sig = schema_key(meta), signature(meta, question)
        with self.store.tx() as db:
            row = db.execute("SELECT id, verified FROM plan_memory WHERE ws=? AND schema_key=? AND lower(question)=?",
                             (ws, key, question.lower())).fetchone()
            if row:
                db.execute("UPDATE plan_memory SET plan=?, verified=max(verified, ?), uses=uses+1, updated=?, vec=?, model=?, "
                           "source=CASE WHEN ? AND (verified=0 OR source='selftest') THEN ? ELSE source END, "
                           "learned_by=coalesce(?, learned_by) WHERE id=?",
                           (json.dumps(plan), int(verified), time.time(), vec.tobytes(), self._model(), int(verified), source,
                            by, row[0]))
            else:
                db.execute("INSERT INTO plan_memory (ws, schema_key, question, signature, vec, plan, verified, source, uses, "
                           "updated, model, learned_by) VALUES (?,?,?,?,?,?,?,?,1,?,?,?)",
                           (ws, key, question, sig, vec.tobytes(), json.dumps(plan), int(verified), source, time.time(),
                            self._model(), by))
        return True

    def verify(self, ws: str, question: str) -> bool:
        with self.store.tx() as db:
            n = db.execute("UPDATE plan_memory SET verified=1 WHERE ws=? AND lower(question)=?", (ws, question.lower())).rowcount
        return n > 0

    def _model(self) -> str:
        return self.sie.models["embed"]

    def _rows(self, ws: str, meta: dict, verified_only: bool = False) -> list[dict]:
        """Rows whose vectors come from the current embedding model. Rows from another model are re-encoded here
        (one batched call); if that fails they are left out, never compared across models."""
        sql = "SELECT * FROM plan_memory WHERE ws=? AND schema_key=?" + (" AND verified=1" if verified_only else "")
        rows = self.store.all(sql, (ws, schema_key(meta)))
        model = self._model()
        stale = [r for r in rows if r.get("model") != model]
        if stale:
            vecs = self.sie.safe(self.sie.encode, [r["question"] for r in stale], is_query=True)
            if vecs is None:
                return [r for r in rows if r.get("model") == model]
            with self.store.tx() as db:
                for r, v in zip(stale, vecs):
                    r["vec"], r["model"] = v.astype(np.float32).tobytes(), model
                    db.execute("UPDATE plan_memory SET vec=?, model=? WHERE id=?", (r["vec"], model, r["id"]))
        return rows

    def recall(self, ws: str, meta: dict, question: str) -> dict | None:
        """A remembered plan for (almost) the same question with the same values, or None."""
        rows = self._rows(ws, meta)
        if not rows:
            return None
        vec = self._vec(question)
        if vec is None:
            return None
        sig = signature(meta, question)
        best, best_sim = None, REUSE_AT
        for r in rows:
            if r["signature"] != sig:
                continue
            sim = float(np.frombuffer(r["vec"], dtype=np.float32) @ vec)
            if sim >= best_sim:
                best, best_sim = r, sim
        if not best:
            return None
        with self.store.tx() as db:  # learn from use (F27): a reused phrasing is recorded
            db.execute("UPDATE plan_memory SET uses=uses+1, reused=reused+1, last_used=? WHERE id=?", (time.time(), best["id"]))
        return {"plan": json.loads(best["plan"]), "question": best["question"], "similarity": round(best_sim, 3),
                "source": best.get("source")}

    def examples(self, ws: str, meta: dict, question: str, k: int = 3) -> list[dict]:
        rows = self._rows(ws, meta, verified_only=True)
        if not rows:
            return []
        vec = self._vec(question)
        if vec is None:
            return []
        sims = np.array([np.frombuffer(r["vec"], dtype=np.float32) @ vec for r in rows])
        top = [rows[i] for i in np.argsort(-sims)[:8]]
        scores = self.sie.safe(self.sie.rerank, question, [r["question"] for r in top])
        if scores:
            top = [r for _, r in sorted(zip(scores, top), key=lambda x: -x[0])]
        return [{"question": r["question"], "plan": json.loads(r["plan"])} for r in top[:k]]

    def corrected(self, ws: str, question: str) -> bool:
        """F29: an owner applied a correction for this very question (its plan is remembered as source 'correction')."""
        return bool(self.store.one("SELECT 1 FROM plan_memory WHERE ws=? AND source='correction' AND lower(trim(question))=?",
                                   (ws, question.strip().lower())))

    def all_questions(self, ws: str) -> list[dict]:
        return self.store.all("SELECT question, plan, verified, uses, source FROM plan_memory WHERE ws=?", (ws,))

    # --- what LinkIQ learned per source (F27) --------------------------------------------------------------------------
    def learned(self, ws: str, meta: dict) -> list[dict]:
        """Phrasings people taught (clarification choices, helpful answers, saved tools), pairs the self-test verified,
        and any remembered phrasing that was reused. Only for the current schema."""
        rows = self.store.all("SELECT p.id, p.question, p.plan, p.source, p.uses, p.reused, p.last_used, p.updated, "
                              "u.name AS learned_by FROM plan_memory p LEFT JOIN users u ON u.id=p.learned_by "
                              "WHERE p.ws=? AND p.schema_key=? AND (p.verified=1 OR p.reused>0) "
                              "ORDER BY coalesce(p.last_used, p.updated) DESC LIMIT 500", (ws, schema_key(meta)))
        return [r | {"plan": json.loads(r["plan"])} for r in rows]

    def forget(self, ws: str, ids: list[int] | None = None, source: str | None = None,
               phrases: list[str] | None = None) -> int:
        """Drop learned rows by id, by source (before a self-test re-run), or whose question names one of `phrases`
        (a glossary term changed, so plans that read it another way go)."""
        n = 0
        with self.store.tx() as db:
            if ids:
                n += db.execute(f"DELETE FROM plan_memory WHERE ws=? AND id IN ({','.join('?' * len(ids))})",
                                (ws, *[int(i) for i in ids])).rowcount
            if source:
                n += db.execute("DELETE FROM plan_memory WHERE ws=? AND source=?", (ws, source)).rowcount
            pats = [re.compile(rf"(?<![a-z0-9]){re.escape(p.lower())}", re.I) for p in phrases or [] if p.strip()]
            if pats:
                gone = [r[0] for r in db.execute("SELECT id, question FROM plan_memory WHERE ws=?", (ws,)).fetchall()
                        if any(p.search(r[1]) for p in pats)]
                for i in gone:
                    n += db.execute("DELETE FROM plan_memory WHERE id=?", (i,)).rowcount
        return n
