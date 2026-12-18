"""LinkIQ adapts to each source (F27): a self-test on connect, verified examples, and an accuracy score per source.

After a database or dataset connects, a background thread writes 30-50 realistic questions for *that* source from
its schema and profiled values: counts and totals by its categories, top-N, by year, in a year, for a value, above a
threshold, its glossary terms, and optionally a few small-LLM paraphrases. Each question is made from a plan, so its
intended answer is known by construction. Each is then asked through the real planner (without plan memory), both
plans are run read-only through `query.py`, and their RESULT ROWS are compared:

    right      the planner's rows equal the constructed plan's rows -> stored as a verified example for this source
    asked back the planner asked a question back or refused (never counted as wrong; rule 2)
    wrong      the planner answered with other rows -> listed for the owner, never stored

Verified pairs become worked examples for the small LLM and reusable plans (memory.py), so LinkIQ gets better at
exactly this source. A pair whose rows didn't match is never stored. The report holds questions, plans and counts,
never row values, so it can't leak personal or masked data.
"""
from __future__ import annotations

import contextvars
import decimal
import json
import os
import re
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

from .auth import Denied
from .query import DATES, NUMERIC, Schema, compile_plan, run

MAX_QUESTIONS = int(os.environ.get("LINKIQ_SELFTEST_QUESTIONS", "50"))
WORKERS = max(1, int(os.environ.get("LINKIQ_SELFTEST_WORKERS", "4")))  # questions asked at once (bounded thread pool)
# Shared by every self-test in this process: sources connected together (and the search index built on connect) never
# see more than WORKERS self-test questions in flight at once.
IN_FLIGHT = threading.BoundedSemaphore(WORKERS)
MAX_GROUPS = 100  # constructed groupings stay under the row cap, so both sides return every row
NAMEISH = ("name", "title", "label")


def words(name: str) -> str:
    return name.replace("_", " ").strip()


def plural(w: str) -> str:
    if w.endswith("s"):
        return w
    if w.endswith("y") and not w.endswith(("ay", "ey", "oy", "uy")):
        return w[:-1] + "ies"
    if w.endswith(("x", "ch", "sh")):
        return w + "es"
    return w + "s"


def singular(w: str) -> str:
    if w.endswith("ies"):
        return w[:-3] + "y"
    if w.endswith(("xes", "ches", "shes", "sses")):
        return w[:-2]
    return w[:-1] if w.endswith("s") and not w.endswith("ss") else w


# --- questions from the schema -----------------------------------------------------------------------------------
def _hidden(meta: dict, t: str) -> set[str]:
    return set(meta.get("pii", {}).get(t, [])) | set(meta.get("mask", {}).get(t, []))


