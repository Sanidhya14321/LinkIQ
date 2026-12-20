"""F46: Policies. Access-controlled GraphRAG over the policy documents a person reads in full.

A policy source is any database or dataset table from `Knowledge.sources(who)` (never a partner's agreement view or a
row-scoped member) with a long text column. Rows are read through `service.run_plan` (so `compile_plan` and masking
apply), split into chunks, and linked into a graph: chunk -> entity (GLiNER on SIE, plus exact title matches), chunk ->
chunk when they share two entities or one names the other's title. Retrieval: dense seeds (SIE encode) + keyword score,
one hop through shared entities, SIE rerank. The answer comes from the small LLM on SIE, and is kept only if every
citation is in the context and every number is in a cited chunk; otherwise the passages are returned without one.
"""
from __future__ import annotations

import hashlib
import math
import re
import time
from collections import Counter

from .auth import Who
from .extras import _numbers

POLICY_NAME = re.compile(r"polic|handbook|guideline|terms|procedure|compliance|rulebook|\bsop\b|playbook", re.I)
LONG_TEXT = 120          # average characters that make a column a document body
CHUNK = 800
SEEDS, CONTEXT = 8, 5
LABELS = ["team", "country", "city", "role", "policy", "amount", "document", "time period"]
NOT_FOUND = "not in the policies you can access"
WORD = re.compile(r"[a-z0-9]+")
STOP = set("a an the of to in on for and or is are be by with at from what which how do does can i my our when if it "
           "as that this there was were will within any".split())


def _words(text: str) -> list[str]:
    return [w for w in WORD.findall(text.lower()) if w not in STOP]


def _norm(text: str) -> str:
    """Lower case, punctuation as spaces ("extraordinary-circumstances" names "Extraordinary circumstances")."""
    return " " + " ".join(WORD.findall(text.lower())) + " "


def chunks(doc: dict) -> list[dict]:
    """Paragraphs packed up to ~CHUNK characters; each chunk keeps its document's title and id."""
    parts, cur = [], ""
    for para in [p.strip() for p in re.split(r"\n\s*\n|\n", doc["text"]) if p.strip()]:
        if cur and len(cur) + len(para) > CHUNK:
            parts.append(cur)
            cur = ""
        cur = f"{cur}\n{para}".strip()
    if cur:
        parts.append(cur)
    return [{"id": f"{doc['source']}:{doc['id']}:{i}", "source": doc["source"], "label": doc["label"], "doc": str(doc["id"]),
             "title": doc["title"], "text": p} for i, p in enumerate(parts)]


def build(sie, docs: list[dict], trace: list) -> dict:
    """The graph: chunks, entities per chunk, chunk-chunk edges."""
    cs = [c for d in docs for c in chunks(d)]
    ents: list[set[str]] = [set() for _ in cs]
    t0 = time.perf_counter()
    found = sie.safe(sie.entities_many, [c["title"] + ". " + c["text"] for c in cs], LABELS, 0.5, default=None) if cs else None
    trace.append({"step": "policy entities", "model": sie.models.get("entities"), "ms": round((time.perf_counter() - t0) * 1000),
                  "result": f"{len(cs)} chunks" if found is not None else "SIE off: title matches only"})
    titles = {_norm(c["title"]) for c in cs if len(c["title"]) >= 4}
    for i, c in enumerate(cs):
        for e in (found[i] if found else []):
            if len(e.get("text", "")) >= 3:
                ents[i].add(e["text"].lower())
        low = _norm(c["text"])
        ents[i] |= {t for t in titles if t in low or t == _norm(c["title"])}
    edges = set()
    for i in range(len(cs)):
        for j in range(i + 1, len(cs)):
            if len(ents[i] & ents[j]) >= 2 or _norm(cs[j]["title"]) in _norm(cs[i]["text"]) or \
                    _norm(cs[i]["title"]) in _norm(cs[j]["text"]):
                edges.add((i, j))
    return {"chunks": cs, "entities": [sorted(e) for e in ents], "edges": sorted(edges)}


