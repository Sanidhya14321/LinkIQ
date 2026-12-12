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
import time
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


class Policy(list):
    """F25: a sharing agreement another org made with yours, used as your scope (so every path that applies row rules
    applies it). The list holds its row rules; `tables` and `columns` say what is shared (None: everything the owner
    shares); `aggregate_only` allows only totals and groups, each of at least `k` rows. Always truthy, so paths that
    can't apply rules (search, value lookups, table export) refuse even when there are no row rules."""

    AGG_OPS = {"count", "count_distinct", "sum", "avg"}  # min/max would show one row's value
    AGG_FILTERS = {"=", "in", "year"}  # totals only: ranges, "not" and text matches could carve out any set of rows

    def __init__(self, rows=(), tables=None, columns=None, aggregate_only=False, k=5, share="", org="", org_name="",
                 dimensions=None, tools=None, fixed=None):
        super().__init__(rows or [])
        self.tables, self.columns = (list(tables) if tables is not None else None), dict(columns or {})
        self.aggregate_only, self.k = bool(aggregate_only), max(2, int(k or 5))
        self.share, self.org, self.org_name = share, org, org_name
        # totals only: the only columns partners may group or filter by ("schema.table.column"); None: any shared one
        self.dimensions = sorted(dimensions) if dimensions is not None else None
        # a shared company system: the read-only tools partners may run, and argument values LinkIQ always sends
        self.tools = sorted(tools) if tools is not None else None
        self.fixed = {t: dict(a) for t, a in (fixed or {}).items()}

    def system_view(self, meta: dict) -> dict:
        """A shared system as partners see it: only the agreement's tools that are still enabled and read-only, each
        without the inputs the agreement fixes (LinkIQ fills those in itself on every call)."""
        tools = []
        for t in meta.get("tools", []):
            if not (t.get("enabled") and t.get("read_only")) or self.tools is None or t["name"] not in self.tools:
                continue
            fixed = self.fixed.get(t["name"], {})
            schema = dict(t.get("input_schema") or {"type": "object"})
            if fixed and isinstance(schema.get("properties"), dict):
                schema["properties"] = {k: v for k, v in schema["properties"].items() if k not in fixed}
                if isinstance(schema.get("required"), list):
                    schema["required"] = [r for r in schema["required"] if r not in fixed]
            tools.append(dict(t, input_schema=schema, fixed=fixed))
        return dict(meta, tools=tools)

    def __bool__(self) -> bool:
        return True

    def view(self, meta: dict) -> dict:
        """The workspace as this org sees it: shared tables only; columns outside the agreement are withheld like
        personal ones (and listed in `unshared`); their profiled values are dropped. Idempotent."""
        tables = [t for t in meta["shared"] if self.tables is None or t in self.tables]
        out = dict(meta, shared=tables, tables={t: meta["tables"][t] for t in tables}, pii={}, unshared={}, values={})
        for t in tables:
            names = [c["name"] for c in meta["tables"][t]]
            allowed = self.columns.get(t)
            gone = [c for c in names if allowed is not None and c not in allowed]
            pii = sorted(set(meta.get("pii", {}).get(t, [])) | set(gone))
            if pii:
                out["pii"][t] = pii
            if gone:
                out["unshared"][t] = gone
            vals = {c: v for c, v in meta.get("values", {}).get(t, {}).items() if c not in pii}
            if vals:
                out["values"][t] = vals
        for key in ("rows", "types", "kinds", "mask"):
            if isinstance(meta.get(key), dict):
                out[key] = {t: v for t, v in meta[key].items() if t in tables}
        out["fks"] = [f for f in meta.get("fks", []) if f[0] in tables and f[2] in tables]
        return out

    def describe(self) -> str:
        parts = [f"shared by {self.org_name or self.org}"]
        if self.aggregate_only:
            parts.append(f"totals only, groups under {self.k} rows left out")
        return "; ".join(parts)


def _meet(a, b):
    """Both limits at once: None means no limit; two lists keep only what both allow."""
    if a is None:
        return b
    if b is None:
        return a
    return sorted(set(a) & set(b))


def combine(policies: list[Policy]) -> Policy:
    """F25: several agreements on one source for one org at the same level (all made for that org, or all
    alliance-wide): every restriction of every one applies. Tables, columns, dimensions and tools are intersected; all
    row rules hold (each is its own WHERE); totals only if any is, with the largest k; fixed arguments are merged, and
    a tool whose agreements fix one argument to different values is dropped (no call could satisfy both)."""
    if len(policies) == 1:
        return policies[0]
    first = policies[0]
    tables, dims, tools = first.tables, first.dimensions, first.tools
    for p in policies[1:]:
        tables, dims, tools = _meet(tables, p.tables), _meet(dims, p.dimensions), _meet(tools, p.tools)
    rows: list = []
    columns: dict = {}
    fixed: dict = {}
    conflict: set = set()
    for p in policies:
        rows += [r for r in p if r not in rows]
        for t, cols in p.columns.items():
            columns[t] = _meet(columns.get(t), cols)
        for t, args in p.fixed.items():
            mine = fixed.setdefault(t, {})
            for name, value in args.items():
                if name in mine and mine[name] != value:
                    conflict.add(t)
                mine.setdefault(name, value)
    if tools is not None:
        tools = [t for t in tools if t not in conflict]
    if tables is not None:
        tables = [t for t in tables if columns.get(t) != []]  # no column in common: the table isn't shared
    return Policy(rows, tables, columns, any(p.aggregate_only for p in policies),
                  max(p.k for p in policies), "+".join(p.share for p in policies), first.org, first.org_name,
                  dims, tools, {t: a for t, a in fixed.items() if t not in conflict})


