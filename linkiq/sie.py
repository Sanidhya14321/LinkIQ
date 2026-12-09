"""Superlinked SIE: the small models behind LinkIQ, all running on your own machine.

    encode    sentence-transformers/all-MiniLM-L6-v2      table routing, value matching (384-d vectors)
    score     cross-encoder/ms-marco-MiniLM-L-6-v2        rerank candidate tables for a question
    extract   urchade/gliner_multi-v2.1                   entities in questions; personal data in sample values
    extract   knowledgator/gliclass-base-v1.0             intent guard: read / change data / personal data
    chat      Qwen/Qwen3.5-4B (LINKIQ_LLM)            JSON plans when the rules can't decide

Encode/score/extract run on the main SIE server (default http://127.0.0.1:8080). On Apple Silicon generation runs
as a second SIE process with the MLX backend (default http://127.0.0.1:8081). Every call has a timeout and a
fallback: if SIE is down LinkIQ still answers with its deterministic rules, and says so.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time

import httpx
import numpy as np

log = logging.getLogger("linkiq.sie")

EMBED = os.environ.get("LINKIQ_EMBED_MODEL", "sentence-transformers/all-MiniLM-L6-v2")
RERANK = os.environ.get("LINKIQ_RERANK_MODEL", "cross-encoder/ms-marco-MiniLM-L-6-v2")
NER = os.environ.get("LINKIQ_NER_MODEL", "urchade/gliner_multi-v2.1")
CLASSIFY = os.environ.get("LINKIQ_CLASSIFY_MODEL", "knowledgator/gliclass-base-v1.0")
LLM = os.environ.get("LINKIQ_LLM", "Qwen/Qwen3.5-4B")

PERSONAL_LABELS = ["email address", "phone number", "person name", "street address"]


class SIE:
    def __init__(self, url: str | None = None, gen_url: str | None = None):
        self.url = (url or os.environ.get("LINKIQ_SIE_URL", "http://127.0.0.1:8080")).rstrip("/")
        self.gen_url = (gen_url or os.environ.get("LINKIQ_SIE_GEN_URL", "http://127.0.0.1:8081")).rstrip("/")
        self.http = httpx.Client(timeout=httpx.Timeout(60.0, connect=2.0), headers={"Accept": "application/json"})
        self._ready: dict[str, tuple[float, bool]] = {}
        self._lock = threading.Lock()
        self.stats = {"encode": 0, "score": 0, "extract": 0, "chat": 0, "errors": 0}

    # --- health -----------------------------------------------------------------------------------------------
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
                "models": {"embed": EMBED, "rerank": RERANK, "entities": NER, "intent": CLASSIFY, "llm": LLM},
                "calls": dict(self.stats)}

    def _post(self, base: str, path: str, body: dict, timeout: float = 60.0) -> dict:
        for attempt in range(3):
            r = self.http.post(f"{base}{path}", json=body, timeout=timeout)
            if r.status_code == 503 and attempt < 2:  # model still loading
                time.sleep(min(float(r.headers.get("Retry-After", "2")), 5))
                continue
            r.raise_for_status()
            return r.json()
        r.raise_for_status()
        return {}

    @staticmethod
    def _path(model: str) -> str:
        return model  # encode/score/extract take the plain name; only /v1/generate needs "__"

    # --- primitives ---------------------------------------------------------------------------------------------
    def encode(self, texts: list[str]) -> np.ndarray:
        """Unit-length dense vectors, one row per text."""
        out = self._post(self.url, f"/v1/encode/{self._path(EMBED)}",
                         {"items": [{"id": str(i), "text": t[:2000]} for i, t in enumerate(texts)]})
        self.stats["encode"] += 1
        vecs = np.array([it["dense"]["values"] for it in out["items"]], dtype=np.float32)
        return vecs / np.maximum(np.linalg.norm(vecs, axis=1, keepdims=True), 1e-9)

    def rerank(self, query: str, docs: list[str]) -> list[float]:
        out = self._post(self.url, f"/v1/score/{self._path(RERANK)}",
                         {"query": {"text": query}, "items": [{"id": str(i), "text": d[:2000]} for i, d in enumerate(docs)]})
        self.stats["score"] += 1
        scores = [0.0] * len(docs)
        for s in out["scores"]:
            scores[int(s["item_id"])] = float(s["score"])
        return scores

    def entities(self, text: str, labels: list[str], threshold: float = 0.4) -> list[dict]:
        out = self._post(self.url, f"/v1/extract/{self._path(NER)}",
                         {"items": [{"id": "q", "text": text[:2000]}], "params": {"labels": labels}})
        self.stats["extract"] += 1
        return [e for e in out["items"][0].get("entities", []) if e.get("score", 1) >= threshold]

    def classify(self, text: str, labels: list[str]) -> list[tuple[str, float]]:
        out = self._post(self.url, f"/v1/extract/{self._path(CLASSIFY)}",
                         {"items": [{"id": "q", "text": text[:2000]}], "params": {"labels": labels}})
        self.stats["extract"] += 1
        found = [(c["label"], float(c["score"])) for c in out["items"][0].get("classifications", [])]
        return sorted(found, key=lambda x: -x[1])

    def chat_json(self, system: str, user: str, schema: dict, max_tokens: int = 400) -> dict | None:
        """A JSON object from the small LLM, constrained by a JSON schema. None if generation isn't available."""
        if not self.gen_ready():
            return None
        # The local MLX backend has no response_format, so the plan comes back as the arguments of a tool call
        # (SIE doesn't validate them; query.py does). If the model answers in text instead, parse that.
        body = {"model": LLM, "max_tokens": max_tokens, "temperature": 0,
                "messages": [{"role": "system", "content": system + " /no_think"}, {"role": "user", "content": user}],
                "tools": [{"type": "function", "function": {"name": "run_query", "description": "Run the query plan.",
                                                             "parameters": schema}}]}
        try:
            out = self._post(self.gen_url, "/v1/chat/completions", body, timeout=180)
        except httpx.HTTPError as exc:
            self.stats["errors"] += 1
            log.warning("sie chat failed: %s", exc)
            return None
        self.stats["chat"] += 1
        msg = out["choices"][0]["message"]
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

    # --- helpers built on the primitives -----------------------------------------------------------------------
    def looks_personal(self, samples: list[str]) -> bool:
        """Do most sample values look like emails, phones, names or addresses? (GLiNER on the values themselves.)"""
        try:
            hits = sum(1 for s in samples if self.entities(s, PERSONAL_LABELS, threshold=0.6))
        except httpx.HTTPError:
            return False
        return hits >= max(2, len(samples) * 0.6)

    def safe(self, fn, *args, default=None, **kw):
        """Call a primitive; on any SIE problem return `default` (callers fall back to rules)."""
        if not self.ready():
            return default
        try:
            return fn(*args, **kw)
        except (httpx.HTTPError, KeyError, ValueError, IndexError) as exc:
            self.stats["errors"] += 1
            log.warning("sie call failed: %s", exc)
            return default
