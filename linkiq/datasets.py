"""Datasets built from your databases: combine, upload CSV, prepare for machine learning.

Connected databases stay read-only. A dataset is built in a database LinkIQ manages (LINKIQ_DERIVED_URL), each
in its own schema `ds_<name>`, and is registered as a new workspace the creator owns. A dataset is immediately
askable in the chat and from Claude or Cursor over MCP, like any connected database.

Nobody (person or model) writes SQL here. A *spec* names inputs (workspace, table, columns, optional filters and
aggregates), how they combine (join on keys, or union with a column mapping) and the primary key. It is validated
against the caller's own access (owner of every input; personal-data columns are never copied), then this module
writes the SQL with quoted identifiers and bound values. Every source read is a READ ONLY transaction with a timeout.

ML preparation profiles a dataset table and proposes an explained recipe (drop, impute, clip, scale, one-hot, date
parts, de-duplicate, train/test split). Applying it writes `<table>_ml` next to the source table and stores the fitted
recipe (medians, bounds, means, categories), so the same transformation can be reproduced in Python.
"""
from __future__ import annotations

import csv
import datetime as dt
import decimal
import io
import os
import re
import time
import unicodedata
from urllib.parse import urlsplit, urlunsplit

import psycopg
from psycopg import sql as S

from .auth import Denied, require
from .query import is_sqlite, lite_select, lite_source
from .workspaces import PII

SENSITIVE_NAME = re.compile(r"(e_?mail|phone|ssn|password|secret|token|birth|address|mobile|passport|aadhaar)", re.I)