class Schema:
    """What a plan may touch in one workspace."""

    def __init__(self, meta: dict):
        self.tables = {t: {c["name"]: c["type"] for c in meta["tables"][t]} for t in meta["shared"]}
        self.pii = {t: set(c) for t, c in meta.get("pii", {}).items()}
        self.unshared = {t: set(c) for t, c in meta.get("unshared", {}).items()}  # F25: not in the sharing agreement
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

    def paths(self, start: str, goal: str, limit: int = 12) -> list[list[tuple[str, str, str, str, bool]]]:
        """Every shortest foreign-key path start -> goal (preferring paths that never fan out). More than one means the
        goal plays several roles: routes reach airports as origin and as destination, countries through either
        airport or through the airline."""
        first = self.path(start, goal)
        if not first:
            return [first]
        fanned = any(h[4] for h in first)
        out: list = []

        def walk(node, hops, seen):
            if len(out) >= limit:
                return
            if len(hops) == len(first):
                if node == goal:
                    out.append(list(hops))
                return
            for nxt, nc, oc, fan in self.edges.get(node, []):
                if nxt not in seen and (fanned or not fan):
                    walk(nxt, hops + [(node, nc, nxt, oc, fan)], seen | {nxt})
        walk(start, [], {start})
        unique = list({tuple(h[:4] for h in p): p for p in out}.values())  # a key declared twice is one path
        return unique or [first]

    def choose(self, start: str, goal: str, via: list | None) -> list[tuple[str, str, str, str, bool]]:
        """The one path start -> goal, or a refusal naming the roles when there are several and the plan's `via` (key
        columns on the path) doesn't pick one. Never a silent first pick: that answers a different question."""
        found = self.paths(start, goal)
        if len(found) > 1 and via:
            picked = [p for p in found if any(h[1] in via or h[3] in via for h in p)]
            found = picked or found
        if len(found) > 1:
            roles = []
            for p in found:
                k = next(i for i in range(len(p)) if any(q[i][:4] != p[i][:4] for q in found))
                roles.append(p[k][1])
            exc = Denied(422, "ambiguous_join", f"{goal.split('.')[-1]} is linked to {start.split('.')[-1]} in "
                         f"{len(found)} ways (through {', '.join(dict.fromkeys(roles))}), so LinkIQ won't pick one: "
                         "say which one you mean.")
            exc.roles, exc.goal = list(dict.fromkeys(roles)), goal
            raise exc
        return found[0]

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
        # F25 totals only: queries that must return no row before the answer runs (each row is a group too small)
        self.guards: list[S.Composable] = []
        self.k = 0