def generate(meta: dict, glossary: list[dict] | None = None, limit: int = MAX_QUESTIONS) -> list[dict]:
    """Questions with the plan they mean, built from this schema. Values to fill in at run time (a year, a threshold)
    are left as {year} / {threshold} with `fill` saying how to find them."""
    sch = Schema(meta)
    glossary = [e for e in glossary or [] if e.get("active", True)]
    flags = {(e["definition"]["table"], e["definition"]["column"]) for e in glossary if e["kind"] == "filter"}
    phrases = [p for e in glossary for p in [e["term"], *e.get("aliases", [])]]
    colnames = Counter(c for t in sch.tables for c in sch.tables[t])
    values = meta.get("values", {})
    rows = meta.get("rows", {})
    owners_of_value: Counter = Counter(v.lower() for t in values for vs in values[t].values() for v in vs)
    buckets: dict[str, list[dict]] = {}

    def add(kind: str, question: str, plan: dict, **extra) -> None:
        q = question.lower()
        if any(re.search(rf"(?<![a-z0-9]){re.escape(p)}", q) for p in phrases) and kind != "glossary":
            return  # the glossary decides those words; its own questions test it
        plan = {"group_by": [], "filters": [], "limit": 100} | plan
        try:
            compile_plan(_substitute(_substitute(plan, "year", 2000), "threshold", 0), meta)
        except (Denied, ValueError, TypeError):
            return
        buckets.setdefault(kind, []).append({"question": question, "plan": plan, "kind": kind, **extra})

    for t in meta["shared"]:
        short = t.split(".", 1)[1]
        noun = words(short)
        nouns = plural(noun)
        hid = _hidden(meta, t)
        n_rows = rows.get(t) or 0
        if not n_rows:
            continue
        cols = sch.tables[t]
        fk_cols = {ac for a, ac, _, _ in meta.get("fks", []) if a == t}
        measures = [c for c, k in cols.items() if k in NUMERIC and c not in hid and not c.endswith("_id") and c != "id"
                    and c not in fk_cols and (t, c) not in flags and colnames[c] == 1
                    and not re.search(r"(^|_)(year|yr|code|number|no|zip|lat|lon|latitude|longitude)$", c)]
        dates = [c for c, k in cols.items() if k in DATES and c not in hid]
        types = {c: (v or {}).get("type") for c, v in meta.get("types", {}).get(t, {}).items() if isinstance(v, dict)}
        years = [c for c, k in cols.items() if k in NUMERIC and c not in hid and (c.lower() in ("year", "yr", "fiscal_year")
                                                                                  or types.get(c) == "year")]
        counted = singular(noun) not in {singular(words(m)) for m in measures}  # "how many populations": no
        dims: list[tuple[str, str]] = []  # (ref, words)
        for c, vs in values.get(t, {}).items():
            if c in hid or c.endswith("_id") or c in NAMEISH or not 2 <= len(vs) <= min(40, MAX_GROUPS) or len(vs) > n_rows * 0.5:
                continue  # a row's own name groups nothing
            dims.append((c, words(c)))
        for a, ac, b, bc in meta.get("fks", []):  # many-to-one: "tracks per genre" groups by genre.name
            if a != t or b not in sch.tables or b == t or not 2 <= (rows.get(b) or 0) <= MAX_GROUPS:
                continue
            bshort, bhid = b.split(".", 1)[1], _hidden(meta, b)
            label = next((c for c in sorted(sch.tables[b], key=lambda c: c not in NAMEISH)
                          if c not in bhid and (c in NAMEISH or c.endswith("_name"))
                          and sch.tables[b][c] in ("text", "character varying")), None)
            if label:
                bw = words(singular(bshort))
                if not any(bw == w for _, w in dims):
                    dims.append((f"{b}.{label}", bw))
        for ref, dw in dims[:3] if counted else []:
            add("count by", f"how many {nouns} per {dw}", {"table": t, "metrics": [{"op": "count", "column": "*"}], "group_by": [ref]})
        for m in measures[:2]:
            mw = words(m)
            mw_full = f"{noun} {mw}" if m in ("total", "amount", "value", "price", "count", "size") else mw
            for ref, dw in dims[:2]:
                add("total by", f"total {mw_full} by {dw}", {"table": t, "metrics": [{"op": "sum", "column": m}], "group_by": [ref]})
                add("average by", f"average {mw_full} by {dw}", {"table": t, "metrics": [{"op": "avg", "column": m}], "group_by": [ref]})
                add("top", f"top 5 {plural(dw)} by total {mw_full}",
                    {"table": t, "metrics": [{"op": "sum", "column": m}], "group_by": [ref], "limit": 5})
            if dates:
                add("by year", f"total {mw_full} by year",
                    {"table": t, "metrics": [{"op": "sum", "column": m}], "time_grain": {"column": dates[0], "grain": "year"}})
                add("in a year", f"total {mw_full} in {{year}}",
                    {"table": t, "metrics": [{"op": "sum", "column": m}], "filters": [{"column": dates[0], "op": "year", "value": "{year}"}]},
                    fill={"year": dates[0]})
                for grain, said in (("month", "monthly total {m} in {{year}}"), ("quarter", "total {m} by quarter in {{year}}")):
                    add("time grain", said.format(m=mw_full), {"table": t, "metrics": [{"op": "sum", "column": m}],
                                                               "time_grain": {"column": dates[0], "grain": grain},
                                                               "filters": [{"column": dates[0], "op": "year", "value": "{year}"}]},
                        fill={"year": dates[0]})
            for ref, dw in (dims[:1] or ([(years[0], "year")] if years else [])):  # "maximum freight by ship country"
                add("highest", f"maximum {mw_full} by {dw}", {"table": t, "metrics": [{"op": "max", "column": m}], "group_by": [ref]}
                    | ({"sort": "label"} if ref in years else {}))
                add("highest", f"minimum {mw_full} by {dw}", {"table": t, "metrics": [{"op": "min", "column": m}], "group_by": [ref]}
                    | ({"sort": "label"} if ref in years else {}))
            if years and not dates:  # a plain year column (World Bank style): "population by year", "... in 2015"
                add("by year", f"total {mw_full} by year", {"table": t, "metrics": [{"op": "sum", "column": m}],
                                                            "group_by": [years[0]], "sort": "label"})
                add("average by", f"average {mw_full} by year", {"table": t, "metrics": [{"op": "avg", "column": m}],
                                                                 "group_by": [years[0]], "sort": "label"})
                add("in a year", f"total {mw_full} in {{year}}",
                    {"table": t, "metrics": [{"op": "sum", "column": m}], "filters": [{"column": years[0], "op": "=", "value": "{year}"}]},
                    fill={"year_column": years[0]})
                for c, vs in values.get(t, {}).items():  # "top 5 countries by population in 2015"
                    if c not in hid and not c.endswith(("_id", "_code")) and c not in NAMEISH and 6 <= len(vs) <= 3000:
                        add("top", f"top 5 {plural(words(c))} by {mw_full} in {{year}}",
                            {"table": t, "metrics": [{"op": "sum", "column": m}], "group_by": [c], "limit": 5,
                             "filters": [{"column": years[0], "op": "=", "value": "{year}"}]}, fill={"year_column": years[0]})
                        add("bottom", f"bottom 5 {plural(words(c))} by {mw_full} in {{year}}",
                            {"table": t, "metrics": [{"op": "sum", "column": m}], "group_by": [c], "limit": 5, "order": "asc",
                             "filters": [{"column": years[0], "op": "=", "value": "{year}"}]}, fill={"year_column": years[0]})
                        add("top", f"top 3 {plural(words(c))} by {mw_full} in {{year}}",
                            {"table": t, "metrics": [{"op": "sum", "column": m}], "group_by": [c], "limit": 3,
                             "filters": [{"column": years[0], "op": "=", "value": "{year}"}]}, fill={"year_column": years[0]})
                        break
            if not counted:
                continue
            add("above", f"how many {nouns} with {words(m)} above {{threshold}}",
                {"table": t, "metrics": [{"op": "count", "column": "*"}], "filters": [{"column": m, "op": ">", "value": "{threshold}"}]},
                fill={"threshold": m})
            add("above", f"how many {nouns} with {words(m)} below {{threshold}}",
                {"table": t, "metrics": [{"op": "count", "column": "*"}], "filters": [{"column": m, "op": "<", "value": "{threshold}"}]},
                fill={"threshold": m})
            for ref, dw in dims[:1]:  # a threshold and a breakdown together
                add("above", f"how many {nouns} with {words(m)} above {{threshold}} per {dw}",
                    {"table": t, "metrics": [{"op": "count", "column": "*"}], "group_by": [ref],
                     "filters": [{"column": m, "op": ">", "value": "{threshold}"}]}, fill={"threshold": m})
        if dates:
            add("by year", f"number of {nouns} by year",
                {"table": t, "metrics": [{"op": "count", "column": "*"}], "time_grain": {"column": dates[0], "grain": "year"}})
        picked = 0
        for c, vs in list(values.get(t, {}).items())[:4]:  # "how many orders for Germany": clear, unique values
            if c in hid or c.endswith("_id") or c in NAMEISH or not 2 <= len(vs) <= 300 or len(vs) > n_rows * 0.5:
                continue  # a category with repeats ("orders for Germany"), not a row's own name
            fine = [v for v in vs if re.fullmatch(r"[A-Za-z][A-Za-z .'&-]{3,30}", v) and owners_of_value[v.lower()] == 1
                    and not re.search(r"\b(by|per|top|in|for|with|above|below|over|under|and|or|year|total|average)\b", v.lower())]
            chosen = fine[:: max(1, len(fine) // 3)][: 3 if not picked else 1]
            for pick in chosen:
                value = {"column": c, "op": "=", "value": pick}
                if counted:
                    add("for a value", f"how many {nouns} for {pick}",
                        {"table": t, "metrics": [{"op": "count", "column": "*"}], "filters": [value]})
                if measures:
                    mw = words(measures[0])
                    mw_full = f"{noun} {mw}" if measures[0] in ("total", "amount", "value", "price") else mw
                    add("for a value", f"total {mw_full} for {pick}",
                        {"table": t, "metrics": [{"op": "sum", "column": measures[0]}], "filters": [value]})
                    if dates or years:
                        add("by year", f"total {mw_full} of {pick} by year",
                            {"table": t, "metrics": [{"op": "sum", "column": measures[0]}], "filters": [value]}
                            | ({"time_grain": {"column": dates[0], "grain": "year"}} if dates else {"group_by": [years[0]], "sort": "label"}))
                    if years and not dates:
                        add("in a year", f"total {mw_full} of {pick} in {{year}}",
                            {"table": t, "metrics": [{"op": "sum", "column": measures[0]}],
                             "filters": [value, {"column": years[0], "op": "=", "value": "{year}"}]}, fill={"year_column": years[0]})
                        add("value stats", f"average {mw_full} of {pick} by year",
                            {"table": t, "metrics": [{"op": "avg", "column": measures[0]}], "filters": [value],
                             "group_by": [years[0]], "sort": "label"})
                    for op, said in (("avg", "average"), ("max", "maximum"), ("min", "minimum")):  # "maximum freight for Brazil"
                        add("value stats", f"{said} {mw_full} for {pick}",
                            {"table": t, "metrics": [{"op": op, "column": measures[0]}], "filters": [value]})
                    if dates:
                        add("in a year", f"total {mw_full} for {pick} in {{year}}",
                            {"table": t, "metrics": [{"op": "sum", "column": measures[0]}],
                             "filters": [value, {"column": dates[0], "op": "year", "value": "{year}"}]}, fill={"year": dates[0]})
            if len(chosen) >= 2:  # two values of one column: "orders for Brazil and Germany" (an IN filter)
                both = {"column": c, "op": "in", "value": chosen[:2]}
                if counted:
                    add("two values", f"how many {nouns} for {chosen[0]} and {chosen[1]}",
                        {"table": t, "metrics": [{"op": "count", "column": "*"}], "filters": [both]})
                if measures:
                    mw = words(measures[0])
                    mw_full = f"{noun} {mw}" if measures[0] in ("total", "amount", "value", "price") else mw
                    add("two values", f"total {mw_full} for {chosen[0]} and {chosen[1]}",
                        {"table": t, "metrics": [{"op": "sum", "column": measures[0]}], "filters": [both]})
                    if years and not dates:
                        add("two values", f"total {mw_full} of {chosen[0]} and {chosen[1]} by year",
                            {"table": t, "metrics": [{"op": "sum", "column": measures[0]}], "filters": [both],
                             "group_by": [years[0]], "sort": "label"})
            picked += 1
    for e in glossary:  # the glossary's own terms, asked the way people use them
        d = e["definition"]
        t = d["table"]
        nouns = plural(words(t.split(".", 1)[1]))
        if e["kind"] == "filter":
            add("glossary", f"how many {e['term']} {nouns}" if not e["term"].endswith(nouns) else f"how many {e['term']}",
                {"table": t, "metrics": [{"op": "count", "column": "*"}],
                 "filters": [{"column": d["column"], "op": d["op"], "value": d["value"]}]})
        elif e["kind"] == "measure":
            add("glossary", f"total {e['term']}", {"table": t, "metrics": [{"op": d["op"], "column": d["column"]}]})
        else:
            add("glossary", f"how many {nouns} per {e['term']}", {"table": t, "metrics": [{"op": "count", "column": "*"}],
                                                                  "group_by": [d["column"]]})
    # round-robin over kinds, so a small budget still tests every kind of question
    out, seen = [], set()
    order = ["count by", "total by", "glossary", "by year", "for a value", "top", "average by", "in a year", "above", "highest",
             "value stats", "two values", "time grain", "bottom"]
    while len(out) < limit and any(buckets.values()):
        for kind in order:
            if buckets.get(kind):
                case = buckets[kind].pop(0)
                if case["question"].lower() not in seen:
                    seen.add(case["question"].lower())
                    out.append(case)
                if len(out) >= limit:
                    break
    return out


# --- comparing answers -------------------------------------------------------------------------------------------
def _norm(v):
    if isinstance(v, bool) or v is None:
        return str(v)
    if isinstance(v, (int, float, decimal.Decimal)):
        return f"{decimal.Decimal(str(v)).quantize(decimal.Decimal('0.01'), rounding=decimal.ROUND_HALF_UP).normalize():f}"
    return str(v)


def same_rows(a: dict, b: dict) -> bool:
    """The same answer: the same rows, whatever the column names or order (a row is a multiset of its values)."""
    ra = Counter(tuple(sorted(_norm(r[c]) for c in a["columns"])) for r in a["rows"])
    rb = Counter(tuple(sorted(_norm(r[c]) for c in b["columns"])) for r in b["rows"])
    return bool(ra) and ra == rb and bool(a.get("capped")) == bool(b.get("capped"))


def _substitute(obj, key: str, value):
    if isinstance(obj, dict):
        return {k: _substitute(v, key, value) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_substitute(v, key, value) for v in obj]
    return value if obj == f"{{{key}}}" else obj


def _round_threshold(x: float) -> float | int:
    if x <= 0:
        return 0
    mag = 10 ** max(0, len(str(int(x))) - 2)
    r = round(x / mag) * mag
    return int(r) if r >= 10 or r == int(r) else round(x, 2)


# --- the runner --------------------------------------------------------------------------------------------------
class SelfTest:
    def __init__(self, store, workspaces, planner, memory, sie, glossary):
        self.store, self.ws, self.planner, self.memory, self.sie, self.glossary = store, workspaces, planner, memory, sie, glossary
        self.status: dict[str, dict] = {}
        self._lock = threading.Lock()

    def enabled(self) -> bool:
        return os.environ.get("LINKIQ_SELFTEST", "1") != "0"

    def run_async(self, ws: str, paraphrase: bool = True) -> bool:
        with self._lock:
            if self.status.get(ws, {}).get("state") == "running":
                return False
            self.status[ws] = {"state": "running", "done": 0, "total": 0, "started": time.time()}
        threading.Thread(target=self._safe_run, args=(ws, paraphrase), daemon=True, name="selftest").start()
        return True

    def _safe_run(self, ws: str, paraphrase: bool) -> None:
        from .sie import FEATURE, SPENT
        FEATURE.set("self-test (background)")
        SPENT.set([0.0, 0])
        from .alliance import BILL
        BILL.set({"ws": ws})  # F37: the workspace's daily budget
        try:
            self.run(ws, paraphrase)
        except Exception as exc:  # shown on the Quality page
            self.status[ws] = {"state": "failed", "note": str(exc).splitlines()[0][:200] if str(exc) else type(exc).__name__}
            self._save(ws, "failed", {"state": "failed", "note": self.status[ws]["note"], "finished": time.time()})

    def report(self, ws: str) -> dict:
        live = self.status.get(ws)
        if live and live.get("state") == "running":
            return live
        row = self.store.one("SELECT report FROM selftest WHERE ws=?", (ws,))
        return json.loads(row["report"]) if row else (live or {"state": "not run"})

    def _save(self, ws: str, state: str, report: dict) -> None:
        with self.store.tx() as db:
            db.execute("INSERT INTO selftest (ws, state, report, updated) VALUES (?,?,?,?) ON CONFLICT(ws) DO UPDATE SET "
                       "state=excluded.state, report=excluded.report, updated=excluded.updated",
                       (ws, state, json.dumps(report, default=str), time.time()))

    def _fill(self, url: str, meta: dict, case: dict) -> dict | None:
        """Pick a year with data, or a threshold near the column's average, by asking the database (read-only)."""
        fill = case.get("fill") or {}
        plan = case["plan"]
        question = case["question"]
        if "year_column" in fill:
            got = run(url, compile_plan({"table": plan["table"], "metrics": [{"op": "count", "column": "*"}],
                                         "group_by": [fill["year_column"]], "limit": 300}, meta))
            years = sorted(r[fill["year_column"]] for r in got["rows"] if r.get(fill["year_column"]))
            if not years:
                return None
            year = int(years[len(years) * 3 // 4])
            plan, question = _substitute(plan, "year", year), question.replace("{year}", str(year))
        if "year" in fill:
            got = run(url, compile_plan({"table": plan["table"], "metrics": [{"op": "count", "column": "*"}],
                                         "time_grain": {"column": fill["year"], "grain": "year"}, "limit": 100}, meta))
            years = [r["year"] for r in got["rows"] if r.get("year")]
            if not years:
                return None
            year = sorted(years)[len(years) // 2]
            plan, question = _substitute(plan, "year", int(year)), question.replace("{year}", str(int(year)))
        if "threshold" in fill:
            got = run(url, compile_plan({"table": plan["table"], "metrics": [{"op": "avg", "column": fill["threshold"], "as": "a"}],
                                         "limit": 1}, meta))
            avg = (got["rows"] or [{}])[0].get("a")
            if avg is None:
                return None
            th = _round_threshold(float(avg))
            plan, question = _substitute(plan, "threshold", th), question.replace("{threshold}", str(th))
        return case | {"plan": plan, "question": question}

    def _paraphrase(self, meta: dict, cases: list[dict], n: int = 8) -> list[dict]:
        """A few rewrites by the small LLM, kept only when every value and number survives. Same intended plan."""
        if not cases or not self.sie.gen_ready():
            return []
        picked = cases[:: max(1, len(cases) // n)][:n]
        schema = {"type": "object", "properties": {"questions": {"type": "array", "items": {"type": "string"}}},
                  "required": ["questions"]}
        out = self.sie.safe(self.sie.chat_json, "Rewrite each numbered question the way a business person would ask it. Keep "
                            "every name, value, number and year exactly. Keep the meaning: the same measure, grouping and "
                            "filters. Return the rewrites in the same order.",
                            "\n".join(f"{i + 1}. {c['question']}" for i, c in enumerate(picked)), schema, 600)
        rewrites = (out or {}).get("questions") or []
        found = []
        for c, r in zip(picked, rewrites):
            r = re.sub(r"^\s*\d+[.)]\s*", "", str(r)).strip()
            if not 8 <= len(r) <= 200 or r.lower() == c["question"].lower():
                continue
            keep = re.findall(r"\d+(?:\.\d+)?", c["question"]) + [f["value"] for f in c["plan"].get("filters", [])
                                                                   if isinstance(f.get("value"), str)]
            if all(str(k).lower() in r.lower() for k in keep):
                found.append(c | {"question": r, "kind": "paraphrase", "of": c["question"]})
        return found

    def run(self, ws: str, paraphrase: bool = True) -> dict:
        started = time.time()
        w = self.ws.get(ws)
        if w["kind"] == "system":
            report = {"state": "not applicable", "note": "Systems are tested by their tool checks, not by questions."}
            self.status[ws] = report
            return report
        meta, url = w["meta"], self.ws.url(ws)
        entries = self.glossary.seed(ws, meta, url)
        from .sie import SPENT
        spent = SPENT.get()
        if spent is None:
            spent = [0.0, 0]
            SPENT.set(spent)
        before = list(spent)

        def prepare(case: dict) -> dict | None:
            try:
                filled = self._fill(url, meta, case) if case.get("fill") else case
                if not filled:
                    return None
                truth = run(url, compile_plan(filled["plan"], meta))
            except Exception:  # noqa: BLE001 - a constructed question that can't run is simply not asked
                return None
            if truth["rows"] and (not truth["capped"] or filled["plan"].get("limit", 100) < MAX_GROUPS):  # top-N: capped
                return filled | {"truth": truth}
            return None

        with ThreadPoolExecutor(max_workers=WORKERS, thread_name_prefix="selftest-db") as pool:
            cases = [c for c in pool.map(prepare, generate(meta, entries)) if c]
        if paraphrase:
            for p in self._paraphrase(meta, cases):
                cases.append(p)
        self.status[ws] = {"state": "running", "done": 0, "total": len(cases), "started": started}
        self.memory.forget(ws, source="selftest")  # the score measures the planner as it is now
        done = [0]
        lock = threading.Lock()

        def one(case: dict) -> dict:
            with IN_FLIGHT:
                entry = self._ask(ws, meta, url, case)
            with lock:
                done[0] += 1
                self.status[ws] = {"state": "running", "done": done[0], "total": len(cases), "started": started}
            return entry

        # Each question runs in a copy of this thread's context, so its SIE calls are billed to the self-test (FEATURE)
        # and counted in this run's SPENT list, whichever pool thread asks it.
        with ThreadPoolExecutor(max_workers=min(WORKERS, max(1, len(cases))), thread_name_prefix="selftest-q") as pool:
            futures = [pool.submit(contextvars.copy_context().run, one, case) for case in cases]
            results = [f.result() for f in futures]
        stored = 0
        right = [c["question"] for c, e in zip(cases, results) if e["outcome"] == "right"]
        vecs = {}  # cost: the questions to keep are encoded in batches, not one SIE call each
        for i in range(0, len(right), 256):
            got = self.sie.safe(self.sie.encode, right[i:i + 256], is_query=True)
            if got is not None:
                vecs.update(zip(right[i:i + 256], got))
        for case, entry in zip(cases, results):  # stored one by one, in question order, after every answer is in
            if entry["outcome"] == "right" and self._store(ws, meta, case["question"], case["plan"], vecs.get(case["question"])):
                entry["stored"] = True
                stored += 1
        score = {k: sum(1 for r in results if r["outcome"] == k) for k in ("right", "asked", "wrong", "error")}
        score["total"] = len(results)
        score["accuracy"] = round(score["right"] / max(score["total"], 1), 3)
        report = {"state": "done", "started": started, "finished": time.time(), "seconds": round(time.time() - started, 1),
                  "score": score, "stored": stored, "results": results, "workers": WORKERS,
                  "cost": {"calls": spent[1] - before[1], "credits": round(spent[0] - before[0], 3)},
                  "glossary_terms": len([e for e in entries if e.get("active")])}
        self._save(ws, "done", report)
        self.status[ws] = {"state": "done"}
        self.store.audit(ws, None, "selftest", "ok", right=score["right"], asked=score["asked"], wrong=score["wrong"],
                         stored=stored, credits=report["cost"]["credits"])
        return report

    def _ask(self, ws: str, meta: dict, url: str, case: dict) -> dict:
        """One self-test question through the real planner (no plan memory); its rows against the constructed plan's."""
        q, truth = case["question"], case["truth"]
        t0 = time.perf_counter()
        entry = {"question": q, "kind": case["kind"], "plan": case["plan"]} | ({"of": case["of"]} if case.get("of") else {})
        try:
            res = self.planner.plan(ws, meta, q, [], [], recall=False)
        except Exception as exc:  # noqa: BLE001
            res = None
            entry |= {"outcome": "error", "note": str(exc)[:160]}
        if res is not None:
            entry["planner"] = res.planner
            if res.refusal or res.clarify or res.unlock or not res.plan:
                entry |= {"outcome": "asked", "note": (res.refusal or res.clarify or "")[:160]}
            else:
                entry["got"] = res.plan
                try:
                    got = run(url, compile_plan(res.plan, meta))
                    if same_rows(got, truth):
                        entry["outcome"] = "right"
                    else:
                        entry |= {"outcome": "wrong", "note": f"{len(got['rows'])} rows, expected {len(truth['rows'])}"
                                  + (" (same count, other values)" if len(got["rows"]) == len(truth["rows"]) else "")}
                except Denied as exc:
                    entry |= {"outcome": "asked", "note": exc.message[:160]}
                except Exception as exc:  # noqa: BLE001 - the database refused the plan: not an answer
                    entry |= {"outcome": "error", "note": str(exc).splitlines()[0][:160]}
        entry["ms"] = round((time.perf_counter() - t0) * 1000)
        return entry

    def _store(self, ws: str, meta: dict, question: str, plan: dict, vec=None) -> bool:
        """A verified example for this source. Never over a phrasing a person taught (choice, helpful, saved tool)."""
        clash = self.store.one("SELECT source FROM plan_memory WHERE ws=? AND lower(question)=? AND verified=1 AND source<>'selftest'",
                               (ws, question.lower()))
        if clash:
            return False
        return self.memory.remember(ws, meta, question, plan, verified=True, source="selftest", vec=vec) is not False
