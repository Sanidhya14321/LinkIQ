"""A business glossary per workspace (F27): what this team means by its own words, as validated plan fragments.

    measure    "revenue"          = sum(unit_price*quantity) on public.invoice_line
    filter     "discontinued"     = public.products.discontinued = 1
    dimension  "region"           = public.customers.country

Entries are data, not code: they are seeded from the schema and profiled values at connect time (general rules, the same
for every database) and edited by owners. Each is checked by compiling a small plan with `query.compile_plan`, so a
term can never reach a personal or masked column, an unknown table or a non-numeric measure. The planner places
glossary terms before its general rules; a question that names a term is never answered without it (rule 2).
"""
from __future__ import annotations

import json
import re
import time

import psycopg
from psycopg import sql as S

from .auth import Denied, require
from .query import FILTER_OPS, NUMERIC, OPS, Schema, compile_plan

KINDS = ("measure", "filter", "dimension")
TERM = re.compile(r"^[a-z][a-z0-9 '\-]{1,39}$")
FLAG_TYPES = NUMERIC | {"boolean"}
GROUPING_TYPES = {"country", "city", "region", "state", "category", "department", "currency", "company", "product"}


def _hidden(meta: dict, table: str) -> set[str]:
    return set(meta.get("pii", {}).get(table, [])) | set(meta.get("mask", {}).get(table, []))


def probe(entry: dict) -> dict:
    """The small plan that shows what an entry means (and proves it compiles)."""
    d, kind = entry["definition"], entry["kind"]
    if kind == "measure":
        return {"table": d["table"], "metrics": [{"op": d["op"], "column": d["column"]}], "group_by": [], "filters": []}
    if kind == "filter":
        return {"table": d["table"], "metrics": [{"op": "count", "column": "*"}], "group_by": [],
                "filters": [{"column": d["column"], "op": d["op"], "value": d["value"]}]}
    return {"table": d["table"], "metrics": [{"op": "count", "column": "*"}], "group_by": [d["column"]], "filters": []}


def describe(entry: dict) -> str:
    d, t = entry["definition"], entry["definition"]["table"].split(".", 1)[-1]
    if entry["kind"] == "measure":
        return f"{d['op']}({d['column']}) on {t}"
    if entry["kind"] == "filter":
        v = ", ".join(map(str, d["value"])) if isinstance(d["value"], list) else d["value"]
        return f"{t}.{d['column']} {d['op']} {v}"
    return f"{t}.{d['column']}"


