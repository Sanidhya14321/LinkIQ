"""Superlinked SIE: the small models behind LinkIQ, all running on your own machine.

    encode   sentence-transformers/all-MiniLM-L6-v2          dense vectors (query vs document mode)
    encode   ibm-granite/granite-embedding-30m-sparse        sparse lexical vectors (hybrid search)
    encode   ibm-granite/granite-embedding-97m-multilingual-r2   questions in other languages
    score    cross-encoder/ms-marco-MiniLM-L-6-v2            rerank tables, search hits, suggestions, clarifications
    extract  urchade/gliner_multi-v2.1                       entities in questions
    extract  knowledgator/gliner-pii-small-v1.0              personal data in values and free text
    extract  fastino/gliner2-base-v1                         question slots (structured extraction planner)
    extract  knowledgator/gliclass-base-v1.0                 intent guard, column types, text labels
    chat     Qwen/Qwen3.5-4B                                 JSON plans (tool calling), verified insights

Encode/score/extract run on the main SIE server (default 127.0.0.1:8080). On Apple Silicon generation runs as a second
SIE process with the MLX backend (127.0.0.1:8081). Every call has a timeout and a fallback, and is timed (Models page).
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections import defaultdict, deque

import httpx
import numpy as np

log = logging.getLogger("linkiq.sie")

MODELS = {
    "embed": os.environ.get("LINKIQ_EMBED_MODEL", "sentence-transformers/all-MiniLM-L6-v2"),
    "sparse": os.environ.get("LINKIQ_SPARSE_MODEL", "ibm-granite/granite-embedding-30m-sparse"),
    "multilingual": os.environ.get("LINKIQ_MULTILINGUAL_MODEL", "ibm-granite/granite-embedding-97m-multilingual-r2"),
    "rerank": os.environ.get("LINKIQ_RERANK_MODEL", "cross-encoder/ms-marco-MiniLM-L-6-v2"),
    "entities": os.environ.get("LINKIQ_NER_MODEL", "urchade/gliner_multi-v2.1"),
    "pii": os.environ.get("LINKIQ_PII_MODEL", "knowledgator/gliner-pii-small-v1.0"),
    "slots": os.environ.get("LINKIQ_SLOTS_MODEL", "fastino/gliner2-base-v1"),
    "classify": os.environ.get("LINKIQ_CLASSIFY_MODEL", "knowledgator/gliclass-base-v1.0"),
    "types": os.environ.get("LINKIQ_TYPES_MODEL", "knowledgator/gliclass-modern-large-v3.0"),
    "llm": os.environ.get("LINKIQ_LLM", "Qwen/Qwen3.5-4B"),
}
# Kept for older imports.
EMBED, RERANK, NER, CLASSIFY, LLM = (MODELS[k] for k in ("embed", "rerank", "entities", "classify", "llm"))
ROLES = {"embed": "Routing, value/column matching, search (dense)", "sparse": "Search by exact words (sparse)",
         "multilingual": "Questions in other languages", "rerank": "Reranking", "entities": "Entities in questions",
         "pii": "Personal data detection and masking", "slots": "Question slots (structured extraction)",
         "classify": "Intent guard (fast)", "types": "Column types and text labels (zero-shot)", "llm": "Plans and insights (generation)"}
PERSONAL_LABELS = ["email", "phone number", "person", "street address", "credit card number", "iban", "passport number",
                   "ip address", "date of birth"]


class SIE:
    def __init__(self, url: str | None = None, gen_url: str | None = None):
        self.url = (url or os.environ.get("LINKIQ_SIE_URL", "http://127.0.0.1:8080")).rstrip("/")
        self.gen_url = (gen_url or os.environ.get("LINKIQ_SIE_GEN_URL", "http://127.0.0.1:8081")).rstrip("/")
        self.http = httpx.Client(timeout=httpx.Timeout(60.0, connect=2.0), headers={"Accept": "application/json"})
        self.models = dict(MODELS)
        self._ready: dict[str, tuple[float, bool]] = {}
        self._lock = threading.Lock()
        self.stats = defaultdict(int)
        self.timings: dict[str, deque] = defaultdict(lambda: deque(maxlen=500))
        self.broken: dict[str, str] = {}  # model -> last error (e.g. not offered by this server)

    # --- health ---------------------------------------------------------------------------------------------------
    def _up(self, base: str) -> bool:
        with self._lock:
            hit = self._ready.get(base)
            if hit and time.monotonic() - hit[0] < 15:
                return hit[1]
        try:
            ok = self.http.get(f"{base}/readyz", timeout=1.5).text.strip() == "ok"
        except httpx.HTTPError:
            ok = False
        with self._lock:
            self._ready[base] = (time.monotonic(), ok)
        return ok

    def ready(self) -> bool:
        return self._up(self.url)

    def gen_ready(self) -> bool:
        return self._up(self.gen_url)

    def status(self) -> dict:
        return {"server": self.url, "up": self.ready(), "generation": self.gen_url, "generation_up": self.gen_ready(),
                "models": dict(self.models), "calls": dict(self.stats)}

    def latency(self) -> dict:
        out = {}
        for key, ms in self.timings.items():
            arr = np.array(ms)
            out[key] = {"calls": len(arr), "p50": round(float(np.percentile(arr, 50)), 1),
                        "p95": round(float(np.percentile(arr, 95)), 1)}
        return out

    def catalogue(self) -> list[dict]:
        r = self.http.get(f"{self.url}/v1/models", timeout=5)
        r.raise_for_status()
        data = r.json()
        items = data.get("data") or data.get("models") or data
        return [{"name": m.get("id") or m.get("name"), "outputs": m.get("outputs") or [], "loaded": bool(m.get("loaded"))}
                for m in items if isinstance(m, dict)]

    def set_model(self, role: str, model: str) -> None:
        if role not in self.models:
            raise KeyError(role)
        self.models[role] = model
        self.broken.pop(model, None)

    def _post(self, base: str, path: str, body: dict, kind: str, timeout: float = 60.0) -> dict:
        started = time.perf_counter()
        for attempt in range(3):
            r = self.http.post(f"{base}{path}", json=body, timeout=timeout)
            if r.status_code == 503 and attempt < 2:  # model still loading
                time.sleep(min(float(r.headers.get("Retry-After", "2")), 5))
                continue
            break
        if r.status_code >= 400:
            self.stats["errors"] += 1
            if r.status_code in (400, 404, 422, 502):
                self.broken[path.rsplit("/v1/", 1)[-1]] = r.text[:200]
        r.raise_for_status()
        self.stats[kind] += 1
        self.timings[kind].append((time.perf_counter() - started) * 1000)
        return r.json()

    # --- primitives -----------------------------------------------------------------------------------------------
    def encode(self, texts: list[str], is_query: bool | None = None, model: str | None = None) -> np.ndarray:
        """Unit-length dense vectors. is_query=True for questions, False/None for the things searched."""
        body: dict = {"items": [{"id": str(i), "text": t[:2000]} for i, t in enumerate(texts)]}
        if is_query is not None:
            body["params"] = {"options": {"is_query": is_query}}
        out = self._post(self.url, f"/v1/encode/{model or self.models['embed']}", body, "encode")
        vecs = np.array([it["dense"]["values"] for it in out["items"]], dtype=np.float32)
        return vecs / np.maximum(np.linalg.norm(vecs, axis=1, keepdims=True), 1e-9)

    def sparse(self, texts: list[str], is_query: bool | None = None) -> list[dict[int, float]]:
        """Sparse lexical vectors as {token id: weight}."""
        body: dict = {"items": [{"id": str(i), "text": t[:2000]} for i, t in enumerate(texts)],
                      "params": {"output_types": ["sparse"]}}
        if is_query is not None:
            body["params"]["options"] = {"is_query": is_query}
        out = self._post(self.url, f"/v1/encode/{self.models['sparse']}", body, "sparse", timeout=180)
        result = []
        for it in out["items"]:
            sp = it["sparse"]
            idx, val = sp["indices"], sp["values"]
            idx = idx.get("values", idx) if isinstance(idx, dict) else idx
            val = val.get("values", val) if isinstance(val, dict) else val
            result.append({int(i): float(v) for i, v in zip(idx, val)})
        return result

    def rerank(self, query: str, docs: list[str]) -> list[float]:
        out = self._post(self.url, f"/v1/score/{self.models['rerank']}",
                         {"query": {"text": query}, "items": [{"id": str(i), "text": d[:2000]} for i, d in enumerate(docs)]},
                         "score")
        scores = [0.0] * len(docs)
        for s in out["scores"]:
            scores[int(s["item_id"])] = float(s["score"])
        return scores

    def entities(self, text: str, labels: list[str], threshold: float = 0.4, model: str | None = None) -> list[dict]:
        return self.entities_many([text], labels, threshold, model)[0]

    def entities_many(self, texts: list[str], labels: list[str], threshold: float = 0.4, model: str | None = None) -> list[list[dict]]:
        out = self._post(self.url, f"/v1/extract/{model or self.models['entities']}",
                         {"items": [{"id": str(i), "text": t[:2000]} for i, t in enumerate(texts)], "params": {"labels": labels}},
                         "extract")
        return [[e for e in it.get("entities", []) if e.get("score", 1) >= threshold] for it in out["items"]]

    def classify(self, text: str, labels: list[str]) -> list[tuple[str, float]]:
        return self.classify_many([text], labels)[0]

    def classify_many(self, texts: list[str], labels: list[str], model: str | None = None) -> list[list[tuple[str, float]]]:
        out = self._post(self.url, f"/v1/extract/{model or self.models['classify']}",
                         {"items": [{"id": str(i), "text": t[:2000]} for i, t in enumerate(texts)], "params": {"labels": labels}},
                         "extract")
        return [sorted(((c["label"], float(c["score"])) for c in it.get("classifications", [])), key=lambda x: -x[1])
                for it in out["items"]]

    def structured(self, text: str, schema: dict) -> dict:
        """Structured extraction (GLiNER2): fields of a schema filled from the text."""
        out = self._post(self.url, f"/v1/extract/{self.models['slots']}",
                         {"items": [{"id": "q", "text": text[:2000]}], "params": {"output_schema": schema}}, "extract")
        return out["items"][0]

    def _chat(self, messages: list[dict], max_tokens: int, tools: list | None = None) -> dict | None:
        if not self.gen_ready():
            return None
        body = {"model": self.models["llm"], "max_tokens": max_tokens, "temperature": 0, "messages": messages}
        if tools:
            body["tools"] = tools
        try:
            out = self._post(self.gen_url, "/v1/chat/completions", body, "chat", timeout=180)
        except httpx.HTTPError as exc:
            log.warning("sie chat failed: %s", exc)
            return None
        return out["choices"][0]["message"]

    def chat_json(self, system: str, user: str, schema: dict, max_tokens: int = 400) -> dict | None:
        """A JSON object from the small LLM. The local MLX backend has no response_format, so the plan comes back as
        the arguments of a tool call (SIE doesn't validate them; query.py does)."""
        msg = self._chat([{"role": "system", "content": system + " /no_think"}, {"role": "user", "content": user}], max_tokens,
                         [{"type": "function", "function": {"name": "run_query", "description": "Run the query plan.",
                                                            "parameters": schema}}])
        if msg is None:
            return None
        for call in msg.get("tool_calls") or []:
            args = call.get("function", {}).get("arguments")
            try:
                return json.loads(args) if isinstance(args, str) else args
            except ValueError:
                pass
        text = (msg.get("content") or "").split("</think>")[-1].strip()
        start, end = text.find("{"), text.rfind("}")
        try:
            return json.loads(text[start:end + 1]) if start >= 0 else None
        except ValueError:
            return None

    def chat_tool(self, system: str, user: str, tools: list[dict], max_tokens: int = 400) -> dict | None:
        """{"name", "arguments"} of the one tool the small LLM chose, or None. `tools`: [{name, description, parameters}]."""
        try:
            msg = self._chat([{"role": "system", "content": system + " /no_think"}, {"role": "user", "content": user}], max_tokens,
                             [{"type": "function", "function": t} for t in tools])
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            log.warning("sie chat failed: %s", exc)
            return None
        if not msg:
            return None
        for call in msg.get("tool_calls") or []:
            fn = call.get("function") or {}
            args = fn.get("arguments")
            try:
                args = json.loads(args) if isinstance(args, str) else (args or {})
            except ValueError:
                continue
            if fn.get("name"):
                return {"name": fn["name"], "arguments": args}
        return None

    def chat_text(self, system: str, user: str, max_tokens: int = 120) -> str | None:
        msg = self._chat([{"role": "system", "content": system + " /no_think"}, {"role": "user", "content": user}], max_tokens)
        if not msg:
            return None
        return (msg.get("content") or "").split("</think>")[-1].strip() or None

    # --- helpers ----------------------------------------------------------------------------------------------------
    def looks_personal(self, samples: list[str]) -> bool:
        """Do most sample values contain personal data? (GLiNER PII model on the values themselves.)"""
        try:
            found = self.entities_many(samples, PERSONAL_LABELS, threshold=0.6, model=self.models["pii"])
        except httpx.HTTPError:
            return False
        return sum(1 for f in found if f) >= max(2, len(samples) * 0.6)

    def safe(self, fn, *args, default=None, **kw):
        """Call a primitive; on any SIE problem return `default` (callers fall back to rules)."""
        if not self.ready():
            return default
        try:
            return fn(*args, **kw)
        except (httpx.HTTPError, KeyError, ValueError, IndexError, TypeError) as exc:
            self.stats["errors"] += 1
            log.warning("sie call failed: %s", exc)
            return default
