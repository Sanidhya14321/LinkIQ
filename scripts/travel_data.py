"""System 1's data: real public travel data, downloaded once and built into the demo company's sources.
    make travel-data        (Postgres 17 on 127.0.0.1:55432, superuser `linkiq`; internet for the first run)

System 1 is a made-up European travel marketplace. Its products run on real, public data:

  Flights   Postgres `flights` (reader flights_reader): OurAirports countries, regions and the 5,461 airports with an
            IATA code and scheduled service; OpenFlights airlines and routes (the routes are OpenFlights' last
            snapshot, June 2014).
  Stays     Postgres `stays` (reader stays_reader): Inside Airbnb listings for Lisbon, Porto and Barcelona
            (scraped September 2026), their neighbourhoods, and a sample of guest reviews (the start of each city's
            review file: the reviews of its oldest listings).
  Files     .data/travel/files/: the World Bank's international tourism indicators as an Excel workbook, OurAirports
            runways as a SQLite file, Porto's 90-day availability calendar as Parquet, and System 1's traveller
            policies (written for the demo) as JSON.

Raw downloads stay in .data/travel/raw/ and are reused. Licences: OurAirports (public domain), OpenFlights (ODbL),
Inside Airbnb (CC BY 4.0), World Bank (CC BY 4.0).
"""
from __future__ import annotations

import csv
import datetime as dt
import gzip
import io
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import httpx
import psycopg

csv.field_size_limit(10_000_000)
ROOT = Path(os.environ.get("LINKIQ_DATA_DIR", ".data")) / "travel"
RAW, FILES = ROOT / "raw", ROOT / "files"
ADMIN = os.environ.get("LINKIQ_PG_ADMIN", "postgresql://linkiq@127.0.0.1:55432/{}")
OA = "https://davidmegginson.github.io/ourairports-data/"
OF = "https://raw.githubusercontent.com/jpatokal/openflights/master/data/"
AIRBNB = {"Lisbon": ("PT", "LIS", "portugal/lisbon/lisbon/2026-09-19"),
          "Porto": ("PT", "OPO", "portugal/norte/porto/2026-09-19"),
          "Barcelona": ("ES", "BCN", "spain/catalonia/barcelona/2026-09-17")}
REVIEW_BYTES = 10_000_000  # the start of each city's (150-260 MB) review file
REVIEWS_PER_CITY = 20_000
WB = {"ST.INT.ARVL": "arrivals", "ST.INT.RCPT.CD": "receipts_usd", "ST.INT.DPRT": "departures",
      "ST.INT.XPND.CD": "expenditure_usd"}
CONTINENTS = {"AF": "Africa", "AN": "Antarctica", "AS": "Asia", "EU": "Europe", "NA": "North America",
              "OC": "Oceania", "SA": "South America"}
# OpenFlights spells some countries differently from OurAirports
ALIASES = {"Republic of Korea": "South Korea", "Hong Kong SAR of China": "Hong Kong", "Burma": "Myanmar",
           "Reunion": "Réunion", "Macao": "Macau", "Democratic People's Republic of Korea": "North Korea",
           "Russian Federation": "Russia", "Lao Peoples Democratic Republic": "Laos",
           "Congo (Kinshasa)": "Congo (Kinshasa)", "Netherlands Antilles": "Curaçao"}


def fetch(name: str, url: str, byte_range: int | None = None) -> Path:
    path = RAW / name
    if not path.exists():
        RAW.mkdir(parents=True, exist_ok=True)
        headers = {"User-Agent": "Mozilla/5.0"} | ({"Range": f"bytes=0-{byte_range - 1}"} if byte_range else {})
        with httpx.stream("GET", url, headers=headers, follow_redirects=True, timeout=300) as r:
            r.raise_for_status()
            with open(path, "wb") as f:
                for chunk in r.iter_bytes():
                    f.write(chunk)
        print(f"  downloaded {name} ({path.stat().st_size:,} bytes)")
    return path


def rows(path: Path, **kw) -> list[dict]:
    return list(csv.DictReader(open(path, encoding="utf-8", newline=""), **kw))