def compile_plan(plan: dict, meta: dict, scope: list[dict] | None = None) -> Compiled:
    """`scope`: the person's row rules (F20), e.g. [{"table": "public.invoice", "column": "billing_country",
    "values": ["Brazil"]}]. A rule filters every query that reads its table or a table that points to it (many-to-one),
    so totals, groupings and listings only ever see the allowed rows. It never comes from a model or a plan."""
    for f in plan.get("filters") or []:  # a model may hand back nested objects: refuse, don't crash
        v = f.get("value") if isinstance(f, dict) else None
        if not isinstance(f, dict) or isinstance(v, dict) or (isinstance(v, list) and any(isinstance(x, (dict, list)) for x in v)):
            raise Denied(422, "invalid_plan", "A filter value must be a plain value or a list of values.")
    policy = scope if isinstance(scope, Policy) else None
    if policy:  # F25: another org's source: only what its agreement shares
        meta = policy.view(meta)
    sch = Schema(meta)
    lite = meta.get("engine") == "sqlite"  # a SQLite file (F28): same plan, SQLite spellings of the date and number parts
    duck = meta.get("engine") == "duckdb"  # a DuckDB file or Parquet files (F28): Postgres spellings except where noted
    base = sch.table(str(plan.get("table") or ""))
    via = [str(v) for v in plan.get("via") or [] if isinstance(v, str)][:4]  # key columns naming the path's roles
    joined: dict[str, str] = {base: "t0"}  # table -> alias
    joins: list[S.Composable] = []
    fanout = [False]

    def alias_for(table: str) -> str:
        if table in joined:
            return joined[table]
        for frm, fc, to, tc, fan in sch.choose(base, table, via):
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
        require(name not in sch.unshared.get(table, set()), 403, "personal_data",  # refused like personal data
                f"{table}.{name} isn't shared with your organization, so LinkIQ withholds it from every answer.")
        require(allow_pii or name not in sch.pii.get(table, set()), 403, "personal_data",
                f"{name.replace('_', ' ').capitalize()} ({table}.{name}) is personal data, so LinkIQ withholds it from every answer.")
        last[0] = (table, name)
        return S.SQL("{}.{}").format(S.Identifier(alias_for(table)), S.Identifier(name)), sch.tables[table][name], name

    totals = bool(policy and policy.aggregate_only)

    def dimension(what: str) -> None:
        """Totals only: grouping and filtering stay on the agreement's dimensions (when it names them)."""
        if totals and policy.dimensions is not None:
            ref = f"{last[0][0]}.{last[0][1]}"
            require(ref in policy.dimensions, 403, "aggregate_only",
                    f"This source is {policy.describe()}: {what} {last[0][1]} isn't allowed. You can group and filter by "
                    + (", ".join(d.split(".")[-1] for d in policy.dimensions) or "nothing") + ".")

    select: list[S.Composable] = []
    names: list[str] = []
    group: list[S.Composable] = []

    grain = plan.get("time_grain") or None
    if grain:
        require(grain.get("grain") in GRAINS, 422, "bad_grain", "Group time by year, quarter, month, week or day.")
        expr, kind, _ = col(grain["column"])
        dimension("grouping by")
        require(kind in DATES, 422, "not_a_date", f"{grain['column']} isn't a date.")
        g = grain["grain"]
        e = _lite_grain(g, expr) if lite else _duck_grain(g, expr) if duck else (S.SQL("EXTRACT(YEAR FROM {})::int").format(expr) if g == "year" else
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
        dimension("grouping by")
        owner = ".".join(str(ref).split(".")[:-1])
        if owner and name in ("name", "title", "label") and sch.table(owner) != base:
            name = sch.table(owner).split(".", 1)[1]  # genre.name -> "genre"
        label = name if name not in names else str(ref).replace(".", "_")
        origins[label] = last[0]
        select.append(S.SQL("{} AS {}").format(expr, S.Identifier(label)))
        group.append(expr)
        names.append(label)

    metrics = plan.get("metrics") or []
    if policy and policy.aggregate_only:
        require(metrics, 403, "aggregate_only", f"This source is {policy.describe()}: ask for a count, sum or average, "
                "overall or by a grouping, not a list of rows.")
        require(all(m.get("op") in Policy.AGG_OPS for m in metrics), 403, "aggregate_only",
                f"This source is {policy.describe()}: minimum and maximum would show single rows. Ask for a count, sum or average.")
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
            inner = S.SQL(" * ").join(S.SQL("{}::text::numeric").format(p[0]) if p[1] == "real" and not lite and not duck else p[0]
                                      for p in parts)
            expr = (S.SQL("count(DISTINCT {})").format(inner) if op == "count_distinct" else
                    # SQLite rounds doubles: an average of 11.385 is 11.38499999..., which Postgres rounds to 11.39. A
                    # nudge of 1e-9 away from zero puts exact halves back on the right side, as numeric would (it is far
                    # below the 4 or 2 decimals kept, and lost in the double's spacing for large totals)
                    S.SQL("round({0}({1}) + (CASE WHEN {0}({1}) < 0 THEN -1e-9 ELSE 1e-9 END), "
                          "CASE WHEN abs({0}({1})) < 10 THEN 4 ELSE 2 END)").format(S.SQL(op), inner)
                    if lite and op in ("sum", "avg") else
                    # DuckDB: round's precision must be a constant for DECIMAL, ::numeric is DECIMAL(18,3), and avg is a
                    # double (11.385 rounds to 11.38): round in DECIMAL(38,10), half away from zero like Postgres; each
                    # branch becomes a double, since CASE would give both the smaller scale (5.8006 -> 5.80)
                    S.SQL("CASE WHEN abs({0}({1})) < 10 THEN CAST(round(CAST({0}({1}) AS DECIMAL(38,10)), 4) AS DOUBLE) "
                          "ELSE CAST(round(CAST({0}({1}) AS DECIMAL(38,10)), 2) AS DOUBLE) END").format(S.SQL(op), inner)
                    if duck and op in ("sum", "avg") else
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
    cells: list[S.Composable] = []  # totals only: what each filter picks values of (its column, or a date's year)
    for f in plan.get("filters") or []:
        op = f.get("op", "=")
        require(op in FILTER_OPS, 422, "bad_filter", f"Filters can use {', '.join(sorted(FILTER_OPS))}.")
        expr, kind, _ = col(f["column"])
        v = f.get("value")
        if op == "year":  # a model may hand back no year or a word: refuse, don't crash
            require(isinstance(v, (int, float)) and not isinstance(v, bool) or isinstance(v, str) and v.strip().isdigit(),
                    422, "bad_filter", "A year filter needs a year, like 2023.")
        if totals:
            dimension("filtering on")
            require(op in Policy.AGG_FILTERS, 403, "aggregate_only",
                    f"This source is {policy.describe()}: filter by naming values (is, one of, a year), not by ranges, "
                    "exclusions or text matches, which could single out a few rows.")
            year = S.SQL("CAST(strftime('%Y', {}) AS INTEGER)" if lite else "EXTRACT(YEAR FROM {})").format(expr)
            cells.append(year if op == "year" else expr)
        if op == "year" and lite:
            where.append(S.SQL("CAST(strftime('%Y', {}) AS INTEGER) = {}").format(expr, S.Literal(int(v))))
        elif op == "year":
            where.append(S.SQL("EXTRACT(YEAR FROM {}) = {}").format(expr, S.Literal(int(v))))
        elif op == "in":
            values = v if isinstance(v, list) else [v]
            require(0 < len(values) <= 50, 422, "bad_filter", "Filter on 1–50 values.")
            where.append(S.SQL("{} IN ({})").format(expr, S.SQL(", ").join(S.Literal(x) for x in values)))
        elif op == "contains" and lite:
            where.append(S.SQL("CAST({} AS TEXT) LIKE {}").format(expr, S.Literal(f"%{v}%")))  # LIKE ignores case in SQLite
        elif op == "contains":
            where.append(S.SQL("{}::text ILIKE {}").format(expr, S.Literal(f"%{v}%")))
        elif op == "between":
            require(isinstance(v, list) and len(v) == 2, 422, "bad_filter", "between needs [low, high].")
            where.append(S.SQL("{} BETWEEN {} AND {}").format(expr, S.Literal(v[0]), S.Literal(v[1])))
        else:
            where.append(S.SQL("{} {} {}").format(expr, S.SQL("<>" if op == "!=" else op), S.Literal(v)))

    filtered = len(where)  # where[:filtered] are the plan's filters; the rest are row rules
    applied = []
    for rule in scope or []:
        t = sch.table(str(rule.get("table") or ""))
        c, vals = rule.get("column"), rule.get("values") or []
        require(c in sch.tables[t] and vals, 403, "scope", "Your access rule no longer matches this database. Ask the owner.")
        if t != base:
            try:
                hops = sch.path(base, t)
            except Denied:
                continue  # not linked to the scoped table: none of its rows are in this query
            if not any(fan for *_, fan in hops) and len(sch.paths(base, t)) > 1:
                # routes reach airports as origin and as destination: a rule on airports has no one meaning for a route,
                # so it is never applied through just one of them
                raise Denied(403, "scope", f"Your access rule on {t.split('.', 1)[1]} can't be applied to "
                             f"{base.split('.', 1)[1]}, which reaches it in several ways. Ask the owner for a rule on "
                             f"{base.split('.', 1)[1]} itself.")
        if t not in joined:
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
    guards: list[S.Composable] = []
    if totals:  # small groups (or a small total) could single out a row: leave them out
        counted = base_rows(sch, base, fanout[0])
        query = S.SQL("{} HAVING {} >= {}").format(query, counted, S.Literal(policy.k))
        guards = totals_guards(base, joins, where, filtered, group, cells, counted, policy.k)
    if metrics:
        direction = S.SQL("ASC" if plan.get("order") == "asc" else "DESC")
        order = S.SQL("1 ASC") if (grain or plan.get("sort") == "label") and not plan.get("order") else S.SQL("{} {} NULLS LAST").format(
            S.Identifier(names[len(group)]), direction)
        query = S.SQL("{} ORDER BY {}").format(query, order)
    query = S.SQL("{} LIMIT {}").format(query, S.Literal(limit + 1))
    if policy:
        applied.append(policy.describe())
    out = Compiled(query, names, sorted(joined), limit, origins)
    out.scope, out.guards, out.k = applied, guards, policy.k if totals else 0
    return out


def base_rows(sch: Schema, base: str, fanned: bool) -> S.Composable:
    """F25 totals only: how many rows of the asked table a group holds. Without a one-to-many join every base row
    appears once, so count(*). With one, joined rows repeat base rows: count the distinct values of a base column
    another table's foreign key points to (so it is the table's key). Without one, refuse rather than miscount."""
    if not fanned:
        return S.SQL("count(*)")
    key = next((bc for _, bc, _, fan in sch.edges.get(base, []) if fan), None)
    require(key, 403, "aggregate_only", f"This source is shared as totals only, and LinkIQ can't count distinct "
            f"{base.split('.')[1]} rows through that join. Ask about the more detailed table instead.")
    return S.SQL("count(DISTINCT t0.{})").format(S.Identifier(key))


def totals_guards(base: str, joins: list, where: list, filtered: int, group: list, cells: list,
                  counted: S.Composable, k: int) -> list[S.Composable]:
    """F25 differencing guard for totals-only shares. Each query returns a row only when the answer could be
    subtracted from another one to single out fewer than k rows:
      cells       a filter's value (or year) together with the groups covers fewer than k rows: every value named
                  in a filter must be a group of at least k rows on its own (so `country IN (A, B)` minus
                  `country IN (A)` reveals B only if B alone would have been shown)
      complement  the rows a filter leaves out (within the other filters and the row rules; NULLs included) number
                  1 to k-1 per group: the unfiltered total minus this answer would reveal them
      remainder   the groups left out by HAVING add up to 1 to k-1 rows: the total minus the shown groups would
                  reveal them"""
    src = S.Composed([S.SQL("FROM {}.{} t0").format(S.Identifier(base.split(".")[0]), S.Identifier(base.split(".")[1])), *joins])

    def where_of(conds: list) -> S.Composable:
        return S.SQL(" WHERE {}").format(S.SQL(" AND ").join(conds)) if conds else S.SQL("")

    def group_of(exprs: list) -> S.Composable:
        return S.SQL(" GROUP BY {}").format(S.SQL(", ").join(exprs)) if exprs else S.SQL("")

    small = S.SQL("{0} > 0 AND {0} < {1}").format(counted, S.Literal(k))
    out = []
    if cells:
        out.append(S.SQL("SELECT {} {}{}{} HAVING {} LIMIT 1").format(counted, src, where_of(where), group_of(group + cells), small))
    rules = where[filtered:]
    for i in range(filtered):
        others = [c for j, c in enumerate(where[:filtered]) if j != i]
        left_out = S.SQL("({}) IS NOT TRUE").format(where[i])
        out.append(S.SQL("SELECT {} {}{}{} HAVING {} LIMIT 1").format(counted, src, where_of(others + rules + [left_out]), group_of(group), small))
    if group:
        inner = S.SQL("SELECT {} AS n {}{}{}").format(counted, src, where_of(where), group_of(group))
        out.append(S.SQL("SELECT 1 FROM (SELECT sum(CASE WHEN g.n < {0} THEN g.n ELSE 0 END) AS hidden FROM ({1}) g) h "
                         "WHERE h.hidden > 0 AND h.hidden < {0}").format(S.Literal(k), inner))
    return out


SMALL_GROUP = ("This source is shared as totals only. Comparing this answer with another one could single out fewer "
               "than {k} rows, so LinkIQ doesn't answer it. Ask without that filter, or by a broader grouping.")


def run(url: str, compiled: Compiled) -> dict:
    if is_sqlite(url):
        return _lite_run(url, compiled)
    with psycopg.connect(url, connect_timeout=8) as conn:
        conn.execute("SET TRANSACTION READ ONLY")
        conn.execute(S.SQL("SET LOCAL statement_timeout = {}").format(S.Literal(TIMEOUT_MS)))
        for guard in compiled.guards:  # F25 totals only: refuse an answer that differencing could break
            if conn.execute(guard).fetchone():
                raise Denied(403, "small_group", SMALL_GROUP.format(k=compiled.k))
        sql_text = compiled.query.as_string(conn)
        cur = conn.execute(compiled.query)
        rows = [dict(zip(compiled.columns, map(_plain, r))) for r in cur.fetchall()]
    capped = len(rows) > compiled.limit
    return {"rows": rows[:compiled.limit], "columns": compiled.columns, "origins": compiled.origins, "sql": sql_text.replace(f" LIMIT {compiled.limit + 1}", f" LIMIT {compiled.limit}"),
            "capped": capped, "tables": compiled.tables, "scope": compiled.scope}


# --- database files: SQLite, DuckDB, Parquet (F28) --------------------------------------------------------------------
# A SQLite or DuckDB file is a read-only source like a Postgres database (Parquet files become one DuckDB file, a table
# each, when they are stored). Plans compile through the same compile_plan (one dialect switch per engine: date parts,
# ROUND, LIKE); the result is rendered here with bound values. Tables and columns are shown to the planner in snake_case
# (`InvoiceLine.UnitPrice` -> `main.invoice_line.unit_price`) and mapped back when the SQL is written. Views are read
# like tables (they are read-only anyway). SQLite files are opened `mode=ro` with `query_only`, `trusted_schema=OFF` and
# a time limit; DuckDB files `read_only` with external access (files, URLs, extensions) off and locked, a memory and
# thread cap, and a time limit (interrupt). The `lite_*` helpers below serve both engines; `is_sqlite` is true for both.
LITE = "sqlite:///"
DUCK = "duckdb:///"
FILE_ENGINES = ("sqlite", "duckdb")
LITE_TYPES = [("INT", "integer"), ("CHAR", "character varying"), ("CLOB", "text"), ("TEXT", "text"), ("BLOB", "bytea"),
              ("REAL", "double precision"), ("FLOA", "double precision"), ("DOUB", "double precision"),
              ("DATETIME", "timestamp without time zone"), ("TIMESTAMP", "timestamp without time zone"), ("DATE", "date"),
              ("BOOL", "boolean")]
DUCK_CONFIG = {"enable_external_access": False, "autoload_known_extensions": False, "autoinstall_known_extensions": False,
               "threads": 2, "memory_limit": "1GB", "lock_configuration": True}


def is_sqlite(url: str) -> bool:
    """A database file LinkIQ stored itself: SQLite (`sqlite:///`) or DuckDB (`duckdb:///`)."""
    return str(url or "").startswith((LITE, DUCK))


def is_duck(url: str) -> bool:
    return str(url or "").startswith(DUCK)


def file_engine(url: str) -> str | None:
    return "duckdb" if is_duck(url) else "sqlite" if is_sqlite(url) else None


def _lite_grain(g: str, expr) -> S.Composable:
    return (S.SQL("CAST(strftime('%Y', {}) AS INTEGER)").format(expr) if g == "year" else
            S.SQL("strftime('%Y', {0}) || '-Q' || ((CAST(strftime('%m', {0}) AS INTEGER) + 2) / 3)").format(expr) if g == "quarter" else
            S.SQL("strftime('%Y-%m', {})").format(expr) if g == "month" else
            S.SQL("date({}, '-6 days', 'weekday 1')").format(expr) if g == "week" else  # the Monday on or before
            S.SQL("date({})").format(expr))


def _duck_grain(g: str, expr) -> S.Composable:
    """DuckDB has EXTRACT and date_trunc but no to_char: the same labels as Postgres (2021, 2021-Q1, 2021-03, 2021-03-01)."""
    return (S.SQL("EXTRACT(YEAR FROM {})::int").format(expr) if g == "year" else
            S.SQL("strftime({0}, '%Y') || '-Q' || quarter({0})").format(expr) if g == "quarter" else
            S.SQL("strftime({}, '%Y-%m')").format(expr) if g == "month" else
            S.SQL("strftime(date_trunc('week', {}), '%Y-%m-%d')").format(expr) if g == "week" else
            S.SQL("({})::date").format(expr))


def snake(name: str) -> str:
    s = re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", "_", str(name))
    s = re.sub(r"[^a-z0-9]+", "_", s.lower()).strip("_") or "column"
    return s if re.match(r"[a-z_]", s) else f"c_{s}"


def lite_type(declared: str) -> str:
    d = (declared or "").upper()
    return next((kind for key, kind in LITE_TYPES if key in d), "numeric" if d else "text")


def duck_type(declared: str) -> str:
    d = (declared or "").upper()
    if "[" in d or d.startswith(("STRUCT", "MAP", "UNION", "LIST", "JSON", "INTERVAL", "TIME ", "UUID", "BIT")) or d in ("TIME", "VARINT"):
        return "text"  # nested and unusual types: read as text, never measured
    if d.startswith("TIMESTAMP"):
        return "timestamp without time zone"
    return lite_type(d)


class _Duck:
    """A read-only DuckDB connection with the small interface the SQLite helpers use. DuckDB errors are raised as
    sqlite3 errors, so every caller's `except sqlite3.Error` covers both engines."""

    def __init__(self, path: str, timeout_ms: int):
        import sqlite3
        import threading

        import duckdb
        self._error, self._sqlite_error = duckdb.Error, sqlite3.OperationalError
        try:
            self.conn = duckdb.connect(path, read_only=True, config=dict(DUCK_CONFIG))
        except duckdb.Error as exc:
            raise sqlite3.OperationalError(str(exc).splitlines()[0][:300]) from None
        self.timer = threading.Timer(timeout_ms / 1000, self.conn.interrupt)
        self.timer.daemon = True
        self.timer.start()

    def _guard(self, fn, *args):
        try:
            return fn(*args)
        except self._error as exc:
            raise self._sqlite_error(str(exc).splitlines()[0][:300]) from None

    def execute(self, sql: str, params=()):
        self._guard(self.conn.execute, sql, list(params))
        return self

    def fetchall(self):
        return self._guard(self.conn.fetchall)

    def fetchone(self):
        return self._guard(self.conn.fetchone)

    def fetchmany(self, n: int):
        return self._guard(self.conn.fetchmany, n)

    def close(self):
        self.timer.cancel()
        self.conn.close()


def _lite_open(url: str, timeout_ms: int = TIMEOUT_MS):
    import sqlite3
    from urllib.parse import quote
    path = str(url)[len(DUCK if is_duck(url) else LITE) - 1:]
    require(is_sqlite(url) and path.startswith("/"), 422, "invalid_url", "That isn't a database file LinkIQ stored.")
    if is_duck(url):
        return _Duck(path, timeout_ms)
    conn = sqlite3.connect(f"file:{quote(path)}?mode=ro", uri=True, timeout=5, check_same_thread=False)
    conn.execute("PRAGMA query_only = ON")
    conn.execute("PRAGMA trusted_schema = OFF")
    deadline = time.monotonic() + timeout_ms / 1000
    conn.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 10000)
    return conn


def _q(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def _catalog(conn) -> list[tuple[str, str, list[tuple[str, str, int]]]]:
    """[(real table, "table" | "view", [(column, declared type, primary-key position)])] of the file's main schema."""
    if isinstance(conn, _Duck):
        rels = conn.execute("SELECT table_name, table_type FROM information_schema.tables WHERE table_schema = 'main' "
                            "AND table_catalog = current_database() ORDER BY table_name").fetchall()
        pks: dict[str, list[str]] = {}
        for table, cols in conn.execute("SELECT table_name, constraint_column_names FROM duckdb_constraints() "
                                        "WHERE constraint_type = 'PRIMARY KEY' AND schema_name = 'main'").fetchall():
            pks[table] = list(cols)
        out = []
        for real, kind in rels:
            cols = conn.execute("SELECT column_name, data_type FROM information_schema.columns WHERE table_schema = 'main' "
                                "AND table_catalog = current_database() AND table_name = ? ORDER BY ordinal_position", [real]).fetchall()
            key = pks.get(real, [])
            out.append((real, "view" if kind == "VIEW" else "table", [(c, t, key.index(c) + 1 if c in key else 0) for c, t in cols]))
        return out
    out = []
    for real, kind in conn.execute("SELECT name, type FROM sqlite_master WHERE type IN ('table', 'view') AND name NOT LIKE 'sqlite_%' "
                                   "ORDER BY name").fetchall():
        info = conn.execute(f"PRAGMA table_info({_q(real)})").fetchall()  # cid, name, type, notnull, default, pk
        out.append((real, kind, [(c[1], c[2] or "", c[5]) for c in info]))
    return out


def _lite_names(conn) -> dict:
    """{"tables": {snake: real}, "columns": {real table: [(snake, real, declared type, pk position)]}, "all": {snake: real},
    "views": {real view names}}."""
    tables, columns, every, views = {}, {}, {}, set()

    def claim(real: str) -> str:
        name = snake(real)
        while name in every and every[name].lower() != real.lower():
            name += "_2"
        every[name] = real
        return name

    for real, kind, cols in _catalog(conn):
        tables[claim(real)] = real
        columns[real] = [(claim(c), c, declared, pk) for c, declared, pk in cols]
        if kind == "view":
            views.add(real)
    return {"tables": tables, "columns": columns, "all": every, "views": views}

def _lite_value(v):
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, decimal.Decimal):
        return float(v)
    if isinstance(v, dt.datetime):
        return v.isoformat(sep=" ")
    if isinstance(v, dt.date):
        return v.isoformat()
    return v


def _lite_literal(v) -> str:
    v = _lite_value(v)
    if v is None:
        return "NULL"
    if isinstance(v, (int, float)):
        return repr(v)
    return "'" + str(v).replace("'", "''") + "'"


def lite_sql(query: S.Composable, names: dict, inline: bool = False) -> tuple[str, list]:
    """A composed query as SQLite text: identifiers mapped to the file's real names and quoted, values bound as `?`
    (or written out, for showing the SQL that ran)."""
    out: list[str] = []
    params: list = []

    def walk(node):
        if isinstance(node, S.Composed):
            for part in node:
                walk(part)
        elif isinstance(node, S.SQL):
            out.append(node.as_string(None))
        elif isinstance(node, S.Identifier):
            out.append(".".join(_q(names.get(p, p)) for p in node._obj))
        elif isinstance(node, S.Literal):
            if inline:
                out.append(_lite_literal(node._obj))
            else:
                out.append("?")
                params.append(_lite_value(node._obj))
        else:
            raise Denied(422, "invalid_plan", "That query can't run on a database file.")
    walk(query)
    return "".join(out), params


def _lite_plain(v):
    return v.hex() if isinstance(v, (bytes, bytearray, memoryview)) else _plain(v)


def _lite_run(url: str, compiled: Compiled) -> dict:
    conn = _lite_open(url)
    try:
        names = _lite_names(conn)["all"]
        for guard in compiled.guards:  # F25 totals only: refuse an answer that differencing could break
            g_text, g_params = lite_sql(guard, names)
            if conn.execute(g_text, g_params).fetchone():
                raise Denied(403, "small_group", SMALL_GROUP.format(k=compiled.k))
        text, params = lite_sql(compiled.query, names)
        shown, _ = lite_sql(compiled.query, names, inline=True)
        rows = [dict(zip(compiled.columns, map(_lite_plain, r))) for r in conn.execute(text, params).fetchall()]
    finally:
        conn.close()
    capped = len(rows) > compiled.limit
    return {"rows": rows[:compiled.limit], "columns": compiled.columns, "origins": compiled.origins,
            "sql": shown.replace(f" LIMIT {compiled.limit + 1}", f" LIMIT {compiled.limit}"),
            "capped": capped, "tables": compiled.tables, "scope": compiled.scope}


def _lite_untyped(conn, real: str, column: str) -> str:
    """SQLite gives a view's computed columns (sum(...), a || b) no declared type: read it from a sample of the values."""
    kinds = {r[0] for r in conn.execute(f"SELECT DISTINCT typeof({_q(column)}) FROM (SELECT {_q(column)} FROM {_q(real)} "
                                        f"WHERE {_q(column)} IS NOT NULL LIMIT 200)").fetchall()}
    return "integer" if kinds == {"integer"} else "double precision" if kinds and kinds <= {"integer", "real"} else "text"


def lite_inspect(url: str) -> dict:
    """Tables and views, columns (snake_case names, Postgres-style types) and foreign keys of a SQLite or DuckDB file,
    as `inspect` returns them. Views are listed like tables (`views` names them). With no declared keys at all, keys are
    inferred like for Postgres (`<name>_id` -> the table whose first column it is)."""
    duck = is_duck(url)
    conn = _lite_open(url, 10000)
    try:
        n = _lite_names(conn)
        snake_of = {real: s for s, real in n["tables"].items()}
        tables = {}
        for s, real in n["tables"].items():
            tables[f"main.{s}"] = [{"name": c[0], "type": duck_type(c[2]) if duck else lite_type(c[2]) if c[2] or real not in n["views"]
                                    else _lite_untyped(conn, real, c[1])} for c in n["columns"][real]]
        if duck:
            found = [(t, list(c), rt, list(rc or [])) for t, c, rt, rc in conn.execute(
                "SELECT table_name, constraint_column_names, referenced_table, referenced_column_names FROM duckdb_constraints() "
                "WHERE constraint_type = 'FOREIGN KEY' AND schema_name = 'main'").fetchall()]
        else:
            found = []
            for real in n["tables"].values():
                if real in n["views"]:
                    continue
                for fk in conn.execute(f"PRAGMA foreign_key_list({_q(real)})").fetchall():  # id, seq, table, from, to, ...
                    found.append((real, [fk[3]], fk[2], [fk[4]] if fk[4] else []))
        fks = []
        for real, frm, ref, to in found:
            target = next((t for t in n["tables"].values() if t.lower() == str(ref).lower()), None)
            if not target or len(frm) != 1:
                continue
            cols = {c[1].lower(): c[0] for c in n["columns"][real]}
            tcols = {c[1].lower(): c[0] for c in n["columns"][target]}
            dest = (to[0] if to else None) or next((c[1] for c in n["columns"][target] if c[3] == 1), None)
            if frm[0] and dest and str(frm[0]).lower() in cols and str(dest).lower() in tcols:
                fks.append([f"main.{snake_of[real]}", cols[str(frm[0]).lower()], f"main.{snake_of[target]}", tcols[str(dest).lower()]])
        if not fks:  # no declared keys (Parquet files, most CSV-born files): infer <name>_id -> <name>.<name>_id
            bykey = {cols[0]["name"]: t for t, cols in tables.items() if cols and cols[0]["name"].endswith("_id")}
            fks = [[t, c["name"], bykey[c["name"]], c["name"]] for t, cols in tables.items() for c in cols[1:]
                   if c["name"] in bykey and bykey[c["name"]] != t]
    finally:
        conn.close()
    return {"tables": tables, "writable": [], "fks": sorted(fks), "engine": "duckdb" if duck else "sqlite",
            "views": sorted(f"main.{snake_of[v]}" for v in n["views"])}


def _lite_rel(n: dict, table: str) -> tuple[str, dict]:
    """(quoted real table, {snake column: quoted real column}) for `main.<snake>`."""
    real = n["tables"].get(table.split(".", 1)[-1])
    require(real, 404, "unknown_table", "No such table in that database file.")
    return _q(real), {c[0]: _q(c[1]) for c in n["columns"][real]}


def lite_profile(url: str, tables: dict, pii: dict, mask: dict | None = None, distinct: int = 3000) -> dict:
    """Row counts and short text columns' distinct values, as `workspaces.profile` returns them (withheld and masked
    columns are never read)."""
    out: dict = {"rows": {}, "values": {}}
    conn = _lite_open(url, 8000)
    try:
        n = _lite_names(conn)
        for table, cols in tables.items():
            rel, real = _lite_rel(n, table)
            out["rows"][table] = conn.execute(f"SELECT count(*) FROM {rel}").fetchone()[0]
            for c in cols:
                if c["name"] in pii.get(table, []) or c["name"] in (mask or {}).get(table, []) \
                        or c["type"] not in ("text", "character varying", "character"):
                    continue
                col = real[c["name"]]
                values = conn.execute(f"SELECT DISTINCT {col} FROM {rel} WHERE {col} IS NOT NULL LIMIT ?", (distinct + 1,)).fetchall()
                if 0 < len(values) <= distinct:
                    out["values"].setdefault(table, {})[c["name"]] = sorted(str(v[0]) for v in values)
    finally:
        conn.close()
    return out


def _lite_typed(v, kind: str):
    """A sampled value as Postgres would hand it over: SQLite keeps dates as text ("2021-01-01 00:00:00"), which must
    reach profiling as a date, not as a string of digits that looks like a phone number."""
    v = _lite_plain(v)
    if kind in DATES and isinstance(v, str):
        try:
            return dt.datetime.fromisoformat(v) if kind != "date" else dt.date.fromisoformat(v[:10])
        except ValueError:
            return v
    return v


def lite_sample(url: str, tables: dict, n: int = 30) -> dict:
    """Up to n distinct values per column, for column types and personal-data detection at connect."""
    out = {}
    conn = _lite_open(url, 10000)
    try:
        names = _lite_names(conn)
        for table, cols in tables.items():
            rel, real = _lite_rel(names, table)
            for c in cols:
                col = real[c["name"]]
                out[(table, c["name"])] = [_lite_typed(r[0], c["type"]) for r in conn.execute(
                    f"SELECT DISTINCT {col} FROM {rel} WHERE {col} IS NOT NULL LIMIT ?", (n,)).fetchall()]
    finally:
        conn.close()
    return out


def lite_distinct(url: str, table: str, column: str, n: int = 300) -> list[str]:
    conn = _lite_open(url, 10000)
    try:
        rel, real = _lite_rel(_lite_names(conn), table)
        col = real.get(column)
        require(col, 404, "unknown_column", "No such column.")
        rows = conn.execute(f"SELECT DISTINCT CAST({col} AS TEXT) FROM {rel} WHERE {col} IS NOT NULL LIMIT ?", (n,)).fetchall()
    finally:
        conn.close()
    return [r[0] for r in rows if r[0] and r[0].strip()]


def lite_rows(url: str, table: str, columns: list[str], limit: int) -> tuple[str, list]:
    """(key column label, rows of (row key, *values)) for the search index: the primary key, else the rowid (a view has
    none: its row number)."""
    conn = _lite_open(url, 30000)
    try:
        n = _lite_names(conn)
        rel, real = _lite_rel(n, table)
        name = n["tables"][table.split(".", 1)[-1]]
        pk = sorted((c for c in n["columns"][name] if c[3]), key=lambda c: c[3])
        key = " || '|' || ".join(f"CAST({_q(c[1])} AS TEXT)" for c in pk) if pk else \
            "CAST(row_number() OVER () AS TEXT)" if name in n["views"] else "CAST(rowid AS TEXT)"
        rows = conn.execute(f"SELECT {key}, {', '.join(real[c] for c in columns)} FROM {rel} LIMIT ?", (limit,)).fetchall()
    finally:
        conn.close()
    return (",".join(c[0] for c in pk) if pk else "row"), rows


def lite_select(url: str, table: str, columns: list[str], limit: int, batch: int = 256):
    """Every row of some columns, in batches (CSV export)."""
    conn = _lite_open(url, 60000)
    try:
        rel, real = _lite_rel(_lite_names(conn), table)
        cur = conn.execute(f"SELECT {', '.join(real[c] for c in columns)} FROM {rel} LIMIT ?", (limit,))
        while rows := cur.fetchmany(batch):
            yield [tuple(map(_lite_plain, r)) for r in rows]
    finally:
        conn.close()


def lite_source(url: str, p: dict, limit: int):
    """One dataset input's rows from a SQLite file: its columns, or measures per grouping, with its filters (the spec was
    validated by datasets.py against the workspace; values are bound)."""
    conn = _lite_open(url, 60000)
    try:
        rel, real = _lite_rel(_lite_names(conn), p["table"])
        ops = {"count_distinct": "COUNT(DISTINCT {})", "count": "COUNT({})", "sum": "SUM({})", "avg": "AVG({})",
               "min": "MIN({})", "max": "MAX({})"}
        if p["metrics"]:
            parts = [real[c] for c in p["group_by"]] + [
                ops[m["op"]].format(real[m["column"]] if m["column"] else "*") + " AS " + _q(m["as"]) for m in p["metrics"]]
        else:
            parts = [real[c] for c in p["output"]]
        where, params = [], []
        cmp = {"=": "=", "!=": "<>", ">": ">", ">=": ">=", "<": "<", "<=": "<="}
        for f in p["filters"]:
            if f["op"] == "not_null":
                where.append(f"{real[f['column']]} IS NOT NULL")
            elif f["op"] == "in":
                vals = list(f["value"])
                where.append(f"{real[f['column']]} IN ({', '.join('?' * len(vals))})")
                params += [_lite_value(v) for v in vals]
            else:
                where.append(f"{real[f['column']]} {cmp[f['op']]} ?")
                params.append(_lite_value(f["value"]))
        text = f"SELECT {', '.join(parts)} FROM {rel}" + (" WHERE " + " AND ".join(where) if where else "")
        if p["group_by"]:
            text += " GROUP BY " + ", ".join(real[c] for c in p["group_by"])
        cur = conn.execute(text + " LIMIT ?", (*params, limit + 1))
        while rows := cur.fetchmany(5000):
            yield from (tuple(map(_lite_plain, r)) for r in rows)
    finally:
        conn.close()
