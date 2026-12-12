"""F30: links across sources, place facts under the person's own access, notes."""
from linkiq.auth import Who
from linkiq.knowledge import Knowledge


class FakeWS:
    def __init__(self, spaces):
        self.spaces = spaces

    def get(self, ws):
        return self.spaces[ws]


def meta(tables, values):
    return {"tables": {t: [{"name": c, "type": k} for c, k in cols] for t, cols in tables.items()},
            "shared": list(tables), "values": values, "pii": {}, "mask": {}}


SPACES = {
    "flights": {"label": "Flights", "kind": "database", "meta": meta(
        {"public.airports": [("iata_code", "text"), ("city", "text"), ("latitude", "double precision"), ("longitude", "double precision")]},
        {"public.airports": {"iata_code": ["LIS", "OPO", "BCN", "JFK"], "city": ["Lisbon", "Porto", "Barcelona", "New York"]}})},
    "stays": {"label": "Stays", "kind": "database", "meta": meta(
        {"public.cities": [("city", "text"), ("airport_code", "text"), ("latitude", "double precision"), ("longitude", "double precision")]},
        {"public.cities": {"city": ["Lisbon", "Porto", "Barcelona"], "airport_code": ["LIS", "OPO", "BCN"]}})},
    "partner": {"label": "Partner", "kind": "database", "meta": meta(
        {"public.hubs": [("code", "text")]}, {"public.hubs": {"code": ["LIS", "OPO", "BCN"]}})},
}


def who(**roles):
    return Who(id="u1", email="d@example.org", name="Dana", via="session", roles=roles)


def test_links_join_sources_by_their_values_and_skip_partner_views():
    k = Knowledge(None, FakeWS(SPACES))
    links = k.links(who(flights="owner", stays="owner", partner="partner"))
    pairs = {(x["a"]["column"], x["b"]["column"]) for x in links}
    assert ("iata_code", "airport_code") in pairs and ("city", "city") in pairs
    assert all("Partner" not in (x["a"]["label"], x["b"]["label"]) for x in links)


def test_place_facts_come_from_the_persons_rows_and_disagreement_fills_nothing():
    k = Knowledge(None, FakeWS(SPACES))
    rows = {"flights": [{"city": "Lisbon", "latitude": 38.78, "longitude": -9.13}],
            "stays": [{"city": "Lisbon", "latitude": 38.72, "longitude": -9.14}]}
    fact = k.places(who(flights="owner", stays="owner"), "weather forecast for Lisbon", lambda ws, plan: rows[ws])
    assert fact and abs(fact["latitude"] - 38.75) < 0.05 and fact["place"] == "Lisbon" and fact["agree"] == 2
    far = {"flights": [{"city": "Lisbon", "latitude": 10.0, "longitude": 10.0}], "stays": rows["stays"]}
    assert k.places(who(flights="owner", stays="owner"), "weather for Lisbon", lambda ws, plan: far[ws]) is None
    assert k.places(who(flights="owner"), "weather for Madrid", lambda ws, plan: []) is None


def test_codes_count_only_in_capitals_and_few_shared_values_need_related_names():
    from linkiq.knowledge import _related, named
    assert named("LIS", "flights from LIS") and not named("FOR", "weather forecast for Lisbon")
    assert named("Lisbon", "weather in lisbon")
    assert not _related("public.country_codes", "continent", "public.airlines", "iata")
    assert _related("public.airports", "city", "public.cities", "city")
