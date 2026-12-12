"""Understanding columns at connect time with Superlinked SIE: semantic types (F8) and personal data inside values (F7).

One sampling pass per column feeds both:
  * GLiClass (SIE extract) labels what a column holds: money, country, year, category, identifier, free text, ...
    so "revenue" finds `amt_usd` and "per country" finds `ctry` on schemas with unhelpful names.
  * The GLiNER PII model (SIE extract) reads the samples: a column where most values are personal is withheld; a
    column where only some values carry an email or phone (free-text notes) stays visible with those spans masked.
"""
from __future__ import annotations

import re

import psycopg
from psycopg import sql as S

from .query import is_sqlite, lite_sample

NUM_LABELS = {"money amount or price": "money", "rating from 1 to 5": "rating", "number of things or duration": "count",
              "identifier code": "identifier", "percentage": "percentage"}
TEXT_LABELS = {"country": "country", "city": "city", "category or type": "category", "person name": "person",
               "identifier code": "identifier", "free text": "text"}
NUMERIC = {"smallint", "integer", "bigint", "numeric", "real", "double precision", "money"}
EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
PHONE = re.compile(r"\+?\d[\d ()-]{7,}\d")
CARD = re.compile(r"\b(?:\d[ -]?){13,19}\b")
MASK_LABELS = ["email", "phone number", "person", "street address", "credit card number", "iban"]
# a person's name by their role: host_name, reviewer_name, customer_name, passenger_name (not product or city names)
PERSON_ROLES = (r"(?:host|reviewer|customer|contact|guest|passenger|traveller|traveler|employee|user|author|owner|"
                r"patient|driver|buyer|seller|tenant|client|person|recipient|sender|applicant|cardholder|account_holder)")
NAME_KINDS = [(r"e?mail", "email"), (r"phone|mobile|tel|fax", "phone number"), (r"address|street|postal|post_?code|zip", "address"),
              (r"birth|dob", "date of birth"), (r"first_name|last_name|full_name|surname|" + PERSON_ROLES + r"_?name", "person name"),
              (r"ssn|social_security|passport|national_id|tax_id|license", "government id"), (r"iban|account|card", "financial"),
              (r"password|secret|token", "secret"), (r"(^|_)ip($|_)", "ip address")]


def kind_from_name(column: str) -> str:
    return next((k for pat, k in NAME_KINDS if re.search(pat, column, re.I)), "personal")


def sample(url: str, tables: dict, n: int = 30) -> dict[tuple[str, str], list]:
    if is_sqlite(url):
        return lite_sample(url, tables, n)
    out: dict[tuple[str, str], list] = {}
    with psycopg.connect(url, connect_timeout=8) as conn:
        conn.execute("SET TRANSACTION READ ONLY")
        conn.execute("SET LOCAL statement_timeout = 10000")
        for table, cols in tables.items():
            schema, name = table.split(".", 1)
            for c in cols:
                ident = S.Identifier(c["name"])
                rows = conn.execute(S.SQL("SELECT DISTINCT {} FROM {}.{} WHERE {} IS NOT NULL LIMIT {}").format(
                    ident, S.Identifier(schema), S.Identifier(name), ident, S.Literal(n))).fetchall()
                out[(table, c["name"])] = [r[0] for r in rows]
    return out


def phone_like(found: str) -> bool:
    """Nine digits or more, written the way phone numbers are: an international +, an area code in brackets, dashes or
    a group of four digits or more. Lists of 3-digit codes ("319 320 321", aircraft types) are not phone numbers."""
    if sum(ch.isdigit() for ch in found) < 9:
        return False
    return found.lstrip().startswith("+") or "(" in found or "-" in found or bool(re.search(r"\d{4,}", found))


def regex_hits(text: str) -> list[tuple[int, int, str]]:
    spans = [(m.start(), m.end(), "email") for m in EMAIL.finditer(text)]
    spans += [(m.start(), m.end(), "phone number") for m in PHONE.finditer(text) if phone_like(m.group())]
    return spans


