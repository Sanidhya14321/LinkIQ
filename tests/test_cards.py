"""In-chat cards are kept as conversation turns: plain text in a fixed shape, only in conversations you own."""
import time
from types import SimpleNamespace

import pytest

from linkiq.auth import Denied, Who
from linkiq.service import Service
from linkiq.store import Store


def _svc(tmp_path):
    store = Store(tmp_path / "s.db")
    with store.tx() as db:
        db.execute("INSERT INTO workspaces VALUES ('w','Sales','database','',?,'{}',?,0)", ("u1", time.time()))
    svc = SimpleNamespace(store=store, CARDS=Service.CARDS)
    svc._save_turn = lambda *a: Service._save_turn(svc, *a)
    svc.conversation = lambda *a, **k: Service.conversation(svc, *a, **k)
    return svc


def test_a_card_starts_or_joins_a_conversation_and_keeps_only_its_shape(tmp_path):
    svc, me = _svc(tmp_path), Who("u1", "a@example.com", "A", "session", {"w": "owner"})
    r = Service.save_card(svc, me, "w", None, "policy: delays?", "policy", "250 euros [1]",
                          {"citations": [{"title": "Flight delays", "label": "Policies", "text": "x" * 5000, "html": "<script>"}]})
    Service.save_card(svc, me, "w", r["conversation"], "show costs", "costs", "spent", {"rows": [["ask", 3, 0.0001, 0.0003]]})
    turns = Service.conversation(svc, me, r["conversation"])["turns"]
    assert [t["card"] for t in turns] == ["policy", "costs"]
    cite = turns[0]["data"]["citations"][0]
    assert set(cite) == {"title", "label", "text"} and len(cite["text"]) == 2000


def test_cards_refuse_unknown_kinds_bad_numbers_and_other_peoples_conversations(tmp_path):
    svc, me = _svc(tmp_path), Who("u1", "a@example.com", "A", "session", {"w": "owner"})
    other = Who("u2", "b@example.com", "B", "session", {"w": "analyst"})
    with pytest.raises(Denied):
        Service.save_card(svc, me, "w", None, "q", "html", "m", {})
    with pytest.raises(Denied):
        Service.save_card(svc, me, "w", None, "q", "costs", "m", {"rows": [["ask", "lots", 0, 0]]})
    cid = Service.save_card(svc, me, "w", None, "q", "map", "m", {})["conversation"]
    with pytest.raises(Denied):
        Service.save_card(svc, other, "w", cid, "q", "map", "m", {})