def keyword_scores(q: str, cs: list[dict]) -> list[float]:
    """BM25-ish over title + text (the SIE-off ranking and the lexical half of the seeds)."""
    docs = [_words(c["title"] + " " + c["text"]) for c in cs]
    n, avg = len(docs), (sum(map(len, docs)) / len(docs)) if docs else 1
    df = Counter(w for d in docs for w in set(d))
    out = []
    for d in docs:
        tf = Counter(d)
        out.append(sum(math.log(1 + (n - df[w] + 0.5) / (df[w] + 0.5)) * tf[w] * 2.2 / (tf[w] + 1.2 * (0.25 + 0.75 * len(d) / avg))
                       for w in set(_words(q)) if w in tf))
    return out


def retrieve(sie, graph: dict, q: str, trace: list) -> tuple[list[dict], bool]:
    """(context chunks, whether models ranked them)."""
    cs = graph["chunks"]
    if not cs:
        return [], False
    kw = keyword_scores(q, cs)
    top = max(kw) or 1.0
    t0 = time.perf_counter()
    vecs = sie.safe(sie.encode, [q], True, default=None)
    docv = sie.safe(sie.encode, [c["title"] + ". " + c["text"] for c in cs], False, default=None) if vecs is not None else None
    models = docv is not None
    if models:
        dense = (docv @ vecs[0]).tolist()
        score = [d + 0.3 * k / top for d, k in zip(dense, kw)]
    else:
        score = kw
    trace.append({"step": "policy seeds", "model": sie.models.get("embed") if models else None,
                  "ms": round((time.perf_counter() - t0) * 1000), "how": "dense + keyword" if models else "SIE off: keyword (BM25) only"})
    seeds = [i for i in sorted(range(len(cs)), key=lambda i: -score[i])[:SEEDS] if score[i] > 0]
    pool = list(seeds)
    for a, b in graph["edges"]:  # one hop through shared entities / cited titles
        for x, y in ((a, b), (b, a)):
            if x in seeds and y not in pool:
                pool.append(y)
    trace.append({"step": "graph expand", "result": f"{len(seeds)} seeds -> {len(pool)} chunks"})
    if models and pool:
        t0 = time.perf_counter()
        rr = sie.safe(sie.rerank, q, [cs[i]["title"] + ". " + cs[i]["text"] for i in pool], default=None)
        trace.append({"step": "policy rerank", "model": sie.models.get("rerank"), "ms": round((time.perf_counter() - t0) * 1000),
                      "result": "ranked" if rr else "SIE off: kept seed order"})
        if rr:
            pool = [i for _, i in sorted(zip(rr, pool), key=lambda x: -x[0])]
    return [cs[i] for i in pool[:CONTEXT]], models


def verify(answer: str, ctx: list[dict]) -> str | None:
    """Why the answer can't be kept, or None. Citations must be in context; numbers must be in a cited chunk."""
    cited = {int(n) for n in re.findall(r"\[(\d+)\]", answer)}
    if not cited:
        return "no citation"
    if any(n < 1 or n > len(ctx) for n in cited):
        return "cites a passage that wasn't given"
    allowed = set().union(*(_numbers(ctx[n - 1]["title"] + " " + ctx[n - 1]["text"]) for n in cited))
    bad = [x for x in _numbers(re.sub(r"\[\d+\]", "", answer)) if not any(abs(x - a) < 0.006 for a in allowed)]
    return f"number {bad[0]:g} is not in the cited passages" if bad else None


def generate(sie, q: str, ctx: list[dict], trace: list) -> str | None:
    if not ctx or not sie.gen_ready():
        trace.append({"step": "policy answer", "result": "no generation: " + ("no passages" if not ctx else "SIE off")})
        return None
    passages = "\n\n".join(f"[{i}] {c['title']} ({c['label']}): {c['text']}" for i, c in enumerate(ctx, 1))
    t0 = time.perf_counter()
    text = sie.safe(sie.chat_text, "You answer questions about company policies using ONLY the numbered passages. "
                    "Cite every sentence with [n]. Copy numbers exactly. If the passages don't answer it, reply exactly: "
                    f"\"{NOT_FOUND}\". One to three sentences.", f"Passages:\n{passages}\n\nQuestion: {q}", 200, default=None)
    trace.append({"step": "policy answer", "model": sie.models.get("llm"), "ms": round((time.perf_counter() - t0) * 1000),
                  "result": "written" if text else "SIE off or empty"})
    return text


