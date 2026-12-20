"""F44 unit tests: starter packs bind only to real, allowed columns. No database and no SIE."""
import json

from linkiq.packs import PACKS, bind, questions
from tests.test_core import COLS, META

STAYS = {"tables": {"public.listings": COLS(("listing_id", "bigint"), ("price_eur", "numeric"), ("accommodates", "integer"),
                                            ("superhost", "boolean"), ("room_type", "text"), ("property_type", "text"),
                                            ("host_name", "text"), ("rating", "text"))},
         "pii": {"public.listings": ["host_name"]}, "fks": []}
STAYS["shared"] = sorted(STAYS["tables"])


def test_travel_pack_binds_real_columns_and_skips_what_it_must():
    got = {e["term"]: e for e in bind(STAYS, "travel")}
    assert got["nightly rate"]["definition"] == {"table": "public.listings", "column": "price_eur", "op": "avg"}
    assert got["top host"]["definition"]["value"] is True and got["property kind"]["definition"]["column"] == "property_type"
    assert "guest rating" not in got  # rating is text here: a measure must be numeric
    assert "instant book" not in got and "open nights" not in got  # no such columns: nothing guessed
    assert all(e["note"].startswith("From the Travel") for e in got.values())
    assert questions(list(got.values()))[0] == "nightly rate by property kind"


def test_personal_columns_never_bind_and_unrelated_packs_stay_empty():
    meta = json.loads(json.dumps(STAYS))
    meta["tables"]["public.listings"].append({"name": "branch", "type": "text"})
    meta["pii"]["public.listings"].append("branch")
    assert not any(e["term"] == "branch" for e in bind(meta, "lending"))
    assert bind(STAYS, "clinics") == [] and questions([]) == []
    assert {e["term"] for e in bind(META, "retail")} >= {"revenue", "units sold"}  # total on invoice, quantity on lines
    assert all(len(p["terms"]) >= 5 for p in PACKS.values())