def gz_text(path: Path, partial: bool = False) -> str:
    data = path.read_bytes()
    if not partial:
        return gzip.decompress(data).decode("utf-8")
    out = io.BytesIO()
    with gzip.GzipFile(fileobj=io.BytesIO(data)) as g:
        try:
            while chunk := g.read(1 << 20):
                out.write(chunk)
        except (EOFError, OSError):
            pass  # a byte range ends mid-stream: keep what decompressed
    text = out.getvalue().decode("utf-8", "ignore")
    return text[: text.rfind("\n", 0, len(text) - 1) + 1]  # drop the cut last line


def num(v, kind=float):
    v = (v or "").replace("$", "").replace(",", "").strip()
    if v in ("", "\\N", "N/A"):
        return None
    try:
        return kind(float(v)) if kind is int else kind(v)
    except ValueError:
        return None


def flag(v):
    return {"t": True, "f": False, "yes": True, "no": False, "Y": True, "N": False}.get((v or "").strip())


def database(name: str, reader: str, ddl: str, tables: dict[str, list[tuple]]) -> None:
    with psycopg.connect(ADMIN.format("postgres"), autocommit=True) as c:
        c.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        c.execute(f"CREATE DATABASE {name}")
        c.execute(f"DO $$BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='{reader}') THEN "
                  f"CREATE ROLE {reader} LOGIN; END IF; END$$")
    with psycopg.connect(ADMIN.format(name), autocommit=True) as c:
        c.execute(ddl)
        for table, data in tables.items():
            cols = [r[0] for r in c.execute("SELECT column_name FROM information_schema.columns WHERE table_name=%s "
                                            "ORDER BY ordinal_position", (table,)).fetchall()]
            with c.cursor().copy(f"COPY {table} ({', '.join(cols)}) FROM STDIN") as cp:
                for row in data:
                    cp.write_row(row)
        c.execute(f"GRANT CONNECT ON DATABASE {name} TO {reader}; GRANT USAGE ON SCHEMA public TO {reader}; "
                  f"GRANT SELECT ON ALL TABLES IN SCHEMA public TO {reader}; ANALYZE")
        counts = {t: c.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in tables}
    print(f"  {name}: " + ", ".join(f"{t} {n:,}" for t, n in counts.items()))


