"""Plans become SQL here, and nowhere else. Models never write SQL.

A plan names a base table, measures, groupings, filters and an optional time grain. Columns of related tables are
written `table.column`; the join path is found by following foreign keys between shared tables. Every identifier is
checked against the workspace (shared tables only, personal columns refused) and quoted; every value is a literal.
Execution is a READ ONLY transaction with a statement timeout and a row cap.

    {"table": "public.invoice_line",
     "metrics": [{"op": "sum", "column": "unit_price*quantity", "as": "revenue"}],
     "group_by": ["genre.name"], "filters": [{"column": "invoice.billing_country", "op": "=", "value": "USA"}],
     "time_grain": null, "order": "desc", "limit": 5}
"""
from __future__ import annotations

import datetime as dt
import decimal
import re
from collections import deque

import psycopg
from psycopg import sql as S

from .auth import Denied, require

OPS = {"sum", "avg", "min", "max", "count", "count_distinct"}
FILTER_OPS = {"=", "!=", ">", ">=", "<", "<=", "in", "contains", "year", "between"}
GRAINS = {"year", "quarter", "month", "week", "day"}
NUMERIC = {"smallint", "integer", "bigint", "numeric", "real", "double precision", "money"}
DATES = {"date", "timestamp without time zone", "timestamp with time zone"}
MAX_LIMIT = 1000
TIMEOUT_MS = 15000
NAME = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")


def _plain(v):
    if isinstance(v, decimal.Decimal):
        return float(v)
    if isinstance(v, (dt.date, dt.datetime)):
        return v.isoformat()
    return v


class Schema:
    """What a plan may touch in one workspace."""

    def __init__(self, meta: dict):
        self.tables = {t: {c["name"]: c["type"] for c in meta["tables"][t]} for t in meta["shared"]}
        self.pii = {t: set(c) for t, c in meta.get("pii", {}).items()}
        self.edges: dict[str, list[tuple[str, str, str]]] = {}
        for a, ac, b, bc in meta.get("fks", []):
            if a in self.tables and b in self.tables:
                self.edges.setdefault(a, []).append((b, ac, bc, False))  # many -> one: safe
                self.edges.setdefault(b, []).append((a, bc, ac, True))   # one -> many: multiplies rows

    def table(self, name: str) -> str:
        """`invoice` or `public.invoice` -> `public.invoice`."""
        if name in self.tables:
            return name
        hits = [t for t in self.tables if t.split(".", 1)[1] == name]
        require(len(hits) == 1, 422, "unknown_table", f"There's no shared table called {name!r}.")
        return hits[0]

    def reachable(self, start: str, goal: str) -> bool:
        try:
            self.path(start, goal)
            return True
        except Denied:
            return False

    def path(self, start: str, goal: str) -> list[tuple[str, str, str, str, bool]]:
        """Shortest foreign-key path start -> goal as (from, from_col, to, to_col, fans_out) hops, preferring paths
        that never fan out."""
        best = None
        for allow_fanout in (False, True):
            seen, queue = {start: None}, deque([start])
            while queue:
                node = queue.popleft()
                if node == goal:
                    hops, cur = [], goal
                    while seen[cur]:
                        prev, pc, cc, fan = seen[cur]
                        hops.append((prev, pc, cur, cc, fan))
                        cur = prev
                    best = hops[::-1]
                    break
                for nxt, nc, oc, fan in self.edges.get(node, []):
                    if nxt not in seen and len(seen) < 64 and (allow_fanout or not fan):
                        seen[nxt] = (node, nc, oc, fan)
                        queue.append(nxt)
            if best is not None:
                return best
        require(False, 422, "no_join", f"{goal} isn't linked to {start} by a key, so they can't be combined here.")


class Compiled:
    def __init__(self, query: S.Composed, columns: list[str], tables: list[str], limit: int, origins: dict | None = None):
        self.query, self.columns, self.tables, self.limit = query, columns, tables, limit
        self.origins = origins or {}  # output column -> (table, column), for masking personal spans (F7)
        self.scope: list[str] = []  # row rules applied (F20), shown with the answer