def validate(meta: dict, entry: dict) -> dict:
    """A clean entry, or Denied (422/403) saying what is wrong."""
    require(isinstance(entry, dict), 422, "invalid_term", "A glossary entry is {term, kind, definition}.")
    term = re.sub(r"\s+", " ", str(entry.get("term") or "").strip().lower())
    require(TERM.match(term), 422, "invalid_term", "Name the term with 2–40 letters, digits or spaces.")
    kind = entry.get("kind")
    require(kind in KINDS, 422, "invalid_term", "kind is measure, filter or dimension.")
    d = entry.get("definition")
    require(isinstance(d, dict), 422, "invalid_term", "definition is an object.")
    sch = Schema(meta)
    table = sch.table(str(d.get("table") or ""))
    column = str(d.get("column") or "").strip()
    clean: dict = {"table": table, "column": column}
    hidden = _hidden(meta, table)
    parts = [p.strip() for p in column.split("*") if p.strip()]
    if kind == "measure":
        op = d.get("op") or "sum"
        require(op in OPS, 422, "invalid_term", f"A measure is one of {', '.join(sorted(OPS))}.")
        require(column == "*" and op == "count" or 1 <= len(parts) <= 2 and all(p in sch.tables[table] for p in parts), 422,
                "invalid_term", f"{table} has no column {column!r} (a measure is one column or the product of two).")
        clean |= {"op": op, "column": "*" if column == "*" else "*".join(parts)}
    else:
        require(column in sch.tables[table], 422, "invalid_term", f"{table} has no column {column!r}.")
    require(not set(parts) & hidden, 403, "personal_data",
            f"{column} is personal (withheld or masked), so it can't be part of a glossary term.")
    if kind == "filter":
        op = d.get("op") or "="
        require(op in FILTER_OPS - {"year"}, 422, "invalid_term", "A filter uses =, !=, >, >=, <, <=, in, contains or between.")
        value = d.get("value")
        require(value is not None and not isinstance(value, dict) and
                (not isinstance(value, list) or all(isinstance(x, (str, int, float)) for x in value)), 422, "invalid_term",
                "A filter needs a plain value (or a list of values).")
        clean |= {"op": op, "value": value}
    aliases = entry.get("aliases") or []
    require(isinstance(aliases, list) and len(aliases) <= 5, 422, "invalid_term", "Up to 5 other names.")
    aliases = sorted({re.sub(r"\s+", " ", str(a).strip().lower()) for a in aliases} - {term, ""})
    require(all(TERM.match(a) for a in aliases), 422, "invalid_term", "Other names use 2–40 letters, digits or spaces.")
    out = {"term": term, "kind": kind, "definition": clean, "aliases": aliases,
           "note": str(entry.get("note") or "")[:200] or None, "active": bool(entry.get("active", True))}
    compile_plan(probe(out), meta)  # Denied if it touches anything a plan may not
    return out


DEF_OPS = {">=": ">=", "<=": "<=", "!=": "!=", "=": "=", ">": ">", "<": "<", "above": ">", "over": ">", "more than": ">",
           "greater than": ">", "at least": ">=", "below": "<", "under": "<", "less than": "<", "at most": "<=", "is": "="}
_OPS_RE = "|".join(re.escape(o) if not o[0].isalpha() else rf"\b{o}\b" for o in sorted(DEF_OPS, key=len, reverse=True))
_RHS = re.compile(rf"^\s*([a-z_][a-z0-9_ .]*?)\s*({_OPS_RE})\s*(.+?)\s*\.?\s*$", re.I)
_LHS = re.compile(r"^\s*[\"“']?([a-z][a-z0-9 '\-]{0,39}?)[\"”']?\s*(?:=|:|\bmeans\b|\bis\b)\s*(.+)$", re.I)


def parse_definition(meta: dict, text: str, ask: dict) -> dict | None:
    """A reply to "What counts as a long track?": `long = milliseconds > 300000`, `long means milliseconds above
    300000`, or just `milliseconds > 300000`. Returns a glossary filter entry (validated), or None if the reply isn't
    a definition on the asked table. The column must belong to the table the question was about."""
    word = str(ask.get("word") or "").lower()
    table = ask.get("table")
    if not word or not table:
        return None
    sch = Schema(meta)
    if table not in sch.tables:
        return None
    tries = []
    if m := _LHS.match(text):
        tries.append((m.group(1).strip().lower(), m.group(2)))
    tries.append((word, text))
    for term, rhs in tries:
        rhs = re.sub(r"\b(?:is|are|was|were)\s+(?=(?:above|over|below|under|more|less|greater|at)\b)", "", rhs, flags=re.I)
        m = _RHS.match(rhs)
        if not m:
            continue
        col = m.group(1).strip().lower().split(".")[-1].replace(" ", "_")
        if col not in sch.tables[table]:
            continue
        raw = m.group(3).strip().strip("\"“”'")
        value: object = raw
        if re.fullmatch(r"-?\d[\d,]*(?:\.\d+)?", raw):
            num = float(raw.replace(",", ""))
            value = int(num) if num.is_integer() else num
        elif sch.tables[table][col] in NUMERIC or raw.lower() in ("true", "false"):
            if raw.lower() not in ("true", "false"):
                continue
            value = raw.lower() == "true"
        if word not in re.findall(r"[a-z0-9]+", term):
            term = word
        parts = term.split()
        if len(parts) > 1 and parts[-1].endswith("s") and not parts[-1].endswith("ss"):  # "long tracks" -> "long track"
            term = " ".join(parts[:-1] + [parts[-1][:-1]])
        try:
            return validate(meta, {"term": term, "kind": "filter", "definition": {"table": table, "column": col,
                                                                                "op": DEF_OPS[m.group(2).lower()], "value": value},
                                   "note": "Defined while answering a question."})
        except Denied:
            return None
    return None