def flights() -> None:
    countries = rows(fetch("countries.csv", OA + "countries.csv"))
    regions = rows(fetch("regions.csv", OA + "regions.csv"))
    airports = rows(fetch("airports.csv", OA + "airports.csv"))
    by_name = {c["name"]: c["code"] for c in countries}
    keep = [a for a in airports if a["iata_code"] and (a["type"] in ("large_airport", "medium_airport")
                                                       or a["scheduled_service"] == "yes")]
    iata = {a["iata_code"] for a in keep}
    region_codes = {a["iso_region"] for a in keep}
    al = list(csv.reader(open(fetch("airlines.dat", OF + "airlines.dat"), encoding="utf-8")))
    rt = [line.strip().split(",") for line in open(fetch("routes.dat", OF + "routes.dat"), encoding="utf-8") if line.strip()]
    airline_ids = {r[0] for r in al}
    seen, routes = set(), []
    for r in rt:
        if r[2] in iata and r[4] in iata and r[1] in airline_ids and (r[1], r[2], r[4]) not in seen:
            seen.add((r[1], r[2], r[4]))
            routes.append((len(routes) + 1, int(r[1]), r[2], r[4], r[6] == "Y", int(r[7] or 0), r[8] or None))
    used = {r[1] for r in routes}
    airlines = []
    for r in al:
        if r[0].lstrip("-").isdigit() and int(r[0]) in used:
            code = by_name.get(ALIASES.get(r[6], r[6]))
            airlines.append((int(r[0]), r[1], r[3] if r[3] not in ("\\N", "-", "") else None,
                             r[4] if r[4] not in ("\\N", "N/A", "") else None, r[5] if r[5] not in ("\\N", "") else None,
                             code, r[7] == "Y"))
    ddl = """
    CREATE TABLE countries (code text PRIMARY KEY, name text NOT NULL, continent text NOT NULL);
    CREATE TABLE regions (code text PRIMARY KEY, name text NOT NULL, country_code text REFERENCES countries(code));
    CREATE TABLE airports (ident text PRIMARY KEY, iata_code text UNIQUE NOT NULL, name text NOT NULL,
      airport_type text NOT NULL, city text, country_code text REFERENCES countries(code),
      region_code text REFERENCES regions(code), latitude double precision, longitude double precision,
      elevation_ft integer, scheduled_service boolean);
    CREATE TABLE airlines (airline_id integer PRIMARY KEY, name text NOT NULL, iata text, icao text, callsign text,
      country_code text REFERENCES countries(code), active boolean);
    CREATE TABLE routes (route_id integer PRIMARY KEY, airline_id integer REFERENCES airlines(airline_id),
      origin text REFERENCES airports(iata_code), destination text REFERENCES airports(iata_code),
      codeshare boolean, stops integer, equipment text);
    COMMENT ON TABLE routes IS 'Scheduled routes, OpenFlights snapshot of June 2014';"""
    database("flights", "flights_reader", ddl, {
        "countries": [(c["code"], c["name"], CONTINENTS[c["continent"]]) for c in countries],
        "regions": [(r["code"], r["name"], r["iso_country"]) for r in regions if r["code"] in region_codes],
        "airports": [(a["ident"], a["iata_code"], a["name"], a["type"].replace("_", " "), a["municipality"] or None,
                      a["iso_country"], a["iso_region"], num(a["latitude_deg"]), num(a["longitude_deg"]),
                      num(a["elevation_ft"], int), a["scheduled_service"] == "yes") for a in keep],
        "airlines": airlines, "routes": routes})
    # runways of the same airports: the airport-operations team's SQLite file
    FILES.mkdir(parents=True, exist_ok=True)
    idents = {a["ident"] for a in keep}
    rw = [r for r in rows(fetch("runways.csv", OA + "runways.csv")) if r["airport_ident"] in idents]
    path = FILES / "runways.sqlite"
    path.unlink(missing_ok=True)
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE runways (runway_id INTEGER PRIMARY KEY, airport_ident TEXT NOT NULL, length_ft INTEGER, "
                   "width_ft INTEGER, surface TEXT, lighted INTEGER, closed INTEGER, runway_end TEXT, other_end TEXT)")
        db.executemany("INSERT INTO runways VALUES (?,?,?,?,?,?,?,?,?)",
                       [(int(r["id"]), r["airport_ident"], num(r["length_ft"], int), num(r["width_ft"], int),
                         r["surface"] or None, num(r["lighted"], int), num(r["closed"], int), r["le_ident"] or None,
                         r["he_ident"] or None) for r in rw])
    print(f"  runways.sqlite: {len(rw):,} runways")