def answer(sie, graph: dict, q: str) -> dict:
    trace: list = []
    ctx, _ = retrieve(sie, graph, q, trace)
    text = generate(sie, q, ctx, trace)
    refused = bool(text) and NOT_FOUND in text.lower()
    if text and not refused and (why := verify(text, ctx)):
        trace.append({"step": "verify", "result": f"answer dropped: {why}"})
        text = None
    elif text and not refused:
        trace.append({"step": "verify", "result": "every citation and number checked"})
    cites = [{k: c[k] for k in ("source", "label", "title", "text", "id")} for c in ctx]
    return {"answer": NOT_FOUND if refused else text, "found": not refused and bool(ctx), "citations": [] if refused else cites,
            "trace": trace}


class Policies:
    def __init__(self, service):
        self.svc = service
        self._cache: dict[str, dict] = {}  # content hash -> graph (rebuilt only when the documents change)

    def docs(self, who: Who) -> list[dict]:
        out = []
        for s in self.svc.knowledge.sources(who):  # read in full only: never partner or row-scoped
            meta = s["meta"]
            for t in meta.get("shared", []):
                if not POLICY_NAME.search(f"{s['label']} {t}"):  # reviews and descriptions are long text but not policy
                    continue
                # withheld columns never; masked ones are read through run_plan, which masks their personal spans (rule 3)
                cols = [c["name"] for c in meta["tables"].get(t, []) if c["name"] not in set(meta.get("pii", {}).get(t, []))]
                texts = [c["name"] for c in meta["tables"].get(t, []) if c["name"] in cols and ("char" in c["type"] or c["type"] == "text")]
                if not texts:
                    continue
                try:
                    rows = self.svc.run_plan(who, s["id"], {"table": t, "columns": cols, "limit": 500})["rows"]
                except Exception:  # noqa: BLE001 - a source that's down or refuses: no policies from it
                    continue
                avg = {c: sum(len(str(r.get(c) or "")) for r in rows) / max(1, len(rows)) for c in texts if c in cols}
                body = max(avg, key=avg.get, default=None)
                if not body or avg[body] < LONG_TEXT:
                    continue
                title = next((c for c in ("title", "name", "heading", "subject") if c in cols), None)
                key = next((c for c in cols if c == "id" or c.endswith("_id")), None)
                for n, r in enumerate(rows):
                    out.append({"source": s["id"], "label": f"{s['label']} · {t.split('.')[-1]}", "id": r.get(key, n) if key else n,
                                "title": str(r.get(title) or f"Row {n + 1}") if title else f"Row {n + 1}", "text": str(r.get(body) or "")})
        return out

    def graph(self, who: Who, trace: list | None = None) -> dict:
        docs = self.docs(who)
        h = hashlib.sha256(repr(sorted((d["source"], str(d["id"]), d["title"], d["text"]) for d in docs)).encode()).hexdigest()
        if h not in self._cache:
            self._cache[h] = build(self.svc.sie, docs, trace if trace is not None else [])
            while len(self._cache) > 20:
                self._cache.pop(next(iter(self._cache)))
        return self._cache[h]

    def ask(self, who: Who, question: str) -> dict:
        q = str(question or "").strip()[:500]
        if not q:
            return {"answer": None, "found": False, "citations": [], "trace": [], "message": "Ask a question about a policy."}
        g = self.graph(who)
        if not g["chunks"]:
            return {"answer": None, "found": False, "citations": [], "trace": [], "message": "No policy documents you can read in full."}
        return answer(self.svc.sie, g, q)

    def overview(self, who: Who) -> dict:
        g = self.graph(who)
        ents = Counter(e for es in g["entities"] for e in es)
        return {"chunks": len(g["chunks"]), "documents": len({(c["source"], c["doc"]) for c in g["chunks"]}),
                "sources": sorted({c["label"] for c in g["chunks"]}), "entities": len(ents), "edges": len(g["edges"]),
                "top_entities": [{"name": e, "chunks": n} for e, n in ents.most_common(12)]}
