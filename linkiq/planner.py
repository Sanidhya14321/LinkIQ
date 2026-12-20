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

import contextvars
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
from .query import DATES, NUMERIC, Schema
from .query import compile_plan as _compile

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
ORDERING = re.compile(r"\b(latest|newest|most recent|earliest|oldest|least recent|last|first|least|lowest|fewest|smallest|bottom|cheapest|most|highest|top|biggest|largest|greatest)\b", re.I)
BOTTOM = re.compile(r"\b(bottom|worst|lowest|least|smallest)\s+(\d{1,3})\b", re.I)
GRAIN = re.compile(r"\b(?:by|per|each|every|over)\s+(year|quarter|month|week|day)s?\b|\b(yearly|annual(?:ly)?|quarterly|monthly|weekly|daily)\b|\bover time\b", re.I)
BY = re.compile(r"\b(?:by|per|for each|for every|across|split by|broken down by|grouped by|in each|each|every)\s+(.+?)(?=\s+(?:for|in|where|with|during|since|from|top|limit|only|ordered|sorted)\b|[?.!,]|$)", re.I)
COMPARE = re.compile(r"\b([a-z_ ]{2,40}?)\s+(?:is\s+|are\s+|was\s+)?(above|over|more than|greater than|at least|below|under|less than|fewer than|at most|=|>=|<=|>|<)\s+\$?(-?\d[\d,]*(?:\.\d+)?)", re.I)
CMP_OPS = {"above": ">", "over": ">", "more than": ">", "greater than": ">", "at least": ">=", "below": "<", "under": "<",
           "fewer than": "<",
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
# A negation right before a stored value: "not in Rock", "except for Brazil", "other than the USA", "non-Rock"
NEGATED = re.compile(r"(?:\b(?:not|except(?:\s+for)?|excluding|other\s+than|besides|apart\s+from|aside\s+from)\s+"
                     r"(?:(?:in|from|of|the|including|for)\s+)*|\bnon-?\s*)$")
NEGATION_WORDS = {"not", "except", "excluding", "other", "besides", "apart", "aside", "non"}
VERB_MEASURE = {"spent": "spend", "spends": "spend", "spending": "spend", "earned": "earning", "earns": "earning", "earn": "earning",
                "brings": "revenue", "generates": "revenue", "generated": "revenue", "paid": "spend", "pays": "spend"}
MONEY_STEMS = {"revenue", "sale", "spend", "spent", "income", "turnover", "earning", "money", "amount", "billing", "value", "cost", "paid"}
# Columns that describe a row ("title", "description"; not "name", which names the table's own thing): their
# model-guessed type never overrides the name ("title" typed as city must not answer "by city")
PLAIN_NAMES = {"title", "description", "desc", "text", "comment", "note", "summary", "url", "link", "email"}
TYPE_WORDS = {"nation": "country", "countri": "country", "town": "city", "kind": "category", "type": "category",
              "categori": "category", "segment": "category", "satisfaction": "rating"}
GRAIN_WORDS = {"yearly": "year", "annual": "year", "annually": "year", "quarterly": "quarter", "monthly": "month",
               "weekly": "week", "daily": "day"}

# F27: every content word of a question must be placed by the plan (a table, column, value, measure, grouping, time,
# filter, comparison or glossary term). These are the words that carry no condition of their own: grammar, asking,
# the measure and ranking vocabulary the rules read, time grains and comparisons. A qualifier that isn't here and that
# the plan doesn't place ("long", "recent", "active", "big", "not", "since", "median") means the plan answers another
# question, so it is never used as is (rule 2): the LLM gets the word flagged, else LinkIQ asks what it means.
FUNCTION_WORDS = set("""
a an the of in on at to for from by per with within across among into onto via as and or than then also too only just
even instead about what whats which who whom whose where when how is are was were be been being am do does did done has
have had having will would could should can may might shall must there here it its this that these those they them
their theirs our ours we us me my mine you your yours he she his her i
show shows showing list lists listing display tell give gives get gets got find see know want need like let lets please
fetch return compare comparing break broken down organised organized according grouped grouping arranged sorted ranked
split splitting arrange
go goes going went fly flies flying flew flown operate operates operated operating
much many number numbers count counts counted counting total totals totalled sum sums summed overall altogether combined
together average averages avg mean typical typically max maximum min minimum highest lowest largest smallest biggest
greatest most least fewest more less fewer top bottom best worst leading rank ranking ranks cheapest priciest fastest
slowest strongest weakest single distinct unique different individual each every all any whole entire
above over below under greater smaller larger higher lower equal equals exceeding exceeds exceed between
year years yearly annual annually quarter quarters quarterly month months monthly week weeks weekly day days daily
time times trend trends during
amount amounts value values size sizes volume volumes figure figures level levels breakdown data record records row rows
entry entries result results stats statistics info information details
type types kind kinds sort sorts class format formats style styles form forms variety name names title titles label
labels
sold sell sells selling bought buy buys buying purchased spent spend spends spending paid pay pays made make makes
earned earn earns brought bring brings bringing generated generate generates received receive receives contain contains
contained exist exists
""".split())
# Words for money: placed by any summed or averaged numeric measure (the rules map them to the right column).
MEASURE_WORDS = {"revenue", "revenues", "sales", "sale", "income", "turnover", "money", "earnings", "billing", "billed",
                 "gmv", "payout", "payouts", "cost", "costs", "spend"}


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


def root(w: str) -> str:
    """A light root for matching question words with schema words: shipped/ship, categories/category, supplies/supply."""
    w = w.lower()
    if len(w) > 4 and w.endswith(("ies", "ied")):
        w = w[:-3] + "y"
    elif len(w) > 5 and w.endswith("ing"):
        w = w[:-3]
    elif len(w) > 4 and w.endswith("ed"):
        w = w[:-2]
    elif w.endswith(("sses", "xes", "ches", "shes")):
        w = w[:-2]
    elif len(w) > 3 and w.endswith("s") and not w.endswith(("ss", "us")):
        w = w[:-1]
    if len(w) > 3 and w[-1] == w[-2] and w[-1] not in "aeiouls":
        w = w[:-1]
    return w


def _like(a: str, b: str) -> bool:
    """Same root, or a shared start of 5+ letters (supply/supplier, customer/customers)."""
    if a == b:
        return True
    n = 0
    for x, y in zip(a, b):
        if x != y:
            break
        n += 1
    return n >= 5 and min(len(a), len(b)) >= 5


def _abbreviates(part: str, word: str) -> bool:
    """A column part that abbreviates the word: its letters in order from the word's first ("ctry"/country,
    "amt"/amount, "qty"/quantity), or one or two initials then the word's start ("csat"/satisfaction, as in customer
    satisfaction). Only ever used for columns the plan actually uses."""
    if len(part) < 3 or len(word) < len(part) + 2 or not part.isalpha():
        return False
    if part[0] == word[0]:
        it = iter(word)
        if all(ch in it for ch in part):
            return True
    return any(len(part) - k >= 3 and word.startswith(part[k:]) for k in (1, 2))


def tokens(text: str) -> list[str]:
    return [w for w in re.findall(r"[a-z0-9]+(?:\.\d+)?", text.lower().replace(",", "")) if len(w) > 1 or w.isdigit()]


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
    define: dict | None = None  # F27: a word nothing placed; the person can define it (and save it to the glossary)


VALUE_WAIT = float(os.environ.get("LINKIQ_VALUE_WAIT", "3"))  # seconds a question waits for a source's value vectors
VALUE_LOCK = threading.Lock()
NO_SIE: contextvars.ContextVar[bool] = contextvars.ContextVar("linkiq_no_sie", default=False)  # Planner.fast

# --- roles: a table reached in several ways (routes -> airports as origin or destination) ----------------------------
QUESTION = contextvars.ContextVar("linkiq_question", default="")
ROLE_TO = re.compile(r"\b(?:to|into|towards?|arriving (?:in|at)|arrivals? (?:in|at|to)|inbound (?:to|for)|landing (?:in|at)|"
                     r"bound for|destined for)\s+(?:the\s+)?$", re.I)
ROLE_FROM = re.compile(r"\b(?:from|out of|leaving|departing(?: from)?|departures? (?:from|in|at)|outbound from)\s+(?:the\s+)?$", re.I)
COL_TO = re.compile(r"dest|arriv|(^|_)to($|_)|target|inbound|recipient|receiv", re.I)
COL_FROM = re.compile(r"orig|source|(^|_)src|depart|(^|_)from($|_)|outbound|sender", re.I)


COUNT_COLUMN = re.compile(r"^(?:number|num|count|total|no)_of_|^(?:num|n|count)_", re.I)
OTHER_AGG = re.compile(r"\b(average|avg|mean|typical|total|sum|max(?:imum)?|min(?:imum)?|highest|lowest|largest|smallest)\b", re.I)


def count_column(sch: Schema, q: str) -> tuple[str, str] | None:
    """("number of reviews", "number_of_reviews") when a numeric column named like a count is written out in the
    question and another aggregate word goes with it: then the phrase is that column, not a count of rows. A bare
    "number of reviews" keeps its count reading."""
    for t, cols in sch.tables.items():
        for c, k in cols.items():
            if k not in NUMERIC or not COUNT_COLUMN.search(c):
                continue
            phrase = c.lower().replace("_", " ")
            at = re.search(rf"\b{re.escape(phrase)}\b", q)
            if at and OTHER_AGG.search(q[:at.start()]):
                return phrase, c.lower()
    return None


def pick_role(roles: list[str], plan: dict, question: str) -> str | None:
    """The one key column the question names a role for, else None (ask back). Role words right before a value
    ("routes to Portugal", "flights from LIS") or the key's own name in the question ("by destination country",
    "per airline") count; two roles named, or none, is no answer."""
    text = question.lower()
    score = dict.fromkeys(roles, 0)
    values = []
    for f in plan.get("filters") or []:
        v = f.get("value") if isinstance(f, dict) else None
        values += [str(x) for x in (v if isinstance(v, list) else [v]) if x is not None and str(x).strip()]
    for v in values:
        at = text.find(v.lower())
        if at < 0:
            continue
        before = text[max(0, at - 40):at]
        for r in roles:
            if (ROLE_TO.search(before) and COL_TO.search(r)) or (ROLE_FROM.search(before) and COL_FROM.search(r)):
                score[r] += 1
    said = {root(w) for w in words(text)}
    grouped = {root(x) for g in plan.get("group_by") or [] if "." in str(g)
               for x in str(g).split(".")[-2].split("_")}  # "per airline" groups by the airline: no hint for a path
    for r in roles:
        parts = [x for x in r.lower().split("_") if x not in ("id", "code", "key", "no", "fk")]
        if parts and all(root(x) in said for x in parts) and not all(root(x) in grouped for x in parts):
            score[r] += 1
    best = max(score.values(), default=0)
    top = [r for r, n in score.items() if n == best]
    return top[0] if best > 0 and len(top) == 1 else None


def compile_plan(plan: dict, meta: dict, scope=None):
    """query.compile_plan, with the path's roles picked from the question when a table is reached in several ways."""
    for _ in range(4):
        try:
            return _compile(plan, meta, scope)
        except Denied as exc:
            if exc.code != "ambiguous_join":
                raise
            pick = pick_role(getattr(exc, "roles", []), plan, QUESTION.get())
            if not pick or pick in (plan.get("via") or []):
                raise
            plan["via"] = [*(plan.get("via") or []), pick]
    return _compile(plan, meta, scope)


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

    ROUTE_TTL = 120  # seconds a prefetched route is kept

    def prefetch_route(self, ws: str, meta: dict, question: str) -> None:
        """Route while the guard model reads the question (latency): routing only embeds and ranks the question's
        tables, it never acts on it, and the result is used only if the guard passes."""
        trace: list = []
        tables = self._route(ws, meta, question, trace)
        with VALUE_LOCK:
            cache = self.__dict__.setdefault("_routes", {})
            cache[(ws, question, tuple(meta.get("shared", [])))] = (time.time(), tables, trace)
            for k in [k for k, v in cache.items() if time.time() - v[0] > self.ROUTE_TTL]:
                cache.pop(k, None)

    def route(self, ws: str, meta: dict, question: str, trace: list) -> list[str]:
        with VALUE_LOCK:
            hit = self.__dict__.get("_routes", {}).pop((ws, question, tuple(meta.get("shared", []))), None)
        if hit and time.time() - hit[0] <= self.ROUTE_TTL:
            trace.extend(dict(step, prefetched=True) for step in hit[2])
            return list(hit[1])
        return self._route(ws, meta, question, trace)

    def _route(self, ws: str, meta: dict, question: str, trace: list) -> list[str]:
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

                from .alliance import BILL
                from .sie import FEATURE
                ws = (BILL.get() or {}).get("ws")

                def build():
                    FEATURE.set("value vectors (background)")
                    BILL.set({"ws": ws})  # F37: billed to the workspace that asked
                    texts = [v for _, _, v in cand]
                    parts = [self.sie.safe(self.sie.encode, texts[i:i + 256], is_query=False) for i in range(0, len(texts), 256)]
                    if all(p is not None for p in parts):
                        self._values[key] = np.vstack(parts)
                        while len(self._values) > 32:
                            try:  # questions are planned on several threads (the app's pool, the self-test)
                                self._values.pop(next(iter(self._values)), None)
                            except (RuntimeError, StopIteration):
                                break
                    self._value_jobs.pop(key, None)
                job = self._value_jobs[key] = threading.Thread(target=contextvars.Context().run, args=(build,), daemon=True)
                job.start()
        job.join(wait)
        return self._values.get(key)

    # --- step 4: filters ----------------------------------------------------------------------------------------
    def filters(self, meta: dict, tables: list[str], question: str, trace: list, latest: str = "", use_sie: bool = True) -> list[dict]:
        found: list[dict] = []
        q = question.lower()
        pool: list[tuple[str, str, str]] = []  # (table, column, value)
        for t in tables + [x for x in meta["shared"] if x not in tables]:
            for c, values in meta.get("values", {}).get(t, {}).items():
                pool.extend((t, c, v) for v in values)
        # The words after "by"/"per" name a grouping ("revenue by music style"): a lowercase word there that happens to
        # be a stored value (a playlist called "Music") is not a filter. Written as the value ("by Music"), it still is.
        breakdown = [m.span(1) for m in re.finditer(
            r"\b(?:by|per|for each|for every|across)\s+((?:(?!(?:in|for|from|of|with|during|since|after|before|where|and|"
            r"over|under|above|below|between|than|on|at|to)\b)[a-z0-9'-]+\s*){1,3})", q)]
        for t, c, v in sorted(pool, key=lambda x: -len(x[2])):
            if breakdown and v.lower() != v and (m := re.search(rf"(?<![a-z0-9]){re.escape(v.lower())}(?![a-z0-9])", q)) and \
                    any(a <= m.start() < b for a, b in breakdown) and \
                    not re.search(rf"(?<![A-Za-z0-9]){re.escape(v)}(?![A-Za-z0-9])", question):
                continue
            plural = "(?:e?s)?" if len(v) >= 4 and v[-1:].isalpha() else ""  # "large airports" names "large airport"
            if len(v) >= 2 and re.search(rf"(?<![a-z0-9]){re.escape(v.lower())}{plural}(?![a-z0-9])", q) and \
                    (v.lower() not in SHORT_WORDS or re.search(rf"(?<![A-Za-z0-9]){re.escape(v)}(?![A-Za-z0-9])", question)):
                same = next((f for f in found if isinstance(f["value"], str) and f["value"].lower() == v.lower()), None)
                if same is not None:  # the same value in another column: an alternative, the nearest one is used
                    same.setdefault("alts", []).append((t, c))
                    continue
                if any(v.lower() in f["value"].lower() for f in found if isinstance(f["value"], str)):
                    continue  # "United States" already matched: don't also match "States"
                found.append({"table": t, "column": c, "op": "=", "value": v})
        # "heavy metal music", "Jazz songs": a lowercase word right after another matched value describes it, even when
        # it is also a stored value of another column (a playlist called "Music")
        def follows_value(f: dict) -> bool:
            v = str(f["value"])
            if v.lower() == v or re.search(rf"(?<![A-Za-z0-9]){re.escape(v)}(?![A-Za-z0-9])", question):
                return False
            m = re.search(rf"(?<![a-z0-9]){re.escape(v.lower())}(?![a-z0-9])", q)
            return bool(m) and any(isinstance(g["value"], str) and g is not f and
                                   re.search(rf"{re.escape(g['value'].lower())}\s+$", q[:m.start()]) for g in found)
        described = [str(f["value"]).lower() for f in found if follows_value(f)]
        found = [f for f in found if not follows_value(f)]
        spans = (self.sie.safe(self.sie.entities, question, ["country", "city", "place", "person", "organization",
                                                             "product", "category", "genre"], default=[]) or []) if use_sie else []
        loose = [s["text"] for s in spans if not any(s["text"].lower() in str(f["value"]).lower() or
                                                     str(f["value"]).lower() in s["text"].lower() for f in found)]
        if loose and pool:
            # one canonical list per source, so questions routed in another order reuse the same vectors (they were
            # re-encoded per ordering); a source with more values keeps the routed tables' values first
            cand = sorted(set(pool)) if len(pool) <= 6000 else pool[:6000]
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
        replaced = []
        if latest and len(found) > 1:  # "what about France" after "...Germany...": France replaces Germany
            newest = {(f["table"], f["column"]) for f in found if str(f["value"]).lower() in latest.lower()}
            replaced = [str(f["value"]) for f in found if (f["table"], f["column"]) in newest and str(f["value"]).lower() not in latest.lower()]
            found = [f for f in found if (f["table"], f["column"]) not in newest or str(f["value"]).lower() in latest.lower()]
        for f in found:  # "not in Rock", "except Brazil", "other than Germany", "non-Rock": the value is excluded
            m = isinstance(f["value"], str) and re.search(rf"(?<![a-z0-9]){re.escape(f['value'].lower())}(?![a-z0-9])", q)
            if m and NEGATED.search(q[:m.start()]):
                f["negated"] = True
        merged: dict[tuple, dict] = {}
        for f in found:  # "Brazil and Germany" on one column -> IN
            k = (f["table"], f["column"])
            if k in merged:
                prev = merged[k]
                prev["op"], prev["value"] = "in", (prev["value"] if isinstance(prev["value"], list) else [prev["value"]]) + [f["value"]]
            else:
                merged[k] = dict(f)
        found = list(merged.values())
        for f in found:
            if f.pop("negated", False) and f["op"] == "=":
                f["op"] = "!="  # several excluded values on one column stay unplaced ("not" is asked back)
        for y in YEAR.findall(question):
            found.append({"table": None, "column": None, "op": "year", "value": int(y)})
        if found:
            trace.append({"step": "filters", "how": "profiled values + GLiNER (SIE extract)" if spans else "profiled values",
                          "filters": [f"{f.get('column') or 'date'} {f['op']} {f['value']}" for f in found]}
                         | ({"replaced": replaced} if replaced else {}) | ({"described": described} if described else {}))
        return found

    # --- step 5: rules --------------------------------------------------------------------------------------------
    def rules(self, meta: dict, tables: list[str], question: str, filters: list[dict], pins: dict | None = None) -> dict | None:
        plan = self._rules(meta, tables, question, filters, pins)
        if plan is None and not pins and not AGGREGATE.search(question):
            plan = self._listing(meta, question, filters)  # "tracks in heavy metal", "list the orders shipped to France"
        return plan

    @staticmethod
    def _listing(meta: dict, question: str, filters: list[dict]) -> dict | None:
        """Rows of one table, filtered by the values the question names. Only for a question that asks for rows: it
        starts with list/show/... or names the table in the plural ("tracks", "orders"), and it has no measure, ranking,
        comparison or time grain (those need the measuring rules or the LLM)."""
        q = question.lower()
        if COMPARE.search(q) or GRAIN.search(q) or ORDERING.search(q):
            return None
        sch = Schema(meta)
        listing = LISTING.search(q)
        toks = re.findall(r"[a-z0-9]+", LISTING.sub("", q, count=1))
        best = None
        for i in range(len(toks)):
            for t in meta["shared"]:
                parts = [x for x in t.split(".", 1)[1].lower().split("_") if x]
                seg = toks[i:i + len(parts)]
                if len(seg) == len(parts) and [stem(x) for x in seg] == [stem(x) for x in parts] and \
                        (listing or seg[-1] != stem(seg[-1])):
                    if best is None or (i, -len(parts)) < (best[0], -best[1]):
                        best = (i, len(parts), [t])
                    elif (i, len(parts)) == (best[0], best[1]) and t not in best[2]:
                        best[2].append(t)
            if best:
                break
        if not best or len(best[2]) != 1:
            return None
        base = best[2][0]
        hidden = set(meta.get("pii", {}).get(base, [])) | set(meta.get("mask", {}).get(base, []))
        cols = [c for c in sch.tables[base] if c not in hidden and not c.endswith("_id") and c != "id"][:8]
        if not cols:
            return None
        placed = []
        for f in filters:
            if f["op"] == "year":
                dates = [c for c, k in sch.tables[base].items() if "date" in k or "time" in k]
                if len(dates) != 1:
                    return None
                placed.append({"column": dates[0], "op": "year", "value": f["value"]})
                continue
            spots = []
            for t, c in [(f["table"], f["column"])] + list(f.get("alts") or []):
                if t == base:
                    spots.append((0, c))
                else:
                    try:
                        spots.append((1 + len(sch.path(base, t)), f"{t}.{c}"))
                    except Denied:
                        pass
            if not spots:
                return None  # a value this table can't reach: never list as if it weren't asked
            placed.append({"column": min(spots)[1], "op": f["op"], "value": f["value"]})
        return {"table": base, "metrics": [], "group_by": [], "columns": cols, "filters": placed, "limit": 100}

    def _rules(self, meta: dict, tables: list[str], question: str, filters: list[dict], pins: dict | None = None) -> dict | None:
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
        named_count = count_column(sch, q)
        if named_count:  # "average number of reviews": the column number_of_reviews, averaged; not a count of reviews
            phrase, column = named_count
            q = q.replace(phrase, column)
            question = re.sub(re.escape(phrase), column, question, flags=re.I)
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
            measure_text_override = question[which.end(1):]  # the verb is part of the measure: "spent", "sold", "earns"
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
        mwords = [VERB_MEASURE.get(w, stem(w)) for w in re.findall(r"[a-z0-9]+", measure_text.lower()) if w not in STOP or w == "total"]
        if op == "sum" and not pin and (RANKING.search(q) or (BY.search(q) and mwords and len(mwords) <= 2)) \
                and not set(mwords) & MONEY_STEMS:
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

        by_meaning: dict[str, set[str]] = {}  # base table -> phrases resolved as a whole (by meaning or a glossary term)

        def dim_for(base: str, text: str) -> str | None:
            said = re.sub(r"\s+", " ", text.lower().strip())
            for phrase, (t, c) in pin_dims.items():  # a glossary dimension: exactly its column, if this table reaches it
                if re.fullmatch(rf"(?:the\s+)?{re.escape(phrase)}(?:e?s)?", said):
                    by_meaning.setdefault(base, set()).add(text)
                    return None if t not in reachable(base) else c if t == base else f"{t}.{c}"
            dw = [stem(w) for w in words(text)]
            if not dw:
                return None
            if best := role_dim(base, dw):  # "destination country": the country of the routes' destination airport
                return best
            best = lexical_dim(base, dw)
            if best:
                return best
            best = self._semantic_dim(sch, base, text, reachable(base))
            if best:  # "music style" -> genre.name: the phrase is placed as a whole (F27)
                by_meaning.setdefault(base, set()).add(text)
            return best

        fan_ok = op in ("max", "min") or bool(noun and re.search(r"\b(distinct|unique|different)\b", q))  # count(DISTINCT)

        role_via: dict[str, list[str]] = {}  # base table -> key columns a phrase named as a role

        def role_dim(base: str, dw: list[str]) -> str | None:
            """A phrase that starts with a key column's own words and goes on to name something behind that key:
            "destination country", "origin airport city", "airline country". Only tables reached through that key count."""
            for target, kc, _, fan in sch.edges.get(base, []):
                kw = [stem(x) for x in kc.lower().split("_") if x not in ("id", "code", "key", "no", "fk")]
                if fan or not kw or dw[:len(kw)] != kw or len(dw) <= len(kw):
                    continue
                within = {target} | {t for t in sch.tables if t not in (base, target) and sch.reachable(target, t)
                                     and not any(h[4] for h in sch.path(target, t))}
                if not any(len(sch.paths(base, t)) > 1 for t in within):
                    continue  # nothing behind the key is reached another way: the ordinary rules place it
                hit = lexical_dim(base, dw[len(kw):], within)
                if hit and "." in hit:
                    role_via.setdefault(base, []).append(kc)
                    return hit
            return None

        def lexical_dim(base: str, dw: list[str], within: set | None = None) -> str | None:
            best, score = None, 0
            for t in reachable(base):
                if within is not None and t not in within:
                    continue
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
                    if (ctypes(t).get(c) and not cw & PLAIN_NAMES  # a plainly named column keeps its own meaning
                            and ctypes(t).get(c) in set(dw) | {TYPE_WORDS[w] for w in dw if w in TYPE_WORDS}):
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
                post = re.findall(r"[a-z0-9]+", q[m.end():])[:2]  # "with more than 4 bedrooms": the column after the number
                tries += (["_".join(post)] if len(post) > 1 else []) + post[:1]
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
            if role_via.get(cand[1]):
                plan["via"] = sorted(set(role_via[cand[1]]))
            if BY.search(q) and not plan.get("group_by") and not plan.get("time_grain") and not WHICH.search(q):
                continue  # the question asks for a breakdown we couldn't place: never answer it as one total
            try:
                compile_plan(plan, meta)
            except Denied as exc:
                if exc.code == "personal_data":
                    return plan  # let the caller explain the refusal
                if exc.code == "ambiguous_join" and not self.unplaced(meta, question, plan):
                    # routes reach countries through the origin, the destination and the airline: one plan each, asked
                    goal = exc.goal.split(".")[-1].replace("_", " ")
                    options = []
                    for role in exc.roles:
                        alt = dict(plan, via=[*(plan.get("via") or []), role])
                        try:
                            compile_plan(alt, meta)
                        except Denied:
                            continue
                        name = re.sub(r"_(?:id|code|key|no)$", "", role).replace("_", " ")
                        options.append({"label": f"{goal} of the {name}", "plan": alt})
                    if len(options) > 1:
                        plan["_choices"] = options
                        return plan
                continue
            if self.unplaced(meta, question, plan):
                continue  # the question names a column this plan leaves out
            _, base, _, _, date_col, year_col = cand
            if by_meaning.get(base):
                plan["_said"] = sorted(by_meaning[base])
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
        if NO_SIE.get():
            return None  # the zero-call path: a phrase that needs meaning goes the full way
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
        if key in self._slots:
            return self._slots.get(key)
        if len(self._slots) > 2000:
            self._slots.clear()
        val = self._slots[key] = self._slots_uncached(text)  # no read-back: another thread may clear meanwhile
        return val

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
    def names_personal(meta: dict, question: str) -> tuple[str, str] | None:
        """A withheld column the question names word for word ("host names" -> host_name, "reviewer names"), else None."""
        said = {stem(w) for w in re.findall(r"[a-z0-9]+", question.lower())}
        for t, cols in (meta.get("pii") or {}).items():
            if t not in meta.get("shared", []):
                continue
            for c in sorted(cols):
                parts = [stem(x) for x in c.lower().split("_") if x]
                if parts and all(x in said for x in parts):
                    return t, c
        return None

    @staticmethod
    def unplaced(meta: dict, question: str, plan: dict) -> list[str]:
        """Columns the question names word for word that the plan doesn't use ("revenue after discount": discount).
        Such a plan answers a different question, so it isn't used (rule 2: no partial answers)."""
        sch = Schema(meta)
        q = {stem(w) for w in re.findall(r"[a-z0-9]+", question.lower())}
        refs = [m.get("column") or "" for m in plan.get("metrics") or []] + list(plan.get("group_by") or []) + \
            [f.get("column") or "" for f in plan.get("filters") or []] + list(plan.get("columns") or []) + \
            [(plan.get("time_grain") or {}).get("column") or ""] + list(plan.get("via") or [])
        used = {part.strip().split(".")[-1] for ref in refs for part in str(ref).split("*") if part.strip()}
        placed = {stem(x) for u in used for x in u.lower().split("_")}
        placed |= {stem(x) for ref in refs for part in str(ref).split("*") if "." in part.strip()
                   for x in part.strip().rsplit(".", 1)[0].split(".")[-1].split("_")}  # "artist.name" places "artist"
        placed |= {stem(w) for f in plan.get("filters") or [] for w in re.findall(r"[a-z0-9]+", str(f.get("value")).lower())}
        if any(m.get("op") == "count" and m.get("column") in ("*", None) for m in plan.get("metrics") or []):
            # counting the rows of neighbourhoods answers "how many neighbourhoods", not its column "neighbourhood"
            placed |= {stem(x) for x in str(plan.get("table") or "").split(".")[-1].split("_") if x}
        missing = set()
        for t in sch.tables:
            for c in sch.tables[t]:
                parts = {stem(x) for x in c.lower().split("_") if x}
                if c in used or c in sch.pii.get(t, set()) or not parts or parts & GENERIC_COLUMN_WORDS:
                    continue  # ids, names, dates and totals are named loosely all the time
                if parts <= q and not parts <= placed:
                    missing.add(c)
        return sorted(missing)

    @staticmethod
    def ungrounded(question: str, plan: dict, hints: list[dict] | tuple = (), said: list[str] | tuple = ()) -> list[str]:
        """Filters whose value the question never gave: a model that adds "genre_id = 1" to "revenue by music style"
        answers for Rock alone. A value is grounded when the question states it (a number, a year, a word or phrase),
        when it is one of the values matched from the question's words (`hints`), when it comes from a glossary
        term (`said`), or, for a yes/no or 0/1 value, when the question names the column ("discontinued products")."""
        q = question.lower()
        qnums = {float(x) for x in re.findall(r"\d+(?:\.\d+)?", q.replace(",", ""))}
        qstems = {stem(w) for w in re.findall(r"[a-z0-9]+", q)}
        known = {str(h.get("value")).lower() for h in hints or [] if h.get("value") is not None}
        said_text = " ".join(said).lower()
        out = []
        for f in plan.get("filters") or []:
            col = str(f.get("column") or "").split(".")[-1].lower()
            vals = f.get("value") if isinstance(f.get("value"), list) else [f.get("value")]
            for v in vals:
                if isinstance(v, bool) or (isinstance(v, (int, float)) and v in (0, 1)) or str(v).lower() in (
                        "true", "false", "yes", "no", "t", "f", "y", "n"):
                    if {stem(x) for x in col.split("_") if x} & qstems:
                        continue
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    if float(v) in qnums or (f.get("op") in ("<", ">", "<=", ">=") and float(v) * 1000 in qnums | {
                            n * 1000 for n in qnums}):
                        continue
                    if any(float(v) == n * k for n in qnums for k in (1000, 60000, 3600, 86400, 100, 0.01)):
                        continue  # "over 5 minutes" -> 300000 ms, "above 50%" -> 0.5
                    out.append(f"{f.get('column')} {f.get('op')} {v}")
                    continue
                text = str(v).strip().strip("%").strip().lower()
                if not text or text in q or text in known or (said_text and text in said_text):
                    continue
                if re.fullmatch(r"\d{4}(-\d{2}(-\d{2})?)?", text) and float(text[:4]) in qnums:
                    continue  # a date written from the year the question gives
                if all(stem(w) in qstems for w in re.findall(r"[a-z0-9]+", text)):
                    continue  # the same words, written differently ("united states" for "United States")
                out.append(f"{f.get('column')} {f.get('op')} {v}")
        return out

    @staticmethod
    def loose_words(meta: dict, question: str, plan: dict, said: list[str] | tuple = ()) -> list[str]:
        """F27: the question's content words that this plan doesn't place, in order. A word is placed when it names a
        table the plan reads (or joins through), a column it uses (or that column's profiled type), a filter value,
        a number the plan uses (a threshold, a year, top N), a money word over a summed measure, or a phrase the
        rules resolved by meaning or a glossary term (`said`). Grammar and the analysis vocabulary are FUNCTION_WORDS."""
        sch = Schema(meta)
        try:
            base = sch.table(str(plan.get("table") or ""))
        except Denied:
            return []
        refs = [m.get("column") or "" for m in plan.get("metrics") or []] + list(plan.get("group_by") or []) + \
            [f.get("column") or "" for f in plan.get("filters") or []] + list(plan.get("columns") or []) + \
            [(plan.get("time_grain") or {}).get("column") or ""] + list(plan.get("via") or [])
        tables, cols = {base}, set()
        for ref in refs:
            for part in str(ref).split("*"):
                part = part.strip()
                if not part:
                    continue
                bits = part.split(".")
                t = base
                if len(bits) > 1:
                    try:
                        t = sch.table(".".join(bits[:-1]))
                    except Denied:
                        t = base
                tables.add(t)
                cols.add((t, bits[-1]))
        for t in list(tables):  # the tables a join passes through: "sales of Jazz tracks" joins through track
            if t != base:
                try:
                    tables |= {h[0] for h in sch.path(base, t)} | {h[2] for h in sch.path(base, t)}
                except Denied:
                    pass
        vocab = {root(x) for t in tables for x in t.split(".", 1)[-1].split("_") if x}
        entities = set()  # what a row of the base table is: in class_data, keyed by student_name, a row is a student
        for c in sch.tables.get(base, {}):
            bits = c.lower().split("_")
            if len(bits) == 2 and bits[1] in ("name", "id", "key", "code", "no", "number") and bits[0]:
                entities.add(root(bits[0]))
        if any(m.get("op") == "count" for m in plan.get("metrics") or []):
            vocab |= entities  # counting rows counts what a row is
        elif plan.get("metrics") and entities:
            # a total over the rows says whose: "the population in 2020 of the countries", "revenue across all customers"
            for m in re.finditer(r"\b(?:of|for|across|among)\s+(?:the\s+|all\s+(?:the\s+)?|these\s+|those\s+)([a-z]+)", question.lower()):
                if root(m.group(1)) in entities:
                    vocab.add(root(m.group(1)))
        types = meta.get("types", {})
        for t, c in cols:
            vocab |= {root(x) for x in c.lower().split("_") if x}
            typ = ((types.get(t) or {}).get(c) or {})
            if isinstance(typ, dict) and typ.get("type"):
                vocab.add(root(typ["type"]))
        if plan.get("time_grain"):
            vocab.add(root(str(plan["time_grain"].get("grain") or "")))
        numbers = set()
        for f in plan.get("filters") or []:
            vals = f.get("value") if isinstance(f.get("value"), list) else [f.get("value")]
            fcol = str(f.get("column") or "").split(".")
            ftab = base
            if len(fcol) > 1:
                try:
                    ftab = sch.table(".".join(fcol[:-1]))
                except Denied:
                    ftab = base
            known = {str(x).lower() for x in (meta.get("values", {}).get(ftab, {}) or {}).get(fcol[-1], []) or []}
            for v in vals:
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    numbers.add(float(v))
                    continue
                text = str(v).strip("%").strip()
                # A text value places words only when it is real: one of the column's profiled values, or (for a
                # column too varied to profile) an exact match written like a name in the question ("AC/DC",
                # "Berlin"). A model that turns a qualifier into a filter ("company like 'big'") places nothing.
                real = text.lower() in known if known else (
                    f.get("op") == "=" and re.search(rf"(?<![A-Za-z0-9]){re.escape(text)}(?![A-Za-z0-9])", question) is not None
                    and (any(ch.isupper() or ch.isdigit() for ch in text)))
                if real:
                    vocab |= {root(x) for x in tokens(text)}
                    numbers |= {float(x) for x in re.findall(r"\d+(?:\.\d+)?", text)}
        if isinstance(plan.get("limit"), int) and plan.get("limit") != 100:
            numbers.add(float(plan["limit"]))
        summed = any(m.get("op") in ("sum", "avg", "min", "max") and m.get("column") not in (None, "*")
                     for m in plan.get("metrics") or [])
        said_roots = {root(w) for p in said for w in tokens(p)}
        if any(f.get("op") == "!=" for f in plan.get("filters") or []):
            said_roots |= NEGATION_WORDS  # "not", "except": placed by the excluded value's filter
        abbrevs = {x.lower() for _, c in cols for x in c.split("_") if x}
        out = []
        for w in tokens(question):
            if re.fullmatch(r"\d+(?:\.\d+)?", w):
                if float(w) not in numbers:
                    out.append(w)
                continue
            r = root(w)
            if w in FUNCTION_WORDS or r in FUNCTION_WORDS or r in said_roots or w in STOP:
                continue
            if any(_like(r, v) for v in vocab) or any(_abbreviates(v, w) for v in abbrevs):
                continue
            if (w in MEASURE_WORDS or r in MEASURE_WORDS) and summed:
                continue
            mapped = TYPE_WORDS.get(stem(w)) or TYPE_WORDS.get(r)
            if mapped and any(_like(root(mapped), v) for v in vocab):
                continue
            if any(_like(root(x), v) for x in SYN.get(stem(w), ()) for v in vocab):
                continue
            if w not in out:
                out.append(w)
        if not plan.get("metrics") and not plan.get("time_grain"):
            # A listing has no order: "the latest opened date" as a listing with LIMIT 1 returns any row, often the
            # earliest. Ordering words are analysis vocabulary elsewhere, but a listing can't honour them.
            for w in ORDERING.findall(question):
                w = w.lower()
                if not any(_like(root(x), v) for x in w.split() for v in vocab) and w not in out:
                    out.append(w)
        return out

    @staticmethod
    def _names_filter(words_: list[str], plan: dict | None) -> bool:
        """Does an unplaced word name a column the plan filters on ("countries" -> country_name)? Then the model was
        close (a retry can group instead of inventing values); otherwise ("long" -> milliseconds) retrying can't help."""
        cols = {root(p) for f in (plan or {}).get("filters") or [] for p in str(f.get("column") or "").split(".")[-1].split("_") if p}
        return any(_like(root(w), c) for w in words_ for c in cols)

    @staticmethod
    def define_ask(meta: dict, question: str, words_: list[str], table: str | None) -> tuple[str, dict]:
        """The question back for words nothing placed, and the form to define one (a glossary filter)."""
        sch = Schema(meta)
        word = words_[0]
        toks = tokens(question)
        phrase = word
        if table and table in sch.tables and word in toks:  # "long tracks" -> "a long track"
            i = toks.index(word)
            tname = {root(x) for x in table.split(".", 1)[1].split("_")}
            if i + 1 < len(toks) and root(toks[i + 1]) in tname:
                phrase = f"{word} {stem(toks[i + 1])}"
        cols = []
        if table and table in sch.tables:
            hid = set(meta.get("pii", {}).get(table, [])) | set(meta.get("mask", {}).get(table, []))
            cols = [c for c, k in sch.tables[table].items() if c not in hid and not c.endswith("_id") and c != "id"][:12]
        others = f" (and {', '.join('“' + w + '”' for w in words_[1:])})" if len(words_) > 1 else ""
        msg = (f"What counts as {'an' if phrase[:1] in 'aeiou' else 'a'} {phrase}? “{word}”{others} isn't a column or a value "
               f"here, so I won't guess. Reply with a definition, for example “{word} = "
               f"{(cols[0] if cols else 'column')} > 100”, and I'll answer with it and offer to save it to the glossary.")
        return msg, {"word": word, "words": words_, "phrase": phrase, "table": table, "columns": cols, "question": question}

    def _loose(self, meta: dict, question: str, plan: dict | None, said=()) -> list[str]:
        if not plan:
            return []
        said = list(said) + list(plan.pop("_said", []) or [])
        for o in plan.get("_choices") or []:
            o["plan"].pop("_said", None)
        return self.loose_words(meta, question, plan, said)

    # --- the whole thing ------------------------------------------------------------------------------------------
    def fast(self, ws: str, meta: dict, question: str, history: list[dict], unlockable: list[str]) -> Result | None:
        """The zero-call path (cost): the rules over every shared table with exact profiled values, no SIE call at all.
        Used only when the plan compiles, is a single reading, and places every word of the question (F27's check),
        so there is no free text left for a guard, a translation or a model to read. Anything else returns None and the
        question takes the full path (guard model, routing, GLiNER, plan memory, the small LLM)."""
        text = question.strip()
        QUESTION.set(text)
        if WRITE.search(text) or PERSONAL_ASK.search(text) or not re.fullmatch(r"[A-Za-z0-9 ,.'?%&$€£/-]+", text):
            return None
        if history and expand(text, history):
            return None  # a follow-up: the full path expands it
        if any(t.split(".", 1)[1].replace("_", " ") in text.lower() for t in unlockable):
            return None
        if self.glossary and ws:
            from .glossary import match
            if match(self.glossary(ws), text):
                return None
        if ws and self.memory and self.memory.corrected(ws, text):
            return None  # F29: an owner applied a correction for this question: plan memory answers it
        trace: list = []
        qstems = {stem(w) for w in re.findall(r"[a-z0-9]+", text.lower())}
        named = [t for t in meta["shared"] if all(stem(x) in qstems for x in t.split(".", 1)[1].lower().split("_") if x)]
        token = NO_SIE.set(True)
        try:  # routing (an SIE call) is replaced by the tables the question names, else every shared table
            filters = self.filters(meta, list(meta["shared"]), text, trace, use_sie=False)
            plan = self.rules(meta, named or list(meta["shared"]), text, filters)
        finally:
            NO_SIE.reset(token)
        if not plan or plan.get("_choices") or plan.pop("_said", None):
            return None  # a phrase resolved by meaning (an SIE call) or two readings: the full path decides
        sch = Schema(meta)
        try:
            base = sch.table(str(plan.get("table")))
        except Denied:
            return None
        if base not in named:
            # Without routing, a measure column that several tables have ("unit_price" on products and on order lines)
            # is a guess: only the full path, which ranks the tables by meaning, may choose.
            for m in plan.get("metrics") or []:
                for part in str(m.get("column") or "*").split("*"):
                    c = part.strip().split(".")[-1]
                    if c and c != "*" and sum(1 for t in meta["shared"] if c in sch.tables.get(t, {})) > 1:
                        return None
        try:
            compile_plan(plan, meta)
        except Denied:
            return None
        if self.unplaced(meta, text, plan) or self.loose_words(meta, text, plan):
            return None
        res = Result(question=question, plan=plan, planner="rules")
        res.trace = trace + [{"step": "plan", "how": "rules only, no model call: every word of the question is a table, "
                              "column, stored value or analysis word"}]
        return res

    def plan(self, ws: str, meta: dict, question: str, history: list[dict], unlockable: list[str], recall: bool = True,
             extra_terms: list[dict] | None = None) -> Result:
        """`recall=False` skips plan memory (the self-test measures the planner itself, not what it remembers).
        `extra_terms`: glossary entries for this one question only (a definition given in reply to a question back)."""
        res = Result(question=question)
        text = question.strip()
        QUESTION.set(text)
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
        if named := self.names_personal(meta, text):  # "show host names": host_name is withheld; never a stand-in column
            res.refusal = (f"{named[1].replace('_', ' ').capitalize()} ({named[0].split('.')[-1]}.{named[1]}) is personal data, so "
                           "LinkIQ withholds it from every answer, for everyone. You can count or group the same rows by other columns.")
            res.trace.append({"step": "guard", "how": "rule", "result": "a personal column named"})
            return res
        if quick := self.fast(ws, meta, text, history, unlockable):  # cost: no SIE call when the rules place every word
            return quick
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
        if self.glossary or extra_terms:  # F27: this workspace's own words come first; a remembered plan may predate a term's edit
            from .glossary import describe, match
            mine = {e["term"] for e in extra_terms or []}
            terms = match(list(extra_terms or []) + [e for e in (self.glossary(ws) if self.glossary else []) if e["term"] not in mine], text)
            if terms:
                res.trace.append({"step": "glossary", "how": "business terms of this workspace",
                                  "result": "; ".join(f"{p} = {describe(e)}" for e, p, _ in terms)})
        if self.memory and recall and not terms:  # F4: the same question asked before, with the same values
            started = time.perf_counter()
            hit = self.memory.recall(ws, meta, text)
            if hit:
                try:
                    compile_plan(hit["plan"], meta)
                    # F27: words the remembered question didn't have must be placed by its plan ("long tracks" never
                    # reuses "tracks"); the words it did have were verified with it
                    known = {root(w) for w in tokens(hit["question"])}
                    extra = [w for w in self.loose_words(meta, text, hit["plan"]) if root(w) not in known]
                    if extra:
                        res.trace.append({"step": "placement", "how": "rule", "result": f"not reusing “{hit['question']}”: "
                                          f"it doesn't place {', '.join('“' + w + '”' for w in extra)}"})
                    else:
                        res.plan, res.planner = hit["plan"], "memory"
                        res.trace.append({"step": "plan", "how": f"reused from “{hit['question']}” (similarity {hit['similarity']}, SIE encode)"
                                          + (", checked by the self-test" if hit.get("source") == "selftest" else ""),
                                          "ms": round((time.perf_counter() - started) * 1000)})
                        return res
                except Denied:
                    pass
        tables = self.route(ws, meta, text, res.trace)
        filters = self.filters(meta, tables, text, res.trace, question if res.interpreted else "")
        # a follow-up's new value replaces the old one ("what about France"): the old value's words are placed by it
        old = [v for st in res.trace if st.get("step") == "filters" for v in st.get("replaced", []) + st.get("described", [])]
        if terms:
            return self._with_terms(ws, meta, tables, text, filters, terms, res, old)
        plan = self.rules(meta, tables, text, filters)
        problem = None
        flagged: list[str] = []
        home = plan.get("table") if plan else None  # the table a define form offers columns of
        if plan and (loose := self._loose(meta, text, plan, old)):
            flagged, plan = loose, None
            res.trace.append({"step": "placement", "how": "rule", "result": "the rules' plan doesn't place "
                              + ", ".join(f"“{w}”" for w in loose)})
            problem = self._flag_problem(loose)
        if plan and plan.get("_choices"):
            options = plan.pop("_choices")
            for o in options:
                o["plan"].pop("_choices", None)
            scores = self.sie.safe(self.sie.rerank, text, [o["label"] for o in options])
            if scores:  # F10: the reading the cross-encoder finds closest to the question first
                options = [o for _, o in sorted(zip(scores, options), key=lambda x: -x[0])]
            res.clarify = ("This could mean two different things. Which one?" if len(options) == 2 else
                           f"This could mean {len(options)} different things. Which one?")
            res.choices = options
            res.trace.append({"step": "clarify", "how": "two valid plans, ranked by SIE score", "tables": [o["label"] for o in options]})
            return res
        if plan and not plan.get("group_by") and not plan.get("time_grain") and not plan.get("limit") == 1 \
                and len(words(text)) >= 6 and not BY.search(text):
            # F5 cross-check: the slots model hears a breakdown ("organised according to genre") the rules missed
            canon = self.slots(text)
            if canon and " by " in canon:
                grouped = self.rules(meta, tables, canon, filters)
                if grouped and grouped.get("group_by") and not grouped.get("_choices") and not self._loose(meta, text, grouped, old):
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
            home = home or (plan or {}).get("table")
            loose = self._loose(meta, text, plan, old)  # placed against the person's words, not the rewrite
            if loose:
                flagged = flagged or loose
            elif plan and not plan.get("_choices"):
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
                if bad := self.ungrounded(text, plan, filters, list(old)):
                    raise Denied(422, "ungrounded", f"The plan filters on {'; '.join(bad)}, which the question doesn't ask for. "
                                 "Use only values the question gives.")
                if plan.get("group_by") and not plan.get("time_grain") and not self._breakdown_asked(text):
                    raise Denied(422, "unplaced", "The plan breaks the answer down by "
                                 f"{', '.join(map(str, plan['group_by']))}, which the question doesn't ask for.")
                if loose := self.loose_words(meta, text, plan, list(old) + self._meant_dims(meta, text, plan)):  # F27: every word
                    flagged = flagged or loose
                    home = home or plan.get("table")
                    raise Denied(422, "unplaced", self._flag_problem(loose))
                res.plan, res.planner = plan, "llm"
                res.trace.append({"step": "plan", "how": f"small LLM on SIE ({self.sie_model()})",
                                  "ms": round((time.perf_counter() - started) * 1000), "attempt": attempt + 1})
                return res
            except Denied as exc:
                if exc.code == "personal_data":
                    res.refusal = exc.message
                    return res
                problem = exc.message
                res.trace.append({"step": "plan rejected", "how": f"small LLM attempt {attempt + 1}", "result": exc.message[:200],
                                  "ms": round((time.perf_counter() - started) * 1000)})
                if exc.code == "ungrounded" and flagged and not self._names_filter(flagged, plan):
                    break  # it invented a value for a word nothing places ("long" -> 300000): asked back either way
        if flagged:  # F27: a qualifier nothing could place: ask what it means, never answer without it
            return self._ask_define(meta, text, flagged, home or (tables[0] if tables else None), res)
        res.clarify = "I couldn't work out how to answer that from this data, so I won't guess. Name what to measure and how to break it down (for example “revenue by country”), or try one of these:"
        options = self.suggest(meta, tables)
        scores = self.sie.safe(self.sie.rerank, text, options) if options else None
        if scores:  # F10: closest answerable questions first
            options = [o for _, o in sorted(zip(scores, options), key=lambda x: -x[0])]
        res.choices = options[:4]
        return res

    def _meant_dims(self, meta: dict, text: str, plan: dict) -> list[str]:
        """Breakdown phrases ("by music style") that mean the plan's grouping by the same embedding check the rules use
        for unnamed groupings (SIE encode, similarity >= 0.6): the LLM's grouping places such a phrase as a whole."""
        if not plan.get("group_by"):
            return []
        sch = Schema(meta)
        try:
            base = sch.table(str(plan.get("table") or ""))
        except Denied:
            return []

        def key(ref: str) -> tuple[str, str]:
            bits = str(ref).split(".")
            if len(bits) == 1:
                return (base.split(".", 1)[1], bits[0])
            return (bits[-2], bits[-1])

        grouped = {key(g) for g in plan["group_by"]}
        reach = [base] + [t for t in sch.tables if t != base and sch.reachable(base, t)]
        out = []
        for m in BY.finditer(text):
            for part in re.split(r"\s*(?:,|\band\b)\s*", m.group(1).strip()):
                content = [w for w in tokens(part) if w not in FUNCTION_WORDS and w not in STOP]
                if not content or set(self.loose_words(meta, part, plan)) != set(content):
                    continue  # partly named ("big customers"): its other words must be placed on their own
                if (hit := self._semantic_dim(sch, base, part, reach)) and key(hit) in grouped:
                    out.append(part)
        return out

    @staticmethod
    def _breakdown_asked(text: str) -> bool:
        """Does the question ask for a breakdown or a ranking (so a grouped plan answers it)?"""
        return bool(BY.search(text) or WHICH.search(text) or WHICH_MOST.search(text) or TOP.search(text) or
                    BOTTOM.search(text) or RANKING.search(text) or GRAIN.search(text) or LISTING.search(text) or
                    re.search(r"\b(breakdown|broken down|split|grouped|according to|organi[sz]ed)\b", text, re.I))

    @staticmethod
    def _flag_problem(loose: list[str]) -> str:
        return (f"The question says {', '.join('“' + w + '”' for w in loose)}, which no table, column or value in the plan "
                "places. Use a column or value whose name says it, or the plan answers a different question.")

    def _ask_define(self, meta: dict, text: str, flagged: list[str], table: str | None, res: Result) -> Result:
        res.clarify, res.define = self.define_ask(meta, text, flagged, table)
        res.trace.append({"step": "clarify", "how": "rule: a word nothing placed",
                          "result": ", ".join(f"“{w}”" for w in flagged)})
        return res

    # --- F27: business glossary terms ----------------------------------------------------------------------------------
    def _with_terms(self, ws: str, meta: dict, tables: list[str], text: str, filters: list[dict], terms: list,
                    res: Result, old: list[str] | tuple = ()) -> Result:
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
        said = spans + list(old)
        kept = [f for f in filters if not any(str(f.get("value")).lower() in s for s in spans)]  # a value inside a term
        filters = kept + extra
        stripped = re.sub(r"\s+", " ", stripped).strip()
        flagged: list[str] = []
        home = None
        if sum(1 for e, _, _ in terms if e["kind"] == "measure") <= 1:  # two measure terms: the rules don't choose
            plan = self.rules(meta, tables, stripped, filters, pins)
            if plan and (loose := self._loose(meta, text, plan, said)):  # F27: words beside the terms are placed too
                flagged, home, plan = loose, plan.get("table"), None
                res.trace.append({"step": "placement", "how": "rule", "result": "the rules' plan doesn't place "
                                  + ", ".join(f"“{w}”" for w in loose)})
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
        problem = self._flag_problem(flagged) if flagged else None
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
                if bad := self.ungrounded(text, plan, filters, said):
                    raise Denied(422, "ungrounded", f"The plan filters on {'; '.join(bad)}, which the question doesn't ask for. "
                                 "Use only values the question gives.")
                if not self.honours(meta, plan, terms):
                    raise Denied(422, "unplaced", "The plan doesn't use the business terms as defined.")
                if loose := self.loose_words(meta, text, plan, said):
                    flagged, home = flagged or loose, home or plan.get("table")
                    raise Denied(422, "unplaced", self._flag_problem(loose))
                res.plan, res.planner = plan, "llm"
                res.trace.append({"step": "plan", "how": f"small LLM on SIE ({self.sie_model()}), with the glossary",
                                  "ms": round((time.perf_counter() - started) * 1000), "attempt": attempt + 1})
                return res
            except Denied as exc:
                if exc.code == "personal_data":
                    res.refusal = exc.message
                    return res
                problem = exc.message
                res.trace.append({"step": "plan rejected", "how": f"small LLM attempt {attempt + 1}", "result": exc.message[:200],
                                  "ms": round((time.perf_counter() - started) * 1000)})
                if exc.code == "ungrounded" and flagged and not self._names_filter(flagged, plan):
                    break  # it invented a value for a word nothing places ("long" -> 300000): asked back either way
        if flagged:
            return self._ask_define(meta, text, flagged, home or (tables[0] if tables else None), res)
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
