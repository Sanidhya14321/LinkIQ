"""SIE Cloud mode: key scoping, cold starts, result redirects, credit errors. No network: a fake transport."""
import httpx
import pytest

from linkiq import sie as sie_mod
from linkiq.sie import SIE


def client(handler, monkeypatch, **kw):
    monkeypatch.setattr(sie_mod.time, "sleep", lambda s: None)
    s = SIE(**kw)
    s.http = httpx.Client(transport=httpx.MockTransport(handler), headers={"Accept": "application/json"})
    return s


def test_local_by_default(monkeypatch):
    monkeypatch.delenv("LINKIQ_SIE_API_KEY", raising=False)
    monkeypatch.delenv("SIE_API_KEY", raising=False)
    monkeypatch.delenv("LINKIQ_SIE_URL", raising=False)
    s = SIE()
    assert not s.cloud and s.url == "http://127.0.0.1:8080" and s._auth(s.url) == {}


def test_key_switches_to_cloud_and_is_scoped(monkeypatch):
    monkeypatch.delenv("LINKIQ_SIE_URL", raising=False)
    monkeypatch.delenv("LINKIQ_SIE_GEN_URL", raising=False)
    s = SIE(api_key="k-123")
    assert s.cloud and s.url == sie_mod.CLOUD_URL and s.gen_url == s.url
    assert s._auth(s.url) == {"Authorization": "Bearer k-123"}
    assert s._auth("http://127.0.0.1:8081") == {}  # never sent elsewhere
    assert "k-123" not in str(s.status())


def test_cold_start_then_redirected_result(monkeypatch):
    seen = []

    def handler(req):
        seen.append((req.method, req.url.path, req.headers.get("authorization")))
        if req.method == "POST" and len(seen) == 1:
            return httpx.Response(503, headers={"Retry-After": "1"}, json={"error": {"code": "PROVISIONING"}})
        if req.method == "POST":
            return httpx.Response(303, headers={"Location": "/v1/results/abc"})
        return httpx.Response(200, json={"items": [{"dense": {"values": [3.0, 4.0]}}]})

    s = client(handler, monkeypatch, api_key="k")
    v = s.encode(["hi"])
    assert v.shape == (1, 2) and abs(v[0][0] - 0.6) < 1e-6
    assert [m for m, _, _ in seen] == ["POST", "POST", "GET"]
    assert all(a == "Bearer k" for _, _, a in seen)


def test_redirect_to_other_origin_not_followed(monkeypatch):
    def handler(req):
        return httpx.Response(303, headers={"Location": "https://evil.example/steal"})

    s = client(handler, monkeypatch, api_key="k")
    with pytest.raises(Exception):
        s.encode(["hi"])


def test_out_of_credits_is_terminal_and_falls_back(monkeypatch):
    calls = []

    def handler(req):
        calls.append(req.url.path)
        if req.url.path == "/v1/models":
            return httpx.Response(200, json={"models": []})
        return httpx.Response(402, json={"error": {"code": "INSUFFICIENT_CREDITS"}})

    s = client(handler, monkeypatch, api_key="k")
    assert s.safe(s.encode, ["hi"], default="fallback") == "fallback"
    assert len([c for c in calls if c.startswith("/v1/encode")]) == 1  # not retried
    assert "credits" in s.account_error and not s.ready()


def test_plan_memory_never_mixes_embedding_models(tmp_path):
    """Switching the embedding model (e.g. local MiniLM -> SIE Cloud bge-m3) re-encodes remembered questions."""
    import numpy as np

    from linkiq.memory import Memory as PlanMemory
    from linkiq.store import Store

    class FakeSie:
        def __init__(self, model, dim):
            self.models, self.dim = {"embed": model}, dim

        def encode(self, texts, is_query=None):
            v = np.ones((len(texts), self.dim), dtype=np.float32)
            return v / np.linalg.norm(v, axis=1, keepdims=True)

        def safe(self, fn, *a, default=None, **k):
            return fn(*a, **k)

    meta = {"shared": ["public.t"], "tables": {"public.t": [{"name": "a", "type": "text"}]}}
    store = Store(tmp_path / "s.db")
    PlanMemory(store, FakeSie("small", 384)).remember("w", meta, "total a", {"table": "public.t"})
    mem = PlanMemory(store, FakeSie("big", 1024))
    hit = mem.recall("w", meta, "total a")  # would raise on a 384 x 1024 product without re-encoding
    assert hit and hit["plan"] == {"table": "public.t"}
    assert store.one("SELECT model, length(vec) AS n FROM plan_memory") == {"model": "big", "n": 1024 * 4}