def compile_plan(plan: dict, meta: dict, scope: list[dict] | None = None) -> Compiled:
    """`scope`: the person's row rules (F20), e.g. [{"table": "public.invoice", "column": "billing_country",
    "values": ["Brazil"]}]. A rule filters every query that reads its table or a table that points to it (many-to-one),
    so totals, groupings and listings only ever see the allowed rows. It never comes from a model or a plan."""
    for f in plan.get("filters") or []:  # a model may hand back nested objects: refuse, don't crash
        v = f.get("value") if isinstance(f, dict) else None
        if not isinstance(f, dict) or isinstance(v, dict) or (isinstance(v, list) and any(isinstance(x, (dict, list)) for x in v)):
            raise Denied(422, "invalid_plan", "A filter value must be a plain value or a list of values.")
    sch = Schema(meta)
    base = sch.table(str(plan.get("table") or ""))
    joined: dict[str, str] = {base: "t0"}  # table -> alias
    joins: list[S.Composable] = []
    fanout = [False]

    def alias_for(table: str) -> str:
        if table in joined:
            return joined[table]
        for frm, fc, to, tc, fan in sch.path(base, table):
            if fan:
                fanout[0] = True
            if to not in joined:
                joined[to] = f"t{len(joined)}"
                joins.append(S.SQL(" JOIN {}.{} {} ON {}.{} = {}.{}").format(
                    S.Identifier(to.split(".")[0]), S.Identifier(to.split(".")[1]), S.Identifier(joined[to]),
                    S.Identifier(joined[frm]), S.Identifier(fc), S.Identifier(joined[to]), S.Identifier(tc)))
        return joined[table]

    origins: dict[str, tuple[str, str]] = {}
    last: list = [None]

    def col(ref: str, allow_pii=False) -> tuple[S.Composable, str, str]:
        ref = str(ref).strip()
        parts = ref.split(".")
        if len(parts) == 1:
            table, name = base, parts[0]
            if name not in sch.tables[base]:  # unqualified but unique in a linked table: qualify it
                owners = [t for t in sch.tables if name in sch.tables[t] and t != base and sch.reachable(base, t)]
                if len(owners) == 1:
                    table = owners[0]
        else:
            table, name = sch.table(".".join(parts[:-1])), parts[-1]
            if name not in sch.tables[table] and base != table and name in sch.tables[base]:
                table = base
        require(name in sch.tables[table], 422, "unknown_column", f"{table} has no column {name!r}.")
        require(allow_pii or name not in sch.pii.get(table, set()), 403, "personal_data",
                f"{name.replace('_', ' ').capitalize()} ({table}.{name}) is personal data, so LinkIQ withholds it from every answer.")
        last[0] = (table, name)
        return S.SQL("{}.{}").format(S.Identifier(alias_for(table)), S.Identifier(name)), sch.tables[table][name], name

    select: list[S.Composable] = []
    names: list[str] = []
    group: list[S.Composable] = []

    grain = plan.get("time_grain") or None
    if grain:
        require(grain.get("grain") in GRAINS, 422, "bad_grain", "Group time by year, quarter, month, week or day.")
        expr, kind, _ = col(grain["column"])
        require(kind in DATES, 422, "not_a_date", f"{grain['column']} isn't a date.")
        g = grain["grain"]
        e = (S.SQL("EXTRACT(YEAR FROM {})::int").format(expr) if g == "year" else
             S.SQL("to_char(date_trunc('quarter', {0}), 'YYYY-\"Q\"Q')").format(expr) if g == "quarter" else
             S.SQL("to_char(date_trunc('month', {}), 'YYYY-MM')").format(expr) if g == "month" else
             S.SQL("to_char(date_trunc('week', {}), 'YYYY-MM-DD')").format(expr) if g == "week" else
             S.SQL("({})::date").format(expr))
        select.append(S.SQL("{} AS {}").format(e, S.Identifier(g)))
        group.append(e)
        names.append(g)

    for ref in plan.get("group_by") or []:
        if grain and (str(ref).split(".")[-1] in GRAINS or str(ref) == grain.get("column")):
            continue  # "invoice_date.year" next to a year grain: already grouped
        expr, _, name = col(ref)
        owner = ".".join(str(ref).split(".")[:-1])
        if owner and name in ("name", "title", "label") and sch.table(owner) != base:
            name = sch.table(owner).split(".", 1)[1]  # genre.name -> "genre"
        label = name if name not in names else str(ref).replace(".", "_")
        origins[label] = last[0]
        select.append(S.SQL("{} AS {}").format(expr, S.Identifier(label)))
        group.append(expr)
        names.append(label)

    metrics = plan.get("metrics") or []
    for m in metrics:
        op = m.get("op")
        require(op in OPS, 422, "bad_metric", f"Measures can be {', '.join(sorted(OPS))}.")
        column = (m.get("column") or "").strip()
        if op == "count" and column in ("", "*"):
            expr = S.SQL("count(*)")
            default = "row_count"
        else:
            factors = [f.strip() for f in column.split("*")] if column else []
            require(factors and len(factors) <= 2, 422, "bad_metric", "Measure one column, or the product of two (price*quantity).")
            parts = [col(f) for f in factors]
            if op not in ("count", "count_distinct"):
                require(all(k in NUMERIC for _, k, _ in parts), 422, "not_numeric", f"{column} isn't a number.")
            # real (float4) sums in float4 and casts to numeric with 6 significant digits (13771.28 -> 13771.3): use
            # each value as stored in decimal (its shortest text form), so totals are exact
            inner = S.SQL(" * ").join(S.SQL("{}::text::numeric").format(p[0]) if p[1] == "real" else p[0] for p in parts)
            expr = (S.SQL("count(DISTINCT {})").format(inner) if op == "count_distinct" else
                    # 2 decimals, or 4 below 10 (exchange rates, ratios, scores): 1.0521 must not become 1.05
                    S.SQL("round(({0}({1}))::numeric, CASE WHEN abs({0}({1})) < 10 THEN 4 ELSE 2 END)").format(S.SQL(op), inner)
                    if op in ("sum", "avg") else
                    S.SQL("{}({})").format(S.SQL(op), inner))
            default = f"{op}_{'_'.join(p[2] for p in parts)}"
        label = m.get("as") if NAME.match(str(m.get("as") or "")) else default
        select.append(S.SQL("{} AS {}").format(expr, S.Identifier(label)))
        names.append(label)

    if not metrics and not group:  # plain listing of rows
        for ref in plan.get("columns") or list(sch.tables[base])[:12]:
            try:
                expr, _, name = col(ref)
            except Denied as exc:
                if exc.code == "personal_data" and not plan.get("columns"):
                    continue  # listing a whole table: personal columns are simply left out
                raise
            origins[name] = last[0]
            select.append(S.SQL("{} AS {}").format(expr, S.Identifier(name)))
            names.append(name)
        require(select, 403, "personal_data", "Every column asked for is personal data.")

    where: list[S.Composable] = []
    for f in plan.get("filters") or []:
        op = f.get("op", "=")
        require(op in FILTER_OPS, 422, "bad_filter", f"Filters can use {', '.join(sorted(FILTER_OPS))}.")
        expr, kind, _ = col(f["column"])
        v = f.get("value")
        if op == "year":
            where.append(S.SQL("EXTRACT(YEAR FROM {}) = {}").format(expr, S.Literal(int(v))))
        elif op == "in":
            values = v if isinstance(v, list) else [v]
            require(0 < len(values) <= 50, 422, "bad_filter", "Filter on 1–50 values.")
            where.append(S.SQL("{} IN ({})").format(expr, S.SQL(", ").join(S.Literal(x) for x in values)))
        elif op == "contains":
            where.append(S.SQL("{}::text ILIKE {}").format(expr, S.Literal(f"%{v}%")))
        elif op == "between":
            require(isinstance(v, list) and len(v) == 2, 422, "bad_filter", "between needs [low, high].")
            where.append(S.SQL("{} BETWEEN {} AND {}").format(expr, S.Literal(v[0]), S.Literal(v[1])))
        else:
            where.append(S.SQL("{} {} {}").format(expr, S.SQL("<>" if op == "!=" else op), S.Literal(v)))

    applied = []
    for rule in scope or []:
        t = sch.table(str(rule.get("table") or ""))
        c, vals = rule.get("column"), rule.get("values") or []
        require(c in sch.tables[t] and vals, 403, "scope", "Your access rule no longer matches this database. Ask the owner.")
        if t not in joined:
            try:
                hops = sch.path(base, t)
            except Denied:
                continue  # not linked to the scoped table: none of its rows are in this query
            if any(fan for *_, fan in hops):
                continue  # the scoped table hangs below the base table: the base rows aren't scoped by it
            alias_for(t)
        where.append(S.SQL("{}.{} IN ({})").format(S.Identifier(joined[t]), S.Identifier(c),
                                                   S.SQL(", ").join(S.Literal(x) for x in vals)))
        applied.append(f"{t.split('.', 1)[1]}.{c} in {', '.join(map(str, vals))}")

    if fanout[0] and metrics:
        base_measured = any(m.get("op") in ("sum", "avg", "count") and all("." not in f or sch.table(".".join(f.split(".")[:-1])) == base
                                                                           for f in (m.get("column") or "*").split("*") if f.strip())
                            for m in metrics)
        require(not base_measured, 422, "fan_out",
                f"Grouping {base} by a table it has many of would count each {base.split('.')[1]} row several times. "
                "Measure the more detailed table instead.")

    limit = max(1, min(int(plan.get("limit") or 100), MAX_LIMIT))
    query = S.SQL("SELECT {} FROM {}.{} t0").format(S.SQL(", ").join(select), S.Identifier(base.split(".")[0]),
                                                      S.Identifier(base.split(".")[1]))
    query = S.Composed([query, *joins])
    if where:
        query = S.SQL("{} WHERE {}").format(query, S.SQL(" AND ").join(where))
    if group and metrics:
        query = S.SQL("{} GROUP BY {}").format(query, S.SQL(", ").join(group))
    if metrics:
        direction = S.SQL("ASC" if plan.get("order") == "asc" else "DESC")
        order = S.SQL("1 ASC") if (grain or plan.get("sort") == "label") and not plan.get("order") else S.SQL("{} {} NULLS LAST").format(
            S.Identifier(names[len(group)]), direction)
        query = S.SQL("{} ORDER BY {}").format(query, order)
    query = S.SQL("{} LIMIT {}").format(query, S.Literal(limit + 1))
    out = Compiled(query, names, sorted(joined), limit, origins)
    out.scope = applied
    return out


def run(url: str, compiled: Compiled) -> dict:
    with psycopg.connect(url, connect_timeout=8) as conn:
        conn.execute("SET TRANSACTION READ ONLY")
        conn.execute(S.SQL("SET LOCAL statement_timeout = {}").format(S.Literal(TIMEOUT_MS)))
        sql_text = compiled.query.as_string(conn)
        cur = conn.execute(compiled.query)
        rows = [dict(zip(compiled.columns, map(_plain, r))) for r in cur.fetchall()]
    capped = len(rows) > compiled.limit
    return {"rows": rows[:compiled.limit], "columns": compiled.columns, "origins": compiled.origins, "sql": sql_text.replace(f" LIMIT {compiled.limit + 1}", f" LIMIT {compiled.limit}"),
            "capped": capped, "tables": compiled.tables, "scope": compiled.scope}