def phrases(entry: dict) -> list[str]:
    return [entry["term"], *entry.get("aliases", [])]


def match(entries: list[dict], question: str) -> list[tuple[dict, str, tuple[int, int]]]:
    """Active entries named in the question, longest phrase first, never overlapping: (entry, phrase, span)."""
    q = question.lower()
    found, taken = [], []
    cands = sorted(((e, p) for e in entries if e.get("active", True) for p in phrases(e)), key=lambda x: -len(x[1]))
    for e, p in cands:
        for m in re.finditer(rf"(?<![a-z0-9]){re.escape(p)}(?:e?s)?(?![a-z0-9])", q):
            if any(m.start() < b and a < m.end() for a, b in taken) or any(f[0] is e for f in found):
                continue
            taken.append(m.span())
            found.append((e, p, m.span()))
            break
    return found


# --- seeding: general rules over the schema and profiled values ---------------------------------------------------------
def seed(meta: dict, url: str | None) -> list[dict]:
    """Entries any database gets from its own columns. Active only when a term merely names what a column already says
    (a yes/no column used as a filter); readings that could change an answer are seeded as suggestions."""
    sch = Schema(meta)
    out: list[dict] = []
    # 1. Money: one table holds both a unit price and a quantity -> "revenue" (suggested: totals may live elsewhere too)
    money = [t for t in sch.tables if {"unit_price", "quantity"} <= set(sch.tables[t]) and not {"unit_price", "quantity"} & _hidden(meta, t)
             and sch.tables[t]["unit_price"] in NUMERIC and sch.tables[t]["quantity"] in NUMERIC]
    if len(money) == 1:
        out.append({"term": "revenue", "kind": "measure", "aliases": ["sales"], "active": False,
                    "note": "Price times quantity on the most detailed sales table. Turn it on to use it for every question.",
                    "definition": {"table": money[0], "op": "sum", "column": "unit_price*quantity"}})
    # 2. Yes/no columns (0/1 or boolean): "discontinued products" means discontinued = 1
    names: dict[str, list[str]] = {}
    for t in sch.tables:
        for c, k in sch.tables[t].items():
            if k in FLAG_TYPES and not c.endswith("_id") and c != "id" and c not in _hidden(meta, t):
                names.setdefault(c, []).append(t)
    flags = _flag_columns(url, [(ts[0], c) for c, ts in names.items() if len(ts) == 1]) if url else {}
    for (t, c), true_value in flags.items():
        word = re.sub(r"^(is|has)_", "", c).replace("_", " ")
        if TERM.match(word):
            out.append({"term": word, "kind": "filter", "active": True,
                        "note": f"Rows where {c} is set (a yes/no column).",
                        "definition": {"table": t, "column": c, "op": "=", "value": true_value}})
    # 3. Abbreviated columns whose type says what they hold ("ctry" holds countries): suggested dimensions
    by_type: dict[str, list[tuple[str, str]]] = {}
    for t, cols in meta.get("types", {}).items():
        for c, v in cols.items():
            typ = (v or {}).get("type") if isinstance(v, dict) else None
            if t in sch.tables and c in sch.tables[t] and typ in GROUPING_TYPES and c not in _hidden(meta, t) \
                    and typ not in c.lower() and sch.tables[t][c] not in NUMERIC:
                by_type.setdefault(typ, []).append((t, c))
    for typ, cols in by_type.items():
        if len(cols) == 1:
            out.append({"term": typ, "kind": "dimension", "active": False,
                        "note": f"{cols[0][1]} holds {typ} values (column type found by GLiClass).",
                        "definition": {"table": cols[0][0], "column": cols[0][1]}})
    clean = []
    for e in out:
        try:
            clean.append(validate(meta, e) | {"note": e.get("note")})
        except Denied:
            continue
    return clean