def stays() -> None:
    cities, hoods, listings, reviews = [], [], [], []
    hood_id: dict[tuple, int] = {}
    review_ids: set[str] = set()
    for city, (country, airport, path) in AIRBNB.items():
        base = f"https://data.insideairbnb.com/{path}/"
        slug = city.lower()
        lst = list(csv.DictReader(io.StringIO(gz_text(fetch(f"{slug}-listings.csv.gz", base + "data/listings.csv.gz")))))
        lat = [num(r["latitude"]) for r in lst if num(r["latitude"])]
        lon = [num(r["longitude"]) for r in lst if num(r["longitude"])]
        cities.append((city, country, airport, round(sum(lat) / len(lat), 4), round(sum(lon) / len(lon), 4),
                       lst[0]["last_scraped"]))
        for h in rows(fetch(f"{slug}-neighbourhoods.csv", base + "visualisations/neighbourhoods.csv")):
            if (city, h["neighbourhood"]) in hood_id:
                continue  # a name listed twice
            hood_id[(city, h["neighbourhood"])] = len(hood_id) + 1
            hoods.append((len(hood_id), city, h["neighbourhood_group"] or None, h["neighbourhood"]))
        ids = set()
        for r in lst:
            hid = hood_id.get((city, r["neighbourhood_cleansed"]))
            if not hid:
                continue
            ids.add(r["id"])
            listings.append((int(r["id"]), city, hid, r["name"] or None, int(r["host_id"]), r["host_name"] or None,
                             flag(r["host_is_superhost"]), r["property_type"] or None, r["room_type"] or None,
                             num(r["accommodates"], int), num(r["bedrooms"], int), num(r["beds"], int),
                             num(r["price"]), num(r["minimum_nights"], int), num(r["availability_365"], int),
                             num(r["number_of_reviews"], int), num(r["review_scores_rating"]), flag(r["instant_bookable"]),
                             num(r["latitude"]), num(r["longitude"]), r["first_review"] or None, r["last_review"] or None))
        text = gz_text(fetch(f"{slug}-reviews-part.gz", base + "data/reviews.csv.gz", REVIEW_BYTES), partial=True)
        taken = 0
        for r in csv.DictReader(io.StringIO(text)):
            if taken >= REVIEWS_PER_CITY:
                break
            if r.get("listing_id") in ids and r.get("comments") and r["id"] not in review_ids:
                review_ids.add(r["id"])
                taken += 1
                reviews.append((int(r["id"]), int(r["listing_id"]), r["date"], r["reviewer_name"] or None,
                                r["comments"].replace("<br/>", " ").replace("\r", " ")))
    ddl = """
    CREATE TABLE cities (city text PRIMARY KEY, country_code text NOT NULL, airport_code text NOT NULL,
      latitude double precision, longitude double precision, scraped date);
    CREATE TABLE neighbourhoods (neighbourhood_id integer PRIMARY KEY, city text REFERENCES cities(city),
      district text, neighbourhood text NOT NULL, UNIQUE (city, neighbourhood));
    CREATE TABLE listings (listing_id bigint PRIMARY KEY, city text REFERENCES cities(city),
      neighbourhood_id integer REFERENCES neighbourhoods(neighbourhood_id), title text, host_id bigint,
      host_name text, superhost boolean, property_type text, room_type text, accommodates integer, bedrooms integer,
      beds integer, price_eur numeric(10,2), minimum_nights integer, availability_365 integer,
      number_of_reviews integer, rating numeric(3,2), instant_bookable boolean, latitude double precision,
      longitude double precision, first_review date, last_review date);
    CREATE TABLE reviews (review_id bigint PRIMARY KEY, listing_id bigint REFERENCES listings(listing_id),
      review_date date NOT NULL, reviewer_name text, comments text);
    COMMENT ON COLUMN listings.price_eur IS 'Nightly price in euros';
    COMMENT ON TABLE reviews IS 'A sample: the reviews of each city''s oldest listings';"""
    database("stays", "stays_reader", ddl, {"cities": cities, "neighbourhoods": hoods, "listings": listings,
                                             "reviews": reviews})
    # Porto's next 90 days of availability: the data lake's Parquet export
    porto = AIRBNB["Porto"][2]
    cal = fetch("porto-calendar.csv.gz", f"https://data.insideairbnb.com/{porto}/data/calendar.csv.gz")
    start = dt.date.fromisoformat(cities[1][5])
    end = (start + dt.timedelta(days=90)).isoformat()
    tmp = RAW / "porto-calendar.csv"
    tmp.write_text(gz_text(cal), encoding="utf-8")
    out = FILES / "porto-availability.parquet"
    out.unlink(missing_ok=True)
    import duckdb
    con = duckdb.connect()
    con.execute(f"""COPY (SELECT listing_id::BIGINT AS listing_id, date::DATE AS night, available = 't' AS available,
                    minimum_nights::INTEGER AS minimum_nights FROM read_csv('{tmp}', header=true, all_varchar=true)
                    WHERE date < '{end}') TO '{out}' (FORMAT parquet)""")
    n = con.execute(f"SELECT count(*) FROM '{out}'").fetchone()[0]
    tmp.unlink()
    print(f"  porto-availability.parquet: {n:,} listing-nights")


def tourism() -> None:
    """The World Bank's tourism indicators, one row per country (or aggregate: World, regions) and year."""
    import openpyxl
    data: dict[tuple, dict] = {}
    kinds: dict[str, str] = {}
    meta = fetch("wb-countries.json", "https://api.worldbank.org/v2/country?format=json&per_page=400")
    for c in json.loads(meta.read_text())[1]:
        kinds[c["id"]] = "aggregate" if c["region"]["id"] == "NA" else "country"
    for code, col in WB.items():
        raw = fetch(f"wb-{code}.json", f"https://api.worldbank.org/v2/country/all/indicator/{code}?format=json&per_page=20000&date=2010:2022")
        for r in json.loads(raw.read_text())[1]:
            if r["value"] is None:
                continue
            row = data.setdefault((r["countryiso3code"] or r["country"]["id"], int(r["date"])),
                                  {"country": r["country"]["value"], "iso3": r["countryiso3code"], "year": int(r["date"])})
            row[col] = r["value"]
    book = openpyxl.Workbook()
    ws = book.active
    ws.title = "Tourism by country"
    cols = ["country", "iso3", "year", *WB.values()]
    ws.append(cols)
    for (_, _), row in sorted(data.items(), key=lambda kv: (kv[1]["country"], kv[1]["year"])):
        if kinds.get(row["iso3"]) == "country":
            ws.append([row.get(c) for c in cols])
    agg = book.create_sheet("World and regions")
    agg.append(cols)
    for (_, _), row in sorted(data.items(), key=lambda kv: (kv[1]["country"], kv[1]["year"])):
        if kinds.get(row["iso3"]) != "country":
            agg.append([row.get(c) for c in cols])
    book.save(FILES / "tourism.xlsx")
    print(f"  tourism.xlsx: {ws.max_row - 1:,} country-years, {agg.max_row - 1:,} world and region years")


