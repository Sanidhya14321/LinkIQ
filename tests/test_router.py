"""F19: routing a question across sources."""
import numpy as np

from linkiq.router import Router


def src(label, tables, kind="database"):
    return {"label": label, "kind": kind, "meta": {"shared": [f"public.{t}" for t in tables],
            "tables": {f"public.{t}": [{"name": c, "type": "text"} for c in cols] for t, cols in tables.items()},
            "pii": {}, "values": {}}}


SOURCES = {"wb": src("World Bank", {"population": ["country_name", "year", "population"]}),
           "nw": src("Northwind", {"orders": ["ship_country", "freight"], "customers": ["country", "company_name"]})}


class FakeSie:
    models = {"embed": "e", "rerank": "r"}

    def __init__(self, prefer):
        self.prefer = prefer

    def encode(self, texts, is_query=None):
        return np.array([[1.0, 0.0] if (self.prefer in t or is_query) else [0.0, 1.0] for t in texts])

    def rerank(self, q, docs):
        return [0.9 if self.prefer in d else 0.001 for d in docs]

    def safe(self, fn, *a, **k):
        return fn(*a, **k)


def test_clear_question_routes():
    r = Router(FakeSie("World Bank")).route("population of India in 2010", SOURCES)
    assert r.get("workspace") == "wb"


def test_generic_question_asks_even_when_the_reranker_is_sure():
    r = Router(FakeSie("World Bank")).route("total by country", SOURCES)
    assert "workspace" not in r and set(r["choices"]) == {"wb", "nw"}


def test_without_sie_routes_only_on_a_clear_word_match():
    class Off(FakeSie):
        def safe(self, fn, *a, **k):
            return None
    assert Router(Off("x")).route("freight by ship country", SOURCES).get("workspace") == "nw"
    assert "choices" in Router(Off("x")).route("total by country", SOURCES)


def test_one_source_needs_no_routing():
    assert Router(FakeSie("x")).route("anything", {"wb": SOURCES["wb"]})["workspace"] == "wb"
