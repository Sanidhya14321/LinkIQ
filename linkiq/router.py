"""Ask everything (F19): one question box across every database, dataset and company system a person can read.

Each source gets a card: its name, tables, shared columns, a sample of its profiled values, and for a system the titles
and descriptions of its enabled tools. Superlinked SIE ranks the cards twice: dense vectors (question in query mode,
cards as documents) and the cross-encoder reranker. LinkIQ routes only when both agree on the best source and the
reranker's lead is clear; otherwise it asks which source was meant, listing the top candidates. It never guesses
between two plausible sources (rule 2: a question back beats a wrong answer). Without SIE, a word-overlap score routes
only when exactly one source matches.

The routed question then runs through the normal path for that source (`Service.ask`), so access, row rules, personal
data, guardrails and the audit trail are exactly the same as asking that source directly.
"""
from __future__ import annotations

import hashlib
import json
import re
import threading

import numpy as np

STOP = {"the", "a", "an", "of", "by", "in", "for", "and", "or", "to", "what", "which", "how", "many", "much", "is", "are",
        "show", "me", "list", "per", "each", "with", "top", "total", "average", "number", "count", "all", "from", "on"}


def words(text: str) -> set[str]:
    return {w[:-1] if w.endswith("s") and len(w) > 3 else w for w in re.findall(r"[a-z0-9]+", text.lower())} - STOP


def card(info: dict) -> str:
    meta = info["meta"]
    if info["kind"] == "system":
        tools = [f"{t.get('title') or t['name']}: {(t.get('description') or '')[:160]}" for t in meta.get("tools", [])
                 if t.get("enabled")]
        return f"{info['label']} (company system). Tools: " + "; ".join(tools[:25])
    parts = [f"{info['label']} ({info['kind']})."]
    for t in meta.get("shared", [])[:40]:
        pii = set(meta.get("pii", {}).get(t, []))
        cols = [c["name"] for c in meta["tables"].get(t, []) if c["name"] not in pii and not c["name"].endswith("_id")]
        parts.append(f"{t.split('.', 1)[-1]}: {', '.join(cols[:14])}.")
    vals = [v for cols in meta.get("values", {}).values() for vs in cols.values() for v in vs[:6]]
    if vals:
        parts.append("Values such as " + ", ".join(dict.fromkeys(vals[:40])) + ".")
    return " ".join(parts)[:2400]


class Router:
    def __init__(self, sie):
        self.sie = sie
        self._vecs: dict[str, tuple[str, np.ndarray]] = {}  # ws -> (card hash, vector)
        self._lock = threading.Lock()

    def _card_vectors(self, cards: dict[str, str]) -> np.ndarray | None:
        model = self.sie.models["embed"]
        keys = {ws: hashlib.sha256((model + c).encode()).hexdigest() for ws, c in cards.items()}
        with self._lock:
            missing = [ws for ws in cards if self._vecs.get(ws, ("",))[0] != keys[ws]]
        if missing:
            vecs = self.sie.safe(self.sie.encode, [cards[ws] for ws in missing], is_query=False)
            if vecs is None:
                return None
            with self._lock:
                for ws, v in zip(missing, vecs):
                    self._vecs[ws] = (keys[ws], v)
        with self._lock:
            return np.stack([self._vecs[ws][1] for ws in cards])

    def route(self, question: str, sources: dict[str, dict]) -> dict:
        """{"workspace": ws} when one source clearly fits, else {"choices": [...]} (best first), with a trace step."""
        ids = list(sources)
        if len(ids) == 1:
            return {"workspace": ids[0], "trace": {"step": "route", "how": "only source you can read"}}
        cards = {ws: card(sources[ws]) for ws in ids}
        q = words(question)
        overlap = {ws: len(q & words(cards[ws])) for ws in ids}
        vecs = self._card_vectors(cards)
        qv = self.sie.safe(self.sie.encode, [question], is_query=True)
        if vecs is None or qv is None:  # no SIE: route only on an unambiguous word match
            best = sorted(ids, key=lambda w: -overlap[w])
            if overlap[best[0]] and overlap[best[0]] > overlap[best[1]] * 2:
                return {"workspace": best[0], "trace": {"step": "route", "how": "word overlap (SIE off)",
                                                         "scores": {sources[w]["label"]: overlap[w] for w in best[:3]}}}
            return {"choices": best[:4], "trace": {"step": "route", "how": "word overlap (SIE off): ambiguous"}}
        cos = vecs @ qv[0]
        by_dense = [ids[i] for i in np.argsort(-cos)]
        short = by_dense[:4]
        scores = self.sie.safe(self.sie.rerank, question, [cards[ws] for ws in short])
        detail = {sources[w]["label"]: round(float(cos[ids.index(w)]), 3) for w in short}
        model = f"{self.sie.models['embed']} + {self.sie.models['rerank']}"
        # F26: what dense and rerank say about each source, for the orchestrator (no further SIE calls)
        evidence = {"dense": list(by_dense), "rerank": None}
        if not scores:
            return {"choices": short, "evidence": evidence,
                    "trace": {"step": "route", "how": f"{self.sie.models['embed']} (reranker off): ambiguous", "dense": detail}}
        ranked = [w for _, w in sorted(zip(scores, short), key=lambda x: -x[0])]
        evidence["rerank"] = ranked
        top, second = sorted(scores, reverse=True)[:2]
        lead = (top - second) / (abs(top) + abs(second) + 1e-9)  # scale-free: works for logits and probabilities
        trace = {"step": "route", "how": model, "dense": detail,
                 "rerank": {sources[w]["label"]: round(float(s), 4) for s, w in sorted(zip(scores, short), key=lambda x: -x[0])}}
        # Several sources cover every content word of the question ("total by country"): only a clear lead routes.
        covered = [w for w in ids if q and q <= words(cards[w])]
        if len(covered) >= 2 and ranked[0] in covered:  # the words can't tell them apart: a reranker's confidence
            # on a short, generic question is not evidence enough (it picked World Bank for "total by country")
            order = [w for w in ranked if w in covered] + [w for w in covered if w not in ranked]
            return {"choices": order[:3], "evidence": evidence, "trace": trace | {"result": f"ambiguous: {len(covered)} sources cover every "
                                                                      f"word of the question (rerank lead {lead:.2f})"}}
        if ranked[0] == by_dense[0] and lead >= 0.2:
            return {"workspace": ranked[0], "evidence": evidence, "trace": trace | {"result": f"{sources[ranked[0]]['label']} (lead {lead:.2f})"}}
        return {"choices": ranked[:3], "evidence": evidence, "trace": trace | {"result": f"ambiguous (lead {lead:.2f}; dense and rerank "
                                                                  f"{'agree' if ranked[0] == by_dense[0] else 'disagree'})"}}


def describe_choices(choices: list[str], sources: dict[str, dict]) -> list[dict]:
    return [{"workspace": w, "label": sources[w]["label"], "kind": sources[w]["kind"]} for w in choices]


__all__ = ["Router", "card", "describe_choices", "json"]
