"""Wayfare for Business: a small SYNTHETIC subscription dataset for the "SaaS and startups" starter pack (F44).
    make saas-data          (Postgres 17 on 127.0.0.1:55432, superuser `linkiq`; no internet)

Wayfare sells "Wayfare for Business", a subscription for travel agencies and startups. Postgres `saas` (reader
saas_reader): `accounts`, 400 made-up customer accounts, generated deterministically (seed 42). Company names are fictional.
"""
from __future__ import annotations

import datetime as dt
import random

from scripts.travel_data import database

PLANS = {"Starter": (49, 1, 5), "Growth": (199, 5, 25), "Scale": (799, 20, 120)}
COUNTRIES = ["IN"] * 4 + ["US", "GB", "DE", "PT", "ES", "SG", "AE"]
SOURCES = ["google", "linkedin", "referral", "producthunt"]
FIRST = ["Blue", "Nimbus", "Saffron", "Pebble", "Orbit", "Lotus", "Kite", "Monsoon", "Atlas", "Juniper"]
SECOND = ["Trails", "Voyages", "Journeys", "Escapes", "Routes", "Trips", "Getaways", "Wander"]
SUFFIX = ["Labs", "Travel Co", "Pvt Ltd", "Inc", "Collective"]


def accounts() -> list[tuple]:
    rnd, out = random.Random(42), []
    for i in range(1, 401):
        plan = rnd.choices(list(PLANS), weights=[5, 3, 1])[0]
        price, lo, hi = PLANS[plan]
        seats = rnd.randint(lo, hi)
        mrr = round(price + seats * price * 0.1 * rnd.uniform(0.5, 1.5), 2)
        out.append((i, f"{rnd.choice(FIRST)} {rnd.choice(SECOND)} {rnd.choice(SUFFIX)} {i}", rnd.choice(COUNTRIES),
                    plan, mrr, seats, rnd.random() < 0.18, rnd.random() < 0.1, rnd.choice(SOURCES),
                    dt.date(2024, 1, 1) + dt.timedelta(days=rnd.randint(0, 700))))
    return out


def main() -> None:
    database("saas", "saas_reader", """
        CREATE TABLE accounts (account_id bigint PRIMARY KEY, company text NOT NULL, country text NOT NULL,
            plan text NOT NULL, mrr_usd numeric(10,2) NOT NULL, seats int NOT NULL, churned boolean NOT NULL,
            is_trial boolean NOT NULL, utm_source text NOT NULL, signup_date date NOT NULL);""",
             {"accounts": accounts()})


if __name__ == "__main__":
    main()