POLICIES = [
    ("Cancellations", "Stays", "Flexible stays can be cancelled free of charge until 48 hours before check-in. Within 48 hours "
     "the first night is charged. Non-refundable rates are cheaper by 10% and are never refunded, except under the "
     "extraordinary-circumstances policy."),
    ("Extraordinary circumstances", "Stays", "When an airport closes, a flight is cancelled by the airline or a government "
     "issues a travel warning for the destination, every stay booked for those dates is refunded in full, whatever its rate."),
    ("Flight delays", "Flights", "Under EU regulation 261/2004 a traveller on a flight from an EU airport, or on an EU airline "
     "into the EU, is owed 250 euros for flights up to 1,500 km, 400 euros up to 3,500 km and 600 euros beyond, when the "
     "flight arrives three hours late or more. System 1 files the claim for the traveller."),
    ("Missed connections", "Flights", "Connections sold together on one System 1 booking are protected: if the first flight is "
     "late and the connection is missed, System 1 rebooks the next available flight at no cost and pays for a hotel "
     "night when the next flight leaves the following day."),
    ("Baggage", "Flights", "Checked baggage depends on the airline's fare. System 1 shows the allowance before payment. A "
     "delayed bag is reported to the airline at the airport; System 1 follows up when the bag is more than 21 days late."),
    ("Price match", "Payments", "If the same stay or flight is cheaper on another site within 24 hours of booking, System 1 "
     "refunds the difference as travel credit. Prices are compared in euros at the European Central Bank's rate of the "
     "booking day."),
    ("Currencies", "Payments", "Prices are stored in euros. Travellers can pay in 30 currencies; the amount is converted at "
     "the European Central Bank reference rate of the day, with no added fee."),
    ("Weather warnings", "Support", "When the forecast for a destination shows a severe weather warning, System 1 messages "
     "travellers arriving in the next 72 hours and allows free date changes for stays in that city."),
    ("Accessibility", "Stays", "Listings marked accessible have step-free entry and a bathroom with a roll-in shower. "
     "Travellers can ask support to confirm details with the host before booking."),
    ("Data protection", "Support", "System 1 keeps traveller contact details only as long as a booking is open plus 90 days. "
     "Hosts and partners never see a traveller's email or phone number; messages go through System 1."),
    ("Group bookings", "Stays", "Bookings for more than 8 guests or more than 3 listings go to the groups desk, which "
     "answers within one working day and can hold prices for 72 hours."),
    ("Partner airlines", "Flights", "System 1 sells tickets on airlines with an active IATA code. Codeshare flights are sold "
     "under the operating airline's conditions."),
]


def policies() -> None:
    out = [{"article_id": i + 1, "title": t, "team": team, "body": body, "updated": "2026-11-01"}
           for i, (t, team, body) in enumerate(POLICIES)]
    (FILES / "traveller-policies.json").write_text(json.dumps(out, indent=1), encoding="utf-8")
    print(f"  traveller-policies.json: {len(out)} articles")


def main() -> int:
    try:
        subprocess.run(["pg_isready", "-h", "127.0.0.1", "-p", "55432"], check=True, capture_output=True)
    except (OSError, subprocess.CalledProcessError):
        print("Postgres isn't answering on 127.0.0.1:55432")
        return 1
    FILES.mkdir(parents=True, exist_ok=True)
    print("Flights")
    flights()
    print("Stays")
    stays()
    print("Files")
    tourism()
    policies()
    print(f"Done: Postgres flights and stays, files in {FILES}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