def _flag_columns(url: str, cols: list[tuple[str, str]]) -> dict[tuple[str, str], object]:
    """Which of these columns hold only two values, 0/1 or false/true. Read-only, a few cheap queries."""
    out: dict = {}
    if not cols:
        return out
    try:
        with psycopg.connect(url, connect_timeout=8) as conn:
            conn.execute("SET TRANSACTION READ ONLY")
            conn.execute("SET LOCAL statement_timeout = 5000")
            for t, c in cols[:60]:
                schema, name = t.split(".", 1)
                vals = {r[0] for r in conn.execute(S.SQL("SELECT DISTINCT {} FROM {}.{} WHERE {} IS NOT NULL LIMIT 3").format(
                    S.Identifier(c), S.Identifier(schema), S.Identifier(name), S.Identifier(c))).fetchall()}
                if vals == {True, False} or vals == {0, 1}:
                    out[(t, c)] = True if isinstance(next(iter(vals)), bool) else 1
    except psycopg.Error:
        return out
    return out


# --- storage --------------------------------------------------------------------------------------------------------
class Glossary:
    def __init__(self, store):
        self.store = store

    def entries(self, ws: str, active_only: bool = False) -> list[dict]:
        rows = self.store.all("SELECT * FROM glossary WHERE ws=?" + (" AND active=1" if active_only else "") + " ORDER BY term", (ws,))
        return [{"term": r["term"], "kind": r["kind"], "definition": json.loads(r["definition"]),
                 "aliases": json.loads(r["aliases"] or "[]"), "note": r["note"], "active": bool(r["active"]),
                 "source": r["source"], "updated": r["updated"]} for r in rows]

    def seeded(self, ws: str) -> bool:
        return bool(self.store.one("SELECT 1 FROM records WHERE kind='glossary_seeded' AND id=?", (ws,)))

    def seed(self, ws: str, meta: dict, url: str | None) -> list[dict]:
        """Seed once per workspace; owner edits are never overwritten."""
        if self.seeded(ws):
            return self.entries(ws)
        have = {e["term"] for e in self.entries(ws)}
        for e in seed(meta, url):
            if e["term"] not in have:
                self.put(ws, e, "auto", None)
        self.store.put("glossary_seeded", ws, {"at": time.time()})
        return self.entries(ws)

    def put(self, ws: str, entry: dict, source: str, by: str | None) -> None:
        with self.store.tx() as db:
            db.execute("INSERT INTO glossary (ws, term, kind, definition, aliases, note, active, source, created_by, updated) "
                       "VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(ws, term) DO UPDATE SET kind=excluded.kind, "
                       "definition=excluded.definition, aliases=excluded.aliases, note=excluded.note, active=excluded.active, "
                       "source=excluded.source, created_by=excluded.created_by, updated=excluded.updated",
                       (ws, entry["term"], entry["kind"], json.dumps(entry["definition"]), json.dumps(entry.get("aliases") or []),
                        entry.get("note"), int(entry.get("active", True)), source, by, time.time()))

    def remove(self, ws: str, term: str) -> bool:
        with self.store.tx() as db:
            return db.execute("DELETE FROM glossary WHERE ws=? AND term=?", (ws, term.strip().lower())).rowcount > 0

    def drop(self, ws: str) -> None:
        with self.store.tx() as db:
            db.execute("DELETE FROM glossary WHERE ws=?", (ws,))
            db.execute("DELETE FROM records WHERE kind='glossary_seeded' AND id=?", (ws,))
