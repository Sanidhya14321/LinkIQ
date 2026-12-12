"""Search vectors are stored once per distinct text (migration 8): a second workspace with the same rows encodes
nothing, a changed row is encoded alone, and a removed workspace takes its unshared embeddings with it."""
import numpy as np

from linkiq.search import SearchIndex
from linkiq.store import Store


class CountingSIE:
    models = {"embed": "fake-embed"}
    cloud = False

    def __init__(self):
        self.encoded = []

    def ready(self): return True
    def safe(self, fn, *a, default=None, **k): return fn(*a, **k)

    def encode(self, texts, is_query=None, model=None):
        self.encoded += texts
        return np.array([[float(len(t)), 1.0] for t in texts])

    def sparse(self, texts, is_query=None):
        return [{1: 1.0} for _ in texts]


def make(tmp_path, rows):
    sie = CountingSIE()
    idx = SearchIndex(Store(tmp_path / "s.db"), None, sie)
    idx._rows = lambda ws: iter(rows[ws])
    return idx, sie


def test_each_distinct_text_is_encoded_once(tmp_path):
    same = [("public.genre", "1", "Rock", {"id": 1}), ("public.genre", "2", "Jazz", {"id": 2}), ("public.track", "9", "Rock", {"id": 9})]
    rows = {"a": list(same), "b": list(same)}
    idx, sie = make(tmp_path, rows)
    assert idx.build("a")["encoded"] == 2 and sorted(sie.encoded) == ["Jazz", "Rock"]  # "Rock" twice in a: once
    assert idx.build("b")["encoded"] == 0 and len(sie.encoded) == 2  # the same source again: nothing encoded
    assert len(idx._load("b")["texts"]) == 3
    rows["b"] = same[:2] + [("public.track", "9", "Blues", {"id": 9})]
    assert idx.build("b")["encoded"] == 1 and sie.encoded[-1] == "Blues"
    idx.forget("b")
    hashes = {r["text_hash"] for r in idx.store.all("SELECT text_hash FROM embeddings")}
    assert len(hashes) == 2  # "Blues" was only b's: gone; "Rock" and "Jazz" stay for a
    assert len(idx._load("a")["texts"]) == 3
