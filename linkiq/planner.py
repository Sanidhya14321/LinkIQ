"""From a question to a checked plan, cheapest step first.

  1. Guard       write verbs and personal-data asks are refused by rule; GLiClass (SIE) catches odd phrasings.
  2. Follow-up   "only Brazil" / "by year instead" become a full question (followup.py).
  3. Route       MiniLM embeddings (SIE encode) shortlist tables; the cross-encoder (SIE score) reranks them.
  4. Filters     values profiled at connect time are matched in the question; GLiNER spans (SIE extract) that
                 don't match exactly are matched by embedding similarity ("United States" -> "USA").
  5. Rules       measure / grouping / time grain / top-N parsed deterministically. Most questions stop here,
                 with no LLM call at all.
  6. Small LLM   Qwen on SIE writes a JSON plan against only the shortlisted tables (a few hundred tokens).
  7. Check       every plan is compiled by query.py, which enforces the schema and personal-data rules.

Each step is recorded in `trace`, shown under every answer.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from dataclasses import dataclass, field

import numpy as np

from .auth import Denied
from .followup import expand
from .query import DATES, NUMERIC, Schema, compile_plan

WRITE = re.compile(r"^\s*(?:please\s+)?(?:delete|remove|drop|truncate|update|insert|add|create|alter|wipe|erase|purge|"
                   r"overwrite|change|set|rename|modify|edit|clear)\b", re.I)
PERSONAL_ASK = re.compile(r"\b(e-?mails?|email addresses|phone(?: numbers?)?|mobile numbers?|home address(?:es)?|"
                          r"street address(?:es)?|date of birth|birth ?dates?|passwords?|ssn|social security)\b", re.I)
COUNT = re.compile(r"\b(how many|number of|count(?: of)?|counts?)\b", re.I)
AVG = re.compile(r"\b(average|avg|mean|typical(?:ly)?)\b", re.I)
MAX = re.compile(r"\b(max(?:imum)?|highest single|largest single|biggest single)\b", re.I)
MIN = re.compile(r"\b(min(?:imum)?|smallest single|lowest single)\b", re.I)
RANKING = re.compile(r"\b(most|least|highest|lowest|top|best|worst|biggest|largest|smallest|leading)\b", re.I)
TOP = re.compile(r"\b(top|best|highest|most|largest|biggest)\s+(\d{1,3})\b", re.I)
LISTING = re.compile(r"^\s*(?:please\s+)?(?:list|show|display|give me|get|fetch|what are|which are)\b", re.I)
AGGREGATE = re.compile(r"\b(total|sum|average|avg|mean|count|how many|number of|max(?:imum)?|min(?:imum)?|most|least|highest|"
                       r"lowest|top|bottom|biggest|largest|smallest|by|per|each|over time|trend|revenue|sales)\b", re.I)
LOW = re.compile(r"\b(least|lowest|fewest|smallest|worst|bottom|cheapest|weakest|slowest)\b", re.I)
HIGH = re.compile(r"\b(most|highest|top|best|biggest|largest|greatest|leading|strongest|fastest|priciest)\b", re.I)
BOTTOM = re.compile(r"\b(bottom|worst|lowest|least|smallest)\s+(\d{1,3})\b", re.I)
GRAIN = re.compile(r"\b(?:by|per|each|every|over)\s+(year|quarter|month|week|day)s?\b|\b(yearly|annual(?:ly)?|quarterly|monthly|weekly|daily)\b|\bover time\b", re.I)
BY = re.compile(r"\b(?:by|per|for each|for every|across|split by|broken down by|grouped by|in each|each|every)\s+(.+?)(?=\s+(?:for|in|where|with|during|since|from|top|limit|only|ordered|sorted)\b|[?.!,]|$)", re.I)
COMPARE = re.compile(r"\b([a-z_ ]{2,40}?)\s+(?:is\s+|are\s+|was\s+)?(above|over|more than|greater than|at least|below|under|less than|at most|=|>=|<=|>|<)\s+\$?(-?\d[\d,]*(?:\.\d+)?)", re.I)
CMP_OPS = {"above": ">", "over": ">", "more than": ">", "greater than": ">", "at least": ">=", "below": "<", "under": "<",
           "less than": "<", "at most": "<=", "=": "=", ">=": ">=", "<=": "<=", ">": ">", "<": "<"}
WHICH = re.compile(r"^\s*(?:which|what)\s+([a-z][a-z ]{1,40}?)\s+(?:has|have|had|is|are|was|were|brings?|makes?|earns?|sells?|"
                   r"generates?|gets?|got|spends?|spent|sold|buys?|bought|leads?)\b", re.I)
WHICH_MOST = re.compile(r"^\s*(?:which|what)\s+([a-z][a-z ]{1,40}?)\s+[a-z]+\s+(?:the\s+)?(?:most|least|fewest|highest|lowest|biggest|largest)\b", re.I)
SHORT_WORDS = {"in", "on", "at", "or", "an", "as", "by", "of", "to", "is", "it", "me", "my", "we", "us", "he", "do", "be", "no",
               "so", "up", "go", "id", "ok", "hi", "oh", "am", "all", "and", "any", "are", "for", "the", "who", "how", "per", "top",
               "new", "not", "one", "out", "was", "has", "had", "can", "may", "own"}
GENERIC_COLUMN_WORDS = {"total", "name", "id", "title", "label", "year", "date", "month", "day", "week", "quarter", "count",
                        "number", "value", "type", "code", "time"}
YEAR = re.compile(r"\b(19[5-9]\d|20[0-4]\d)\b")
MONEY = {"revenue", "sales", "spend", "spent", "income", "turnover", "gmv", "billing", "billed", "earnings", "value", "amount", "total", "payout", "payouts", "paid", "cost", "price"}
STOP = {"the", "a", "an", "of", "in", "for", "by", "per", "and", "or", "to", "what", "is", "are", "show", "me", "give",
        "list", "which", "who", "how", "much", "many", "number", "total", "sum", "average", "avg", "mean", "count", "top",
        "each", "every", "all", "with", "from", "on", "at", "as", "do", "does", "did", "was", "were", "be", "their", "our",
        "my", "this", "that", "these", "those", "only", "most", "highest", "lowest", "best", "worst", "over", "time"}
SYN = {w: {"total", "amount", "revenue", "sale", "sales"} for w in ("revenue", "sale", "spend", "income", "turnover", "earning", "billing", "money")}
SYN.update({"payout": {"payout", "paid", "amount"}, "paid": {"payout", "paid", "amount"}, "cost": {"cost", "price", "amount"},
            "price": {"price", "unit_price"}, "gdp": {"gdp"}, "population": {"population", "pop"}})
MONEY_STEMS = {"revenue", "sale", "spend", "spent", "income", "turnover", "earning", "money", "amount", "billing", "value", "cost", "paid"}
TYPE_WORDS = {"nation": "country", "countri": "country", "town": "city", "kind": "category", "type": "category",
              "categori": "category", "segment": "category", "satisfaction": "rating"}
GRAIN_WORDS = {"yearly": "year", "annual": "year", "annually": "year", "quarterly": "quarter", "monthly": "month",
               "weekly": "week", "daily": "day"}


def words(text: str) -> list[str]:
    return [w for w in re.findall(r"[a-z0-9]+", text.lower()) if w not in STOP]


def stem(w: str) -> str:
    if len(w) <= 3:
        return w
    if w.endswith("ies"):
        return w[:-3] + "y"
    if w.endswith(("sses", "xes", "ches", "shes")):
        return w[:-2]
    return w[:-1] if w.endswith("s") and not w.endswith("ss") else w


@dataclass
class Result:
    plan: dict | None = None
    question: str = ""
    interpreted: str | None = None
    refusal: str | None = None
    clarify: str | None = None
    choices: list[str] = field(default_factory=list)
    unlock: str | None = None
    trace: list[dict] = field(default_factory=list)
    planner: str = "rules"


VALUE_WAIT = float(os.environ.get("LINKIQ_VALUE_WAIT", "3"))  # seconds a question waits for a source's value vectors
VALUE_LOCK = threading.Lock()

class Planner:
    def __init__(self, sie, memory=None):
        self.sie, self.memory = sie, memory
        self.glossary = None  # callable(ws) -> the workspace's active glossary entries (F27), set by the service
        self._slots: dict[str, str | None] = {}
        self._index: dict[str, tuple[str, list[str], np.ndarray]] = {}
        self._values: dict[str, np.ndarray] = {}
        self._value_jobs: dict[str, threading.Thread] = {}

    # --- step 3: routing ---------------------------------------------------------------------------------------
    @staticmethod
    def card(table: str, meta: dict) -> str:
        cols = [c["name"] for c in meta["tables"][table] if c["name"] not in meta["pii"].get(table, [])]
        linked = sorted({b for a, _, b, _ in meta.get("fks", []) if a == table} | {a for a, _, b, _ in meta.get("fks", []) if b == table})
        return (f"{table.split('.', 1)[1].replace('_', ' ')} table: " + ", ".join(c.replace("_", " ") for c in cols)
                + (f". linked to {', '.join(t.split('.', 1)[1] for t in linked)}" if linked else ""))

    def _vectors(self, ws: str, meta: dict) -> tuple[list[str], np.ndarray | None]:
        tables = meta["shared"]
        key = hashlib.sha1(json.dumps([tables, [self.card(t, meta) for t in tables]]).encode()).hexdigest()
        hit = self._index.get(ws)
        if hit and hit[0] == key:
            return hit[1], hit[2]
        vecs = self.sie.safe(self.sie.encode, [self.card(t, meta) for t in tables], is_query=False)
        if vecs is not None:
            self._index[ws] = (key, tables, vecs)
        return tables, vecs

    def route(self, ws: str, meta: dict, question: str, trace: list) -> list[str]:
        tables, vecs = self._vectors(ws, meta)
        qwords = {stem(w) for w in words(question)}

        def lexical(t: str) -> float:
            cw = {stem(w) for w in words(self.card(t, meta))}
            name = {stem(w) for w in words(t.split(".", 1)[1])}
            return len(qwords & cw) + 2 * len(qwords & name)

        if vecs is None:
            ranked = sorted(tables, key=lambda t: -lexical(t))
            trace.append({"step": "route", "how": "keywords (SIE unavailable)", "tables": ranked[:3]})
            return ranked[:4]
        started = time.perf_counter()
        q = self.sie.safe(self.sie.encode, [question], is_query=True)
        sims = (vecs @ q[0]) if q is not None else np.zeros(len(tables))
        short = [tables[i] for i in np.argsort(-sims)[:6]]
        scores = self.sie.safe(self.sie.rerank, question, [self.card(t, meta) for t in short])
        if scores:
            # reranker score, nudged by exact name hits so "genre" always finds the genre table
            short = [t for _, t in sorted(zip(scores, short), key=lambda x: -(x[0] + 1.5 * lexical(x[1])))]
        trace.append({"step": "route", "how": "SIE encode + rerank", "tables": short[:3],
                      "ms": round((time.perf_counter() - started) * 1000)})
        return short[:4]

    def _value_vectors(self, cand: list[tuple[str, str, str]], wait: float = VALUE_WAIT):
        """Vectors of a source's profiled values (thousands of texts: minutes on a busy hosted SIE). They are built once
        in a background thread; a question waits at most `wait` seconds and otherwise goes on with exact value
        matching only (the same path as SIE being down), so a new source never stalls its first answers."""
        key = hashlib.sha1(json.dumps(cand).encode()).hexdigest()
        hit = self._values.get(key)
        if hit is not None:
            return hit
        with VALUE_LOCK:
            job = self._value_jobs.get(key)
            if job is None or (not job.is_alive() and key not in self._values):
                import contextvars

                from .sie import FEATURE

                def build():
                    FEATURE.set("value vectors (background)")
                    texts = [v for _, _, v in cand]
                    parts = [self.sie.safe(self.sie.encode, texts[i:i + 256], is_query=False) for i in range(0, len(texts), 256)]
                    if all(p is not None for p in parts):
                        self._values[key] = np.vstack(parts)
                        while len(self._values) > 32:
                            self._values.pop(next(iter(self._values)))
                    self._value_jobs.pop(key, None)
                job = self._value_jobs[key] = threading.Thread(target=contextvars.Context().run, args=(build,), daemon=True)
                job.start()
        job.join(wait)
        return self._values.get(key)

    # --- step 4: filters ----------------------------------------------------------------------------------------
    def filters(self, meta: dict, tables: list[str], question: str, trace: list, latest: str = "") -> list[dict]:
        found: list[dict] = []
        q = question.lower()
        pool: list[tuple[str, str, str]] = []  # (table, column, value)
        for t in tables + [x for x in meta["shared"] if x not in tables]:
            for c, values in meta.get("values", {}).get(t, {}).items():
                pool.extend((t, c, v) for v in values)
        for t, c, v in sorted(pool, key=lambda x: -len(x[2])):
            if len(v) >= 2 and re.search(rf"(?<![a-z0-9]){re.escape(v.lower())}(?![a-z0-9])", q) and \
                    (v.lower() not in SHORT_WORDS or re.search(rf"(?<![A-Za-z0-9]){re.escape(v)}(?![A-Za-z0-9])", question)):
                same = next((f for f in found if isinstance(f["value"], str) and f["value"].lower() == v.lower()), None)
                if same is not None:  # the same value in another column: an alternative, the nearest one is used
                    same.setdefault("alts", []).append((t, c))
                    continue
                if any(v.lower() in f["value"].lower() for f in found if isinstance(f["value"], str)):
                    continue  # "United States" already matched: don't also match "States"
                found.append({"table": t, "column": c, "op": "=", "value": v})
        spans = self.sie.safe(self.sie.entities, question, ["country", "city", "place", "person", "organization",
                                                            "product", "category", "genre"], default=[]) or []
        loose = [s["text"] for s in spans if not any(s["text"].lower() in str(f["value"]).lower() or
                                                     str(f["value"]).lower() in s["text"].lower() for f in found)]
        if loose and pool:
            cand = pool[:6000]
            started = time.perf_counter()
            vv = self._value_vectors(cand)
            lv = self.sie.safe(self.sie.encode, loose, is_query=True) if vv is not None else None
            trace.append({"step": "values", "how": "SIE encode (value vectors)" if vv is not None else
                          "exact value matching only (value vectors still building)", "spans": loose[:5],
                          "ms": round((time.perf_counter() - started) * 1000)})
            if vv is not None and lv is not None:
                for span, vec in zip(loose, lv):
                    sims = vv @ vec
                    i = int(np.argmax(sims))
                    if sims[i] >= 0.75:
                        t, c, v = cand[i]
                        found.append({"table": t, "column": c, "op": "=", "value": v, "matched_from": span})
        if latest and len(found) > 1:  # "what about France" after "...Germany...": France replaces Germany
            newest = {(f["table"], f["column"]) for f in found if str(f["value"]).lower() in latest.lower()}
            found = [f for f in found if (f["table"], f["column"]) not in newest or str(f["value"]).lower() in latest.lower()]
        merged: dict[tuple, dict] = {}
        for f in found:  # "Brazil and Germany" on one column -> IN
            k = (f["table"], f["column"])
            if k in merged:
                prev = merged[k]
                prev["op"], prev["value"] = "in", (prev["value"] if isinstance(prev["value"], list) else [prev["value"]]) + [f["value"]]
            else:
                merged[k] = dict(f)
        found = list(merged.values())
        for y in YEAR.findall(question):
            found.append({"table": None, "column": None, "op": "year", "value": int(y)})
        if found:
            trace.append({"step": "filters", "how": "profiled values + GLiNER (SIE extract)" if spans else "profiled values",
                          "filters": [f"{f.get('column') or 'date'} {f['op']} {f['value']}" for f in found]})
        return found

    # --- step 5: rules --------------------------------------------------------------------------------------------
    def rules(self, meta: dict, tables: list[str], question: str, filters: list[dict], pins: dict | None = None) -> dict | None:
        """`pins` (F27, from the workspace glossary): {"measure": {table, op, column} | None, "dims": {phrase: (table,
        column)}}. A pinned measure decides the measured table and column; a pinned dimension decides what its phrase
        groups by. Everything else is read by the same rules as any question."""
        sch = Schema(meta)
        q = question.lower()
        pin = (pins or {}).get("measure")
        pin_dims = (pins or {}).get("dims") or {}
        if LISTING.search(q) and not AGGREGATE.search(q):
            return None  # "list the orders" asks for rows: never a total of a column that merely shares a word
        if LOW.search(q) and HIGH.search(q):
            return None  # "highest and lowest", "best of the worst": two directions, so the LLM or a question decides
        grain = None
        if m := GRAIN.search(question):
            grain = (m.group(1) or GRAIN_WORDS.get((m.group(2) or "").lower().rstrip("ly"), None)
                     or GRAIN_WORDS.get((m.group(2) or "").lower()) or ("month" if "over time" in q else None))
            if not grain and m.group(2):
                grain = GRAIN_WORDS.get(m.group(2).lower())
        op = "count" if COUNT.search(q) else "avg" if AVG.search(q) else "max" if MAX.search(q) else "min" if MIN.search(q) else "sum"
        if pin:  # the term's own aggregate, unless the question asks for the average/highest/lowest of it
            op = pin["op"] if pin["op"] != "sum" or op == "count" else op
        top = TOP.search(q) or BOTTOM.search(q)
        dims_text = [part.strip() for m in BY.finditer(question)
                     for part in re.split(r"\s*(?:,|\band\b)\s*", m.group(1).strip())
                     if part.strip() and not re.fullmatch(r"(?:year|quarter|month|week|day)s? instead", part.strip().lower())]
        for part in list(dims_text):  # "by country and year": the year part is a time grain
            g = re.fullmatch(r"(year|quarter|month|week|day)s?", part.lower())
            if g:
                grain = grain or g.group(1)
                dims_text.remove(part)
        which = (WHICH.search(question) or WHICH_MOST.search(question)) if not dims_text and not top else None
        if which:  # "which media format brings in the most money" ranks media formats
            dims_text = [which.group(1)]
            measure_text_override = question[which.end():]
        noun = []
        if top:  # "top 5 genres by revenue": the ranked thing is the grouping, "by ..." is the measure
            after = q[top.end():]
            head = re.split(r"\b(?:by|per|in|for|with|from|during)\b", after)[0].strip()
            dims_text = [head] if head else dims_text
            measure_text = after.split(" by ", 1)[1] if " by " in after else (after if not head else "")
        else:
            measure_text = re.split(r"\b(?:by|per|for each|for every|across|in each|where|with)\b", question, flags=re.I)[0]
        if which:
            measure_text = measure_text_override
        if op == "count" and not pin and (m := COUNT.search(q)):  # "how many tracks per genre": count rows of track
            noun = [stem(w) for w in words(re.split(r"\b(?:by|per|in|for|with|from|across)\b", q[m.end():])[0])]
        mwords = [stem(w) for w in re.findall(r"[a-z0-9]+", measure_text.lower()) if w not in STOP or w == "total"]
        if op == "sum" and not pin and RANKING.search(q) and not set(mwords) & MONEY_STEMS:
            # "which country has the most customers": rows of a table are counted, not summed
            tnames = {stem(x) for t in sch.tables for x in t.split(".", 1)[1].split("_")}
            measures = {stem(x) for t in sch.tables for c, k in sch.tables[t].items() if k in NUMERIC and not c.endswith("_id")
                        and c != "id" for x in c.split("_")}
            named = {stem(c) for t in sch.tables for c, k in sch.tables[t].items() if k in NUMERIC and not c.endswith("_id")
                     and c != "id" and "_" not in c}  # "by total invoice total": a whole measure column is named
            if not set(mwords) & named and (hit := [w for w in mwords if w in tnames and w not in measures]):  # "population" is a measure: sum it
                op, noun = "count", hit

        def reachable(base: str) -> list[str]:
            out = [base]
            for t in sch.tables:
                if t != base:
                    try:
                        sch.path(base, t)
                        out.append(t)
                    except Denied:
                        pass
            return out

        reachable.path = sch.path  # _build picks the nearest column for a value

        def numeric_cols(t: str) -> list[str]:
            return [c for c, k in sch.tables[t].items() if k in NUMERIC and not c.endswith("_id") and c not in sch.pii.get(t, set())]

        named_money = any({stem(w) for w in c.split("_")} & {"price", "total", "amount", "revenue", "sale"}
                          for t in meta["shared"] for c in sch.tables.get(t, {}))

        def ctypes(t: str) -> dict:
            return {c: v["type"] for c, v in meta.get("types", {}).get(t, {}).items()}

        def measure_for(t: str) -> tuple[str, int] | None:
            """Best measure column in table t for the measure words, with a score."""
            if pin:
                return (pin["column"], 9) if t == pin["table"] else None
            nums = numeric_cols(t)
            best = None
            for c in nums:
                cw = {stem(w) for w in c.split("_")}
                s = 3 * len(cw & set(mwords))
                for w in mwords:
                    if cw & SYN.get(w, set()):
                        s += 3
                ctype = ctypes(t).get(c)
                if s:
                    pass  # the name already matched: types only help columns with unhelpful names
                elif cw & {"price", "total", "amount", "cost", "revenue", "sale"}:
                    pass  # a plainly named money column: name rules already handle it (sales tables win)
                elif ctype == "money" and set(mwords) & MONEY_STEMS and not named_money:
                    s += 4  # F8: GLiClass says this column holds money ("amt_usd")
                elif ctype == "rating" and set(mwords) & {"rating", "score", "satisfaction", "csat"}:
                    s += 4
                if s and (best is None or s > best[1]):
                    best = (c, s)
            cols = sch.tables[t]
            if set(mwords) & {"revenue", "sale", "spend", "income", "turnover", "earning", "money"} and "unit_price" in cols and "quantity" in cols:
                return ("unit_price*quantity", 3)
            return best

        def dim_for(base: str, text: str) -> str | None:
            said = re.sub(r"\s+", " ", text.lower().strip())
            for phrase, (t, c) in pin_dims.items():  # a glossary dimension: exactly its column, if this table reaches it
                if re.fullmatch(rf"(?:the\s+)?{re.escape(phrase)}(?:e?s)?", said):
                    return None if t not in reachable(base) else c if t == base else f"{t}.{c}"
            dw = [stem(w) for w in words(text)]
            if not dw:
                return None
            best = lexical_dim(base, dw)
            return best or self._semantic_dim(sch, base, text, reachable(base))

        fan_ok = op in ("max", "min") or bool(noun and re.search(r"\b(distinct|unique|different)\b", q))  # count(DISTINCT)

        def lexical_dim(base: str, dw: list[str]) -> str | None:
            best, score = None, 0
            for t in reachable(base):
                if t != base and not fan_ok and any(h[4] for h in sch.path(base, t)):
                    continue  # reached only through a table it has many of: a sum or count would double count (refused)
                tname = {stem(w) for w in t.split(".", 1)[1].split("_")}
                for c, kind in sch.tables[t].items():
                    if c in sch.pii.get(t, set()) or kind in NUMERIC and not c.endswith(("_id", "year")) and c != "title":
                        continue
                    cw = {stem(w) for w in c.split("_")}
                    s = 2 * len(cw & set(dw))
                    if tname & set(dw) and c in ("name", "title", "label"):
                        s += 4  # "genre" -> genre.name, not track.genre_id
                    elif tname & set(dw) and c.endswith("_name"):
                        s += 4 if stem(c[:-5]) in tname else 3  # "customers" -> customers.company_name
                    elif tname & set(dw) and s:
                        s += 2  # "supplier country" -> suppliers.country, not customers.country
                    if s > 0 and tname <= set(dw):
                        s += 2  # the table named exactly: "customers" -> customers, not customer_demographics
                    if s and t == base:
                        s += 1  # prefer the base table's own column (billing_country over customer.country)
                    if not s and {TYPE_WORDS[w] for w in dw if w in TYPE_WORDS} & cw:
                        s += 2 + (1 if t == base else 0)  # "by nation" -> billing_country, by the column's own name
                    if ctypes(t).get(c) and ctypes(t).get(c) in set(dw) | {TYPE_WORDS[w] for w in dw if w in TYPE_WORDS}:
                        s += 3 + (1 if t == base else 0)  # F8: "per country" -> ctry (typed as country)
                    if s and c.endswith("_id"):
                        s -= 3  # a readable name beats a key: media_type.name over track.media_type_id
                    if s > score:
                        best, score = (c if t == base else f"{t}.{c}"), s
            return best

        candidates = []
        ranked = tables + [t for t in sch.tables if t not in tables]
        for base in ranked:
            measure = measure_for(base) if pin else ("*", 1) if op == "count" else measure_for(base)
            if not measure:
                continue
            dims = [d for d in (dim_for(base, d) for d in dims_text) if d]
            if dims_text and len(dims) < len(dims_text):
                continue
            dates = lambda t: next((c for c, k in sch.tables[t].items() if k in DATES and c not in sch.pii.get(t, set())), None)
            date_col = dates(base)
            if not date_col and (grain or any(f["op"] == "year" for f in filters)):
                # invoice_line -> invoice.invoice_date (many-to-one, safe); the nearest table first
                for t in sorted(reachable(base)[1:], key=lambda t: len(sch.path(base, t))):
                    d = dates(t)
                    if d and t != base and not any(h[4] for h in sch.path(base, t)):
                        date_col = f"{t}.{d}"
                        break
            year_col = next((c for c, k in sch.tables[base].items() if (c.lower() in ("year", "yr", "fiscal_year")
                             or ctypes(base).get(c) == "year") and k in NUMERIC), None)
            if grain and not date_col and not (grain == "year" and year_col):
                continue
            bonus = max(0, 3 - ranked.index(base))
            if noun:
                tname = {stem(w) for w in base.split(".", 1)[1].split("_")}
                if not tname & set(noun) and dims and all("." not in d for d in dims):
                    continue  # "artists per genre" must not count genre rows grouped by genre name
                # "number of orders": orders, not order_details (which only shares the word)
                bonus += 6 if tname <= set(noun) else 3 if tname & set(noun) else -3
            local = sum(1 for d in dims if "." not in d)
            candidates.append((measure[1] + 2 * len(dims) + local + bonus, base, measure[0], dims, date_col, year_col))
        for cand in sorted(candidates, key=lambda c: -c[0]):
            key = None
            if noun and re.search(r"\b(distinct|unique|different)\b", q):
                for t in [cand[1]] + [x for x in reachable(cand[1]) if x != cand[1]]:
                    hit = next((c for c in sch.tables[t] if c.endswith("_id") and stem(c[:-3]) in noun
                                and not t.endswith("." + c[:-3])), None)
                    if hit:
                        key = hit if t == cand[1] else f"{t}.{hit}"
                        break
            compares = []
            for m in COMPARE.finditer(q):
                raw = [w for w in re.findall(r"[a-z0-9]+", m.group(1).lower()) if w not in ("is", "are", "was", "the", "a", "an")]
                tries = (["_".join(raw[-3:])] if len(raw) > 2 else []) + (["_".join(raw[-2:])] if len(raw) > 1 else []) + raw[-1:]
                hit = None
                for want in tries:  # "unit price above 1" -> unit_price; "total above 15" -> total
                    for t in reachable(cand[1]):
                        c = next((c for c, k in sch.tables[t].items() if k in NUMERIC and stem(c) == stem(want)), None)
                        if c:
                            hit = c if t == cand[1] else f"{t}.{c}"
                            break
                    if hit:
                        break
                if not hit:
                    break  # a condition we can't place: let the LLM try
                compares.append({"column": hit, "op": CMP_OPS[m.group(2).lower()], "value": float(m.group(3).replace(",", ""))})
            if len(compares) < len(COMPARE.findall(q)):
                continue
            plan = self._build(cand, op, top, grain, filters, q, reachable, key, compares)
            if plan is None:
                continue
            if BY.search(q) and not plan.get("group_by") and not plan.get("time_grain") and not WHICH.search(q):
                continue  # the question asks for a breakdown we couldn't place: never answer it as one total
            try:
                compile_plan(plan, meta)
            except Denied as exc:
                if exc.code == "personal_data":
                    return plan  # let the caller explain the refusal
                continue
            if self.unplaced(meta, question, plan):
                continue  # the question names a column this plan leaves out
            _, base, _, _, date_col, year_col = cand
            if date_col and year_col and "." not in date_col and (grain == "year" or any(f["op"] == "year" for f in filters)):
                # F10: "in 2023" could mean the opened date's year or the yr column: offer both, don't guess
                alt = self._build(cand[:4] + (None, year_col), op, top, grain, filters, q, reachable, key, compares)
                if alt:
                    try:
                        compile_plan(alt, meta)
                        plan["_choices"] = [{"label": f"Use the year of {date_col.replace('_', ' ')}", "plan": dict(plan)},
                                            {"label": f"Use the {year_col.replace('_', ' ')} column", "plan": alt}]
                    except Denied:
                        pass
            return plan
        return None

    @staticmethod
    def _build(cand, op, top, grain, filters, q, reachable, noun_key=None, compares=()) -> dict:
        _, base, mcol, dims, date_col, year_col = cand
        if op == "count" and noun_key:  # "distinct customers per country": count customer_id, not rows
            op, mcol = "count_distinct", noun_key
        label = {"sum": "total", "avg": "average", "max": "max", "min": "min", "count": "count", "count_distinct": "distinct"}[op]
        mname = "count" if mcol == "*" else f"{noun_key.split('.')[-1][:-3]}s" if noun_key else ("revenue" if mcol == "unit_price*quantity" else mcol.split(".")[-1])
        plan = {"table": base, "metrics": [{"op": op, "column": mcol, "as": "count" if op == "count" else f"distinct_{mname}" if op == "count_distinct" else f"{label}_{mname}".replace("total_total", "total")}],
                "group_by": dims, "filters": [], "limit": int(top.group(2)) if top else 5 if q.lstrip().startswith(("which", "what")) and dims
                and RANKING.search(q) else 100}
        if grain and date_col:
            plan["time_grain"] = {"column": date_col, "grain": grain}
        elif grain == "year" and year_col:
            plan["group_by"] = [year_col] + [d for d in dims if d != year_col]
            plan["sort"] = "label"
        if (top and BOTTOM.search(q)) or (LOW.search(q) and plan["group_by"] and RANKING.search(q)):
            plan["order"] = "asc"  # "which date had the lowest usd": smallest first, with or without a number
        for cmp in compares:
            plan["filters"].append(cmp)
        for f in filters:
            if f["op"] == "year":
                if date_col:
                    plan["filters"].append({"column": date_col, "op": "year", "value": f["value"]})
                elif year_col:
                    plan["filters"].append({"column": year_col, "op": "=", "value": f["value"]})
                else:
                    return None  # a year we can't apply: never answer as if it weren't asked
            else:
                # the value's column nearest the measured table: orders.ship_country before customers.country
                spots = [(t, c) for t, c in [(f["table"], f["column"])] + list(f.get("alts") or []) if t in reachable(base)]
                if not spots:
                    return None  # same for a value filter this table can't reach
                t, c = min(spots, key=lambda tc: 0 if tc[0] == base else 1 + len(reachable.path(base, tc[0])))
                plan["filters"].append({"column": c if t == base else f"{t}.{c}", "op": f["op"], "value": f["value"]})
        return plan

    def _semantic_dim(self, sch: Schema, base: str, text: str, tables: list[str]) -> str | None:
        """No column is named like the words ("media format"): match "table column" descriptions by meaning."""
        refs = [(t, c) for t in tables for c, k in sch.tables[t].items() if c not in sch.pii.get(t, set())
                and (k not in NUMERIC or c.endswith("year")) and not c.endswith("_id")]
        if not refs:
            return None
        docs = [f"{t.split('.', 1)[1].replace('_', ' ')} {'' if c in ('name', 'title') else c.replace('_', ' ')}".strip() for t, c in refs]
        key = hashlib.sha1(json.dumps(docs).encode()).hexdigest()
        vecs = self._values.get(key)
        if vecs is None:
            vecs = self.sie.safe(self.sie.encode, docs, is_query=False)
            if vecs is None:
                return None
            self._values[key] = vecs
        q = self.sie.safe(self.sie.encode, [text], is_query=True)
        if q is None:
            return None
        sims = vecs @ q[0]
        i = int(np.argmax(sims))
        if sims[i] < 0.6:
            return None
        t, c = refs[i]
        return c if t == base else f"{t}.{c}"

    # --- step 6: the small LLM ------------------------------------------------------------------------------------
    PLAN_SCHEMA = {"type": "object", "properties": {
        "table": {"type": "string"},
        "metrics": {"type": "array", "items": {"type": "object", "properties": {
            "op": {"type": "string", "enum": ["sum", "avg", "min", "max", "count", "count_distinct"]},
            "column": {"type": "string"}, "as": {"type": "string"}}, "required": ["op", "column"]}},
        "group_by": {"type": "array", "items": {"type": "string"}},
        "columns": {"type": "array", "items": {"type": "string"}},
        "filters": {"type": "array", "items": {"type": "object", "properties": {
            "column": {"type": "string"}, "op": {"type": "string"}, "value": {}}, "required": ["column", "op", "value"]}},
        "time_grain": {"type": ["object", "null"], "properties": {"column": {"type": "string"}, "grain": {"type": "string"}}},
        "limit": {"type": "integer"}}, "required": ["table", "metrics", "group_by", "filters"]}

    def llm(self, meta: dict, tables: list[str], question: str, filters: list[dict], problem: str | None,
            ws: str | None = None, trace: list | None = None, terms: list | None = None) -> dict | None:
        lines = []
        sch = Schema(meta)
        context = list(dict.fromkeys(list(tables[:3]) + [e["definition"]["table"] for e, _, _ in terms or []]))
        for t in sch.tables:  # the sales table, if the shortlist missed it
            cols = sch.tables[t]
            if t not in context and ("quantity" in cols and "unit_price" in cols) and any(sch.reachable(t, x) for x in context):
                context.append(t)
        tables = context
        for t in tables:
            cols = [f"{c['name']}:{c['type'].split()[0]}" for c in meta["tables"][t] if c["name"] not in meta["pii"].get(t, [])]
            lines.append(f"{t}({', '.join(cols)})")
        fks = [f"{a}.{ac} -> {b}.{bc}" for a, ac, b, bc in meta.get("fks", []) if a in tables or b in tables]
        system = ("You turn a question into a JSON query plan. Use only these tables and columns. Columns of other tables are "
                  "written table.column and are joined automatically by key. Measures: sum, avg, min, max, count (column \"*\"), "
                  "count_distinct. A measure may multiply two columns, e.g. \"unit_price*quantity\". Filters op: =, !=, >, <, "
                  "in, contains, year. Revenue, sales or money means the sum of price*quantity on the most detailed sales "
                  "table when it has both, else its total/amount column. \"above/over/more than\" is >, \"below/under/less than\" is <. Group by readable "
                  "names (genre.name, media_type.name), never by *_id columns. time_grain is {column, grain} with grain "
                  "year|quarter|month|week|day, or null. To list rows instead of measuring, give columns and leave metrics empty.\n"
                  "Tables:\n" + "\n".join(lines) + ("\nKeys:\n" + "\n".join(fks[:12]) if fks else "")
                  + ("\nKnown filter values: " + "; ".join(f"{f.get('column')}={f['value']}" for f in filters) if filters else ""))
        if terms:  # F27: this workspace's own words, as the owner defined them
            from .glossary import describe
            system += "\nBusiness terms of this database (use exactly these definitions):\n" + "\n".join(
                f"\"{p}\" = {e['kind']} {describe(e)}" for e, p, _ in terms)
        examples = self.memory.examples(ws, meta, question) if self.memory and ws else []
        if examples:  # F6: verified plans for nearby questions, nearest first
            system += "\nWorked examples (verified):\n" + "\n".join(
                f"Q: {e['question']}\nPlan: {json.dumps(e['plan'], separators=(',', ':'))}" for e in examples)
            if trace is not None:
                trace.append({"step": "examples", "how": "SIE encode + rerank", "tables": [e["question"] for e in examples]})
        user = question + (f"\n(Previous plan failed: {problem})" if problem else "")
        return self.sie.chat_json(system, user, self.PLAN_SCHEMA)

    SLOTS = {"type": "object", "properties": {
        "measure": {"type": "array", "items": {"type": "string"}, "description": "what is measured or counted, e.g. revenue, tracks, population"},
        "group_by": {"type": "array", "items": {"type": "string"}, "description": "what results are broken down by, after 'by' or 'per'"},
        "aggregate": {"type": "string", "enum": ["sum", "average", "count", "maximum", "minimum"]},
        "year": {"type": "array", "items": {"type": "string"}, "description": "a year like 2023"}}}
    AGG_WORDS = {"sum": "total", "average": "average", "count": "how many", "maximum": "highest", "minimum": "lowest"}

    def slots(self, text: str) -> str | None:
        """Structured extraction (GLiNER2 on SIE) of measure / grouping / aggregate, rewritten as a plain question."""
        key = text.strip().lower()
        if key not in self._slots:
            if len(self._slots) > 2000:
                self._slots.clear()
            self._slots[key] = self._slots_uncached(text)
        return self._slots[key]

    def _slots_uncached(self, text: str) -> str | None:
        out = self.sie.safe(self.sie.structured, text, self.SLOTS)
        data = (out or {}).get("data") or {}
        if not data:  # GLiNER2 sometimes rejects its own aggregate: retry without it, read it from the words
            lean = {"type": "object", "properties": {k: v for k, v in self.SLOTS["properties"].items() if k != "aggregate"}}
            data = ((self.sie.safe(self.sie.structured, text, lean) or {}).get("data") or {})
            if data:
                data["aggregate"] = ("average" if AVG.search(text) else "count" if COUNT.search(text) else
                                     "maximum" if MAX.search(text) else "minimum" if MIN.search(text) else "sum")
        measure, group = (data.get("measure") or [None])[0], (data.get("group_by") or [None])[0]
        if not measure:
            return None
        agg = self.AGG_WORDS.get(data.get("aggregate") or "sum", "total")
        q = f"{agg} {measure}" + (f" by {group}" if group and group.lower() != measure.lower() else "")
        if data.get("year"):
            q += f" in {data['year'][0]}"
        return q

    @staticmethod
    def unplaced(meta: dict, question: str, plan: dict) -> list[str]:
        """Columns the question names word for word that the plan doesn't use ("revenue after discount": discount).
        Such a plan answers a different question, so it isn't used (rule 2: no partial answers)."""
        sch = Schema(meta)
        q = {stem(w) for w in re.findall(r"[a-z0-9]+", question.lower())}
        refs = [m.get("column") or "" for m in plan.get("metrics") or []] + list(plan.get("group_by") or []) + \
            [f.get("column") or "" for f in plan.get("filters") or []] + list(plan.get("columns") or []) + \
            [(plan.get("time_grain") or {}).get("column") or ""]
        used = {part.strip().split(".")[-1] for ref in refs for part in str(ref).split("*") if part.strip()}
        placed = {stem(x) for u in used for x in u.lower().split("_")}
        placed |= {stem(x) for ref in refs for part in str(ref).split("*") if "." in part.strip()
                   for x in part.strip().rsplit(".", 1)[0].split(".")[-1].split("_")}  # "artist.name" places "artist"
        placed |= {stem(w) for f in plan.get("filters") or [] for w in re.findall(r"[a-z0-9]+", str(f.get("value")).lower())}
        missing = set()
        for t in sch.tables:
            for c in sch.tables[t]:
                parts = {stem(x) for x in c.lower().split("_") if x}
                if c in used or c in sch.pii.get(t, set()) or not parts or parts & GENERIC_COLUMN_WORDS:
                    continue  # ids, names, dates and totals are named loosely all the time
                if parts <= q and not parts <= placed:
                    missing.add(c)
        return sorted(missing)

    # --- the whole thing ------------------------------------------------------------------------------------------
    def plan(self, ws: str, meta: dict, question: str, history: list[dict], unlockable: list[str], recall: bool = True) -> Result:
        """`recall=False` skips plan memory (the self-test measures the planner itself, not what it remembers)."""
        res = Result(question=question)
        text = question.strip()
        if WRITE.search(text):
            res.refusal = "LinkIQ only reads data: it can't delete, update or insert rows. Ask the database owner to make that change in their own tools."
            res.trace.append({"step": "guard", "how": "rule", "result": "change request refused"})
            return res
        if m := PERSONAL_ASK.search(text):
            res.refusal = (f"{m.group(1).capitalize()} is personal data, so LinkIQ withholds it from every answer, for everyone. "
                           "It can't be shown, filtered or counted on, but you can count or group the same rows by other columns "
                           "(for example customers by country or city).")
            res.trace.append({"step": "guard", "how": "rule", "result": "personal data refused"})
            return res
        intent = self.sie.safe(self.sie.classify, text, ["analytics question", "write or delete request", "personal information request"])
        if intent:
            res.trace.append({"step": "guard", "how": "GLiClass (SIE extract)", "result": f"{intent[0][0]} {intent[0][1]:.2f}"})
            if intent[0][0] == "write or delete request" and intent[0][1] >= 0.9:
                res.refusal = "That sounds like a change to the data. LinkIQ only reads; it never changes rows."
                return res
        full = expand(text, history)
        if full:
            res.interpreted, text = full, full
            res.trace.append({"step": "follow-up", "understood_as": full})
        for t in unlockable:
            short = t.split(".", 1)[1]
            if re.search(rf"\b{re.escape(short.replace('_', ' '))}\b|\b{re.escape(short)}\b", text, re.I) or \
               any(stem(w) in {stem(x) for x in short.split("_")} for w in words(text)) and \
               len({stem(x) for x in short.split("_")} & {stem(w) for w in words(text)}) >= len(short.split("_")):
                res.unlock = t
                res.clarify = (f"Your database has a table {short} ({t}), but it isn't shared with LinkIQ yet. "
                               "An owner can add it with one click.")
                res.trace.append({"step": "unlock", "table": t})
                return res
        terms = []
        if self.glossary:  # F27: this workspace's own words come first; a remembered plan may predate a term's edit
            from .glossary import describe, match
            terms = match(self.glossary(ws), text)
            if terms:
                res.trace.append({"step": "glossary", "how": "business terms of this workspace",
                                  "result": "; ".join(f"{p} = {describe(e)}" for e, p, _ in terms)})
        if self.memory and recall and not terms:  # F4: the same question asked before, with the same values
            started = time.perf_counter()
            hit = self.memory.recall(ws, meta, text)
            if hit:
                try:
                    compile_plan(hit["plan"], meta)
                    res.plan, res.planner = hit["plan"], "memory"
                    res.trace.append({"step": "plan", "how": f"reused from “{hit['question']}” (similarity {hit['similarity']}, SIE encode)"
                                      + (", checked by the self-test" if hit.get("source") == "selftest" else ""),
                                      "ms": round((time.perf_counter() - started) * 1000)})
                    return res
                except Denied:
                    pass
        tables = self.route(ws, meta, text, res.trace)
        filters = self.filters(meta, tables, text, res.trace, question if res.interpreted else "")
        if terms:
            return self._with_terms(ws, meta, tables, text, filters, terms, res)
        plan = self.rules(meta, tables, text, filters)
        problem = None
        if plan and plan.get("_choices"):
            options = plan.pop("_choices")
            for o in options:
                o["plan"].pop("_choices", None)
            scores = self.sie.safe(self.sie.rerank, text, [o["label"] for o in options])
            if scores:  # F10: the reading the cross-encoder finds closest to the question first
                options = [o for _, o in sorted(zip(scores, options), key=lambda x: -x[0])]
            res.clarify = "This could mean two different things. Which one?"
            res.choices = options
            res.trace.append({"step": "clarify", "how": "two valid plans, ranked by SIE score", "tables": [o["label"] for o in options]})
            return res
        if plan and not plan.get("group_by") and not plan.get("time_grain") and not plan.get("limit") == 1 \
                and len(words(text)) >= 6 and not BY.search(text):
            # F5 cross-check: the slots model hears a breakdown ("organised according to genre") the rules missed
            canon = self.slots(text)
            if canon and " by " in canon:
                grouped = self.rules(meta, tables, canon, filters)
                if grouped and grouped.get("group_by") and not grouped.get("_choices"):
                    try:
                        compile_plan(grouped, meta)
                        res.plan, res.planner = grouped, "slots"
                        res.trace.append({"step": "plan", "how": f"GLiNER2 slots on SIE heard a breakdown: “{canon}”, then rules"})
                        return res
                    except Denied:
                        pass
        if plan:
            try:
                compile_plan(plan, meta)
                res.plan, res.planner = plan, "rules"
                res.trace.append({"step": "plan", "how": "rules (no LLM call)"})
                return res
            except Denied as exc:
                if exc.code == "personal_data":
                    res.refusal = exc.message
                    return res
                problem = exc.message
        started = time.perf_counter()
        canon = self.slots(text)
        if canon and canon.lower() != text.lower():  # F5: GLiNER2 slots -> a plain question the rules can plan
            plan = self.rules(meta, tables, canon, filters)
            if plan and not plan.get("_choices"):
                try:
                    compile_plan(plan, meta)
                    res.plan, res.planner = plan, "slots"
                    res.trace.append({"step": "plan", "how": f"GLiNER2 slots on SIE, read as “{canon}”, then rules",
                                      "ms": round((time.perf_counter() - started) * 1000)})
                    return res
                except Denied:
                    pass
        for attempt in range(2):
            started = time.perf_counter()
            # second try without the value hints: a common word matching a stored value ("music" -> playlist
            # "Music") can mislead the model, and the first try's error explains what went wrong
            plan = self.llm(meta, tables, text, filters if attempt == 0 else [], problem, ws, res.trace if attempt == 0 else None)
            if plan is None:
                break
            try:
                compile_plan(plan, meta)
                if left := self.unplaced(meta, text, plan):
                    raise Denied(422, "unplaced", f"The plan ignores {', '.join(left)}, which the question names.")
                if not plan.get("metrics") and (COUNT.search(text) or AVG.search(text) or re.search(r"\b(total|sum)\b", text, re.I)):
                    raise Denied(422, "unplaced", "The question asks for a count or a total, but the plan only lists rows.")
                res.plan, res.planner = plan, "llm"
                res.trace.append({"step": "plan", "how": f"small LLM on SIE ({self.sie_model()})",
                                  "ms": round((time.perf_counter() - started) * 1000), "attempt": attempt + 1})
                return res
            except Denied as exc:
                if exc.code == "personal_data":
                    res.refusal = exc.message
                    return res
                problem = exc.message
        res.clarify = "I couldn't turn that into a query. Here are close questions I can answer:"
        options = self.suggest(meta, tables)
        scores = self.sie.safe(self.sie.rerank, text, options) if options else None
        if scores:  # F10: closest answerable questions first
            options = [o for _, o in sorted(zip(scores, options), key=lambda x: -x[0])]
        res.choices = options[:4]
        return res

    # --- F27: business glossary terms ----------------------------------------------------------------------------------
    def _with_terms(self, ws: str, meta: dict, tables: list[str], text: str, filters: list[dict], terms: list,
                    res: Result) -> Result:
        """A question naming glossary terms: the rules with the terms pinned, else the small LLM told the definitions.
        Either plan must use every term as defined, or LinkIQ asks back (rule 2)."""
        pins: dict = {"measure": None, "dims": {}}
        stripped, extra = text, []
        for e, phrase, (a, b) in sorted(terms, key=lambda x: -x[2][0]):  # from the end, so earlier spans stay valid
            d = e["definition"]
            if e["kind"] == "filter":
                extra.append({"table": d["table"], "column": d["column"], "op": d["op"], "value": d["value"], "term": e["term"]})
                stripped = stripped[:a] + " " + stripped[b:]
            elif e["kind"] == "measure":
                pins["measure"] = d
            else:
                pins["dims"][phrase] = (d["table"], d["column"])
        spans = [text[a:b].lower() for _, _, (a, b) in terms]
        kept = [f for f in filters if not any(str(f.get("value")).lower() in s for s in spans)]  # a value inside a term
        filters = kept + extra
        stripped = re.sub(r"\s+", " ", stripped).strip()
        if sum(1 for e, _, _ in terms if e["kind"] == "measure") <= 1:  # two measure terms: the rules don't choose
            plan = self.rules(meta, tables, stripped, filters, pins)
            if plan and not plan.get("_choices"):
                try:
                    compile_plan(plan, meta)
                    if self.honours(meta, plan, terms) and not self.unplaced(meta, text, plan):
                        if pins["measure"]:
                            name = next(e["term"] for e, _, _ in terms if e["kind"] == "measure")
                            m = plan["metrics"][0]
                            prefix = {"sum": "total", "avg": "average"}.get(m["op"], m["op"])
                            m["as"] = re.sub(r"[^a-z0-9]+", "_", f"{prefix} {name}").strip("_")[:60]
                        res.plan, res.planner = plan, "glossary"
                        res.trace.append({"step": "plan", "how": "glossary terms, then rules (no LLM call)"})
                        return res
                except Denied as exc:
                    if exc.code == "personal_data":
                        res.refusal = exc.message
                        return res
        problem = None
        for attempt in range(2):
            started = time.perf_counter()
            plan = self.llm(meta, tables, text, filters, problem, ws, res.trace if attempt == 0 else None, terms)
            if plan is None:
                break
            try:
                compile_plan(plan, meta)
                if left := self.unplaced(meta, text, plan):
                    raise Denied(422, "unplaced", f"The plan ignores {', '.join(left)}, which the question names.")
                if not plan.get("metrics") and (COUNT.search(text) or AVG.search(text) or re.search(r"\b(total|sum)\b", text, re.I)):
                    raise Denied(422, "unplaced", "The question asks for a count or a total, but the plan only lists rows.")
                if not self.honours(meta, plan, terms):
                    raise Denied(422, "unplaced", "The plan doesn't use the business terms as defined.")
                res.plan, res.planner = plan, "llm"
                res.trace.append({"step": "plan", "how": f"small LLM on SIE ({self.sie_model()}), with the glossary",
                                  "ms": round((time.perf_counter() - started) * 1000), "attempt": attempt + 1})
                return res
            except Denied as exc:
                if exc.code == "personal_data":
                    res.refusal = exc.message
                    return res
                problem = exc.message
        names = ", ".join(f"“{p}”" for _, p, _ in terms)
        res.clarify = (f"Your question uses {names} from this workspace's glossary, and I couldn't build an answer that uses "
                       "it as defined. Could you name the measure and grouping (for example “revenue by year”)?")
        return res

    @staticmethod
    def honours(meta: dict, plan: dict, terms: list) -> bool:
        """Does the plan use every glossary term exactly as defined?"""
        sch = Schema(meta)
        base = sch.table(str(plan.get("table") or ""))

        def owner(ref: str) -> tuple[str, str]:
            parts = str(ref).strip().split(".")
            if len(parts) > 1:
                try:
                    t = sch.table(".".join(parts[:-1]))
                except Denied:
                    return ("", parts[-1])
                return (t if parts[-1] in sch.tables[t] or parts[-1] not in sch.tables[base] else base, parts[-1])
            if parts[0] in sch.tables[base]:
                return (base, parts[0])
            owners = [t for t in sch.tables if parts[0] in sch.tables[t] and sch.reachable(base, t)]
            return (owners[0] if len(owners) == 1 else "", parts[0])

        for e, _, _ in terms:
            d = e["definition"]
            if e["kind"] == "measure":
                want = sorted(d["column"].split("*")) if d["column"] != "*" else []
                ok = any((m.get("op") == d["op"] or d["op"] == "sum" and m.get("op") in ("avg", "min", "max")) and
                         (base == d["table"] if not want else
                          sorted(owner(f)[1] for f in str(m.get("column") or "").split("*")) == want and
                          all(owner(f)[0] == d["table"] for f in str(m.get("column") or "").split("*")))
                         for m in plan.get("metrics") or [])
            elif e["kind"] == "filter":
                ok = any(owner(f.get("column") or "") == (d["table"], d["column"]) and f.get("op") == d["op"]
                         and str(f.get("value")) == str(d["value"]) for f in plan.get("filters") or [])
            else:
                ok = any(owner(g) == (d["table"], d["column"]) for g in plan.get("group_by") or [])
            if not ok:
                return False
        return True

    @staticmethod
    def sie_model() -> str:
        from .sie import LLM
        return LLM

    @staticmethod
    def suggest(meta: dict, tables: list[str]) -> list[str]:
        """Questions that are known to plan, built from the schema (shown as chips)."""
        sch = Schema(meta)
        out = []
        for t in tables or meta["shared"]:
            cols = sch.tables[t]
            nums = [c for c, k in cols.items() if k in NUMERIC and not c.endswith("_id") and c not in sch.pii.get(t, set())]
            texts = [c for c, k in cols.items() if k in ("text", "character varying") and c not in sch.pii.get(t, set())
                     and c in meta.get("values", {}).get(t, {})]
            name = t.split(".", 1)[1].replace("_", " ")
            if nums and texts:
                out.append(f"Total {nums[0].replace('_', ' ')} by {texts[0].replace('_', ' ')}")
            elif texts:
                out.append(f"How many {name} per {texts[0].replace('_', ' ')}")
            if len(out) >= 4:
                break
        return out