def sql_name(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", value)

SPACE = "_sources"
MAX_ROWS = int(os.environ.get("LINKIQ_DATASET_MAX_ROWS", "200000"))
PREVIEW_ROWS = int(os.environ.get("LINKIQ_DATASET_PREVIEW_ROWS", "50000"))
MASK_BATCH = 256
TIMEOUT_MS = int(os.environ.get("LINKIQ_DATASET_TIMEOUT_MS", "60000"))
MAX_COLUMNS = 1000  # Postgres allows 1600 per table
MAX_CSV_BYTES = int(os.environ.get("LINKIQ_DATASET_MAX_CSV_BYTES", str(20 * 1024 * 1024)))
READER = "linkiq_dataset_reader"
NAME = re.compile(r"^[A-Za-z][A-Za-z0-9 _-]{1,39}$")
ALIAS = re.compile(r"^[a-z][a-z0-9_]{0,15}$")
HOWS = {"inner": "INNER JOIN", "left": "LEFT JOIN", "right": "RIGHT JOIN", "full": "FULL JOIN"}
OPS = {"sum", "count", "avg", "min", "max", "count_distinct"}
FILTER_OPS = {"=": "=", "!=": "<>", ">": ">", ">=": ">=", "<": "<", "<=": "<=", "in": "IN", "not_null": "IS NOT NULL"}
NUMERIC = {"smallint", "integer", "bigint", "numeric", "real", "double precision"}
SAFE_TYPES = NUMERIC | {"boolean", "date", "timestamp without time zone", "timestamp with time zone", "text"}


def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")[:30]


def personal(column: str) -> bool:
    return bool(PII.search(column) or SENSITIVE_NAME.search(column))


def _type(kind: str) -> str:
    kind = (kind or "text").lower()
    if kind in SAFE_TYPES:
        return kind
    if kind.startswith(("character", "varchar", "uuid", "citext", "json")):
        return "text"
    return "text"


def _plain(value):
    if isinstance(value, decimal.Decimal):
        return float(value)
    if isinstance(value, (dt.date, dt.datetime)):
        return value.isoformat()
    return value


class DatasetError(Exception):
    pass


# Spreadsheet exports and R/pandas write missing values in many ways; all of them load as NULL.
MISSING = {"", "na", "n/a", "#n/a", "null", "none", "nan", "-", "?", "missing"}


TEXT_DIMS = 8
LABEL_SCHEMA = "_linkiq_labels"  # F40: staged labels, never a dataset schema


class Datasets:
    def __init__(self, sources, store, catalog, url: str | None = None, reader_url: str | None = None):
        self.sources, self.store, self.catalog = sources, store, catalog
        self.url = url if url is not None else os.environ.get("LINKIQ_DERIVED_URL", "")
        self.reader_url = reader_url if reader_url is not None else os.environ.get("LINKIQ_DERIVED_READER_URL", "")
        self.ready = False

    # Setup ---------------------------------------------------------------------------------------------------
    def enabled(self) -> bool:
        return bool(self.url)

    def ensure(self):
        """Create the managed database and a read-only login for serving datasets, when the URL's role may."""
        require(self.url, 503, "datasets_disabled",
                "Datasets need a database LinkIQ can write to: set LINKIQ_DERIVED_URL (make dev does).")
        if self.ready:
            return
        try:
            psycopg.connect(self.url, connect_timeout=5).close()
        except psycopg.OperationalError as exc:
            if "does not exist" not in str(exc):
                raise
            parts = urlsplit(self.url)
            name = parts.path.lstrip("/")
            require(sql_name(name), 500, "invalid_config", "LINKIQ_DERIVED_URL must name a plain database.")
            with psycopg.connect(urlunsplit(parts._replace(path="/postgres")), autocommit=True) as conn:
                conn.execute(S.SQL("CREATE DATABASE {}").format(S.Identifier(name)))
        if not self.reader_url:
            self.reader_url = self.url
            try:
                with psycopg.connect(self.url, autocommit=True) as conn:
                    if not conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (READER,)).fetchone():
                        conn.execute(S.SQL("CREATE ROLE {} LOGIN").format(S.Identifier(READER)))
                    conn.execute(S.SQL("ALTER ROLE {} SET default_transaction_read_only = on").format(S.Identifier(READER)))
                    db = conn.execute("SELECT current_database()").fetchone()[0]
                    conn.execute(S.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(S.Identifier(db), S.Identifier(READER)))
                parts = urlsplit(self.url)
                host = parts.netloc.rsplit("@", 1)[-1]
                self.reader_url = urlunsplit(parts._replace(netloc=f"{READER}@{host}"))
                psycopg.connect(self.reader_url, connect_timeout=5).close()
            except psycopg.Error:
                self.reader_url = self.url  # serving still runs READ ONLY transactions
        self.ready = True

    def _write(self):
        conn = psycopg.connect(self.url, autocommit=False, connect_timeout=5)
        conn.execute(S.SQL("SET statement_timeout = {}").format(S.Literal(TIMEOUT_MS)))
        return conn

    def _grant(self, conn, schema):
        if self.reader_url and self.reader_url != self.url:
            role = S.Identifier(READER)
            conn.execute(S.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(S.Identifier(schema), role))
            conn.execute(S.SQL("GRANT SELECT ON ALL TABLES IN SCHEMA {} TO {}").format(S.Identifier(schema), role))

    # What the caller can combine --------------------------------------------------------------------------------
    def catalog_for(self, workspaces: list[str]) -> list[dict]:
        """Tables and non-personal columns (with types) of the caller's own workspaces."""
        out = []
        for ws in workspaces:
            tables = self.sources.columns(ws)
            pii = self.sources.settings.get(ws, {}).get("pii", {})
            for table, columns in sorted(tables.items()):
                hidden = set(pii.get(table, []))
                out.append({"workspace": ws, "label": self.sources.settings.get(ws, {}).get("label", ws), "table": table,
                            "columns": [{"name": c, "type": _type(t)} for c, t in columns if c not in hidden and not personal(c)],
                            "withheld": sorted(hidden | {c for c, _ in columns if personal(c)})})
        return out

    # Spec validation -------------------------------------------------------------------------------------------
    def validate(self, spec: dict, owned: set[str]) -> dict:
        """Normalise a spec and check it against the caller's tables. Returns the plan (inputs with output columns)."""
        require(isinstance(spec, dict), 422, "invalid_spec", "Describe the dataset as an object.")
        name = str(spec.get("name") or "").strip()
        require(NAME.fullmatch(name), 422, "invalid_name", "Name the dataset with 2-40 letters, digits, spaces or dashes.")
        inputs = spec.get("inputs")
        require(isinstance(inputs, list) and 1 <= len(inputs) <= 5, 422, "invalid_spec", "Use one to five inputs.")
        combine = spec.get("combine") or ("union" if spec.get("union_columns") else "join")
        require(combine in {"join", "union"}, 422, "invalid_spec", "Combine inputs with a join or a union.")
        plan, aliases = [], set()
        for i, item in enumerate(inputs):
            require(isinstance(item, dict), 422, "invalid_spec", "Each input is an object.")
            alias = str(item.get("alias") or f"t{i + 1}")
            require(ALIAS.fullmatch(alias) and alias not in aliases, 422, "invalid_spec", f"Input {i + 1} needs a unique short alias.")
            aliases.add(alias)
            ws, table = item.get("workspace"), item.get("table")
            require(ws in owned, 403, "not_owner", f"You need to own “{ws}” to copy data out of it.")
            columns = dict(self.sources.columns(ws).get(table) or [])
            require(columns, 422, "unknown_table", f"{ws} has no table {table}.")
            pii = set(self.sources.settings.get(ws, {}).get("pii", {}).get(table, []))
            def column(c, where):
                require(isinstance(c, str) and c in columns, 422, "unknown_column", f"{table} has no column {c!r} ({where}).")
                require(c not in pii and not personal(c), 403, "personal_data",
                        f"{table}.{c} is personal data. It is never copied into a dataset.")
                return c
            filters = []
            for f in item.get("filters") or []:
                op = f.get("op", "=")
                require(op in FILTER_OPS, 422, "invalid_spec", f"Unsupported filter {op!r}.")
                value = f.get("value")
                if op == "in":
                    require(isinstance(value, list) and 0 < len(value) <= 100, 422, "invalid_spec", "Use 1-100 values with in.")
                filters.append({"column": column(f.get("column"), "filter"), "op": op, "value": value})
            agg = item.get("aggregate")
            if agg:
                group = [column(c, "group by") for c in agg.get("group_by") or []]
                metrics = []
                for m in agg.get("metrics") or []:
                    op = m.get("op")
                    require(op in OPS, 422, "invalid_spec", f"Unsupported aggregate {op!r}.")
                    col = None if op == "count" and not m.get("column") else column(m.get("column"), "aggregate")
                    out = m.get("as") or (f"{op}_{col}" if col else "row_count")
                    require(sql_name(out), 422, "invalid_spec", f"Use a plain name for {out!r}.")
                    metrics.append({"op": op, "column": col, "as": out})
                require(metrics, 422, "invalid_spec", "An aggregate needs at least one metric.")
                kinds = {c: _type(columns[c]) for c in group}
                for m in metrics:
                    kinds[m["as"]] = ("bigint" if m["op"] in {"count", "count_distinct"} else "numeric" if m["op"] in {"sum", "avg"}
                                      else _type(columns[m["column"]]))
                output = list(kinds)
            else:
                group, metrics = [], []
                picked = item.get("columns") or [c for c in columns if c not in pii and not personal(c)]
                output = [column(c, "columns") for c in picked]
                kinds = {c: _type(columns[c]) for c in output}
            require(output, 422, "invalid_spec", f"Input {alias} selects no columns.")
            join = None
            if i and combine == "join":
                j = item.get("join") or {}
                how = j.get("how", "left")
                require(how in HOWS, 422, "invalid_spec", f"Join {alias} as inner, left, right or full.")
                on = j.get("on") or []
                require(on, 422, "invalid_spec", f"Say which columns join {alias} to the earlier inputs.")
                pairs = []
                for pair in on:
                    left = str(pair.get("left", ""))
                    la, _, lc = left.partition(".")
                    prior = next((p for p in plan if p["alias"] == la), None)
                    require(prior and lc in prior["kinds"], 422, "invalid_spec", f"{left!r} isn't a column of an earlier input.")
                    rc = pair.get("right")
                    require(rc in kinds, 422, "invalid_spec", f"{rc!r} isn't a column of {alias}.")
                    pairs.append((la, lc, rc))
                join = {"how": how, "on": pairs}
            plan.append({"alias": alias, "workspace": ws, "table": table, "filters": filters, "group_by": group,
                         "metrics": metrics, "output": output, "kinds": kinds, "join": join,
                         "label": self.sources.settings.get(ws, {}).get("label", ws)})
        columns_out = self._outputs(spec, plan, combine)
        key = spec.get("key") or {"type": "surrogate"}
        ktype = key.get("type", "surrogate")
        require(ktype in {"surrogate", "natural"}, 422, "invalid_spec", "The key is surrogate or natural.")
        names = [c["name"] for c in columns_out]
        if ktype == "natural":
            kcols = key.get("columns") or []
            require(kcols and all(c in names for c in kcols), 422, "invalid_spec", "A natural key lists output columns.")
            key = {"type": "natural", "columns": kcols, "name": None}
        else:
            kname = key.get("name") or f"{slug(name)}_id"
            require(sql_name(kname) and kname not in names, 422, "invalid_spec", f"Key name {kname!r} clashes or isn't plain.")
            key = {"type": "surrogate", "name": kname, "columns": [kname]}
        return {"name": name, "slug": slug(name), "description": str(spec.get("description") or "")[:300],
                "combine": combine, "inputs": plan, "columns": columns_out, "key": key, "dedupe": bool(spec.get("dedupe"))}

    def _outputs(self, spec, plan, combine):
        if combine == "union":
            mapping = spec.get("union_columns")
            if not mapping:  # same-named columns across inputs
                common = [c for c in plan[0]["output"] if all(c in p["kinds"] for p in plan)]
                require(common, 422, "invalid_spec", "The inputs share no column names; map them with union_columns.")
                mapping = [{"name": c, "from": {p["alias"]: c for p in plan}} for c in common]
            out = []
            for m in mapping:
                require(sql_name(m.get("name")), 422, "invalid_spec", f"Use a plain output name, not {m.get('name')!r}.")
                frm = m.get("from") or {}
                for alias, col in frm.items():
                    p = next((p for p in plan if p["alias"] == alias), None)
                    require(p and (col is None or col in p["kinds"]), 422, "invalid_spec", f"{alias}.{col} isn't an input column.")
                kinds = {plan_kind for p in plan if (c := frm.get(p["alias"])) for plan_kind in [p["kinds"][c]]}
                kind = kinds.pop() if len(kinds) == 1 else ("numeric" if kinds <= NUMERIC else "text")
                out.append({"name": m["name"], "type": kind, "from": {p["alias"]: frm.get(p["alias"]) for p in plan}})
            out.append({"name": "source", "type": "text", "from": {p["alias"]: f"'{p['label']} · {p['table']}'" for p in plan},
                        "literal": True})
            return out
        requested = spec.get("columns")
        if requested:
            out = []
            for c in requested:
                alias, _, col = str(c.get("from", "")).partition(".")
                p = next((p for p in plan if p["alias"] == alias), None)
                require(p and col in p["kinds"], 422, "invalid_spec", f"{c.get('from')!r} isn't an input column.")
                nm = c.get("name") or col
                require(sql_name(nm), 422, "invalid_spec", f"Use a plain output name, not {nm!r}.")
                out.append({"name": nm, "type": p["kinds"][col], "alias": alias, "column": col})
        else:
            out, joined = [], {(p["alias"], rc) for p in plan if p["join"] for _, _, rc in p["join"]["on"]}
            seen = set()
            for p in plan:
                for col in p["output"]:
                    if (p["alias"], col) in joined and p["join"] and p["join"]["how"] in {"left", "inner"}:
                        continue  # the join column already comes from the left side
                    nm = col if col not in seen else f"{p['alias']}_{col}"
                    seen.add(nm)
                    out.append({"name": nm, "type": p["kinds"][col], "alias": p["alias"], "column": col})
        names = [c["name"] for c in out]
        require(len(names) == len(set(names)), 422, "invalid_spec", "Two output columns have the same name.")
        require(len(out) <= 200, 422, "invalid_spec", "Keep datasets to 200 columns.")
        return out

    # Reading sources -----------------------------------------------------------------------------------------
    def _source_sql(self, p, limit):
        schema, table = p["table"].split(".", 1)
        if p["metrics"]:
            parts = [S.Identifier(c) for c in p["group_by"]]
            for m in p["metrics"]:
                col = S.Identifier(m["column"]) if m["column"] else S.SQL("*")
                fn = {"count_distinct": S.SQL("COUNT(DISTINCT {})").format(col),
                      "count": S.SQL("COUNT({})").format(col)}.get(m["op"]) or S.SQL(m["op"].upper() + "({})").format(col)
                parts.append(S.SQL("{} AS {}").format(fn, S.Identifier(m["as"])))
        else:
            parts = [S.Identifier(c) for c in p["output"]]
        query = S.SQL("SELECT {} FROM {}.{}").format(S.SQL(", ").join(parts), S.Identifier(schema), S.Identifier(table))
        params, where = [], []
        for f in p["filters"]:
            if f["op"] == "not_null":
                where.append(S.SQL("{} IS NOT NULL").format(S.Identifier(f["column"])))
            elif f["op"] == "in":
                where.append(S.SQL("{} = ANY(%s)").format(S.Identifier(f["column"])))
                params.append(list(f["value"]))
            else:
                where.append(S.SQL("{} " + FILTER_OPS[f["op"]] + " %s").format(S.Identifier(f["column"])))
                params.append(f["value"])
        if where:
            query += S.SQL(" WHERE ") + S.SQL(" AND ").join(where)
        if p["group_by"]:
            query += S.SQL(" GROUP BY ") + S.SQL(", ").join(S.Identifier(c) for c in p["group_by"])
        query += S.SQL(" LIMIT {}").format(S.Literal(limit + 1))
        return query, params

    def _stage(self, conn, schema, p, limit, temp=False):
        """Copy one input's selected rows from its (read-only) source into a staging table."""
        name = f"_in_{p['alias']}"
        target = S.Identifier(name) if temp else S.SQL("{}.{}").format(S.Identifier(schema), S.Identifier(name))
        cols = S.SQL(", ").join(S.SQL("{} {}").format(S.Identifier(c), S.SQL(p["kinds"][c])) for c in p["kinds"])
        conn.execute(S.SQL("CREATE {} TABLE {} ({})").format(S.SQL("TEMP") if temp else S.SQL(""), target, cols))
        query, params = self._source_sql(p, limit)
        names = list(p["kinds"])
        masked = [i for i, c in enumerate(names) if c in self._masked(p["workspace"], p["table"])]
        count = 0
        url = self.sources.url(p["workspace"])
        if is_sqlite(url):  # a SQLite file (F28): its rows come through query.py
            with conn.cursor().copy(S.SQL("COPY {} ({}) FROM STDIN").format(target, S.SQL(", ").join(S.Identifier(c) for c in names))) as copy:
                batch = []
                for row in lite_source(url, p, limit):
                    count += 1
                    if count > limit:
                        break
                    batch.append(row)
                    if len(batch) >= MASK_BATCH:
                        for r in self._mask_rows(p["workspace"], p["table"], names, masked, batch):
                            copy.write_row(r)
                        batch = []
                for r in self._mask_rows(p["workspace"], p["table"], names, masked, batch):
                    copy.write_row(r)
            return name, count
        with psycopg.connect(url, connect_timeout=8) as src:
            src.execute("SET TRANSACTION READ ONLY")
            src.execute(S.SQL("SET statement_timeout = {}").format(S.Literal(TIMEOUT_MS)))
            with src.cursor(name="siq_stage") as cur, conn.cursor().copy(
                    S.SQL("COPY {} ({}) FROM STDIN").format(target, S.SQL(", ").join(S.Identifier(c) for c in names))) as copy:
                cur.itersize = 5000
                cur.execute(query, params)
                batch: list = []
                for row in cur:
                    count += 1
                    if count > limit:
                        break
                    batch.append(row)
                    if len(batch) >= MASK_BATCH:
                        for r in self._mask_rows(p["workspace"], p["table"], names, masked, batch):
                            copy.write_row(r)
                        batch = []
                for r in self._mask_rows(p["workspace"], p["table"], names, masked, batch):
                    copy.write_row(r)
        return name, count

    def _masked(self, workspace, table) -> set[str]:
        return set(self.sources.settings.get(workspace, {}).get("mask", {}).get(table, []))

    def _mask_rows(self, workspace, table, names, masked, rows):
        """Rows with personal spans masked in the masked columns (emails or phone numbers inside notes)."""
        if not masked or not rows:
            return rows
        rows = [list(r) for r in rows]
        for i in masked:
            for r, v in zip(rows, self.sources.mask(workspace, table, names[i], [r[i] for r in rows])):
                r[i] = v
        return rows

    def _select(self, plan, schema=None):
        def rel(p):
            name = S.Identifier(f"_in_{p['alias']}")
            return S.SQL("{}.{}").format(S.Identifier(schema), name) if schema else name
        a = S.Identifier
        if plan["combine"] == "union":
            parts = []
            for p in plan["inputs"]:
                cols = []
                for c in plan["columns"]:
                    src = c["from"].get(p["alias"])
                    if c.get("literal"):
                        cols.append(S.SQL("{}::text AS {}").format(S.Literal(src.strip("'")), a(c["name"])))
                    elif src is None:
                        cols.append(S.SQL("NULL::{} AS {}").format(S.SQL(c["type"]), a(c["name"])))
                    else:
                        cols.append(S.SQL("{}::{} AS {}").format(a(src), S.SQL(c["type"]), a(c["name"])))
                parts.append(S.SQL("SELECT {} FROM {}").format(S.SQL(", ").join(cols), rel(p)))
            body = S.SQL(" UNION ALL ").join(parts)
            return S.SQL("SELECT {}* FROM ({}) u").format(S.SQL("DISTINCT ") if plan["dedupe"] else S.SQL(""), body)
        first = plan["inputs"][0]
        source = S.SQL("{} AS {}").format(rel(first), a(first["alias"]))
        for p in plan["inputs"][1:]:
            cond = S.SQL(" AND ").join(S.SQL("{}.{} = {}.{}").format(a(la), a(lc), a(p["alias"]), a(rc))
                                       for la, lc, rc in p["join"]["on"])
            source += S.SQL(" {} {} AS {} ON {}").format(S.SQL(HOWS[p["join"]["how"]]), rel(p), a(p["alias"]), cond)
        cols = S.SQL(", ").join(S.SQL("{}.{} AS {}").format(a(c["alias"]), a(c["column"]), a(c["name"])) for c in plan["columns"])
        return S.SQL("SELECT {}{} FROM {}").format(S.SQL("DISTINCT ") if plan["dedupe"] else S.SQL(""), cols, source)

    def _stats(self, conn, plan, rel_prefix=None):
        """Join match rates, so the preview says how well the keys lined up."""
        notes = []
        for p in plan["inputs"][1:]:
            if not p["join"] or p["join"]["how"] not in {"left", "inner"}:
                continue
            la, lc, rc = p["join"]["on"][0]
            left = next(x for x in plan["inputs"] if x["alias"] == la)
            lt = S.Identifier(f"_in_{la}") if not rel_prefix else S.SQL("{}.{}").format(S.Identifier(rel_prefix), S.Identifier(f"_in_{la}"))
            rt = S.Identifier(f"_in_{p['alias']}") if not rel_prefix else S.SQL("{}.{}").format(S.Identifier(rel_prefix), S.Identifier(f"_in_{p['alias']}"))
            total, matched = conn.execute(S.SQL(
                "SELECT count(*), count(*) FILTER (WHERE EXISTS (SELECT 1 FROM {} r WHERE r.{} = l.{})) FROM {} l").format(
                rt, S.Identifier(rc), S.Identifier(lc), lt)).fetchone()
            repeats = conn.execute(S.SQL(
                "SELECT count(*) FILTER (WHERE n > 1), coalesce(max(n), 0) FROM (SELECT count(*) n FROM {} GROUP BY {}) g").format(
                rt, S.Identifier(rc))).fetchone()
            notes.append({"left": f"{left['label']} · {left['table']}", "right": f"{p['label']} · {p['table']}",
                          "on": f"{la}.{lc} = {p['alias']}.{rc}", "matched": matched, "total": total,
                          "repeated_keys": repeats[0], "max_repeat": repeats[1]})
        return notes

    # Preview and create ---------------------------------------------------------------------------------------
    def preview(self, spec: dict, owned: set[str]) -> dict:
        self.ensure()
        plan = self.validate(spec, owned)
        with self._write() as conn:
            counts = {}
            for p in plan["inputs"]:
                _, n = self._stage(conn, None, p, PREVIEW_ROWS, temp=True)
                counts[p["alias"]] = n
            query = self._select(plan)
            total = conn.execute(S.SQL("SELECT count(*) FROM ({}) q").format(query)).fetchone()[0]
            cur = conn.execute(S.SQL("SELECT * FROM ({}) q LIMIT 8").format(query))
            names = [d.name for d in cur.description]
            rows = [{k: _plain(v) for k, v in zip(names, r)} for r in cur.fetchall()]
            notes = self._stats(conn, plan)
            key_issue = None
            if plan["key"]["type"] == "natural":
                dup = conn.execute(S.SQL("SELECT count(*) FROM (SELECT 1 FROM ({}) q GROUP BY {} HAVING count(*) > 1) d").format(
                    query, S.SQL(", ").join(S.Identifier(c) for c in plan["key"]["columns"]))).fetchone()[0]
                if dup:
                    key_issue = f"{dup} key value(s) repeat, so {', '.join(plan['key']['columns'])} can't be the primary key."
            conn.rollback()
        sampled = any(n > PREVIEW_ROWS for n in counts.values())
        return {"plan": self.describe(plan), "spec": self.spec_of(plan, spec), "rows": rows, "row_count": total,
                "input_rows": counts, "sampled": sampled, "joins": notes, "key_issue": key_issue}

    def create(self, spec: dict, owned: set[str], actor: str, email: str, correlation: str) -> dict:
        self.ensure()
        plan = self.validate(spec, owned)
        schema, table = f"ds_{plan['slug']}", plan["slug"]
        require(plan["slug"] not in self.sources.settings and not self._exists(schema), 409, "dataset_exists",
                f"A dataset named {plan['name']!r} already exists. Pick another name.")
        started = time.time()
        with self._write() as conn:
            conn.execute(S.SQL("CREATE SCHEMA {}").format(S.Identifier(schema)))
            counts = {}
            for p in plan["inputs"]:
                _, n = self._stage(conn, schema, p, MAX_ROWS)
                require(n <= MAX_ROWS, 413, "too_large",
                        f"{p['table']} has more than {MAX_ROWS:,} matching rows. Add a filter or aggregate it first.")
                counts[p["alias"]] = n
            query = self._select(plan, schema)
            target = S.SQL("{}.{}").format(S.Identifier(schema), S.Identifier(table))
            notes = self._stats(conn, plan, schema)
            if plan["key"]["type"] == "surrogate":
                conn.execute(S.SQL("CREATE TABLE {} AS SELECT row_number() OVER () AS {}, q.* FROM ({}) q").format(
                    target, S.Identifier(plan["key"]["name"]), query))
            else:
                conn.execute(S.SQL("CREATE TABLE {} AS {}").format(target, query))
            try:
                conn.execute(S.SQL("ALTER TABLE {} ADD PRIMARY KEY ({})").format(
                    target, S.SQL(", ").join(S.Identifier(c) for c in plan["key"]["columns"])))
            except psycopg.errors.UniqueViolation:
                conn.rollback()
                require(False, 422, "key_not_unique",
                        f"{', '.join(plan['key']['columns'])} repeats, so it can't be the primary key. Use a new surrogate key.")
            except psycopg.errors.NotNullViolation:
                conn.rollback()
                require(False, 422, "key_has_nulls", f"{', '.join(plan['key']['columns'])} has empty values; use a surrogate key.")
            for p in plan["inputs"]:
                conn.execute(S.SQL("DROP TABLE {}.{}").format(S.Identifier(schema), S.Identifier(f"_in_{p['alias']}")))
            rows = conn.execute(S.SQL("SELECT count(*) FROM {}").format(target)).fetchone()[0]
            conn.execute(S.SQL("COMMENT ON TABLE {} IS {}").format(target, S.Literal(
                plan["description"] or f"Built by LinkIQ from {', '.join(p['label'] + ' · ' + p['table'] for p in plan['inputs'])}")))
            self._grant(conn, schema)
            conn.commit()
        lineage = {"kind": "combined", "spec": self.spec_of(plan, spec), "plan": self.describe(plan), "rows": rows,
                   "input_rows": counts, "joins": notes, "seconds": round(time.time() - started, 2),
                   "schema": schema, "table": table, "created_at": time.time(), "creator": actor}
        return self._register(plan["name"], schema, lineage, actor, email, correlation)

    def _exists(self, schema) -> bool:
        with psycopg.connect(self.url) as conn:
            return bool(conn.execute("SELECT 1 FROM information_schema.schemata WHERE schema_name = %s", (schema,)).fetchone())

    def _register(self, name, schema, lineage, actor, email, correlation) -> dict:
        made = self.sources.register(actor, email, name, self.reader_url, [schema], correlation,
                                     dataset=True, workspace=slug(name))
        with self.store.transaction(SPACE) as conn:
            self.store.put(conn, SPACE, "datasets", made["workspace"], actor, correlation, lineage)
        return {**made, "dataset": lineage}

    @staticmethod
    def spec_of(plan, original):
        return {k: original[k] for k in ("name", "description", "combine", "inputs", "columns", "union_columns", "key", "dedupe")
                if k in original}

    @staticmethod
    def describe(plan) -> dict:
        steps = []
        for p in plan["inputs"]:
            what = (f"{', '.join(m['op'].replace('_', ' ') + ' of ' + (m['column'] or 'rows') + ' as ' + m['as'] for m in p['metrics'])}"
                    f" per {', '.join(p['group_by']) or 'everything'}") if p["metrics"] else f"{len(p['output'])} columns"
            filt = "; where " + " and ".join(f"{f['column']} {f['op']} {f['value']}" for f in p["filters"]) if p["filters"] else ""
            join = (f"; {p['join']['how']} join on " + ", ".join(f"{la}.{lc} = {p['alias']}.{rc}" for la, lc, rc in p["join"]["on"])
                    if p["join"] else "")
            steps.append({"alias": p["alias"], "source": f"{p['label']} · {p['table']}", "workspace": p["workspace"],
                          "table": p["table"], "detail": what + filt + join})
        return {"name": plan["name"], "combine": plan["combine"], "inputs": steps,
                "columns": [c["name"] for c in plan["columns"]], "key": plan["key"], "dedupe": plan["dedupe"]}

    # Listing and removal --------------------------------------------------------------------------------------
    def lineage(self, workspace) -> dict | None:
        with self.store.engine.connect() as conn:
            found = self.store.record(conn, SPACE, "datasets", workspace)
        return found["data"] if found else None

    def mine(self, actor, workspaces) -> list[dict]:
        out = []
        for record in self.store.records(SPACE, "datasets", latest=True, limit=1000):
            ws, data = record["id"], record["data"]
            if ws in workspaces and not data.get("removed") and ws in self.sources.settings:
                out.append({"workspace": ws, "route_id": self.sources.route_id(ws),
                            "name": self.sources.settings[ws].get("label", ws), **{k: data.get(k) for k in (
                                "kind", "plan", "rows", "table", "tables", "schema", "created_at", "joins", "prepared", "csv")},
                            "source": {k: v for k, v in (data.get("source") or {}).items() if k != "secret"} or None})
        return sorted(out, key=lambda d: -(d.get("created_at") or 0))

    def remove(self, workspace, actor, correlation):
        found = self.lineage(workspace)
        require(found and not found.get("removed"), 404, "not_found", "Dataset not found.")
        self.sources.disconnect(workspace, actor, correlation)
        with self._write() as conn:
            conn.execute(S.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(S.Identifier(found["schema"])))
            conn.commit()
        with self.store.transaction(SPACE) as conn:
            rec = self.store.record(conn, SPACE, "datasets", workspace)
            self.store.put(conn, SPACE, "datasets", workspace, actor, correlation, {**rec["data"], "removed": True},
                           expected_version=rec["version"])

    # CSV ------------------------------------------------------------------------------------------------------
    @staticmethod
    def infer(rows: list[list[str]]) -> list[str]:
        def kind(values):
            vals = [v.strip() for v in values if v is not None and v.strip().lower() not in MISSING]
            if not vals:
                return "text"
            if all(re.fullmatch(r"[-+]?\d{1,18}", v) for v in vals):
                return "bigint"
            # commas only as thousands separators: a European "3,5" stays text, never 35
            if all(re.fullmatch(r"[-+]?((\d{1,3}(,\d{3})+|\d+)\.?\d*|\.\d+)([eE][-+]?\d+)?", v) for v in vals):
                return "numeric"
            if all(v.lower() in {"true", "false", "yes", "no", "t", "f"} for v in vals):
                return "boolean"
            if all(re.fullmatch(r"\d{4}-\d{2}-\d{2}", v) for v in vals):
                return "date"
            if all(re.fullmatch(r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:?\d{2})?", v) for v in vals):
                return "timestamp without time zone"
            return "text"
        width = max(len(r) for r in rows) if rows else 0
        return [kind([r[i] if i < len(r) else "" for r in rows]) for i in range(width)]

    def _parse_csv(self, text):
        """(header, rows, column names, column types) of a CSV text."""
        require(len(text.encode()) <= MAX_CSV_BYTES, 413, "too_large", f"CSV files up to {MAX_CSV_BYTES // (1024 * 1024)} MB.")
        text = text.replace("\x00", "")  # Postgres text can't hold NUL
        sample = text[:4096]
        try:
            dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
        except csv.Error:
            dialect = csv.excel
        try:
            reader = list(csv.reader(io.StringIO(text), dialect))
        except csv.Error as exc:
            raise Denied(422, "invalid_file", f"That file can't be read as CSV ({exc}). Check for an unclosed quote.") from None
        header, rows = (reader[0] if reader else []), [r for r in reader[1:] if any(c.strip() for c in r)]
        require(header and rows, 422, "empty_csv", "The CSV needs a header row and at least one data row.")
        require(len(rows) <= MAX_ROWS, 413, "too_large", f"CSV files up to {MAX_ROWS:,} rows.")
        width = max(i + 1 for r in rows for i, c in enumerate(r) if c.strip()) if rows else 0
        header = header + [""] * max(0, width - len(header))  # cells past the header get a column, never dropped
        require(len(header) <= MAX_COLUMNS, 413, "too_large", f"CSV files up to {MAX_COLUMNS} columns.")
        cols, seen = [], set()
        for i, h in enumerate(header):
            plain = unicodedata.normalize("NFKD", h or "").encode("ascii", "ignore").decode()  # Café -> cafe
            c = re.sub(r"[^a-z0-9]+", "_", plain.strip().lower()).strip("_")[:56] or f"column_{i + 1}"
            c = c if re.match(r"[a-z_]", c) else f"c_{c}"
            base, n = c, 2
            while c in seen:
                c, n = f"{base}_{n}", n + 1
            seen.add(c)
            cols.append(c)
        kinds = self.infer(rows)[:len(cols)]
        return header, rows, cols, kinds + ["text"] * (len(cols) - len(kinds))

    def import_csv(self, name, text, key, actor, email, correlation, source: dict | None = None) -> dict:
        self.ensure()
        require(NAME.fullmatch(name.strip()), 422, "invalid_name", "Name the dataset with 2-40 letters, digits, spaces or dashes.")
        header, rows, cols, kinds = self._parse_csv(text)
        plan_slug = slug(name)
        schema, table = f"ds_{plan_slug}", plan_slug
        require(plan_slug not in self.sources.settings and not self._exists(schema), 409, "dataset_exists",
                f"A dataset named {name!r} already exists. Pick another name.")
        kname = key or f"{plan_slug}_id"
        require(sql_name(kname), 422, "invalid_spec", "Use a plain key name.")
        natural = kname in cols
        with self._write() as conn:
            conn.execute(S.SQL("CREATE SCHEMA {}").format(S.Identifier(schema)))
            self._load(conn, schema, table, cols, kinds, rows, kname, natural)
            conn.commit()
        lineage = {"source": source, "kind": "csv", "csv": {"columns": dict(zip(cols, kinds)), "renamed": {h: c for h, c in zip(header, cols) if h != c}},
                   "rows": len(rows), "schema": schema, "table": table, "created_at": time.time(), "creator": actor,
                   "plan": {"name": name, "combine": "csv", "inputs": [], "columns": cols, "key": {"type": "natural" if natural else "surrogate", "columns": [kname]}}}
        return self._register(name, schema, lineage, actor, email, correlation)

    def import_tables(self, name, parts, key, actor, email, correlation, source: dict | None = None) -> dict:
        """Several tables in one dataset (an Excel workbook's chosen sheets, F28): `parts` is [(sheet, CSV text)]. Each
        sheet becomes a table named after it, with its own key (`key` when the sheet has that column, else
        `<table>_id`). All of them are loaded in one transaction."""
        self.ensure()
        require(NAME.fullmatch(name.strip()), 422, "invalid_name", "Name the dataset with 2-40 letters, digits, spaces or dashes.")
        require(parts, 422, "no_sheet", "Choose at least one sheet.")
        plan_slug = slug(name)
        schema = f"ds_{plan_slug}"
        require(plan_slug not in self.sources.settings and not self._exists(schema), 409, "dataset_exists",
                f"A dataset named {name!r} already exists. Pick another name.")
        loaded, taken = [], set()
        for label, text in parts:
            header, rows, cols, kinds = self._parse_csv(text)
            table = slug(str(label)) or "sheet"
            table = table if re.match(r"[a-z_]", table) else f"s_{table}"
            while table in taken:
                table = f"{table[:27]}_{len(taken) + 1}"
            taken.add(table)
            kname = key if key and key in cols else f"{table}_id"
            require(sql_name(kname), 422, "invalid_spec", "Use a plain key name.")
            loaded.append({"sheet": str(label), "table": table, "header": header, "rows": rows, "cols": cols, "kinds": kinds,
                           "key": kname, "natural": kname in cols})
        require(sum(len(p["rows"]) for p in loaded) <= MAX_ROWS, 413, "too_large", f"Datasets up to {MAX_ROWS:,} rows in all.")
        with self._write() as conn:
            conn.execute(S.SQL("CREATE SCHEMA {}").format(S.Identifier(schema)))
            for p in loaded:
                self._load(conn, schema, p["table"], p["cols"], p["kinds"], p["rows"], p["key"], p["natural"])
            conn.commit()
        tables = [{"sheet": p["sheet"], "table": p["table"], "rows": len(p["rows"]), "columns": p["cols"],
                   "key": {"type": "natural" if p["natural"] else "surrogate", "columns": [p["key"]]}} for p in loaded]
        first = loaded[0]
        lineage = {"source": source, "kind": "csv", "csv": {"columns": dict(zip(first["cols"], first["kinds"])),
                                                           "renamed": {h: c for h, c in zip(first["header"], first["cols"]) if h != c}},
                   "rows": sum(t["rows"] for t in tables), "schema": schema, "table": first["table"], "tables": tables,
                   "created_at": time.time(), "creator": actor,
                   "plan": {"name": name, "combine": "csv", "inputs": [], "columns": first["cols"], "key": tables[0]["key"]}}
        return self._register(name, schema, lineage, actor, email, correlation)

    def replace_csv(self, workspace, text, source: dict | None, actor, correlation, table: str | None = None) -> dict:
        """Refresh an imported table (a file URL or Google Sheet, F28) in place: same dataset, workspace, members and
        key; new rows and, if the file changed shape, new columns. The caller profiles the workspace again. `table`:
        which table of a several-sheet import."""
        found = self.lineage(workspace)
        require(found and not found.get("removed") and found.get("kind") == "csv" and found.get("table"),
                404, "not_refreshable", "Only datasets imported from a file URL or Google Sheet can be refreshed.")
        entry = next((t for t in found.get("tables") or [] if t["table"] == (table or found["table"])), None)
        require(entry or not table, 404, "not_refreshable", "That dataset has no such table.")
        header, rows, cols, kinds = self._parse_csv(text)
        key = (entry or found["plan"])["key"]
        kname = key["columns"][0]
        natural = key["type"] == "natural"
        require(not natural or kname in cols, 422, "key_missing", f"The new file no longer has the key column {kname}.")
        schema, table = found["schema"], (entry or found)["table"]
        with self._write() as conn:
            conn.execute(S.SQL("DROP TABLE IF EXISTS {}.{} CASCADE").format(S.Identifier(schema), S.Identifier(table)))
            self._load(conn, schema, table, cols, kinds, rows, kname, natural)
            conn.commit()
        with self.store.transaction(SPACE) as conn:
            rec = self.store.record(conn, SPACE, "datasets", workspace)
            data = {**rec["data"], "source": source or rec["data"].get("source"), "refreshed_at": time.time()}
            if entry:
                data["tables"] = [t | {"rows": len(rows), "columns": cols} if t["table"] == table else t for t in data["tables"]]
                data["rows"] = sum(t["rows"] for t in data["tables"])
            if table == found["table"]:
                data |= {"csv": {"columns": dict(zip(cols, kinds)), "renamed": {h: c for h, c in zip(header, cols) if h != c}},
                         "plan": {**rec["data"]["plan"], "columns": cols}}
                data["rows"] = data["rows"] if entry else len(rows)
            self.store.put(conn, SPACE, "datasets", workspace, actor, correlation, data, expected_version=rec["version"])
        return {"workspace": workspace, "rows": len(rows), "columns": cols, "table": table}

    def _load(self, conn, schema, table, cols, kinds, rows, kname, natural):
        """Create `schema.table` with the columns and rows, its primary key and read grants (inside the caller's
        transaction)."""
        def cast(v, k):
            v = (v or "").strip()
            if v.lower() in MISSING:
                return None
            if k == "boolean":
                return v.lower() in {"true", "yes", "t"}
            if k == "numeric":
                return v.replace(",", "")
            return v
        target = S.SQL("{}.{}").format(S.Identifier(schema), S.Identifier(table))
        defs = ([] if natural else [S.SQL("{} bigint GENERATED ALWAYS AS IDENTITY").format(S.Identifier(kname))]) + [
            S.SQL("{} {}").format(S.Identifier(c), S.SQL(k)) for c, k in zip(cols, kinds)]
        conn.execute(S.SQL("CREATE TABLE {} ({})").format(target, S.SQL(", ").join(defs)))
        try:
            with conn.cursor().copy(S.SQL("COPY {} ({}) FROM STDIN").format(
                    target, S.SQL(", ").join(S.Identifier(c) for c in cols))) as copy:
                for r in rows:
                    copy.write_row([cast(r[i] if i < len(r) else "", k) for i, k in enumerate(kinds)])
        except psycopg.errors.DataError as exc:  # e.g. 2024-02-30 in a date column; the caller's transaction rolls back
            raise Denied(422, "bad_value", f"A value doesn't fit its column ({str(exc).splitlines()[0][:160]}). "
                                           "Fix it in the file and import again.") from None
        try:
            conn.execute(S.SQL("ALTER TABLE {} ADD PRIMARY KEY ({})").format(target, S.Identifier(kname)))
        except (psycopg.errors.UniqueViolation, psycopg.errors.NotNullViolation):
            conn.rollback()
            require(False, 422, "key_not_unique", f"{kname} repeats or is empty, so it can't be the primary key.")
        self._grant(conn, schema)

    def export_csv(self, workspace, table, withheld: set[str]):
        """Stream every non-personal column of a table as CSV, with personal spans masked in masked columns."""
        cols = [c for c, _ in self.sources.columns(workspace).get(table, []) if c not in withheld and not personal(c)]
        require(cols, 404, "unknown_table", "No such table, or nothing in it can be exported.")
        schema, name = table.split(".", 1)
        query = S.SQL("SELECT {} FROM {}.{} LIMIT {}").format(S.SQL(", ").join(S.Identifier(c) for c in cols),
                                                         S.Identifier(schema), S.Identifier(name), S.Literal(MAX_ROWS))
        url = self.sources.url(workspace)
        masked = [i for i, c in enumerate(cols) if c in self._masked(workspace, table)]

        def rows():
            buf = io.StringIO()
            w = csv.writer(buf)
            w.writerow(cols)
            yield buf.getvalue()
            if is_sqlite(url):  # a SQLite file (F28)
                for batch in lite_select(url, table, cols, MAX_ROWS, MASK_BATCH):
                    buf.seek(0)
                    buf.truncate()
                    for r in self._mask_rows(workspace, table, cols, masked, batch):
                        w.writerow(["'" + v if isinstance(v, str) and v[:1] in "=+-@\t\r" else _plain(v) for v in r])
                    yield buf.getvalue()
                return
            with psycopg.connect(url, connect_timeout=8) as conn:
                conn.execute("SET TRANSACTION READ ONLY")
                with conn.cursor(name="siq_export") as cur:
                    cur.itersize = 5000
                    cur.execute(query)
                    while batch := cur.fetchmany(MASK_BATCH):
                        buf.seek(0)
                        buf.truncate()
                        for r in self._mask_rows(workspace, table, cols, masked, batch):
                            w.writerow(["'" + v if isinstance(v, str) and v[:1] in "=+-@\t\r" else _plain(v) for v in r])
                        yield buf.getvalue()
        return rows()

    # ML preparation -------------------------------------------------------------------------------------------
    def profile(self, workspace, table) -> dict:
        found = self.lineage(workspace)
        require(found and not found.get("removed"), 409, "not_a_dataset",
                "Prepare a dataset you built. To prepare a table from a connected database, first copy it into a dataset.")
        columns = self.sources.columns(workspace).get(table)
        require(columns, 404, "unknown_table", f"No table {table} in this dataset.")
        schema, name = table.split(".", 1)
        rel = S.SQL("{}.{}").format(S.Identifier(schema), S.Identifier(name))
        out = []
        with self._write() as conn:
            total = conn.execute(S.SQL("SELECT count(*) FROM {}").format(rel)).fetchone()[0]
            pk = {r[0] for r in conn.execute(
                "SELECT a.attname FROM pg_index i JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY(i.indkey) "
                "WHERE i.indrelid = %s::regclass AND i.indisprimary", (f'"{schema}"."{name}"',)).fetchall()}
            for col, kind in columns[:150]:
                t = _type(kind)
                c = S.Identifier(col)
                nonnull, distinct = conn.execute(S.SQL("SELECT count({0}), count(DISTINCT {0}) FROM {1}").format(c, rel)).fetchone()
                info = {"name": col, "type": t, "missing": total - nonnull, "distinct": distinct, "primary_key": col in pk}
                if t in NUMERIC and nonnull:
                    lo, p1, med, p99, hi, mean, sd = conn.execute(S.SQL(
                        "SELECT min({0}), percentile_cont(0.01) WITHIN GROUP (ORDER BY {0}), percentile_cont(0.5) WITHIN GROUP (ORDER BY {0}),"
                        " percentile_cont(0.99) WITHIN GROUP (ORDER BY {0}), max({0}), avg({0}), stddev_pop({0}) FROM {1}").format(c, rel)).fetchone()
                    info.update({k: _plain(v) for k, v in zip(("min", "p1", "median", "p99", "max", "mean", "std"), (lo, p1, med, p99, hi, mean, sd))})
                if nonnull and (t not in NUMERIC or distinct <= 25):
                    info["top"] = [[_plain(v), n] for v, n in conn.execute(S.SQL(
                        "SELECT {0}, count(*) FROM {1} WHERE {0} IS NOT NULL GROUP BY 1 ORDER BY 2 DESC, 1 LIMIT 16").format(c, rel)).fetchall()]
                out.append(info)
            conn.rollback()
        return {"workspace": workspace, "table": table, "rows": total, "columns": out}

    @staticmethod
    def recipe(profile: dict, target: str | None = None, exclude: list[str] | None = None, test_share: int = 20) -> dict:
        """An explained ML-preparation plan from a profile. Pure: the same profile always gives the same recipe."""
        rows = max(profile["rows"], 1)
        exclude = set(exclude or [])
        names = {c["name"] for c in profile["columns"]}
        require(target is None or target in names, 422, "unknown_column", f"There's no column {target!r} to predict.")
        key = next((c["name"] for c in profile["columns"] if c["primary_key"]), None)
        steps, columns = [], []
        for c in profile["columns"]:
            n, t, miss, distinct = c["name"], c["type"], c["missing"], c["distinct"]
            share = miss / rows
            if n == key:
                columns.append({"name": n, "action": "keep_key", "why": "Primary key: kept to trace rows, not a feature."})
            elif n == target:
                columns.append({"name": n, "action": "target", "why": "What you want to predict: kept as is; rows without it are dropped."})
            elif n in exclude:
                columns.append({"name": n, "action": "drop", "why": "You asked to leave it out."})
            elif n.endswith("_id") and distinct > 0.9 * rows:
                columns.append({"name": n, "action": "drop", "why": "An identifier (nearly unique per row), not a measurement."})
            elif distinct <= 1:
                columns.append({"name": n, "action": "drop", "why": "Same value in every row: carries no signal."})
            elif share > 0.6:
                columns.append({"name": n, "action": "drop", "why": f"{share:.0%} missing: too sparse to fill in reliably."})
            elif t in NUMERIC and not (n.endswith("_id") and distinct <= 25):
                if n.endswith("_id") and distinct > 0.9 * rows:
                    columns.append({"name": n, "action": "drop", "why": "An identifier (nearly unique per row), not a measurement."})
                    continue
                lo, hi = c.get("p1"), c.get("p99")
                columns.append({"name": n, "action": "numeric", "impute": c.get("median"), "clip": [lo, hi],
                                "flag_missing": miss > 0,
                                "why": f"Number: {'fill ' + str(miss) + ' missing with the median ' + _fmt(c.get('median')) + '; ' if miss else ''}"
                                       f"cap outliers to {_fmt(lo)}…{_fmt(hi)} (1st–99th percentile); scale to mean 0, sd 1."})
            elif t == "boolean":
                columns.append({"name": n, "action": "boolean", "why": "Yes/no: becomes 1/0" + (", missing as 0 plus a flag." if miss else ".")})
            elif t in {"date", "timestamp without time zone", "timestamp with time zone"}:
                columns.append({"name": n, "action": "date", "flag_missing": miss > 0,
                                "why": "Date: split into year, month and day of week (missing filled with the median)."})
            elif distinct <= 25 or distinct <= 0.05 * rows:
                top = [v for v, _ in (c.get("top") or [])][:15]
                columns.append({"name": n, "action": "category", "categories": [str(v).strip().lower() for v in top],
                                "why": f"Category with {distinct} values: one 0/1 column for each of the top {len(top)}"
                                       f"{', the rest as “other”' if distinct > len(top) else ''}; missing becomes “unknown”."})
            elif key:
                columns.append({"name": n, "action": "text", "dims": TEXT_DIMS,
                                "why": f"Free text with {distinct} different values: embedded with Superlinked SIE and reduced "
                                       f"to {TEXT_DIMS} numeric features (PCA), so similar texts get similar numbers."})
            else:
                columns.append({"name": n, "action": "drop", "why": f"Free text with {distinct} different values: not usable as is."})
        steps.append("Remove exact duplicate rows (ignoring the key).")
        if target:
            steps.append(f"Drop rows where {target} is missing.")
        steps.append(f"Add a split column: about {100 - test_share}% train, {test_share}% test, fixed by a hash of the key so it never changes between runs.")
        return {"table": profile["table"], "key": key, "target": target, "test_share": test_share, "columns": columns, "steps": steps,
                "rows_before": profile["rows"]}

    def _text_features(self, conn, out, key: str, c: dict) -> list[str]:
        import numpy as np
        sie = getattr(self, "sie", None)
        require(sie is not None and sie.ready(), 503, "sie_down", "Turning text into features needs the SIE server (make sie).")
        rows = conn.execute(S.SQL("SELECT {}, COALESCE({}::text, ''), _split = 'train' FROM _work").format(
            S.Identifier(key), S.Identifier(c["name"]))).fetchall()
        texts = [r[1] for r in rows]
        vecs = np.vstack([sie.encode(texts[i:i + 256], is_query=False) for i in range(0, len(texts), 256)])
        train = np.array([bool(r[2]) for r in rows])
        fit = vecs[train] if train.sum() >= 2 else vecs  # the PCA is fitted on train rows, then applied to all
        centre = fit.mean(axis=0)
        dims = min(int(c.get("dims", TEXT_DIMS)), len(fit) - 1, vecs.shape[1])
        _, _, vt = np.linalg.svd(fit - centre, full_matrices=False)
        feats = np.round((vecs - centre) @ vt[:dims].T, 6)
        cols = [f"{c['name']}_e{i + 1}"[:60] for i in range(dims)]
        for col in cols:
            conn.execute(S.SQL("ALTER TABLE {} ADD COLUMN {} double precision").format(out, S.Identifier(col)))
        conn.execute("CREATE TEMP TABLE _textfeat (k text, v double precision[])")
        with conn.cursor().copy("COPY _textfeat (k, v) FROM STDIN") as cp:
            for r, f in zip(rows, feats):
                cp.write_row((str(r[0]), [float(x) for x in f]))
        conn.execute(S.SQL("UPDATE {} o SET {} FROM _textfeat t WHERE o.{}::text = t.k").format(
            out, S.SQL(", ").join(S.SQL("{} = t.v[{}]").format(S.Identifier(col), S.Literal(i + 1)) for i, col in enumerate(cols)),
            S.Identifier(key)))
        conn.execute("DROP TABLE _textfeat")
        return cols

    def apply_recipe(self, workspace, recipe: dict, actor, correlation) -> dict:
        table = recipe["table"]
        found = self.lineage(workspace)
        require(found and not found.get("removed"), 409, "not_a_dataset", "Prepare a dataset you built.")
        schema, name = table.split(".", 1)
        require(schema == found["schema"], 403, "forbidden", "That table isn't part of this dataset.")
        out_name = f"{name}_ml"[:60]
        src = S.SQL("{}.{}").format(S.Identifier(schema), S.Identifier(name))
        out = S.SQL("{}.{}").format(S.Identifier(schema), S.Identifier(out_name))
        key, target = recipe.get("key"), recipe.get("target")
        cols = [dict(c) for c in recipe["columns"]]  # fitted values are written into this copy, not the caller's recipe
        features = [c for c in cols if c["action"] not in {"drop", "keep_key", "target"}]
        share = int(recipe.get("test_share", 20))
        require(0 <= share <= 50, 422, "invalid_recipe", "Keep the test share between 0 and 50%.")
        a = S.Identifier
        with self._write() as conn:
            # 1. de-duplicate (and drop missing targets) into a working table
            raw = [c["name"] for c in cols if c["action"] != "keep_key"]
            part = S.SQL(", ").join(a(c) for c in raw) if raw else S.SQL("1")
            order = a(key) if key else S.SQL("1")
            where = S.SQL(" WHERE {} IS NOT NULL").format(a(target)) if target else S.SQL("")
            conn.execute(S.SQL("CREATE TEMP TABLE _work AS SELECT * FROM (SELECT s.*, row_number() OVER (PARTITION BY {} ORDER BY {}) AS _rn "
                               "FROM {} s{}) d WHERE _rn = 1").format(part, order, src, where))
            after = conn.execute("SELECT count(*) FROM _work").fetchone()[0]
            # 2. split first, then fit every statistic (medians, outlier caps, scaling, categories, text PCA) on the
            #    train rows only, so nothing about the test rows leaks into the features
            conn.execute("ALTER TABLE _work ADD COLUMN _split text")
            split_src = S.SQL("{}::text").format(a(key)) if key else S.SQL("w::text")  # no key: a hash of the row itself
            conn.execute(S.SQL("UPDATE _work w SET _split = CASE WHEN abs(hashtext({})) % 100 < {} THEN 'test' ELSE 'train' END").format(
                split_src, S.Literal(share)))
            fitted = {}
            for c in features:
                n = a(c["name"])
                if c["action"] == "numeric":
                    med, lo, hi = conn.execute(S.SQL(
                        "SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY {0}), percentile_cont(0.01) WITHIN GROUP (ORDER BY {0}), "
                        "percentile_cont(0.99) WITHIN GROUP (ORDER BY {0}) FROM _work WHERE _split = 'train'").format(n)).fetchone()
                    if med is not None:
                        c["impute"], c["clip"] = _plain(med), [_plain(lo), _plain(hi)]
                    lo, hi = c["clip"]
                    expr = S.SQL("LEAST(GREATEST(COALESCE({}::double precision, {}), {}), {})").format(
                        n, S.Literal(c["impute"]), S.Literal(lo), S.Literal(hi))
                    mean, sd = conn.execute(S.SQL("SELECT avg({0}), stddev_pop({0}) FROM _work WHERE _split = 'train'").format(expr)).fetchone()
                    fitted[c["name"]] = {"mean": _plain(mean), "std": _plain(sd) or 1.0, "median": c["impute"], "clip": c["clip"]}
                elif c["action"] == "date":
                    med = conn.execute(S.SQL("SELECT percentile_disc(0.5) WITHIN GROUP (ORDER BY {0}::date) FROM _work "
                                             "WHERE _split = 'train'").format(n)).fetchone()[0]
                    fitted[c["name"]] = {"median": _plain(med)}
                elif c["action"] == "category":
                    top = [r[0] for r in conn.execute(S.SQL(
                        "SELECT lower(trim({0}::text)), count(*) FROM _work WHERE _split = 'train' AND {0} IS NOT NULL "
                        "GROUP BY 1 ORDER BY 2 DESC, 1 LIMIT {1}").format(n, S.Literal(max(1, len(c.get("categories") or []))))).fetchall()]
                    if top:
                        c["categories"] = top
                    fitted[c["name"]] = {"categories": c["categories"]}
            # 3. write the prepared table
            select = []
            if key:
                select.append(a(key))
            if target:
                select.append(a(target))
            names = []
            for c in features:
                n = a(c["name"])
                if c["action"] == "numeric":
                    lo, hi = c["clip"]
                    f = fitted[c["name"]]
                    select.append(S.SQL("round(((LEAST(GREATEST(COALESCE({}::double precision, {}), {}), {}) - {}) / {})::numeric, 6)::double precision AS {}").format(
                        n, S.Literal(c["impute"]), S.Literal(lo), S.Literal(hi), S.Literal(f["mean"]),
                        S.Literal(f["std"] if f["std"] else 1.0), a(c["name"])))
                    names.append(c["name"])
                    if c.get("flag_missing"):
                        select.append(S.SQL("({} IS NULL)::int AS {}").format(n, a(c["name"] + "_was_missing")))
                        names.append(c["name"] + "_was_missing")
                elif c["action"] == "boolean":
                    select.append(S.SQL("COALESCE({}::int, 0) AS {}").format(n, a(c["name"])))
                    names.append(c["name"])
                elif c["action"] == "date":
                    d = S.SQL("COALESCE({}::date, {}::date)").format(n, S.Literal(fitted[c["name"]]["median"]))
                    for part_name, fn in (("year", "year"), ("month", "month"), ("dow", "dow")):
                        col = f"{c['name']}_{part_name}"[:60]
                        select.append(S.SQL("EXTRACT({} FROM {})::int AS {}").format(S.SQL(fn), d, a(col)))
                        names.append(col)
                elif c["action"] == "category":
                    norm = S.SQL("lower(trim(COALESCE({}::text, 'unknown')))").format(n)
                    onehot, col = onehot_names(c["name"], c["categories"])
                    for value, vcol in onehot:
                        select.append(S.SQL("({} = {})::int AS {}").format(norm, S.Literal(value), a(vcol)))
                        names.append(vcol)
                    select.append(S.SQL("(NOT ({} = ANY({})))::int AS {}").format(norm, S.SQL("{}::text[]").format(S.Literal(c["categories"])), a(col)))
                    names.append(col)
            select.append(S.SQL("_split AS split"))
            conn.execute(S.SQL("DROP TABLE IF EXISTS {}").format(out))
            conn.execute(S.SQL("CREATE TABLE {} AS SELECT {} FROM _work").format(out, S.SQL(", ").join(select)))
            if key:
                conn.execute(S.SQL("ALTER TABLE {} ADD PRIMARY KEY ({})").format(out, a(key)))
            for c in [c for c in features if c["action"] == "text"]:  # F15: text -> SIE embeddings -> PCA
                names += self._text_features(conn, out, key, c)
            train, test = conn.execute(S.SQL("SELECT count(*) FILTER (WHERE split = 'train'), count(*) FILTER (WHERE split = 'test') FROM {}").format(out)).fetchone()
            conn.execute(S.SQL("COMMENT ON TABLE {} IS {}").format(out, S.Literal(f"ML-ready copy of {table}, prepared by LinkIQ.")))
            self._grant(conn, schema)
            conn.commit()
        result = {"table": f"{schema}.{out_name}", "source": table, "rows_before": recipe.get("rows_before"), "rows_after": after,
                  "train": train, "test": test, "features": names, "key": key, "target": target,
                  "dropped": [{"name": c["name"], "why": c["why"]} for c in cols if c["action"] == "drop"],
                  "recipe": {**recipe, "columns": cols, "fitted": fitted, "fitted_on": "train rows only"}, "prepared_at": time.time(), "by": actor}
        with self.store.transaction(SPACE) as conn:
            rec = self.store.record(conn, SPACE, "datasets", workspace)
            prepared = [p for p in (rec["data"].get("prepared") or []) if p["table"] != result["table"]] + [
                {k: result[k] for k in ("table", "source", "rows_after", "train", "test", "target", "prepared_at")} | {"features": len(names)}]
            self.store.put(conn, SPACE, "datasets", workspace, actor, correlation,
                           {**rec["data"], "prepared": prepared, f"recipe:{out_name}": result["recipe"]},
                           expected_version=rec["version"])
        return result


    # Column labels (F40) ---------------------------------------------------------------------------------------
    # Labels are staged per job in `_linkiq_labels.<stage>` (outside every dataset schema, so no reload shares them)
    # and written into the table in one transaction at the end: questions never see a half-labelled column.
    def label_key(self, workspace, table) -> str:
        """The table's one-column primary key (rows are matched on it). Only tables of a dataset LinkIQ built."""
        found = self.lineage(workspace)
        require(found and not found.get("removed"), 409, "not_a_dataset",
                "Labels are added to datasets you built or imported. Copy a database table into a dataset first.")
        schema, name = table.split(".", 1)
        require(schema == found["schema"], 403, "forbidden", "That table isn't part of this dataset.")
        with self._write() as conn:
            keys = [r[0] for r in conn.execute(
                "SELECT a.attname FROM pg_index i JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY(i.indkey) "
                "WHERE i.indrelid = %s::regclass AND i.indisprimary", (f'"{schema}"."{name}"',)).fetchall()]
            conn.rollback()
        require(len(keys) == 1, 422, "no_key", "Labels need a table with a one-column primary key.")
        return keys[0]

    def _label_target(self, conn, stage):
        conn.execute(S.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(S.Identifier(LABEL_SCHEMA)))
        conn.execute(S.SQL("CREATE TABLE IF NOT EXISTS {}.{} (k text PRIMARY KEY, label text, score real)").format(
            S.Identifier(LABEL_SCHEMA), S.Identifier(stage)))
        return S.SQL("{}.{}").format(S.Identifier(LABEL_SCHEMA), S.Identifier(stage))

    def label_pending(self, table, column, key, stage, n) -> list[tuple[str, str]]:
        """Up to n (key, text) rows not labelled yet by this job."""
        schema, name = table.split(".", 1)
        rel = S.SQL("{}.{}").format(S.Identifier(schema), S.Identifier(name))
        with self._write() as conn:
            st = self._label_target(conn, stage)
            rows = conn.execute(S.SQL(
                "SELECT t.{k}::text, left(COALESCE(t.{c}::text, ''), 2000) FROM {rel} t WHERE NOT EXISTS "
                "(SELECT 1 FROM {st} s WHERE s.k = t.{k}::text) ORDER BY t.{k} LIMIT {n}").format(
                k=S.Identifier(key), c=S.Identifier(column), rel=rel, st=st, n=S.Literal(int(n)))).fetchall()
            conn.commit()
        return [(r[0], r[1]) for r in rows]

    def label_stage(self, stage, rows: list[tuple[str, str | None, float | None]]) -> None:
        with self._write() as conn:
            st = self._label_target(conn, stage)
            conn.cursor().executemany(S.SQL("INSERT INTO {} (k, label, score) VALUES (%s, %s, %s) ON CONFLICT (k) DO NOTHING")
                                      .format(st), rows)
            conn.commit()

    def label_drop(self, stage) -> None:
        with self._write() as conn:
            conn.execute(S.SQL("DROP TABLE IF EXISTS {}.{}").format(S.Identifier(LABEL_SCHEMA), S.Identifier(stage)))
            conn.commit()

    def label_finish(self, table, key, stage, out, score, comment) -> int:
        """Replace `out` / `score` in the table with the staged labels (one transaction); returns rows labelled."""
        schema, name = table.split(".", 1)
        rel = S.SQL("{}.{}").format(S.Identifier(schema), S.Identifier(name))
        a = S.Identifier
        with self._write() as conn:
            st = self._label_target(conn, stage)
            conn.execute(S.SQL("ALTER TABLE {} DROP COLUMN IF EXISTS {}, DROP COLUMN IF EXISTS {}").format(rel, a(out), a(score)))
            conn.execute(S.SQL("ALTER TABLE {} ADD COLUMN {} text, ADD COLUMN {} real").format(rel, a(out), a(score)))
            conn.execute(S.SQL("UPDATE {} t SET {} = s.label, {} = s.score FROM {} s WHERE t.{}::text = s.k").format(
                rel, a(out), a(score), st, a(key)))
            n = conn.execute(S.SQL("SELECT count({}) FROM {}").format(a(out), rel)).fetchone()[0]
            conn.execute(S.SQL("COMMENT ON COLUMN {}.{} IS {}").format(rel, a(out), S.Literal(comment)))
            conn.execute(S.SQL("DROP TABLE {}").format(st))
            self._grant(conn, schema)
            conn.commit()
        return n


def onehot_names(name: str, categories: list) -> tuple[list[tuple[object, str]], str]:
    """([(category, column)], column for the rest). Unique even when a category is itself called "other"."""
    cols, used = [], set()
    for value in categories:
        col = (name + "__" + (re.sub(r"[^a-z0-9]+", "_", str(value).lower()).strip("_") or "blank"))[:60]
        if col not in used:
            used.add(col)
            cols.append((value, col))
    rest, n = f"{name}__other"[:60], 2
    while rest in used:  # Adult census: race has a category "Other"
        rest, n = f"{name}__other_{n}"[:60], n + 1
    return cols, rest


def _fmt(v):
    if v is None:
        return "–"
    v = float(v)
    return f"{v:,.0f}" if abs(v) >= 100 or v == int(v) else f"{v:,.2f}"


def python_recipe(recipe: dict) -> str:
    """The fitted recipe as pandas code, so a data scientist can reproduce the preparation outside LinkIQ."""
    f = recipe.get("fitted", {})
    lines = ["import pandas as pd", "", "", "def prepare(df: pd.DataFrame) -> pd.DataFrame:",
             f'    """Reproduces LinkIQ\'s preparation of {recipe["table"]}."""', "    out = pd.DataFrame(index=df.index)"]
    key, target = recipe.get("key"), recipe.get("target")
    raw = [c["name"] for c in recipe["columns"] if c["action"] != "keep_key"]
    lines.insert(6, f"    df = df.drop_duplicates(subset={raw!r})")
    if target:
        lines.insert(7, f"    df = df[df[{target!r}].notna()]")
        lines.append(f"    out[{target!r}] = df[{target!r}]")
    if key:
        lines.append(f"    out[{key!r}] = df[{key!r}]")
    for c in recipe["columns"]:
        n = c["name"]
        if c["action"] == "numeric":
            m = f.get(n, {})
            lines.append(f"    x = df[{n!r}].astype(float).fillna({c['impute']!r}).clip({c['clip'][0]!r}, {c['clip'][1]!r})")
            lines.append(f"    out[{n!r}] = ((x - {m.get('mean')!r}) / {m.get('std') or 1.0!r}).round(6)")
            if c.get("flag_missing"):
                lines.append(f"    out[{n + '_was_missing'!r}] = df[{n!r}].isna().astype(int)")
        elif c["action"] == "boolean":
            lines.append(f"    out[{n!r}] = df[{n!r}].fillna(False).astype(int)")
        elif c["action"] == "date":
            lines.append(f"    d = pd.to_datetime(df[{n!r}]).fillna(pd.Timestamp({f.get(n, {}).get('median')!r}))")
            lines += [f"    out[{n + '_year'!r}] = d.dt.year", f"    out[{n + '_month'!r}] = d.dt.month",
                      f"    out[{n + '_dow'!r}] = (d.dt.dayofweek + 1) % 7  # PostgreSQL dow: Sunday = 0"]
        elif c["action"] == "text":
            lines.append(f"    # {n}: embedded by Superlinked SIE ({c.get('dims', TEXT_DIMS)} PCA features {n}_e1..). "
                         "Copy them from the prepared table; they need the SIE server to recompute.")
        elif c["action"] == "category":
            lines.append(f"    s = df[{n!r}].fillna('unknown').astype(str).str.strip().str.lower()")
            onehot, rest = onehot_names(n, c["categories"])
            for v, col in onehot:
                lines.append(f"    out[{col!r}] = (s == {v!r}).astype(int)")
            lines.append(f"    out[{rest!r}] = (~s.isin({c['categories']!r})).astype(int)")
    lines.append("    return out")
    return "\n".join(lines) + "\n"