def mask_text(text: str, spans: list[tuple[int, int, str]]) -> str:
    for start, end, label in sorted(set(spans), key=lambda s: -s[0]):
        text = text[:start] + f"[{label}]" + text[end:]
    return text


def personal_spans(sie, texts: list[str], names: bool = True, include_model: bool = True) -> list[list[tuple[int, int, str]]]:
    """Personal-data spans per text: SIE GLiNER PII model when up, regex always (emails and phone numbers)."""
    found = [regex_hits(t) for t in texts]
    ents = sie.safe(sie.entities_many, texts, MASK_LABELS, 0.3, sie.models["pii"]) if sie and include_model else None
    for i, es in enumerate(ents or []):
        for e in es:
            strong = {"email": 0.3, "phone number": 0.5, "street address": 0.7, "credit card number": 0.8, "iban": 0.85,
                      "person": 0.6}.get(e["label"], 1.1)
            if e.get("score", 0) < strong or (e["label"] == "person" and not names):
                continue
            if not any(s <= e["start"] < t for s, t, _ in found[i]):
                found[i].append((e["start"], e["end"], e["label"]))
    return found


def analyse(url: str, tables: dict, withheld: dict, sie) -> dict:
    """Column types, extra columns to withhold, and columns to mask, from one sample of every column."""
    samples = sample(url, tables)
    types: dict = {}
    withhold: dict = {}
    mask: dict = {}
    kinds: dict = {}
    to_classify, keys = [], []
    for (table, col), values in samples.items():
        kind = next(c["type"] for c in tables[table] if c["name"] == col)
        t = None
        if kind.startswith(("date", "timestamp")):
            t = "date"
        elif kind == "boolean":
            t = "boolean"
        elif kind in NUMERIC and values and all(isinstance(v, int) and 1900 <= v <= 2100 for v in values):
            t = "year"
        elif col.endswith("_id") or col == "id":
            t = "identifier"
        if t:
            types.setdefault(table, {})[col] = {"type": t, "by": "rule"}
        elif col not in withheld.get(table, []) and values:
            to_classify.append((kind in NUMERIC, f"A database column named {col.replace('_', ' ')} containing values like "
                                + ", ".join(str(v)[:40] for v in values[:6]) + "."))
            keys.append((table, col))
        if col in withheld.get(table, []):
            kinds.setdefault(table, {})[col] = kind_from_name(col)
    for numeric, labels_map in ((True, NUM_LABELS), (False, TEXT_LABELS)):  # numbers get number labels only
        group = [(k, text) for k, (is_num, text) in zip(keys, to_classify) if is_num == numeric]
        if not group or not sie:
            continue
        found = sie.safe(sie.classify_many, [t for _, t in group], list(labels_map), sie.models["types"])
        for ((table, col), _), f in zip(group, found or []):
            if f:
                types.setdefault(table, {})[col] = {"type": labels_map[f[0][0]], "score": round(f[0][1], 2), "by": "GLiClass"}
    # personal data inside text values
    text_cols = [(t, c) for (t, c), v in samples.items() if v and isinstance(v[0], str) and c not in withheld.get(t, [])]
    for t, c in text_cols:
        values = [str(v) for v in samples[(t, c)]]
        # names alone (artists, composers, product names) are not a reason to hide or mask a column
        spans = personal_spans(sie, values, names=False)
        hit = [sp for sp in spans if sp]
        if not hit:
            continue
        labels_found = sorted({lab for sp in hit for _, _, lab in sp})
        if len(hit) / len(values) >= 0.6:
            withhold.setdefault(t, []).append(c)
            kinds.setdefault(t, {})[c] = labels_found[0]
        else:
            mask.setdefault(t, []).append(c)
            kinds.setdefault(t, {})[c] = "masked: " + ", ".join(labels_found)
    return {"types": types, "withhold": withhold, "mask": mask, "kinds": kinds}
