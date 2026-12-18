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

Two ways to run the models:
  * Superlinked SIE Cloud (hosted): set LINKIQ_SIE_API_KEY (or SIE_API_KEY). Every call goes to
    https://api.superlinked.com with the key as a Bearer token, so nothing is downloaded or run on this machine.
  * Local: encode/score/extract on one SIE server (default 127.0.0.1:8080); on Apple Silicon generation runs as a
    second SIE process with the MLX backend (127.0.0.1:8081).
Every call has a timeout and a fallback, and is timed (Models page).
"""
from __future__ import annotations

import base64
import contextvars
import json
import logging
import os
import re
import threading
import time
from collections import OrderedDict, defaultdict, deque

import httpx
import numpy as np

log = logging.getLogger("linkiq.sie")

LOCAL_MODELS = {
    "embed": "sentence-transformers/all-MiniLM-L6-v2",
    "sparse": "ibm-granite/granite-embedding-30m-sparse",
    "multilingual": "ibm-granite/granite-embedding-97m-multilingual-r2",
    "rerank": "cross-encoder/ms-marco-MiniLM-L-6-v2",
    "entities": "urchade/gliner_multi-v2.1",
    "pii": "knowledgator/gliner-pii-small-v1.0",
    "slots": "fastino/gliner2-base-v1",
    "classify": "knowledgator/gliclass-base-v1.0",
    "types": "knowledgator/gliclass-modern-large-v3.0",
    "llm": "Qwen/Qwen3.5-4B",
    "guard": "",  # no guard model on the local generation server by default: rules only (LINKIQ_GUARD_MODEL to add one)
    "speech": "openai/whisper-large-v3-turbo",  # F42 voice notes; only if the local server offers it, else "please type"
    "decide": "",  # no decision model locally by default: column labels (F40) use "classify" (LINKIQ_DECIDE_MODEL to add one)
    "document": "docling",  # F41: PDFs and page images to tables (not probed on a local server)
}
# SIE Cloud (api.superlinked.com) offers a different catalogue; each was probed with a 1-item call (make check-cloud).
CLOUD_MODELS = {
    "embed": "BAAI/bge-m3",                              # multilingual dense, 1024-d
    "sparse": "prithivida/Splade_PP_en_v2",
    "multilingual": "BAAI/bge-m3",
    "rerank": "Qwen/Qwen3-Reranker-0.6B",
    "entities": "urchade/gliner_multi-v2.1",
    "pii": "urchade/gliner_multi_pii-v1",
    "slots": "fastino/gliner2-base-v1",                  # output_schema returns 500 on the cloud today: falls to the LLM
    "classify": "knowledgator/gliclass-instruct-large-v1.0",
    "types": "knowledgator/gliclass-instruct-large-v1.0",
    "llm": "Qwen/Qwen3.5-4B",
    "guard": "Qwen/Qwen3Guard-Gen-4B",                   # question guardrail: jailbreaks, violence, illegal acts...
    "speech": "openai/whisper-large-v3-turbo",           # F42: voice notes (OGG/Opus probed via /v1/extract)
    "decide": "fastino/GLiNER2.5-Decide",                # F40 column labels: POST /v1/decisions, one text per call
    "document": "docling",                               # F41: PDF/PNG/JPEG -> DoclingDocument JSON; `docling:ocr` for scans
}
ENV = {"embed": "LINKIQ_EMBED_MODEL", "sparse": "LINKIQ_SPARSE_MODEL", "multilingual": "LINKIQ_MULTILINGUAL_MODEL",
       "rerank": "LINKIQ_RERANK_MODEL", "entities": "LINKIQ_NER_MODEL", "pii": "LINKIQ_PII_MODEL",
       "slots": "LINKIQ_SLOTS_MODEL", "classify": "LINKIQ_CLASSIFY_MODEL", "types": "LINKIQ_TYPES_MODEL", "llm": "LINKIQ_LLM",
       "guard": "LINKIQ_GUARD_MODEL", "speech": "LINKIQ_SPEECH_MODEL", "decide": "LINKIQ_DECIDE_MODEL", "document": "LINKIQ_DOCUMENT_MODEL"}


def default_models(cloud: bool) -> dict:
    """Per role: the env override, else the default for where the models run."""
    base = CLOUD_MODELS if cloud else LOCAL_MODELS
    return {role: os.environ.get(ENV[role]) or model for role, model in base.items()}


MODELS = default_models(bool((os.environ.get("LINKIQ_SIE_API_KEY") or os.environ.get("SIE_API_KEY") or "").strip()))
# Kept for older imports.
EMBED, RERANK, NER, CLASSIFY, LLM = (MODELS[k] for k in ("embed", "rerank", "entities", "classify", "llm"))
ROLES = {"guard": "Guardrail on questions (jailbreaks, harmful requests)", "embed": "Routing, value/column matching, search (dense)", "sparse": "Search by exact words (sparse)",
         "multilingual": "Questions in other languages", "rerank": "Reranking", "entities": "Entities in questions",
         "pii": "Personal data detection and masking", "slots": "Question slots (structured extraction)",
         "classify": "Intent guard (fast)", "types": "Column types and text labels (zero-shot)", "llm": "Plans and insights (generation)",
         "speech": "Voice questions (speech to text)", "decide": "Labels over text columns (F40)", "document": "Tables from PDFs and scans (F41)"}
PERSONAL_LABELS = ["email", "phone number", "person", "street address", "credit card number", "iban", "passport number",
                   "ip address", "date of birth"]


CLOUD_URL = "https://api.superlinked.com"
# What one SIE Cloud credit costs. A $20 account starts at 2,000,000 credits; override if your plan differs.
CREDIT_USD = float(os.environ.get("LINKIQ_SIE_CREDIT_USD", "0.00001"))
# Which LinkIQ feature a call belongs to (set per request from its route, or by background jobs), and a per-request
# running total so each response can say what it cost.
FEATURE: contextvars.ContextVar[str] = contextvars.ContextVar("sie_feature", default="other")
SPENT: contextvars.ContextVar[list | None] = contextvars.ContextVar("sie_spent", default=None)
# F38: while a decision is being recorded, each SIE call appends (model, kind, start epoch, ms) here.
CALLS: contextvars.ContextVar[list | None] = contextvars.ContextVar("sie_calls", default=None)


def charged(r: httpx.Response, body: dict | None) -> float:
    """Credits SIE Cloud charged for one call: the settled body value, else the debited header. 0 locally."""
    usage = (body or {}).get("usage") if isinstance(body, dict) else None
    for v in ((usage or {}).get("credits_charged_decimal"), (usage or {}).get("credits_charged"),
              r.headers.get("x-sie-credits-debited-decimal"), r.headers.get("x-sie-credits-debited")):
        try:
            if v is not None:
                return float(v)
        except (TypeError, ValueError):
            continue
    return 0.0
CLOUD_WAIT = 90.0  # seconds a hosted call may wait for a model to scale up from zero
TERMINAL = {402: "out of credits or over the key's spend limit", 401: "the API key was refused",
            403: "the account or key cannot use this model"}


def _api_key() -> str:
    return (os.environ.get("LINKIQ_SIE_API_KEY") or os.environ.get("SIE_API_KEY") or "").strip()


class SIE:
    def __init__(self, url: str | None = None, gen_url: str | None = None, api_key: str | None = None):
        self.api_key = _api_key() if api_key is None else api_key
        self.cloud = bool(self.api_key)
        default = CLOUD_URL if self.cloud else "http://127.0.0.1:8080"
        self.url = (url or os.environ.get("LINKIQ_SIE_URL") or default).rstrip("/")
        self.gen_url = (gen_url or os.environ.get("LINKIQ_SIE_GEN_URL")
                        or (self.url if self.cloud else "http://127.0.0.1:8081")).rstrip("/")
        headers = {"Accept": "application/json"}
        # Hosted calls may cross the internet and wait for a cold model: allow a longer connect.
        self.http = httpx.Client(timeout=httpx.Timeout(60.0, connect=10.0 if self.cloud else 2.0), headers=headers,
                                 follow_redirects=False)
        self.account_error: str | None = None  # set when the hosted account refuses (credits, key)
        self.models = default_models(self.cloud)
        self._ready: dict[str, tuple[float, bool]] = {}
        self._seen_ok: dict[str, float] = {}
        self._lock = threading.Lock()
        self.stats = defaultdict(int)
        self.timings: dict[str, deque] = defaultdict(lambda: deque(maxlen=500))
        self.broken: dict[str, str] = {}  # model -> last error (e.g. not offered by this server)
        # Metering: credits and calls per feature and per model (SIE Cloud reports the charge on every response).
        self.meter: dict[tuple[str, str], list] = defaultdict(lambda: [0, 0.0, 0.0])  # (feature, model) -> calls, credits, ms
        # Embeddings and rerank scores are deterministic per model: repeated texts (a question routed, then matched
        # against examples; a self-test re-run) are served from memory, so they cost no call and no credit.
        self._enc_cache: OrderedDict[tuple, np.ndarray] = OrderedDict()
        self._score_cache: OrderedDict[tuple, list[float]] = OrderedDict()
        self.cache_hits = 0
        self.budget = None  # F37: budgets.Budgets; when over() for this request's scope, SIE counts as unreachable

    def _closed(self) -> bool:
        return self.budget is not None and self.budget.over()

    def _gate(self) -> None:
        if self._closed():  # the same error as an unreachable server, so every caller takes its SIE-off path
            raise httpx.ConnectError("daily budget reached")

    def _auth(self, base: str) -> dict:
        """The key goes only to the configured SIE origin, never to another server."""
        return {"Authorization": f"Bearer {self.api_key}"} if self.api_key and base == self.url else {}

    # --- health ---------------------------------------------------------------------------------------------------
    def _up(self, base: str) -> bool:
        if self._closed():
            return False
        with self._lock:
            hit = self._ready.get(base)
            if hit and time.monotonic() - hit[0] < 15:
                return hit[1]
        try:
            if self.cloud:  # the hosted gateway has no /readyz: an authorised model list means it is reachable
                ok = self.account_error is None and self.http.get(f"{base}/v1/models", timeout=20, headers=self._auth(base)).status_code == 200
            else:
                ok = self.http.get(f"{base}/readyz", timeout=1.5).text.strip() == "ok"
        except httpx.HTTPError:
            ok = False
        with self._lock:
            seen = self._seen_ok.get(base, 0.0)
            if ok:
                self._seen_ok[base] = time.monotonic()
            elif self.cloud and self.account_error is None and time.monotonic() - seen < 180:
                # a slow or failed probe of a hosted gateway that answered in the last 3 minutes: keep it up. Each call
                # still has its own fallback (safe()), so a real outage degrades call by call instead of all at once.
                ok = True
            self._ready[base] = (time.monotonic(), ok)
        return ok

    def ready(self) -> bool:
        return self._up(self.url)

    def gen_ready(self) -> bool:
        return self._up(self.gen_url)

    def status(self) -> dict:
        return {"mode": "cloud" if self.cloud else "local", "server": self.url, "up": self.ready(),
                "generation": self.gen_url, "generation_up": self.gen_ready(), "account_error": self.account_error,
                "models": dict(self.models), "calls": dict(self.stats)}

    def latency(self) -> dict:
        out = {}
        for key, ms in self.timings.items():
            arr = np.array(ms)
            out[key] = {"calls": len(arr), "p50": round(float(np.percentile(arr, 50)), 1),
                        "p95": round(float(np.percentile(arr, 95)), 1)}
        return out

    def catalogue(self) -> list[dict]:
        r = self.http.get(f"{self.url}/v1/models", timeout=15, headers=self._auth(self.url))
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
        self._gate()
        started = time.perf_counter()
        budget = CLOUD_WAIT if self.cloud else 10.0
        attempt = 0
        while True:
            r = self.http.post(f"{base}{path}", json=body, timeout=timeout, headers=self._auth(base))
            r = self._continue(base, r, started, timeout)
            waited = time.perf_counter() - started
            # 503: model loading / scaling up from zero / queue full; 429: rate limit. Both say when to retry.
            if r.status_code in (429, 503) and (attempt < 2 or self.cloud) and waited < budget:
                attempt += 1
                try:
                    delay = float(r.headers.get("Retry-After", "2"))
                except ValueError:
                    delay = 2.0
                time.sleep(max(0.5, min(delay, 5.0, budget - waited)))
                continue
            break
        if self.cloud and r.status_code in TERMINAL:
            # Credits, key or account problems are never retried; LinkIQ falls back to rules until fixed.
            code = ""
            try:
                err = r.json()
                err = err.get("error", err) if isinstance(err, dict) else {}
                code = str(err.get("code", "")) if isinstance(err, dict) else ""
            except ValueError:
                pass
            if r.status_code != 403 or code.startswith(("ACCOUNT", "KEY", "INSUFFICIENT")):
                self.account_error = f"SIE Cloud: {TERMINAL[r.status_code]} ({code or r.status_code})"
                with self._lock:
                    self._ready.clear()
        if r.status_code >= 400:
            self.stats["errors"] += 1
            if r.status_code in (400, 404, 422, 502):
                self.broken[body.get("model") if isinstance(body.get("model"), str) else path.rsplit("/v1/", 1)[-1]] = r.text[:200]
        r.raise_for_status()
        self.stats[kind] += 1
        ms = (time.perf_counter() - started) * 1000
        self.timings[kind].append(ms)
        data = r.json()
        credits = charged(r, data)
        model = body.get("model") if isinstance(body.get("model"), str) else path.split("/v1/", 1)[-1].split("/", 1)[-1]
        spent = SPENT.get()
        if (calls := CALLS.get()) is not None:
            calls.append((model, kind, time.time() - ms / 1000, round(ms)))
        with self._lock:  # one lock: concurrent self-test questions share one SPENT list
            m = self.meter[(FEATURE.get(), model)]
            m[0], m[1], m[2] = m[0] + 1, m[1] + credits, m[2] + ms
            if spent is not None:
                spent[0] += credits
                spent[1] += 1
        if credits and self.budget is not None:
            self.budget.charge(credits)
        return data

    def costs(self) -> dict:
        """What the models cost so far in this process: per feature and per model, in credits and US dollars."""
        with self._lock:
            rows = [(f, m, *v) for (f, m), v in self.meter.items()]
        def roll(key):
            out: dict[str, dict] = {}
            for row in rows:
                k = row[key]
                o = out.setdefault(k, {"calls": 0, "credits": 0.0, "ms": 0.0})
                o["calls"] += row[2]
                o["credits"] += row[3]
                o["ms"] += row[4]
            return {k: {"calls": o["calls"], "credits": round(o["credits"], 3), "usd": round(o["credits"] * CREDIT_USD, 6),
                        "usd_per_call": round(o["credits"] * CREDIT_USD / max(o["calls"], 1), 7),
                        "ms_per_call": round(o["ms"] / max(o["calls"], 1))}
                    for k, o in sorted(out.items(), key=lambda kv: -kv[1]["credits"])}
        total = sum(r[3] for r in rows)
        return {"mode": "cloud" if self.cloud else "local", "credit_usd": CREDIT_USD, "calls": sum(r[2] for r in rows),
                "credits": round(total, 3), "usd": round(total * CREDIT_USD, 6),
                "by_feature": roll(0), "by_model": roll(1)}

    def balance(self) -> dict | None:
        """SIE Cloud account balance (GET /v1/usage), in credits and dollars; None locally or on error."""
        if not self.cloud:
            return None
        try:
            r = self.http.get(f"{self.url}/v1/usage", timeout=10, headers=self._auth(self.url))
            r.raise_for_status()
            j = r.json()
        except (httpx.HTTPError, ValueError):
            return None
        avail = float(j.get("available_decimal") or j.get("available") or 0)
        spent = float((j.get("key") or {}).get("spent_credits_decimal") or 0)
        return {"available_credits": round(avail), "available_usd": round(avail * CREDIT_USD, 2),
                "key_spent_credits": round(spent, 1), "key_spent_usd": round(spent * CREDIT_USD, 4)}

    def _continue(self, base: str, r: httpx.Response, started: float, timeout: float) -> httpx.Response:
        """The hosted gateway may answer a slow call with 303 + a result URL on the same origin: fetch it (GET)."""
        for _ in range(20):
            loc = r.headers.get("Location", "")
            if r.status_code not in (303, 307) or not loc:
                return r
            if loc.startswith("http") and not loc.startswith(base + "/"):
                return r  # never follow (and never send the key) to another origin
            if time.perf_counter() - started > max(timeout, CLOUD_WAIT):
                return r
            url = loc if loc.startswith("http") else f"{base}{loc if loc.startswith('/') else '/' + loc}"
            r = self.http.get(url, timeout=timeout, headers=self._auth(base))
        return r

    # --- primitives -----------------------------------------------------------------------------------------------
    CACHE_SIZE = 20000

    def encode(self, texts: list[str], is_query: bool | None = None, model: str | None = None) -> np.ndarray:
        """Unit-length dense vectors. is_query=True for questions, False/None for the things searched. Texts encoded
        before by the same model (same is_query) come from the cache; only the others are sent."""
        name = model or self.models["embed"]
        if not texts:
            return np.zeros((0, 0), dtype=np.float32)
        self._gate()  # not even from the cache: over budget means the SIE-off path, the same as SIE down
        keys =[(name, is_query, t[:2000]) for t in texts]
        with self._lock:
            got = {k: self._enc_cache[k] for k in keys if k in self._enc_cache}
            for k in got:
                self._enc_cache.move_to_end(k)
            self.cache_hits += len(got)
        todo = list(dict.fromkeys(k for k in keys if k not in got))
        if todo:
            body: dict = {"items": [{"id": str(i), "text": k[2]} for i, k in enumerate(todo)]}
            if is_query is not None:
                body["params"] = {"options": {"is_query": is_query}}
            out = self._post(self.url, f"/v1/encode/{name}", body, "encode", timeout=180)
            vecs = np.array([it["dense"]["values"] for it in out["items"]], dtype=np.float32)
            vecs = vecs / np.maximum(np.linalg.norm(vecs, axis=1, keepdims=True), 1e-9)
            if len(vecs) != len(todo):
                raise ValueError("SIE encode returned another number of vectors")
            with self._lock:
                for k, v in zip(todo, vecs):
                    got[k] = v
                    self._enc_cache[k] = v
                while len(self._enc_cache) > self.CACHE_SIZE:
                    self._enc_cache.popitem(last=False)
        return np.array([got[k] for k in keys], dtype=np.float32).reshape(len(keys), -1)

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
        self._gate()
        key = (self.models["rerank"], query, tuple(d[:2000] for d in docs))
        with self._lock:
            if key in self._score_cache:
                self._score_cache.move_to_end(key)
                self.cache_hits += 1
                return list(self._score_cache[key])
        out = self._post(self.url, f"/v1/score/{self.models['rerank']}",
                         {"query": {"text": query}, "items": [{"id": str(i), "text": d[:2000]} for i, d in enumerate(docs)]},
                         "score")
        scores = [0.0] * len(docs)
        for s in out["scores"]:
            scores[int(s["item_id"])] = float(s["score"])
        with self._lock:
            self._score_cache[key] = list(scores)
            while len(self._score_cache) > 4000:
                self._score_cache.popitem(last=False)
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

    def decide(self, text: str, instructions: str, choices: list[dict]) -> tuple[str, float]:
        """F40: one choice question over one text (POST /v1/decisions, probed on SIE Cloud: `input` is a single string,
        a list is a 400). Returns the chosen value and its probability. `choices`: [{"value", "description"?}]."""
        model = self.models.get("decide")
        if not model:
            raise ValueError("no decision model configured")
        out = self._post(self.url, "/v1/decisions", {"model": model, "input": text[:2000], "questions": [
            {"type": "choice", "name": "label", "instructions": instructions, "choices": choices}]}, "decide")
        answer = out["answers"][0]
        probs = {p["value"]: float(p["probability"]) for p in answer.get("probabilities") or []}
        return answer["choice"], probs.get(answer["choice"], 0.0)

    def structured(self, text: str, schema: dict) -> dict:
        """Structured extraction (GLiNER2): fields of a schema filled from the text. A server error (SIE Cloud answers
        output_schema with 500 today) switches it off for an hour, so each question doesn't pay for a failing call;
        callers fall to the next tier either way."""
        if time.time() < getattr(self, "_structured_off", 0):
            raise ValueError("structured extraction is off after a server error (retried hourly)")
        try:
            out = self._post(self.url, f"/v1/extract/{self.models['slots']}",
                             {"items": [{"id": "q", "text": text[:2000]}], "params": {"output_schema": schema}}, "extract")
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code >= 500:
                self._structured_off = time.time() + 3600
            raise
        return out["items"][0]

    def transcribe(self, audio: bytes, fmt: str = "ogg") -> dict:
        """F42: speech to text through extract (JSON, so the same retries, billing and key handling as every call).
        SIE returns no confidence or detected language (probed 2026-12-18): callers judge the text themselves."""
        started = time.perf_counter()
        model = self.models["speech"]
        out = self._post(self.url, f"/v1/extract/{model}", {"items": [{"id": "a", "audio": {
            "data": base64.b64encode(audio).decode(), "format": fmt}}]}, "transcribe", timeout=120)
        item = out["items"][0]
        if item.get("error"):
            raise ValueError(f"transcription failed: {str(item['error'])[:200]}")
        data = item.get("data") or {}
        return {"text": (data.get("text") or "").strip(), "duration_ms": data.get("duration_ms"), "model": model,
                "ms": round((time.perf_counter() - started) * 1000)}

    def document(self, data: bytes, fmt: str, ocr: bool = False) -> dict:
        """F41: a PDF or page image (pdf | png | jpeg) parsed by Docling: {"markdown", "document"}, the document being
        DoclingDocument JSON (`tables[].data.grid`, `pages`). `ocr`: the OCR profile (`docling:ocr`), for scans."""
        import base64
        name = self.models["document"] + (":ocr" if ocr and ":" not in self.models["document"] else "")
        out = self._post(self.url, f"/v1/extract/{name}",
                         {"items": [{"id": "0", "document": {"data": base64.b64encode(data).decode(), "format": fmt}}]},
                         "extract", timeout=180)
        return out["items"][0]["data"]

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

    def guard(self, text: str) -> dict | None:
        """F21: a guard model's verdict on a question: {"safety": "safe|unsafe|controversial", "categories": [...]}.
        None when no guard model is configured or it isn't answering (the rules still run)."""
        model = self.models.get("guard")
        if not model or model in self.broken or not self.gen_ready():
            return None
        out = self._post(self.gen_url, "/v1/chat/completions", {"model": model, "max_tokens": 30, "temperature": 0,
                                                                 "messages": [{"role": "user", "content": text[:2000]}]},
                         "guard", timeout=60)
        msg = (out["choices"][0]["message"].get("content") or "")
        safety = re.search(r"Safety:\s*(\w+)", msg)
        cats = re.search(r"Categories:\s*(.+)", msg)
        if not safety:
            return None
        return {"safety": safety.group(1).lower(),
                "categories": [c.strip() for c in (cats.group(1) if cats else "").split(",") if c.strip() and c.strip() != "None"]}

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
