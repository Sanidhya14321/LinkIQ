"""F46: policies GraphRAG with SIE stubbed: chunks, graph edges, access, verification, fallback."""
import numpy as np

from linkiq import policies
from linkiq.auth import Who
from linkiq.knowledge import Knowledge

DOCS = [{"source": "kb", "label": "KB", "id": 1, "title": "Cancellations", "text": "Free until 48 hours before check-in. See Refunds."},
        {"source": "kb", "label": "KB", "id": 2, "title": "Refunds", "text": "Refunds are paid within 14 days to the card."},
        {"source": "kb", "label": "KB", "id": 3, "title": "Baggage", "text": "One bag of 23 kg is included."}]


class Off:
    models = {}
    entities_many = encode = rerank = chat_text = None

    def safe(self, fn, *a, default=None, **k):
        return default

    def gen_ready(self):
        return False


class On(Off):
    models = {"llm": "llm", "embed": "e", "rerank": "r", "entities": "g"}

    def __init__(self, reply):
        self.reply = reply

    def safe(self, fn, *a, default=None, **k):
        return fn(*a, **k)

    def gen_ready(self):
        return True

    def entities_many(self, texts, labels, th):
        return [[{"text": "check-in"}, {"text": "card"}] if "Refund" in t else [] for t in texts]

    def encode(self, texts, is_query):
        return np.array([[1.0, float("bag" in t.lower())] for t in texts]) / np.sqrt(2)

    def rerank(self, q, docs):
        return [float("refund" in d.lower()) for d in docs]

    def chat_text(self, system, user, n):
        return self.reply


def test_chunks_split_long_documents_and_keep_title():
    long = {"source": "s", "label": "L", "id": 7, "title": "T", "text": "\n\n".join(["x" * 500] * 3)}
    cs = policies.chunks(long)
    assert len(cs) == 3 and all(c["title"] == "T" and c["doc"] == "7" for c in cs)


def test_graph_links_a_chunk_that_names_another_title():
    g = policies.build(Off(), DOCS, [])
    assert (0, 1) in g["edges"] and not any(2 in e for e in g["edges"])


def test_fallback_without_sie_returns_passages_only():
    r = policies.answer(Off(), policies.build(Off(), DOCS, []), "how many kg of baggage")
    assert r["answer"] is None and r["citations"][0]["title"] == "Baggage"
    assert any("keyword" in (t.get("how") or "") for t in r["trace"])


def test_verified_answer_kept():
    sie = On("Refunds are paid within 14 days [1].")
    r = policies.answer(sie, policies.build(sie, DOCS, []), "when are refunds paid")
    assert r["answer"].startswith("Refunds") and r["citations"][0]["title"] == "Refunds"


def test_unsupported_number_or_citation_drops_the_answer():
    for reply in ("Refunds are paid within 30 days [1].", "Refunds are paid within 14 days [9].", "Refunds come quickly."):
        sie = On(reply)
        r = policies.answer(sie, policies.build(sie, DOCS, []), "when are refunds paid")
        assert r["answer"] is None and r["citations"], reply


def test_refusal_returns_not_found_without_passages():
    sie = On("This is not in the policies you can access.")
    r = policies.answer(sie, policies.build(sie, DOCS, []), "can I bring my dog")
    assert r["answer"] == policies.NOT_FOUND and r["citations"] == [] and not r["found"]


class FakeWS:
    def get(self, ws):
        cols = [{"name": "article_id", "type": "bigint"}, {"name": "title", "type": "text"}, {"name": "body", "type": "text"},
                {"name": "email", "type": "text"}]
        return {"label": ws.title(), "kind": "dataset", "meta": {"tables": {"public.policies": cols}, "shared": ["public.policies"],
                                                                "pii": {"public.policies": ["email"]}, "mask": {}}}


class FakeService:
    def __init__(self):
        self.knowledge, self.sie, self.plans = Knowledge(None, FakeWS()), Off(), []

    def run_plan(self, who, ws, plan):
        self.plans.append((ws, plan))
        return {"rows": [{"article_id": 1, "title": f"{ws} policy", "body": "y" * 200}]}


def test_only_sources_read_in_full_and_never_personal_columns():
    svc = FakeService()
    who = Who(id="u", email="u@x.org", name="U", via="session", roles={"own": "owner", "partner": "partner", "scoped": "member"},
              scopes={"scoped": {"public.policies": []}})
    docs = policies.Policies(svc).docs(who)
    assert {d["source"] for d in docs} == {"own"} and docs[0]["title"] == "own policy"
    assert all("email" not in p["columns"] for _, p in svc.plans)


def test_no_readable_source_gets_nothing():
    r = policies.Policies(FakeService()).ask(Who(id="u", email="u@x.org", name="U", via="session", roles={}), "refunds?")
    assert r["answer"] is None and r["citations"] == []


def test_long_text_that_is_not_policy_is_ignored():
    svc = FakeService()
    svc.knowledge = Knowledge(None, type("W", (), {"get": lambda self, ws: {"label": "Stays", "kind": "dataset", "meta": {
        "tables": {"public.reviews": [{"name": "title", "type": "text"}, {"name": "body", "type": "text"}]},
        "shared": ["public.reviews"], "pii": {}, "mask": {}}}})())
    who = Who(id="u", email="u@x.org", name="U", via="session", roles={"own": "owner"})
    assert policies.Policies(svc).docs(who) == [] and svc.plans == []
