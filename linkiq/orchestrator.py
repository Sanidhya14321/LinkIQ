"""One answer from several sources (F26): split a question that spans databases, datasets and company systems into a
small DAG of checked steps, run them, and combine the rows in Python.

    "Northwind revenue by ship country converted from USD to EUR at the latest ECB rate"
      s1  Northwind            "revenue by ship country"               planner -> plan -> query.compile_plan (row rules)
      s2  ECB exchange rates   "latest exchange rate from USD to EUR"  systems.plan -> read-only tool, grounded inputs
      combine: convert s1 by s2  (money measures x the one rate, direction checked against the question)

    "revenue by ship country in euros, with the World Bank population of each country in 2020"   (3 steps, 2 combines)
      s1 Northwind "revenue by ship country" · s2 World Bank "population by country in 2020" · s3 ECB "rate USD to EUR"
      combine: join s1 with s2, then convert the result by s3

When it runs: ask everything (F19) hands a question here first when
  * it names two or more sources ("World Bank", "Northwind", "ECB"), or names one and has words only another source
    knows; or
  * it names none, but no single source covers its words while a pair (or three) does: each needed source brings
    words of its own (tables, columns, tools; a profiled value alone isn't enough), and the router's evidence (SIE
    dense + rerank, computed once) puts one of them first. Several such sets ask back which sources; none routes the
    question to one source as before. A conversion into a currency counts as a need for a source with rate tools.
The small LLM on SIE proposes the steps as a tool call; LinkIQ then validates them strictly and owns everything after:
  * a step names a source the person can read, and its sub-question uses only words from the question or from that
    source's own schema (tables, columns, tool names): the model can't add a filter, a year or a country;
  * every content word of the question lands in some step, and every step is needed: no part is dropped;
  * the combines come from a fixed set (`convert`, `join`, `filter`, `union`), applied in order (the first on two
    steps, each next one on the result and one more step); keys, measures and the rate are found by code from the rows;
  * a step may wait for an earlier one (`after`): a system step then takes its inputs from that step's rows;
  * each database step is planned by the normal planner and compiled by `query.compile_plan` with the person's row
    rules (models never write SQL); personal columns are withheld and masked columns masked as in any answer;
  * each system step goes through `systems.plan` (only read-only tools; every input must come from the question, or
    from an earlier step's rows when the step names one with `after`);
  * currencies: names and symbols map to ISO codes by a fixed table (`currency.py`); the source currency is stated, or
    read off a column name (`amt_usd`) when exactly one currency appears; else LinkIQ asks;
  * key values that differ between sources ("USA" / "United States", "Venezuela" / "Venezuela, RB") are matched by
    rules, then by SIE encode (mutual best match above a high threshold); every mapping is shown.
Follow-ups in a cross-source conversation ("only Germany", "by year instead", "in GBP instead") change the stored DAG
where it applies (the steps whose source has the value, the steps that group, the rate step) and run it again.
Anything that can't be placed, grounded or matched ends in a question back (or a refusal), never a partial answer.
Independent steps run in parallel. Each step is a `trace` entry with the model that planned it and its time.
"""
from __future__ import annotations

import contextvars
import datetime as dt
import itertools
import re
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np

from . import currency
from .auth import Denied

OPS = ("convert", "join", "filter", "union")
MAX_STEPS = 4
MAX_ROWS = 1000
NEED_RATE = "¤currency"  # stands for "a source that has exchange rates" in word coverage
STOP = {"the", "a", "an", "of", "by", "in", "for", "and", "or", "to", "what", "which", "how", "is", "are", "was", "were",
        "show", "me", "list", "per", "each", "with", "all", "from", "on", "at", "as", "s", "do", "does", "their", "its",
        "there", "it", "they", "them", "that", "this", "these", "those", "be", "has", "have", "had", "i", "we", "our", "my",
        "give", "get", "find", "tell", "please", "where", "who", "whose", "into", "using", "use", "according"}
# Words that say how to combine sources, not what to read from them.
GLUE = {"convert", "converted", "conversion", "converting", "exchange", "rate", "today", "todays", "latest", "current",
        "currently", "now", "alongside", "along", "together", "combined", "combine", "plus", "against", "next", "side",
        "both", "also", "well", "versu", "vs", "compared", "compare", "source", "data", "matching", "match", "based",
        "same", "respective", "corresponding", "includ", "including"}
# Words a sub-question may add beyond the question and the source's schema: how to ask, never what to filter.
ASKING = {"total", "sum", "average", "avg", "mean", "count", "number", "many", "much", "distinct", "unique", "value",
          "amount", "top", "highest", "lowest", "most", "least", "minimum", "maximum", "min", "max", "name", "names"} | GLUE
COUNTING = {"number", "count", "many"}
GENERIC_LABEL ={"database", "db", "data", "dataset", "api", "service", "system", "server", "mcp", "the"}
MONEY = {"revenue", "sale", "sales", "price", "unit_price", "freight", "amount", "total", "cost", "spend", "income",
         "payment", "paid", "value", "turnover", "earning", "billing", "fee", "salary", "budget", "gdp", "invoice", "amt"}
FROM_ARG = re.compile(r"^(base|from|source|src|base_currency|from_currency)$", re.I)
TO_ARG = re.compile(r"^(symbols?|to|target|quote|currenc(y|ies)|to_currency|target_currency)$", re.I)


class Stop(Exception):
    """End the orchestration with a question back (`clarify`) or a refusal; never a partial answer."""

    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind, self.message = kind, message


# --- words -------------------------------------------------------------------------------------------------------------
def stem(w: str) -> str:
    from .planner import stem as _stem
    return _stem(w)


def words(text: str) -> set[str]:
    return {stem(w) for w in re.findall(r"[a-z0-9]+", (text or "").lower().replace("'", "")) if w not in STOP} - STOP - {""}


def numbers(text: str) -> set[float]:
    return {float(x.replace(",", "")) for x in re.findall(r"(?<![a-z0-9])-?\d[\d,]*(?:\.\d+)?", (text or "").lower())}


def label_words(label: str) -> set[str]:
    return words(label) - GENERIC_LABEL


def named(question: str, sources: dict[str, dict]) -> list[str]:
    """Sources the question names: their label (without trailing words like "database"), or an acronym in it ("ECB")."""
    ql = " " + re.sub(r"[^a-z0-9]+", " ", question.lower()) + " "
    out = []
    for ws, info in sources.items():
        label = info["label"]
        toks = re.findall(r"[A-Za-z0-9]+", label)
        core = list(toks)
        while core and core[-1].lower() in GENERIC_LABEL | {"rates", "exchange", "records"}:
            core.pop()
        phrases = {" ".join(toks).lower(), " ".join(core).lower()} - {""}
        others = {t for w2, i2 in sources.items() if w2 != ws for t in re.findall(r"[A-Za-z0-9]+", i2["label"])}
        acronym = any(t.isupper() and 2 <= len(t) <= 6 and t not in others and re.search(rf"(?<![A-Za-z0-9]){t}(?![A-Za-z0-9])", question)
                      for t in toks)
        hit = any(f" {p} " in ql or f" {p}s " in ql for p in phrases)
        if hit and len(core) == 1 and core[0][:1].isupper() and not acronym:
            # A one-word name that is also a word other sources use ("Countries" next to ship_country, country_name)
            # names that source only when written as a name: "the countries Northwind ships to" doesn't name it
            word = core[0].lower()
            word = word[:-3] + "y" if word.endswith("ies") else word.rstrip("s")
            elsewhere = any(word in w.lower() for w2, i2 in sources.items() if w2 != ws for w in schema_words(i2))
            if elsewhere and not re.search(rf"(?<![A-Za-z0-9]){re.escape(core[0])}s?(?![A-Za-z0-9])", question):
                hit = False
        if hit or acronym:
            out.append(ws)
    return out


def schema_words(info: dict) -> set[str]:
    """What a sub-question to this source may say besides the question's own words: its tables, columns and tools."""
    meta = info["meta"]
    if info["kind"] == "system":
        return {w for t in meta.get("tools", []) if t.get("enabled") for w in
                words(f"{t.get('title', '')} {t.get('description', '')} {t['name'].replace('_', ' ')} "
                      + " ".join((t.get("input_schema") or {}).get("properties", {})).replace("_", " "))}
    out = set()
    for t in meta.get("shared", []):
        pii = set(meta.get("pii", {}).get(t, []))
        out |= words(t.split(".", 1)[-1].replace("_", " "))
        for c in meta["tables"].get(t, []):
            if c["name"] not in pii:
                out |= words(c["name"].replace("_", " "))
    return out




def rate_capable(info: dict) -> bool:
    """A system with a read-only tool that takes a from-currency and a to-currency (an exchange-rate API)."""
    if info.get("kind") != "system":
        return False
    for t in info["meta"].get("tools", []):
        props = (t.get("input_schema") or {}).get("properties") or {}
        if t.get("enabled") and t.get("read_only", True) and any(FROM_ARG.match(k) for k in props) and any(TO_ARG.match(k) for k in props):
            return True
    return False


def latest_rate_tool(info: dict) -> dict | None:
    """The one tool for "the latest rate from A to B" (cost: chosen by rule, not by the LLM): enabled, read-only, takes a
    from- and a to-currency, needs nothing else, and is the only such tool or the only one named latest/current."""
    fits = []
    for t in info["meta"].get("tools", []):
        schema = t.get("input_schema") or {}
        props = schema.get("properties") or {}
        if not (t.get("enabled") and t.get("read_only", True) and any(FROM_ARG.match(k) for k in props)
                and any(TO_ARG.match(k) for k in props)):
            continue
        if any(not (FROM_ARG.match(k) or TO_ARG.match(k)) for k in schema.get("required") or []):
            continue  # a date or an amount is required: not the latest-rate tool
        fits.append(t)
    named = [t for t in fits if re.search(r"latest|current|today|now", f"{t.get('name')} {t.get('title')} {t.get('description')}", re.I)]
    pick = named if len(named) == 1 else fits if len(fits) == 1 else []
    return pick[0] if pick else None


def converts(text: str) -> bool:
    """Does a (canonical) question ask for money in another currency? "revenue in EUR", "from USD to GBP"."""
    try:
        frm, to = currency.direction(text)
    except currency.Unclear:
        return True  # it names currencies in a way that needs asking: still a conversion
    return bool(to or frm) and bool(currency.MONEY.search(text) or currency.CONVERT.search(text))


def column_currencies(sources: dict[str, dict], ids) -> dict[str, list[str]]:
    """{code: [table.column]} for currency codes in the column names of these database sources ("amt_usd")."""
    names = []
    for ws in ids:
        info = sources[ws]
        if info["kind"] == "system":
            continue
        meta = info["meta"]
        for t in meta.get("shared", []):
            pii = set(meta.get("pii", {}).get(t, []))
            names += [f"{t.split('.', 1)[-1]}.{c['name']}" for c in meta["tables"].get(t, []) if c["name"] not in pii]
    return currency.in_columns(names)


# --- which sources a question needs, when it names none ----------------------------------------------------------------
def vocab(info: dict, with_values: bool = True) -> set[str]:
    """Words a source knows: its card without the value sample (tables, columns, tools), its schema words, and (with
    `with_values`) every profiled value. A source with rate tools also knows NEED_RATE."""
    from .router import card
    out = words(card(info).split(" Values such as ")[0]) | schema_words(info)
    if info["kind"] == "system":
        out |= words(info["label"])
    if with_values:
        out |= {w for cols in info["meta"].get("values", {}).values() for vals in cols.values() for v in vals for w in words(str(v))}
    if rate_capable(info):
        out.add(NEED_RATE)
    return out


def unnamed(question: str, sources: dict[str, dict], evidence: dict | None = None) -> tuple[list[str], str]:
    """Sources a question that names none of them needs together: ([sources], "sure" | "ask" | "") with a note.
    "sure": no single source knows every word the sources know, exactly one set of two (or three) does, each source in it
    brings words of its own from its schema (not just a value), and the router's best source is in it. "ask": several
    sets fit, or the router's evidence points elsewhere while the words need several sources. "": one source is enough
    (or nothing fits): ask everything routes it as before."""
    qw = {w for w in words(question) - GLUE - ASKING if not w.isdigit()}
    qw -= {c.lower() for c in currency.found(question)}
    if converts(question):
        qw.add(NEED_RATE)
    full = {ws: vocab(info) for ws, info in sources.items()}
    own = {ws: vocab(info, with_values=False) for ws, info in sources.items()}
    known = qw & set().union(*full.values()) if full else set()
    if len(known) < 2 or any(known <= v for v in full.values()):
        return [], ""
    covers = []
    for size in (2, 3):
        for combo in itertools.combinations(sources, size):
            if not known <= set().union(*(full[w] for w in combo)):
                continue
            if all((known & own[w]) - set().union(*(full[o] for o in combo if o != w)) for w in combo):
                covers.append(combo)
        if covers:
            break
    if not covers:
        return [], ""
    ranked = (evidence or {}).get("rerank") or (evidence or {}).get("dense") or []
    tops = ranked[:2]  # the router's two best: dense and rerank put one of the needed sources near the top
    fits = [c for c in covers if not tops or set(tops) & set(c)]
    note = "; ".join(f"{sources[w]['label']}: {', '.join(sorted((known & own[w]) - {NEED_RATE}) or ['exchange rates'])}"
                     for w in dict.fromkeys(x for c in covers for x in c))
    if len(fits) == 1:
        return list(fits[0]), note
    pool = list(dict.fromkeys(x for c in (fits or covers) for x in c))
    if not fits and NEED_RATE not in known:
        return [], ""  # the router's best source isn't in any set: not evidence enough to split; route as before
    return pool[:MAX_STEPS], "ask: " + note


# --- the plan the model proposes, checked ------------------------------------------------------------------------------
def tools_for(labels: list[str]) -> list[dict]:
    return [
        {"name": "plan_steps", "description": "Answer the question with one step per source, then combine the steps.",
         "parameters": {"type": "object", "properties": {
             "steps": {"type": "array", "minItems": 2, "maxItems": MAX_STEPS, "items": {"type": "object", "properties": {
                 "id": {"type": "string", "description": "s1, s2, ..."},
                 "source": {"type": "string", "enum": labels},
                 "question": {"type": "string", "description": "a short question for this one source, in words from the user's question"},
                 "after": {"type": "string", "description": "optional, only for a company system step: id of an earlier "
                                                            "step whose values (a date, a code, a name) this step needs as inputs"}},
                 "required": ["id", "source", "question"]}},
             "combine": {"type": "string", "enum": list(OPS),
                         "description": "convert: multiply money amounts of `target` by the exchange rate from `using`; "
                                        "join: put the columns of `using` next to the rows of `target` on a shared key; "
                                        "filter: keep the rows of `target` whose key appears in `using`; "
                                        "union: stack the rows of every step"},
             "target": {"type": "string", "description": "id of the step whose rows are kept"},
             "using": {"type": "string", "description": "id of the other step"},
             "then": {"type": "array", "maxItems": MAX_STEPS - 2, "description":
                      "optional: more combines applied in order to the result of the first one, each with one more step "
                      "(for example join s1 with s2, then convert the result with s3)",
                      "items": {"type": "object", "properties": {"combine": {"type": "string", "enum": ["convert", "join", "filter"]},
                                                                 "using": {"type": "string"}},
                                "required": ["combine", "using"]}}},
             "required": ["steps", "combine", "target"]}},
        {"name": "one_source", "description": "One source can answer the whole question on its own.",
         "parameters": {"type": "object", "properties": {"source": {"type": "string", "enum": labels}}, "required": ["source"]}},
    ]


def validate(dag, question: str, sources: dict[str, dict], allow: set[str] | frozenset = frozenset()) -> tuple[dict | None, list[str]]:
    """The model's proposal, checked: (clean DAG, []) or (None, problems). Pure: no I/O. `allow`: words any step may
    add (the currency codes the question states or the data shows)."""
    problems: list[str] = []
    if not isinstance(dag, dict) or not isinstance(dag.get("steps"), list):
        return None, ["no steps"]
    by_label = {}
    for ws, info in sources.items():
        by_label.setdefault(info["label"].strip().lower(), ws)
    steps, seen = [], set()
    for raw in dag["steps"][:MAX_STEPS + 1]:
        if not isinstance(raw, dict):
            return None, ["a step isn't an object"]
        sid, label, sub = str(raw.get("id") or "").strip(), str(raw.get("source") or "").strip(), raw.get("question")
        if not re.fullmatch(r"s[1-9]", sid) or sid in seen:
            problems.append(f"step id {sid!r} isn't s1..s9 or repeats")
            continue
        seen.add(sid)
        ws = by_label.get(label.lower())
        if not ws:
            problems.append(f"{label!r} isn't a source you can read")
            continue
        if not isinstance(sub, str) or not 3 <= len(sub.strip()) <= 200:
            problems.append(f"{sid} has no question")
            continue
        after = str(raw.get("after") or "").strip() or None
        steps.append({"id": sid, "workspace": ws, "label": sources[ws]["label"], "kind": sources[ws]["kind"],
                      "question": strip_label(sub.strip(), sources[ws]["label"]), "after": after})
    if problems:
        return None, problems
    if not 2 <= len(steps) <= MAX_STEPS:
        return None, [f"{len(steps)} steps (2 to {MAX_STEPS} needed)"]
    if len({s["workspace"] for s in steps}) < 2:
        return None, ["every step asks the same source"]
    ids = [s["id"] for s in steps]
    op = dag.get("combine")
    if op not in OPS:
        return None, [f"combine {op!r} isn't one of {', '.join(OPS)}"]
    then = dag.get("then") or []
    if not isinstance(then, list):
        return None, ["`then` isn't a list of combines"]
    target, using = str(dag.get("target") or ""), str(dag.get("using") or "")
    for s in steps:
        if s["after"] and (s["after"] not in ids or s["after"] == s["id"]):
            return None, [f"{s['id']} waits for an unknown step"]
        if s["after"] and s["kind"] != "system":
            return None, [f"{s['id']} waits for {s['after']}, but only a company system step can take inputs from another step"]
    providers = {s["after"] for s in steps if s["after"]}
    if op == "union":
        if providers or then:
            return None, ["union stacks independent steps: no waiting, nothing after it"]
        combines = [{"op": "union", "target": ids[0], "using": None}]
    else:
        if all(s["after"] for s in steps):
            return None, ["the steps wait for each other"]
        if target not in ids:
            target = next((i for i in ids if i not in providers), ids[0])
        if using not in ids or using == target:
            using = next((i for i in ids if i != target and i not in providers), None) or next(i for i in ids if i != target)
        combines = [{"op": op, "target": target, "using": using}]
        for t in then:
            o2, u2 = (t.get("combine"), str(t.get("using") or "")) if isinstance(t, dict) else (None, "")
            if o2 not in ("convert", "join", "filter"):
                return None, [f"a later combine {o2!r} isn't convert, join or filter"]
            if u2 not in ids:
                return None, [f"a later combine uses {u2!r}, which isn't a step"]
            combines.append({"op": o2, "target": target, "using": u2})
        used = [target] + [c["using"] for c in combines]
        if len(used) != len(set(used)):
            return None, ["a step is combined twice"]
        if idle := [i for i in ids if i not in used and i not in providers]:
            return None, [f"{', '.join(idle)} isn't combined with anything"]
        if sum(c["op"] == "convert" for c in combines) > 1:
            return None, ["only one conversion per answer"]
    qw, qn = words(question), numbers(question)
    for s in steps:  # a sub-question says nothing the question doesn't (or the source's own names for things)
        extra = words(s["question"]) - qw - schema_words(sources[s["workspace"]]) - ASKING - set(allow)
        nums = numbers(s["question"]) - qn
        if extra or nums:
            problems.append(f"{s['id']} adds {', '.join(sorted(extra | {fmt_num(n) for n in nums}))}, which the question doesn't say")
    used_labels = set().union(*(label_words(s["label"]) for s in steps))
    named_ws = set(named(question, sources))
    covered = set().union(*(words(s["question"]) for s in steps))
    if any(rate_capable(sources[s["workspace"]]) for s in steps):
        covered |= set(allow)  # the settled currencies fill the rate step's inputs (see Orchestrator._system_step)
    if covered & (COUNTING | {"total"}):  # "number of orders" asked as "how many" or "total orders": the plan's
        covered |= COUNTING               # operation is checked after planning (measure_ops)
    left = qw - GLUE - used_labels - covered - {w for s in steps for w in label_words(sources[s["workspace"]]["label"])}
    left |= {fmt_num(n) for n in qn - set().union(*(numbers(s["question"]) for s in steps))}
    if left:
        problems.append(f"no step covers {', '.join(sorted(left))}")
    for s in steps:  # every step is needed: its source is named, or it carries words no other step does
        others = set().union(*(words(o["question"]) for o in steps if o is not s))
        if s["workspace"] not in named_ws and not ((words(s["question"]) & qw) - others - GLUE) and s["id"] not in providers:
            problems.append(f"{s['id']} ({s['label']}) isn't needed for the question")
    for name in [n for n in named_ws if sources[n]["label"] not in {s["label"] for s in steps}]:
        problems.append(f"the question names {sources[name]['label']}, but no step asks it")
    if problems:
        return None, problems
    return {"steps": steps, "combines": combines, "combine": combines[0]["op"], "target": combines[0]["target"],
            "using": combines[0]["using"]}, []


def repair(proposal, sources: dict[str, dict], rate: dict | None, trace: list):
    """The one fix LinkIQ makes to a proposal itself: when the question converts money (currencies settled), a step on
    an exchange-rate source is combined by `convert`, never joined or filtered on (its one row has no key), and the
    conversion comes first so later joins carry the converted columns. Everything else is validated as proposed."""
    if not rate or not isinstance(proposal, dict) or not isinstance(proposal.get("steps"), list):
        return proposal
    by_label = {i["label"].strip().lower(): ws for ws, i in sources.items()}
    rates = {str(s.get("id")) for s in proposal["steps"] if isinstance(s, dict)
             and (ws := by_label.get(str(s.get("source") or "").strip().lower())) and rate_capable(sources[ws])}
    if not rates:
        return proposal
    first = {"combine": proposal.get("combine"), "target": str(proposal.get("target") or ""), "using": str(proposal.get("using") or "")}
    then = [{"combine": t.get("combine"), "using": str(t.get("using") or "")} for t in proposal.get("then") or [] if isinstance(t, dict)]
    fixed = []
    steps = [s for s in proposal["steps"] if isinstance(s, dict)]
    for s in list(steps):  # "rate on the opened date of ticket 50" with no step asking for that date: ask the database
        sid = str(s.get("id"))
        m = re.search(r"\bon\s+(?:the\s+)?([\w ]*\bdate\b[\w ]*)$", str(s.get("question") or ""), re.I)
        partner = first["target"] if first["using"] == sid else first["using"] if first["target"] == sid else None
        host = next((o for o in steps if str(o.get("id")) == partner), None)
        if sid in rates and m and not s.get("after") and host is not None and not any(
                re.search(r"\bdates?\b", str(o.get("question") or ""), re.I) for o in steps if o is not s):
            new = next(f"s{i}" for i in range(1, 10) if f"s{i}" not in {str(o.get("id")) for o in steps})
            steps.append({"id": new, "source": host.get("source"), "question": m.group(1).strip()})
            s["question"] = s["question"][:m.start()].rstrip() + " on the date"
            fixed.append(f"{new} asks {host.get('source')} for “{m.group(1).strip()}”")
    proposal = proposal | {"steps": steps}
    for s in steps:  # "the rate on the date of …": the rate step takes its date from the one step that asks for a date
        sid = str(s.get("id"))
        dated = [str(o.get("id")) for o in steps if str(o.get("id")) not in rates
                 and re.search(r"\bdates?\b", str(o.get("question") or ""), re.I)]
        if sid in rates and not s.get("after") and re.search(r"\bdate\b", str(s.get("question") or ""), re.I) and len(dated) == 1:
            s["after"], d = dated[0], dated[0]
            then = [t for t in then if t["using"] != d]
            if d in (first["target"], first["using"]) and then:  # the date step isn't combined: the next step takes its place
                nxt = then.pop(0)
                keep = first["using"] if first["target"] == d else first["target"]
                first = {"combine": nxt["combine"], "target": keep, "using": nxt["using"]}
            fixed.append(f"{sid} after {d}")
    if first["combine"] in ("join", "filter") and rates & {first["target"], first["using"]}:
        first["combine"] = "convert"
        fixed.append(first["using"] if first["using"] in rates else first["target"])
    for t in then:
        if t["combine"] in ("join", "filter") and t["using"] in rates:
            t["combine"] = "convert"
            fixed.append(t["using"])
    if first["combine"] == "convert" and first["target"] in rates:
        first["target"], first["using"] = first["using"], first["target"]
    conv = next((t for t in then if t["combine"] == "convert"), None)
    if first["combine"] != "convert" and conv:  # convert first: later joins carry the converted columns
        then = [{"combine": first["combine"], "using": first["using"]}] + [t for t in then if t is not conv]
        first = {"combine": "convert", "target": first["target"], "using": conv["using"]}
        fixed.append("order")
    if not fixed:
        return proposal
    trace.append({"step": "repair", "how": "fixed rules: a rate step is converted with (first), never joined; it takes its date from the step that asks for one",
                  "result": f"convert {first['target']} with {first['using']}" + "".join(f", then {t['combine']} {t['using']}" for t in then)})
    return proposal | {"combine": first["combine"], "target": first["target"], "using": first["using"], "then": then}


def combines_of(dag: dict) -> list[dict]:
    """The combines of a DAG, also for answers stored before sequences of combines existed."""
    if dag.get("combines"):
        return dag["combines"]
    return [{"op": dag["combine"], "target": dag["target"], "using": dag.get("using")}]


def proposal_of(dag: dict) -> dict:
    """A checked DAG back in the form the model proposes (to change it and check it again: follow-ups)."""
    cs = combines_of(dag)
    return {"steps": [{"id": s["id"], "source": s["label"], "question": s["question"], "after": s.get("after")} for s in dag["steps"]],
            "combine": cs[0]["op"], "target": cs[0]["target"], "using": cs[0]["using"],
            "then": [{"combine": c["op"], "using": c["using"]} for c in cs[1:]]}


CONVERSION = re.compile(r"\s*,?\s*\b(?:converted|convert(?:ed)?\s+it|expressed|shown)?\s*(?:(?:from\s+)?[A-Z]{3}\s+)?(?:to|into|in)\s+"
                        r"[A-Z]{3}\b(?:\s+at\s+(?:the\s+)?(?:latest|current|today'?s)\s+(?:[A-Za-z]{2,10}\s+)?(?:exchange\s+)?"
                        r"(?:fx\s+)?rates?)?\s*$", re.I)
ALONGSIDE = re.compile(r"\s*,?\s*\b(?:alongside|together with|along with|next to|side by side with|compared (?:with|to))\b\s*", re.I)
DATED = re.compile(r"\b(?:on|as of|at the date|dated?)\b.*\b(?:\d{4}|date|day)\b", re.I)


def _without_labels(text: str, sources: dict[str, dict]) -> str:
    """A step's question without the source names ("Northwind revenue by ship country" -> "revenue by ship country")."""
    for info in sorted(sources.values(), key=lambda i: -len(i["label"])):
        text = re.sub(rf"(?<![\w]){re.escape(info['label'])}(?:'s)?(?![\w])", " ", text, flags=re.I)
    text = re.sub(r"^\s*(?:the|of|in|from)\s+", "", re.sub(r"\s+", " ", text).strip(), flags=re.I)
    return text.strip(" ,.?")


def split(cq: str, cands: list[str], sources: dict[str, dict], rate: dict | None) -> dict | None:
    """The two common shapes, split by fixed rules (cost: no model call). The result goes through the same `repair`,
    `counted` and `validate` as the LLM's, so a rule can't loosen anything; any other shape returns None (the LLM).
    - "<question> converted from USD to EUR at the latest rate": one database step and one exchange-rate step, convert.
    - "<question for A> alongside <question for B>": one step per source, join on the shared key."""
    from .router import card
    from .router import words as rwords
    if len(cands) != 2 or DATED.search(cq):
        return None
    dbs = [w for w in cands if sources[w]["kind"] != "system"]
    rates = [w for w in cands if rate_capable(sources[w])]
    if rate and len(dbs) == 1 and len(rates) == 1 and (m := CONVERSION.search(cq)):
        q1 = re.sub(r"^\s*(?:please\s+)?(?:convert|converting|express|show)\s+", "", _without_labels(cq[:m.start()], sources), flags=re.I)
        if len(q1.split()) < 2:
            return None
        return {"steps": [{"id": "s1", "source": sources[dbs[0]]["label"], "question": q1},
                          {"id": "s2", "source": sources[rates[0]]["label"],
                           "question": f"latest exchange rate from {rate['from']} to {rate['to']}"}],
                "combine": "convert", "target": "s1", "using": "s2", "_how": "fixed rules: question, then conversion"}
    if len(dbs) == 2 and not rate:
        parts = ALONGSIDE.split(cq, maxsplit=1)
        if len(parts) != 2:
            return None
        qs = [_without_labels(p, sources) for p in parts]
        if any(len(q.split()) < 2 for q in qs):
            return None
        vocab = {w: rwords(card(sources[w])) | rwords(sources[w]["label"]) for w in dbs}
        owner = []
        for raw in parts:
            got = {w: len(rwords(raw) & vocab[w]) for w in dbs}
            best = sorted(dbs, key=lambda w: -got[w])
            if got[best[0]] == got[best[1]]:
                return None  # both sources know this part's words as well: the LLM decides
            owner.append(best[0])
        if owner[0] == owner[1]:
            return None
        return {"steps": [{"id": "s1", "source": sources[owner[0]]["label"], "question": qs[0]},
                          {"id": "s2", "source": sources[owner[1]]["label"], "question": qs[1]}],
                "combine": "join", "target": "s1", "using": "s2", "_how": "fixed rules: one part per source, joined"}
    return None


def counted(dag, question: str):
    """"Number of orders per country" split as “total orders per ship country”: the question's own measure words go
    back in (“number of orders per ship country”). Only that swap; the plan's operation is checked after planning."""
    if not isinstance(dag, dict) or not isinstance(dag.get("steps"), list):
        return dag
    m = re.search(r"\b(?:number|count) of\b|\bhow many\b", question, re.I)
    if not m:
        return dag
    for s in dag["steps"]:
        if isinstance(s, dict) and isinstance(s.get("question"), str):
            s["question"] = re.sub(r"(?i)^\s*total\s+(?!revenue|sales|amount|price|freight|cost|value)", "number of ", s["question"])
    return dag


def strip_label(sub: str, label: str) -> str:
    """'Northwind revenue by country' -> 'revenue by country': the sub-question goes to that source anyway."""
    out = re.sub(rf"(?i)\b(in|from|of)?\s*(the\s+)?{re.escape(label)}('s)?\b", " ", sub)
    out = re.sub(r"\s+", " ", out).strip(" ,.")
    return out if len(out) >= 3 else sub


def key_hint(meta: dict, question: str) -> str | None:
    """The one text column of this source that the question names ("countries" -> country_name), as words."""
    qw = words(question)
    hits = set()
    for t in meta.get("shared", []):
        pii = set(meta.get("pii", {}).get(t, [])) | set(meta.get("mask", {}).get(t, []))
        for c in meta["tables"].get(t, []):
            if c["name"] in pii or c["name"].endswith("_id") or c["type"] not in ("text", "character varying", "character", "varchar"):
                continue
            if words(c["name"].replace("_", " ")) - {"name", "code"} & qw:
                hits.add(c["name"])
    named_ = [h for h in hits if not h.endswith("_code")]  # country_name and country_code: the name reads better
    hits = set(named_) if named_ else hits
    return next(iter(hits)).replace("_", " ") if len(hits) == 1 else None


def measure_problem(question: str, plans: list[dict]) -> str | None:
    """The measure the question asks for must be the one the plans compute: "number of" a count, "average" an
    average. (Sub-questions may word it differently; the operation is what counts.)"""
    ops = {m.get("op") for p in plans for m in (p.get("metrics") or [])}
    qw = words(question)
    if qw & COUNTING and not ops & {"count", "count_distinct"}:
        return "The question asks for a number of rows, but no step counts them."
    if qw & {"average", "avg", "mean"} and "avg" not in ops:
        return "The question asks for an average, but no step averages."
    return None


def across_years(meta: dict, plan: dict, question: str) -> str | None:
    """A table with a `year` column holds one row per year (population, GDP): adding its rows up without a year
    counts every year again. Ask which year, unless the question says so."""
    from .query import Schema
    sch = Schema(meta)
    try:
        base = sch.table(str(plan.get("table") or ""))
    except Denied:
        return None
    if "year" not in sch.tables[base] or not any(m.get("op") == "sum" for m in plan.get("metrics") or []):
        return None
    refs = [str(f.get("column", "")) for f in plan.get("filters") or []] + [str(g) for g in plan.get("group_by") or []]
    if any(r.split(".")[-1] == "year" for r in refs) or re.search(r"\b(all|every|across|over the)\s+years\b", question, re.I):
        return None
    return f"{base.split('.')[-1]} has one row per year, so adding it up would count every year. Which year?"


def fmt_num(n: float) -> str:
    return str(int(n)) if float(n).is_integer() else str(n)




def levels(steps: list[dict]) -> list[list[dict]]:
    """Steps in waves: those that wait for nothing first (run in parallel), then the ones that wait for them."""
    done, out, rest = set(), [], list(steps)
    while rest:
        wave = [s for s in rest if not s.get("after") or s["after"] in done]
        if not wave:
            raise Stop("clarify", "The steps of this question wait for each other, so LinkIQ can't run them.")
        out.append(wave)
        done |= {s["id"] for s in wave}
        rest = [s for s in rest if s not in wave]
    return out


# --- follow-ups on a cross-source answer -------------------------------------------------------------------------------
FOLLOW_CURRENCY = re.compile(r"^(?:(?:and|now|but|ok|okay|what\s+about|how\s+about)\s+)?(?:(?:convert(?:ed)?|show|same(?:\s+thing)?\s+but|instead)\s+)?"
                             r"(?:it\s+|that\s+|them\s+|this\s+)?(?:in|into|to)\s+([A-Z]{3})(?:\s+instead)?$", re.I)
FOLLOW_BY = re.compile(r"^(?:and\s+|now\s+|same\s+(?:thing\s+)?but\s+|instead\s+|break\s+(?:it|that|this)\s+down\s+|"
                       r"split\s+(?:it|that)\s+)?(by|per)\s+(.+?)(?:\s+instead)?$", re.I)
FOLLOW_ONLY = re.compile(r"^(?:only|just|what\s+about|how\s+about|and(?:\s+what\s+about)?|same\s+(?:thing\s+)?for)\s+"
                         r"(?:for\s+|in\s+)?(.+?)(?:\s+only)?$", re.I)


def follow_change(question: str) -> tuple[str, str] | None:
    """What a short follow-up changes: ("currency", "GBP"), ("by", "year"), ("only", "Germany"), or None."""
    text = (question or "").strip().rstrip("?.! ")
    if not text or len(text.split()) > 8:
        return None
    try:
        canon, _ = currency.canonical(text, money=True)
    except currency.Unclear as exc:
        raise Stop("clarify", exc.message) from None
    if (m := FOLLOW_CURRENCY.match(canon)) and m.group(1).upper() in currency.CODES and m.group(1).isupper():
        return "currency", m.group(1).upper()
    if m := FOLLOW_BY.match(text):
        return "by", m.group(2).strip()
    if m := FOLLOW_ONLY.match(text):
        value = m.group(1).strip()
        if value.lower().startswith(("by ", "per ")):
            return follow_change(value)
        return "only", value
    return None


def replace_by(text: str, part: str) -> str | None:
    """'revenue by ship country' + 'year' -> 'revenue by year'; None when the text has no grouping. The grouping ends
    where the rest of a cross-source question starts ("converted", "at", "with", ...)."""
    by = re.compile(r"\b(?:by|per)\s+[\w ]+?(?=\s+(?:for|in|where|only|from|during|since|top|limit|converted|convert|at|"
                    r"with|to|into|alongside|and|of|using)\b|[?.!,]|$)", re.I)
    return by.sub(f"by {part}", text, count=1) if by.search(text) else None


def replace_to(text: str, old: str, new: str) -> str | None:
    """The target currency `old` in a canonical question or sub-question, replaced by `new` (only where it is the target)."""
    out, n = re.subn(rf"\b(to|into|in)\s+{re.escape(old)}\b", rf"\1 {new}", text)
    return out if n else None


# --- matching key values across sources --------------------------------------------------------------------------------
def _norm(v) -> str:
    return re.sub(r"\s+", " ", str(v)).strip().lower()


def _head(v: str) -> str:
    """'Venezuela, RB' -> 'venezuela'; 'Korea (Republic of)' -> 'korea'."""
    return _norm(re.split(r"[,(]", str(v))[0])


def _initials(v: str) -> str:
    parts = [p for p in re.findall(r"[A-Za-z]+", str(v)) if p.lower() not in ("of", "the", "and")]
    return "".join(p[0] for p in parts).upper() if len(parts) >= 2 else ""


def match_values(need: list, pool: list, sie=None, trace: list | None = None) -> tuple[dict, dict, list]:
    """Each value in `need` matched to one value in `pool`: (mapping, how per value, unmatched). Rules first (same text,
    same name before a qualifier, initials), then SIE encode for the rest: the best pool value must be above 0.85,
    clearly ahead of the next one, and pick that same value back (mutual best). Without SIE the rest stay unmatched."""
    need = list(dict.fromkeys(v for v in need if v is not None))
    pool = list(dict.fromkeys(v for v in pool if v is not None))
    exact = {}
    for p in pool:
        exact.setdefault(_norm(p), p)
    heads: dict[str, list] = {}
    inits: dict[str, list] = {}
    for p in pool:
        heads.setdefault(_head(p), []).append(p)
        if i := _initials(p):
            inits.setdefault(i, []).append(p)
    mapping, how, rest = {}, {}, []
    for v in need:
        n = _norm(v)
        if n in exact:
            mapping[v], how[v] = exact[n], "same"
        elif len(heads.get(n, [])) == 1:
            mapping[v], how[v] = heads[n][0], "same name"
        elif isinstance(v, str) and v.isupper() and 2 <= len(v) <= 5 and len(inits.get(v, [])) == 1:
            mapping[v], how[v] = inits[v][0], "initials"
        else:
            rest.append(v)
    free = [p for p in pool if p not in set(mapping.values()) and isinstance(p, str)]
    if rest and free and sie is not None and all(isinstance(v, str) for v in rest):
        started = time.perf_counter()
        vecs = _encode(sie, [str(v) for v in rest] + free)
        if vecs is not None:
            a, b = vecs[:len(rest)], vecs[len(rest):]
            sims = a @ b.T
            for i, v in enumerate(rest):
                order = np.argsort(-sims[i])
                j = int(order[0])
                second = float(sims[i, order[1]]) if len(order) > 1 else 0.0
                if sims[i, j] >= 0.85 and sims[i, j] - second >= 0.08 and int(np.argmax(sims[:, j])) == i:
                    mapping[v], how[v] = free[j], f"by meaning ({sims[i, j]:.2f})"
            if trace is not None:
                trace.append({"step": "match", "how": f"SIE encode ({sie.models['embed']}): mutual best, ≥ 0.85",
                              "result": ", ".join(f"{v} → {mapping[v]}" for v in rest if v in mapping) or "no match",
                              "ms": round((time.perf_counter() - started) * 1000)})
    return mapping, how, [v for v in need if v not in mapping]


def _encode(sie, texts: list[str]):
    parts = []
    for k in range(0, len(texts), 256):  # SIE refuses very large batches
        v = sie.safe(sie.encode, texts[k:k + 256], is_query=False)
        if v is None:
            return None
        parts.append(v)
    return np.vstack(parts)


# --- combining rows ----------------------------------------------------------------------------------------------------
def _is_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def key_columns(res: dict) -> list[str]:
    """Columns that can be a key: text values (or whole numbers named like a year)."""
    out = []
    for c in res["columns"]:
        vals = [r.get(c) for r in res["rows"] if r.get(c) is not None]
        if c in res.get("masked", []) or not vals:
            continue  # masked values can't be matched (and must never be shown raw)
        if all(isinstance(v, str) for v in vals) or (c in ("year", "date") and all(isinstance(v, (int, str)) for v in vals)):
            out.append(c)
    return out


def pick_keys(a: dict, b: dict) -> tuple[str, str]:
    """The pair of key columns whose values line up best by rules (no model): one clear winner, else ask back."""
    scored = []
    for ca in key_columns(a):
        for cb in key_columns(b):
            if (ca in ("year", "date")) != (cb in ("year", "date")):
                continue
            need = list(dict.fromkeys(r[ca] for r in a["rows"] if r.get(ca) is not None))
            mapping, _, _ = match_values(need, [r[cb] for r in b["rows"]])
            if need:
                scored.append((len(mapping) / len(need), len(mapping), ca, cb))
    scored.sort(reverse=True)
    if not scored or scored[0][0] < 0.5:
        raise Stop("clarify", "These sources share no column whose values line up, so LinkIQ can't combine them. "
                              "Ask each source separately, or name the column to match on.")
    if len(scored) > 1 and scored[1][:2] == scored[0][:2]:
        raise Stop("clarify", f"Two columns could link these sources ({scored[0][2]} and {scored[1][2]}). Which one?")
    return scored[0][2], scored[0][3]


def combine_join(a: dict, b: dict, sie=None, trace=None, names=("a", "b")) -> tuple[dict, dict]:
    """Rows of `a` with the columns of `b` next to them, matched on a key. Every key of `a` must find exactly one row of
    `b` (no silent drops, no rows counted twice)."""
    ka, kb = pick_keys(a, b)
    keys_a = [r[ka] for r in a["rows"]]
    if blank := sum(1 for k in keys_a if k is None or (isinstance(k, str) and not k.strip())):
        raise Stop("clarify", f"{blank} row{'s' if blank > 1 else ''} of {names[0]} {'have' if blank > 1 else 'has'} no {ka}, so "
                              f"{'they' if blank > 1 else 'it'} can't be matched with {names[1]} and a combined answer would leave "
                              f"{'them' if blank > 1 else 'it'} out. Filter {names[0]} to rows with a {ka}, or ask each source separately.")
    mapping, how, unmatched = match_values(keys_a, [r[kb] for r in b["rows"]], sie, trace)
    if unmatched:
        raise Stop("clarify", f"{names[1]} has no row for {_few(unmatched)}, so a combined answer would leave "
                              f"{'it' if len(unmatched) == 1 else 'them'} out. Ask about the others, or each source separately.")
    index: dict = {}
    for r in b["rows"]:
        index.setdefault(r[kb], []).append(r)
    if any(len(index.get(mapping[k], [])) > 1 for k in keys_a):
        raise Stop("clarify", f"{names[1]} has several rows per {kb}, so joining would repeat rows of {names[0]} (fan-out). "
                              f"Group {names[1]} by {kb} first, or add the filter that makes it one row each.")
    extra = [c for c in b["columns"] if c != kb]
    clash = {c: f"{c}_{_slug(names[1])}" for c in extra if c in a["columns"]}
    cols = a["columns"] + [clash.get(c, c) for c in extra]
    rows = [r | {clash.get(c, c): index[mapping[r[ka]]][0].get(c) for c in extra} for r in a["rows"]]
    return {"columns": cols, "rows": rows}, {"key": [ka, kb], "matched": _mapped(mapping, how)}


def combine_filter(target: dict, by: dict, sie=None, trace=None, names=("a", "b")) -> tuple[dict, dict]:
    """Rows of `target` whose key is one of `by`'s values. Every value of `by` must be found in `target`."""
    kb, kt = pick_keys(by, target)
    need = list(dict.fromkeys(r[kb] for r in by["rows"] if r.get(kb) is not None))
    mapping, how, unmatched = match_values(need, [r[kt] for r in target["rows"]], sie, trace)
    if unmatched:
        raise Stop("clarify", f"{names[0]} has nothing for {_few(unmatched)} (from {names[1]}), so the answer would "
                              f"leave {'it' if len(unmatched) == 1 else 'them'} out. Ask about the others, or each source separately.")
    keep = set(mapping.values())
    origin = {v: k for k, v in mapping.items()}
    rows = [r for r in target["rows"] if r.get(kt) in keep]
    cols = list(target["columns"])
    if any(origin[r[kt]] != r[kt] for r in rows):  # show the other source's name for the key next to this one's
        label = f"{kb}_{_slug(names[1])}" if kb in cols else kb
        cols.insert(cols.index(kt) + 1, label)
        rows = [r | {label: origin[r[kt]]} for r in rows]
    return {"columns": cols, "rows": rows}, {"key": [kt, kb], "matched": _mapped(mapping, how)}


def money_measures(plan: dict | None, columns: list[str]) -> list[str]:
    """Result columns that hold money: sums, averages, minimums or maximums of a price-like column (never counts)."""
    out = []
    for m in (plan or {}).get("metrics") or []:
        if m.get("op") not in ("sum", "avg", "min", "max"):
            continue
        label = m.get("as") or f"{m['op']}_{'_'.join(f.strip().split('.')[-1] for f in (m.get('column') or '').split('*'))}"
        parts = {p for f in (m.get("column") or "").split("*") for p in re.split(r"[._]", f.strip().lower())}
        parts |= set(label.lower().split("_")) - {"total", "sum", "avg", "average", "min", "max", "mean"}
        if label in columns and parts & MONEY:
            out.append(label)
    return out


def rate_of(res: dict) -> tuple[float, str]:
    """(rate, currency) from a one-row result with exactly one rate-like number ('rates.EUR', or a column named rate)."""
    if len(res["rows"]) != 1:
        raise Stop("clarify", f"The rate step returned {len(res['rows'])} rows; converting needs exactly one rate.")
    row = res["rows"][0]
    cands = [c for c in res["columns"] if _is_num(row.get(c)) and c.lower() not in ("amount", "id", "timestamp")
             and (re.search(r"rate", c, re.I) or re.fullmatch(r"(?:.*\.)?[A-Z]{3}", c))]
    if len(cands) != 1:
        raise Stop("clarify", "The rate step returned " + (f"{len(cands)} rates ({', '.join(cands)})" if cands else "no rate")
                   + "; name one currency to convert to.")
    rate = float(row[cands[0]])
    amount = row.get("amount")
    if _is_num(amount) and amount not in (0, 1):
        rate = rate / float(amount)
    if not rate > 0:
        raise Stop("clarify", "The rate step returned a rate that isn't positive.")
    cur = cands[0].split(".")[-1]
    return rate, cur if re.fullmatch(r"[A-Z]{3}", cur) else ""




def direction(question: str, args: dict, inferred: str | None = None) -> tuple[str, str]:
    """(from, to) currencies of a rate call. Both must be what the question says ("from USD to EUR", "USD→EUR", "in
    euros"), the source currency either stated or `inferred` from a column name (amt_usd); else ask back. A default the
    question doesn't say (base=EUR) never decides a conversion."""
    frm = next((v for k, v in args.items() if FROM_ARG.match(k)), None)
    to = next((v for k, v in args.items() if TO_ARG.match(k)), None)
    if isinstance(to, list):
        to = to[0] if len(to) == 1 else None
    if not isinstance(frm, str) or not isinstance(to, str) or "," in to:
        raise Stop("clarify", "Say which currency the amounts are in and which to convert to, for example "
                              "“converted from USD to EUR”.")
    try:
        q_frm, q_to = currency.direction(currency.canonical(question)[0])
    except currency.Unclear as exc:
        raise Stop("clarify", exc.message) from None
    want = q_frm or inferred
    if want and q_to and frm.strip().upper() == want and to.strip().upper() == q_to:
        return want, q_to
    if not want:
        raise Stop("clarify", f"Which currency are the amounts in? Say “converted from … to {q_to or to.upper()}”: LinkIQ won't assume it.")
    raise Stop("clarify", f"Which currency are the amounts in? Say “converted from {frm.upper()} to {to.upper()}” "
                          "(or the other way round): LinkIQ won't assume it.")


def combine_convert(target: dict, rate: float, cur: str, measures: list[str]) -> tuple[dict, dict]:
    if not measures:
        raise Stop("clarify", "Nothing in that answer is a money amount (sums or averages of a price or total), so there "
                              "is nothing to convert.")
    cols = list(target["columns"])
    names = {m: f"{m}_{cur.lower()}" if cur else f"{m}_converted" for m in measures}
    for m in measures:
        cols.insert(cols.index(m) + 1, names[m])
    rows = [r | {names[m]: (round(float(r[m]) * rate, 2) if _is_num(r.get(m)) else None) for m in measures}
            for r in target["rows"]]
    return {"columns": cols, "rows": rows}, {"rate": rate, "currency": cur, "converted": measures}


def combine_union(results: list[dict], labels: list[str]) -> tuple[dict, dict]:
    first = results[0]["columns"]
    for res in results[1:]:
        if len(res["columns"]) != len(first):
            raise Stop("clarify", "Those answers have different columns, so their rows can't be stacked.")
        for a, b in zip(first, res["columns"]):
            va = next((r[a] for r in results[0]["rows"] if r.get(a) is not None), None)
            vb = next((r[b] for r in res["rows"] if r.get(b) is not None), None)
            if va is not None and vb is not None and _is_num(va) != _is_num(vb):
                raise Stop("clarify", f"{a} and {b} hold different kinds of values, so the rows can't be stacked.")
    rows = [{"source": lab, **{a: r.get(b) for a, b in zip(first, res["columns"])}} for res, lab in zip(results, labels)
            for r in res["rows"]]
    return {"columns": ["source"] + first, "rows": rows}, {"stacked": len(results)}


def _few(vals: list) -> str:
    shown = ", ".join(map(str, vals[:5]))
    return shown + (f" and {len(vals) - 5} more" if len(vals) > 5 else "")


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")[:20] or "other"


def _mapped(mapping: dict, how: dict) -> list[str]:
    return [f"{k} → {v} ({how[k]})" for k, v in mapping.items() if how.get(k) != "same"]



def measure_currency(plans: list[dict | None], measures: list[str], frm: str, strict: bool) -> None:
    """The money columns being converted must be in `frm`: a column whose name carries another code ("price_eur") stops
    the answer; with `strict` (the source currency was read off column names) every converted column must carry `frm`."""
    for p in plans:
        for m in (p or {}).get("metrics") or []:
            label = m.get("as") or f"{m.get('op')}_{'_'.join(f.strip().split('.')[-1] for f in (m.get('column') or '').split('*'))}"
            if label not in measures:
                continue
            cols = [f.strip() for f in (m.get("column") or "").split("*") if f.strip()]
            codes = set(currency.in_columns(cols))
            if codes - {frm}:
                raise Stop("clarify", f"{label} is computed from {', '.join(cols)}, which is in {', '.join(sorted(codes))}, "
                                      f"not {frm}. Which currency are the amounts in?")
            if strict and frm not in codes:
                raise Stop("clarify", f"LinkIQ can't tell which currency {label} ({', '.join(cols) or 'a count'}) is in. "
                                      f"Say “converted from … to …”.")


def has_value(info: dict, value: str) -> bool:
    """Does this database source hold `value` in a profiled column (same text, any case)?"""
    v = _norm(value)
    return any(_norm(x) == v for cols in info["meta"].get("values", {}).values() for vals in cols.values() for x in vals)


# --- the service side --------------------------------------------------------------------------------------------------
MODES = {"named": "spans several sources", "hint": "may span several sources",
         "unnamed": "needs several sources: no single one knows every word", "ask": "several sets of sources could answer it"}


class Orchestrator:
    def __init__(self, service):
        self.svc, self.sie = service, service.sie

    # which sources a question spans --------------------------------------------------------------------------------
    def spans(self, question: str, sources: dict[str, dict], evidence: dict | None = None) -> tuple[list[str], str, str]:
        """(candidate sources, mode, how). Modes: "named" (names two or more sources, or one plus a conversion that
        only a rate source can do), "hint" (names one; another source knows some of its other words), "unnamed" (names
        none; the words need exactly one set of sources, see `unnamed`), "ask" (several sets fit), "" (one source)."""
        from .router import card
        from .router import words as rwords
        hits = named(question, sources)
        if len(hits) >= 2:
            return hits[:MAX_STEPS], "named", "names " + " and ".join(sources[w]["label"] for w in hits[:MAX_STEPS])
        if len(hits) == 1:
            label = sources[hits[0]]["label"]
            q = rwords(question) - GLUE - {w for i in sources.values() for w in rwords(i["label"])}
            rest = q - rwords(card(sources[hits[0]]))
            extra = {ws: rest & rwords(card(info)) for ws, info in sources.items() if ws != hits[0]}
            more = sorted((ws for ws in extra if extra[ws]), key=lambda w: -len(extra[w]))
            if converts(question) and not rate_capable(sources[hits[0]]):
                rates = [ws for ws in sources if ws != hits[0] and rate_capable(sources[ws])]
                if rates:  # a conversion the named source can't do: it needs a rate source, never a partial answer
                    pick = [hits[0]] + rates + [m for m in more if m not in rates]
                    return pick[:MAX_STEPS], "named", (f"names {label}; converts money, which "
                                                       + " or ".join(sources[w]["label"] for w in rates) + " can do")
            if rest and more:
                return [hits[0]] + more[:MAX_STEPS - 1], "hint", f"names {label}; other sources know some of its words"
            return [], "", ""
        cands, note = unnamed(question, sources, evidence)
        if not cands:
            return [], "", ""
        if note.startswith("ask: "):
            return cands, "ask", "names no source; " + note[5:]
        return cands, "unnamed", "names no source; words only these know: " + note

    def decompose(self, question: str, cands: list[str], sources: dict[str, dict], trace: list,
                  problems: list[str] | None = None, note: str = "") -> dict | None:
        from .router import card
        if not self.sie.gen_ready():
            trace.append({"step": "decompose", "how": "small LLM is off", "result": "can't split the question"})
            return None
        labels = [sources[ws]["label"] for ws in cands]
        cards = "\n".join(f"- {sources[ws]['label']}: {card(sources[ws])[:700]}" for ws in cands)
        system = ("You split a question that needs data from several sources into steps, one source per step. Sources:\n"
                  f"{cards}\nEach step asks its source a short, plain question using only words from the user's question "
                  "(no new filters, years or values; keep its measure words such as “number of”, “average”, “total”). "
                  "Then pick how to combine the steps. Example: for “Chinook sales by "
                  "genre converted from USD to GBP at the latest FX rate” the steps are s1 Chinook “total sales by genre” "
                  "and s2 FX “latest exchange rate from USD to GBP”, combine convert, target s1, using s2. For “GDP in 2019 "
                  "of the countries Sakila customers live in”: s1 Sakila “list customer countries”, s2 Economy “GDP by "
                  "country in 2019”, combine filter, target s2, using s1. For “Sakila rentals by country in GBP with the "
                  "Economy GDP of each country in 2019” (three sources): s1 Sakila “total rentals by country”, s2 Economy "
                  "“GDP by country in 2019”, s3 FX “latest exchange rate from USD to GBP”; combine join, target s1, using "
                  "s2, then [convert using s3]. A company system step that needs a value from another step's rows (a "
                  "date, a code) names that step in `after`. Example: “Sakila total payments by store in GBP at the FX rate "
                  "on the date of the latest rental” has three steps: s1 Sakila “date of the latest rental”, s2 FX "
                  "“exchange rate on the date” with after s1, s3 Sakila “total payments by store”; combine convert, target "
                  "s3, using s2. If one source can answer everything, call one_source.")
        started = time.perf_counter()
        user = question + (f"\n({note})" if note else "")
        if problems:
            user += f"\n\nA first split was rejected: {'; '.join(problems)[:300]}. Split it again, keeping the question's own words in the steps."
        out = self.sie.chat_tool(system, user, tools_for(labels), max_tokens=600)
        ms = round((time.perf_counter() - started) * 1000)
        model = self.sie.models["llm"]
        if not out:
            trace.append({"step": "decompose", "how": f"small LLM on SIE ({model})", "result": "no plan", "ms": ms})
            return None
        if out["name"] == "one_source":
            trace.append({"step": "decompose", "how": f"small LLM on SIE ({model})",
                          "result": f"one source is enough: {out['arguments'].get('source')}", "ms": ms})
            return None
        args = out.get("arguments") or {}
        then = [f"then {t.get('combine')} {t.get('using')}" for t in (args.get("then") or []) if isinstance(t, dict)]
        trace.append({"step": "decompose", "how": f"small LLM on SIE ({model})", "ms": ms,
                      "result": f"{len(args.get('steps') or [])} steps, {args.get('combine')} {args.get('target')} "
                                f"{args.get('using') or ''}{' ' + ', '.join(then) if then else ''}: " + "; ".join(
                          f"{s.get('id')} {s.get('source')}: “{s.get('question')}”" + (f" (after {s['after']})" if s.get("after") else "")
                          for s in (args.get("steps") or []) if isinstance(s, dict))})
        return args

    def settle_currency(self, text: str, ids: list[str], sources: dict[str, dict], trace: list) -> dict:
        """{"from", "to", "inferred"} of a conversion, before any model runs: both stated, or the source currency read off
        the column names of the database sources (exactly one code, e.g. amt_usd); else a question back."""
        try:
            frm, to = currency.direction(text)
        except currency.Unclear as exc:
            raise Stop("clarify", exc.message) from None
        if not to:
            raise Stop("clarify", "Which currency should the amounts be in? Say “converted from USD to EUR”, for example.")
        codes = column_currencies(sources, ids)
        if frm:
            if len(codes) == 1 and frm not in codes:
                code, cols = next(iter(codes.items()))
                raise Stop("clarify", f"The amounts look like {code} ({', '.join(cols[:3])}), but the question converts from "
                                      f"{frm}. Which currency are they in?")
            return {"from": frm, "to": to, "inferred": None}
        if len(codes) == 1:
            code, cols = next(iter(codes.items()))
            trace.append({"step": "currency", "how": "column names", "result": f"amounts in {code} ({', '.join(cols[:3])}) → {to}"})
            return {"from": code, "to": to, "inferred": cols[:3]}
        raise Stop("clarify", f"Which currency are the amounts in? Say “converted from … to {to}”: LinkIQ won't assume it"
                   + (f" (the columns name {', '.join(sorted(codes))})." if codes else "."))

    # the whole question ---------------------------------------------------------------------------------------------
    def answer(self, who, question: str, sources: dict[str, dict], guard_step: dict, evidence: dict | None = None,
               conversation: str | None = None, lead: list | None = None) -> dict | None:
        """An answer, a question back or a refusal for a cross-source question; None when it isn't one (ask everything
        then routes it to one source as before). `evidence`: the router's dense and rerank order, when it ran."""
        started = time.perf_counter()
        try:
            cq, mapped = currency.canonical(question)
            unclear = None
        except currency.Unclear as exc:
            cq, mapped, unclear = question, [], exc.message
        cands, mode, how = self.spans(cq, sources, evidence)
        if not cands and unclear and any(rate_capable(i) for i in sources.values()) and \
                (currency.MONEY.search(question) or currency.CONVERT.search(question)):
            # "revenue in dollars": a conversion into a currency LinkIQ won't pick is never answered unconverted
            cands, mode, how = [w for w, i in sources.items() if i["kind"] != "system"][:1] or list(sources)[:1], "named", \
                "converts money into a currency several countries share"
        if not cands:
            return None
        trace = [guard_step] + list(lead or []) + [{"step": "orchestrate", "how": how, "result": MODES[mode]}]
        if mapped:
            trace.append({"step": "currency", "how": "fixed table of names and symbols", "result": ", ".join(mapped)})
        home = next((w for w in cands if sources[w]["kind"] != "system"), cands[0])
        stop = lambda kind, message, **kw: self._finish(who, question, trace, started, None, kind=kind, message=message,  # noqa: E731
                                                        home=home, conversation=conversation, **kw)
        from .planner import PERSONAL_ASK, WRITE
        from .router import describe_choices
        if WRITE.search(question):
            return stop("refusal", "LinkIQ only reads data: it can't delete, update or insert rows.")
        if m := PERSONAL_ASK.search(question):
            return stop("refusal", f"{m.group(1).capitalize()} is personal data, so LinkIQ withholds it from every answer.")
        if unclear:
            return stop("clarify", unclear)
        if mode == "ask":
            return stop("clarify", "This needs several sources together, and more than one set could answer it: "
                        + " or ".join(sources[w]["label"] for w in cands) + ". Name the sources to use.",
                        sources=describe_choices(cands, sources))
        rate, note = None, ""
        if converts(cq) and any(rate_capable(sources[w]) for w in cands):
            try:
                rate = self.settle_currency(cq, cands, sources, trace)
            except Stop as s:
                return stop(s.kind, s.message)
            if rate["inferred"]:
                note = f"The amounts are in {rate['from']} (column {', '.join(rate['inferred'])}); convert to {rate['to']}."
        allow = {c.lower() for c in currency.found(cq)} | ({rate["from"].lower(), rate["to"].lower()} if rate else set())
        dag, proposal = None, None
        if fixed := split(cq, cands, sources, rate):  # cost: the common shapes need no model call to split
            how = fixed.pop("_how")
            fixed = repair(fixed, sources, rate, trace)
            dag, problems = validate(counted(fixed, cq), cq, sources, allow) if fixed else (None, ["no plan"])
            trace.append({"step": "decompose", "how": how + " (no model call)", "result": ("ok: " if dag else "rejected: ")
                          + ("; ".join(f"{s.get('id')} {s.get('source')}: “{s.get('question')}”" for s in (fixed or {}).get("steps", []))
                             if dag else "; ".join(problems)[:300])})
        if not dag:
            proposal = repair(self.decompose(cq, cands, sources, trace, note=note), sources, rate, trace)
            dag, problems = validate(counted(proposal, cq), cq, sources, allow) if proposal else (None, ["no plan"])
        if proposal and not dag:  # one more try, told what was wrong (as the planner does with its LLM)
            trace.append({"step": "validate", "how": "sources, grounding, coverage", "result": "; ".join(problems)[:400]})
            again = repair(self.decompose(cq, cands, sources, trace, problems, note=note), sources, rate, trace)
            if again:
                proposal = again
                dag, problems = validate(counted(again, cq), cq, sources, allow)
        if not dag:
            if proposal:
                trace.append({"step": "validate", "how": "sources, grounding, coverage", "result": "; ".join(problems)[:400]})
            if mode == "hint" and not rate:
                return None  # a weak hint and no valid plan: one source it is (ask everything routes it)
            labels = " and ".join(sources[w]["label"] for w in cands)
            return stop("clarify", f"This needs {labels} together, and LinkIQ couldn't split it into steps it can check"
                        + (f" ({problems[0]})" if proposal and problems else "")
                        + ". Ask each source on its own, or say how to combine them, for example "
                          "“… converted from USD to EUR at the latest rate” or “… of the countries in …”.",
                        sources=describe_choices(cands, sources))
        return self._run(who, question, cq, dag, sources, trace, started, rate, conversation)

    def _run(self, who, question: str, cq: str, dag: dict, sources: dict[str, dict], trace: list, started: float,
             rate: dict | None, conversation: str | None) -> dict:
        """A checked DAG: settle its currencies, run it, and answer (or ask back)."""
        interpreted = cq if cq != question else None
        try:
            has_convert = any(c["op"] == "convert" for c in dag["combines"])
            if has_convert and not rate:
                rate = self.settle_currency(cq, [s["workspace"] for s in dag["steps"]], sources, trace)
            if rate and not has_convert:
                raise Stop("clarify", f"The question converts to {rate['to']}, but the steps don't convert anything. "
                                      "Ask again naming the exchange-rate source.")
            if rate:
                dag["currency"] = rate
                for c in dag["combines"]:
                    if c["op"] == "convert":
                        for s in dag["steps"]:
                            if s["id"] in (c["target"], c["using"]) and s["kind"] == "system":
                                s["rate"] = [rate["from"], rate["to"]]
            trace.append({"step": "validate", "how": "sources, grounding, coverage, fixed combines", "result":
                          "ok: " + ", then ".join(c["op"] for c in dag["combines"]) + " of "
                          + ", ".join(f"{s['id']} {s['label']}" + (f" (after {s['after']})" if s.get("after") else "") for s in dag["steps"])})
            out = self.execute(who, dag, cq, sources, trace)
        except Stop as stop:
            return self._finish(who, question, trace, started, dag, kind=stop.kind, message=stop.message,
                                conversation=conversation, interpreted=interpreted)
        except Denied as exc:
            kind = "refusal" if exc.code in ("personal_data", "no_access", "read_only_token") else "clarify"
            return self._finish(who, question, trace, started, dag, kind=kind, message=exc.message,
                                conversation=conversation, interpreted=interpreted)
        return self._finish(who, question, trace, started, dag, conversation=conversation, interpreted=interpreted, **out)

    def _finish(self, who, question: str, trace: list, started: float, dag: dict | None, home: str | None = None,
                conversation: str | None = None, interpreted: str | None = None, **out) -> dict:
        steps = (dag or {}).get("steps") or []
        home = next((s["workspace"] for s in steps if s["kind"] != "system"), steps[0]["workspace"] if steps else home)
        res = {"question": question, "interpreted": interpreted, "trace": trace, "planner": "orchestrator", **out}
        if dag:
            cs = combines_of(dag)
            res |= {"workspace": home, "workspace_label": " + ".join(dict.fromkeys(s["label"] for s in steps)),
                    "dag": {"steps": [{k: s.get(k) for k in ("id", "workspace", "label", "kind", "question", "after", "rate")}
                                      for s in steps],
                            "combines": cs, "combine": cs[0]["op"], "target": cs[0]["target"], "using": cs[0]["using"],
                            "currency": dag.get("currency")}}
        elif home:
            res["workspace"] = home
        res["ms"] = round((time.perf_counter() - started) * 1000)
        if home:
            res["conversation"] = self.svc._save_turn(who, home, conversation, question, res)
        self.svc.store.audit(home, who.id, "ask_all", res["kind"], question=question[:200], planner="orchestrator",
                             steps=len(steps), rows=len(res.get("rows", [])), ms=res["ms"], via=who.via)
        return res

    # follow-ups ----------------------------------------------------------------------------------------------------
    def follow_up(self, who, question: str, conversation: str, last: dict, sources: dict[str, dict], guard_step: dict) -> dict | None:
        """A follow-up on a cross-source answer: the change ("only Germany", "by year instead", "in GBP instead") goes
        into the stored DAG where it applies, then the DAG is checked and run again. None: the question stands on its
        own (ask everything answers it afresh)."""
        started = time.perf_counter()
        dag0 = last["dag"]
        base = last.get("interpreted") or last["question"]
        try:
            base = currency.canonical(base)[0]
        except currency.Unclear:
            pass
        home = last.get("workspace")
        trace = [guard_step]
        stop = lambda kind, message: self._finish(who, question, trace, started, None, kind=kind, message=message,  # noqa: E731
                                                  home=home, conversation=conversation)
        try:
            change = follow_change(question)
        except Stop as s:
            return stop(s.kind, s.message)
        if change is None:
            from .followup import expand
            full = expand(question, [{"question": base, "status": "success"}])
            if not full:
                return None
            lead = [{"step": "follow-up", "how": "the earlier cross-source question, changed", "understood_as": full}]
            out = self.answer(who, full, sources, guard_step, conversation=conversation, lead=lead)
            if out is None:
                trace += lead
                return stop("clarify", "That follow-up no longer needs several sources. Ask it as a full question.")
            out["question"], out["interpreted"] = question, full
            return out
        lost = [s["label"] for s in dag0["steps"] if s["workspace"] not in sources]
        if lost:
            return stop("refusal", f"You no longer have access to {', '.join(lost)}.")
        prop = proposal_of(dag0)
        kind, value = change
        touched = []
        cur = dag0.get("currency") or {}
        if kind == "currency":
            if not cur.get("to"):
                return stop("clarify", "That answer wasn't converted. Ask the full question with both currencies.")
            full = replace_to(base, cur["to"], value) or (f"{base} in {value}" if cur.get("inferred") else None)
            if not full:
                return stop("clarify", f"LinkIQ can't find where the earlier question says {cur['to']}. Ask the full question.")
            for st, s0 in zip(prop["steps"], dag0["steps"]):
                if s0.get("rate"):
                    st["question"] = replace_to(st["question"], cur["to"], value) or f"latest exchange rate from {cur['from']} to {value}"
                    touched.append(st["id"])
        elif kind == "by":
            full = replace_by(base, value) or f"{base} by {value}"
            for st, s0 in zip(prop["steps"], dag0["steps"]):
                if s0["kind"] != "system" and (q2 := replace_by(st["question"], value)):
                    st["question"] = q2
                    touched.append(st["id"])
        else:
            full = f"{base} for {value}"
            for st, s0 in zip(prop["steps"], dag0["steps"]):
                if s0["kind"] != "system" and has_value(sources[s0["workspace"]], value):
                    st["question"] = f"{st['question']} for {value}"
                    touched.append(st["id"])
        trace.append({"step": "follow-up", "how": f"{'only' if kind == 'only' else kind} {value}: changes "
                      + (", ".join(touched) or "no step"), "understood_as": full})
        if not touched:
            return stop("clarify", "None of the steps groups its rows, so there's nothing to regroup. Ask the full question."
                        if kind == "by" else f"None of the sources in this answer has “{value}”. Ask the full question.")
        rate = None
        if cur.get("to"):
            try:
                rate = self.settle_currency(full, [s["workspace"] for s in dag0["steps"]], sources, trace)
            except Stop as s:
                return stop(s.kind, s.message)
        allow = {c.lower() for c in currency.found(full)} | ({rate["from"].lower(), rate["to"].lower()} if rate else set())
        dag, problems = validate(prop, full, sources, allow)
        if not dag:
            trace.append({"step": "validate", "how": "sources, grounding, coverage", "result": "; ".join(problems)[:400]})
            return stop("clarify", f"LinkIQ couldn't apply that to the earlier steps ({problems[0]}). Ask the full question.")
        out = self._run(who, question, full, dag, sources, trace, started, rate, conversation)
        out["interpreted"] = full
        return out

    # running the steps ----------------------------------------------------------------------------------------------
    def execute(self, who, dag: dict, question: str, sources: dict[str, dict], trace: list, fixed: dict | None = None) -> dict:
        """Run every step (independent ones in parallel), then the combines in order. `fixed`: stored plans and tool
        calls per step id, to re-run an answer exactly (export) without any model."""
        results: dict[str, dict] = {}
        records: dict[str, dict] = {}
        combines = combines_of(dag)
        rate = dag.get("currency") or None

        def ops(sid: str) -> set[str]:  # how a step's rows are used: the first target carries into every combine
            first = combines[0]["target"]
            return {c["op"] for c in combines if sid in (c["target"], c["using"]) or sid == first}
        deferred: list[dict] = []
        for wave in levels(dag["steps"]):
            jobs = []
            with ThreadPoolExecutor(max(1, len(wave))) as pool:
                for s in wave:
                    dep = results.get(s["after"]) if s.get("after") else None
                    ctx = contextvars.copy_context()
                    jobs.append((s, pool.submit(ctx.run, self._step, who, s, question, ops(s["id"]), dep, (fixed or {}).get(s["id"]))))
                failures = []
                for s, job in jobs:
                    try:
                        results[s["id"]], records[s["id"]] = job.result()
                    except (Stop, Denied) as exc:
                        failures.append((s, exc))
            capped = [(s, exc) for s, exc in failures if getattr(exc, "capped", False)]
            if capped and len(capped) == len(failures) and not fixed:
                deferred += [s for s, _ in capped]  # retried after the other steps, with their keys pushed down
                failures = []
            for s, exc in failures:
                trace.append({"step": f"{s['id']} · {s['label']}", "how": f"“{s['question']}”", "result": f"stopped: {exc.message}"})
            if failures:
                s, exc = failures[0]
                if isinstance(exc, Denied) and exc.code == "personal_data":
                    raise Stop("refusal", exc.message)
                raise Stop(exc.kind if isinstance(exc, Stop) else "clarify", f"{s['label']}: {exc.message}")
            for s in wave:
                if s["id"] not in records:
                    continue  # deferred
                rec = records[s["id"]]
                trace.append({"step": f"{s['id']} · {s['label']}", "how": f"“{s['question']}” — {rec['model']}",
                              "result": f"{len(results[s['id']]['rows'])} rows" + (f" · {rec['call']}" if rec.get("call") else ""),
                              "ms": rec["ms"]})
        for s in deferred:
            partners = [c["using"] if c["target"] == s["id"] else c["target"] for c in combines
                        if s["id"] in (c["target"], c["using"]) and c["op"] in ("join", "filter")]
            cands = []
            for o in partners:
                if o in results:
                    r = results[o]
                    for col in r["columns"]:
                        vals = [x.get(col) for x in r["rows"]]
                        if col not in r.get("masked", []) and vals and all(isinstance(v, str) and v for v in vals):
                            cands.append(list(dict.fromkeys(vals)))
            try:
                results[s["id"]], records[s["id"]] = self._step(who, s, question, ops(s["id"]), None, None, keys=cands or None)
            except (Stop, Denied) as exc:
                trace.append({"step": f"{s['id']} · {s['label']}", "how": f"“{s['question']}”", "result": f"stopped: {exc.message}"})
                raise Stop(exc.kind if isinstance(exc, Stop) else "clarify", f"{s['label']}: {exc.message}") from None
            rec = records[s["id"]]
            trace.append({"step": f"{s['id']} · {s['label']}", "how": f"“{s['question']}” — {rec['model']} (keys pushed down)",
                          "result": f"{len(results[s['id']]['rows'])} rows", "ms": rec["ms"]})
        if problem := measure_problem(question, [r["plan"] for r in records.values() if r.get("plan")]):
            raise Stop("clarify", problem)
        label = lambda sid: sources[_ws(dag, sid)]["label"]  # noqa: E731
        details, acc, acc_name, plans = [], None, "", []
        if combines[0]["op"] == "union":
            started = time.perf_counter()
            order = [s["id"] for s in dag["steps"]]
            acc, detail = combine_union([results[i] for i in order], [s["label"] for s in dag["steps"]])
            details.append({"op": "union", "target": order[0], "using": None, **detail})
            trace.append({"step": "combine", "how": f"union of {len(order)} steps (Python, over the rows)",
                          "result": f"{len(acc['rows'])} rows", "ms": round((time.perf_counter() - started) * 1000)})
        for i, c in enumerate(combines if combines[0]["op"] != "union" else []):
            started = time.perf_counter()
            op, t_id, u_id = c["op"], c["target"], c["using"]
            first = i == 0
            if op == "convert":
                if first and (len(results[t_id]["rows"]) == 1 and len(results[u_id]["rows"]) != 1
                              or records[t_id].get("tool") and not records[u_id].get("tool")):
                    t_id, u_id = u_id, t_id  # the rate is the one-row system answer, whichever way the model put it
                tgt = results[t_id] if first else acc
                tplans = [records[t_id].get("plan")] if first else plans
                rec = records[u_id]
                inferred = rate["from"] if rate and rate.get("inferred") else None
                frm, to = direction(question, (rec.get("tool") or {}).get("arguments") or {}, inferred)
                r, cur = rate_of(results[u_id])
                if cur and cur != to:
                    raise Stop("clarify", f"The rate step returned {cur}, but the question converts to {to}.")
                measures = list(dict.fromkeys(m for p in tplans for m in money_measures(p, tgt["columns"])))
                measure_currency(tplans, measures, frm, strict=bool(inferred))
                combined, detail = combine_convert(tgt, r, to, measures)
                detail |= {"from": frm, "to": to}
                how = f"convert {', '.join(detail['converted'])} from {frm} to {to} at {r:g} ({label(u_id)})"
            elif op in ("join", "filter"):
                fn = combine_join if op == "join" else combine_filter
                tgt = results[t_id] if first else acc
                tname = label(t_id) if first else acc_name
                tplans = [records[t_id].get("plan")] if first else plans
                try:
                    combined, detail = fn(tgt, results[u_id], self.sie, trace, (tname, label(u_id)))
                except Stop as problem:  # the model may have the two the wrong way round: try the other way once
                    if not first:
                        raise
                    try:
                        combined, detail = fn(results[u_id], results[t_id], self.sie, trace, (label(u_id), label(t_id)))
                    except Stop:
                        raise problem from None
                    t_id, u_id = u_id, t_id
                    tname, tplans = label(t_id), [records[t_id].get("plan")]
                how = (f"{op} {tname}.{detail['key'][0]} with {label(u_id)}.{detail['key'][1]}"
                       + (f"; matched {', '.join(detail['matched'][:6])}" if detail["matched"] else ""))
            else:
                raise Stop("clarify", f"{op} can't follow another combine.")
            acc, plans = combined, tplans + [records[u_id].get("plan")]
            acc_name = f"{label(t_id) if first else acc_name} + {label(u_id)}"
            details.append({"op": op, "target": t_id if first else "result", "using": u_id, **detail})
            trace.append({"step": "combine" if len(combines) == 1 else f"combine {i + 1}", "how": how + " (Python, over the rows)",
                          "result": f"{len(combined['rows'])} rows", "ms": round((time.perf_counter() - started) * 1000)})
        rows = acc["rows"]
        withheld, scope = {}, []
        for s in dag["steps"]:
            rec = records[s["id"]]
            withheld |= {f"{s['label']} · {t}": c for t, c in (rec.get("withheld") or {}).items() if c}
            scope += [f"{s['label']}: {x}" for x in rec.get("scope") or []]
        return {"kind": "answer", "columns": acc["columns"], "rows": rows[:MAX_ROWS], "capped": len(rows) > MAX_ROWS,
                "sql": None, "combine": details[0], "combines": details,
                "steps": [records[s["id"]] for s in dag["steps"]],
                "sources": [src for s in dag["steps"] for src in records[s["id"]]["sources"]],
                "withheld": withheld, "masked": sorted({f"{records[s['id']]['label']}: {m}" for s in dag["steps"]
                                                         for m in records[s["id"]].get("masked") or []}),
                "scope": scope}

    @staticmethod
    def push_keys(plan: dict, meta: dict, candidates: list[list[str]]) -> tuple[str, list[str]] | None:
        """(grouping column, keys) when every key of one candidate list is a stored (profiled) value of one of the
        plan's grouping columns: `IN (keys)` then removes only rows the combine would drop anyway (exact values)."""
        base = plan.get("table") or ""
        for ref in plan.get("group_by") or []:
            ref = str(ref)
            table, col = (".".join(ref.split(".")[:-1]), ref.split(".")[-1]) if "." in ref else (base, ref)
            if table.count(".") == 0:
                table = next((t for t in meta.get("shared", []) if t.split(".")[-1] == table), table)
            stored = set((meta.get("values") or {}).get(table, {}).get(col) or [])
            for keys in candidates:
                if keys and len(keys) <= 500 and set(keys) <= stored:
                    return ref, keys
        return None

    def _step(self, who, s: dict, question: str, ops: set[str], dep: dict | None, fixed: dict | None,
              keys: list[list[str]] | None = None):
        if not who.can_read(s["workspace"]):
            raise Denied(403, "no_access", "You don't have access to that source.")
        w = self.svc.ws.get(s["workspace"])
        started = time.perf_counter()
        if w["kind"] == "system":
            # F25: a partner's step sees only the shared tools (fixed inputs are added by Systems.call)
            return self._system_step(who, s, self.svc.view(who, s["workspace"], w), question, dep, fixed, started)
        matching = bool(ops & {"join", "filter"})
        meta = self.svc.view(who, s["workspace"], w)["meta"]  # F25: a partner's step plans on the agreement's view only
        inner: list = []
        if fixed:
            plan, model = fixed["plan"], "the stored plan"
        else:
            from .service import withheld_message, withheld_named
            if named := withheld_named(s["question"], w["meta"], meta):  # F25: never the nearest visible column
                raise Stop("refusal", withheld_message(named))
            res = self.svc.planner.plan(s["workspace"], meta, s["question"], [], [])
            inner = res.trace
            if res.refusal:
                raise Stop("refusal", res.refusal)
            if res.clarify or res.unlock or not res.plan:
                raise Stop("clarify", f"for “{s['question']}”: {res.clarify or 'no plan'}")
            plan = dict(res.plan)
            if matching and plan.get("metrics") and not plan.get("group_by") and not plan.get("time_grain"):
                # one total can't be matched to anything: group by the column the question names as the key
                hint = key_hint(meta, question)
                if not hint:
                    raise Stop("clarify", f"“{s['question']}” gives one total, so there is nothing to match the other "
                                          "source on. Say what to group it by.")
                res = self.svc.planner.plan(s["workspace"], meta, f"{s['question']} by {hint}", [], [])
                inner += res.trace
                if res.refusal or not res.plan or not res.plan.get("group_by"):
                    raise Stop("clarify", f"for “{s['question']}”: couldn't group it by {hint}.")
                plan = dict(res.plan)
            model = next((t.get("how") for t in reversed(inner) if t.get("step") == "plan"), res.planner)
            if problem := across_years(meta, plan, question):
                raise Stop("clarify", problem)
            if matching and not ({float(plan.get("limit") or 0)} & numbers(s["question"])):
                plan["limit"] = MAX_ROWS  # every key is needed to match: the default 100-row page isn't enough
            if keys and (pushed := self.push_keys(plan, meta, keys)):
                # routes per destination is 3,000 rows; only the other step's airports are needed: exact keys, pushed down
                plan["filters"] = [*(plan.get("filters") or []), {"column": pushed[0], "op": "in", "value": pushed[1]}]
                inner.append({"step": "push down", "how": "the other step's keys as a filter (exact stored values)",
                              "result": f"{pushed[0]} in {len(pushed[1])} values"})
        from .query import compile_plan, run
        compiled = compile_plan(plan, meta, who.scopes.get(s["workspace"]))  # the person's row rules, every time
        result = self.svc._mask(s["workspace"], meta, run(self.svc.ws.url(s["workspace"]), compiled))
        if result["capped"] and matching:
            exc = Stop("clarify", f"“{s['question']}” returned more than {plan.get('limit')} rows, so LinkIQ can't match every "
                                  "key. Narrow it down (a year, a filter).")
            exc.capped = not keys  # retried once with the other step's keys pushed down
            raise exc
        rec = {"id": s["id"], "workspace": s["workspace"], "label": s["label"], "kind": w["kind"], "question": s["question"],
               "plan": plan, "sql": result["sql"], "rows": len(result["rows"]), "columns": result["columns"],
               "scope": result.get("scope") or [], "masked": result.get("masked") or [], "model": model,
               "withheld": {t: c for t, c in meta.get("pii", {}).items() if t in result["tables"]},
               "sources": [{"table": f"{s['label']} · {t}", "rows": meta.get("rows", {}).get(t)} for t in result["tables"]],
               "ms": round((time.perf_counter() - started) * 1000), "trace": inner}
        return {"columns": result["columns"], "rows": result["rows"], "masked": result.get("masked") or []}, rec

    def _system_step(self, who, s, w, question, dep, fixed, started):
        from .systems import grounded
        inner: list = []
        values = ""
        if dep is not None:  # an earlier step's values (text, dates) may be inputs here (and count as grounded)
            vals = []
            for r in dep["rows"]:
                for c in dep["columns"]:
                    v = r.get(c)
                    if c in dep.get("masked", []):
                        continue
                    if isinstance(v, (dt.datetime, dt.date)):
                        v = v.isoformat()[:10]
                    if isinstance(v, str):
                        vals.append(v)
            from .guard import screen
            safe, _ = screen(self.sie, [{"value": v} for v in dict.fromkeys(vals)][:30], inner)  # F36: before the LLM reads them
            values = ", ".join(r["value"] for r in safe if r["value"])
        frm, to = s.get("rate") or (None, None)
        if fixed:
            name, args, model = fixed["tool"]["name"], fixed["tool"]["arguments"], "the stored call"
        else:
            sub = s["question"]
            if frm and not (re.search(rf"\b{frm}\b", sub) and re.search(rf"\b{to}\b", sub)):
                sub += f" from {frm} to {to}"
            tool = latest_rate_tool(w) if frm and dep is None and re.search(r"\blatest\b", sub, re.I) else None
            if tool:  # cost: "latest exchange rate from USD to EUR" needs no model to pick the tool
                p = {"kind": "call", "tool": tool, "arguments": {}}
                inner.append({"step": "plan", "how": "rule: the one latest-rate tool (no model call)", "result": tool["name"]})
            else:
                p = self.svc.systems.plan(w, sub + (f" (values: {values})" if values else ""), inner)
            if p["kind"] != "call":
                raise Stop("clarify", f"for “{s['question']}”: {p.get('message') or 'no tool fits'}")
            name, args = p["tool"]["name"], dict(p["arguments"])
            props = (p["tool"].get("input_schema") or {}).get("properties") or {}
            if frm:  # the currencies are settled from the question (or the column names): they fill the rate inputs
                for k, spec in props.items():
                    if FROM_ARG.match(k):
                        args[k] = frm
                    elif TO_ARG.match(k):
                        args[k] = [to] if (spec or {}).get("type") == "array" else to
                inner.append({"step": "currency", "how": "rate inputs set from the settled currencies", "result": f"{frm} → {to}"})
            ground = f"{question} {values}" + (f" from {frm} to {to}" if frm else "")
            loose = [k for k, v in args.items() if not grounded(v, ground, props.get(k))]
            if loose:  # grounded in the sub-question isn't enough: the person's own question must say it
                raise Stop("clarify", f"{', '.join(loose)} for {p['tool']['title']} isn't in your question, so LinkIQ won't guess it.")
            model = next((t.get("how") for t in reversed(inner) if t.get("step") == "plan"), "tool")
        result = self.svc.systems.call(who, s["workspace"], name, args)  # read-only only: unconfirmed writes refuse
        rec = {"id": s["id"], "workspace": s["workspace"], "label": s["label"], "kind": "system", "question": s["question"],
               "tool": result["tool"], "call": result["call"], "rows": len(result["rows"]), "columns": result["columns"],
               "masked": result.get("masked") or [], "model": model,
               "withheld": {result["tool"]["title"]: result["withheld_columns"]} if result["withheld_columns"] else {},
               "sources": [{"table": f"{s['label']} · {result['tool']['title']}", "rows": None}],
               "ms": round((time.perf_counter() - started) * 1000), "trace": inner}
        return {"columns": result["columns"], "rows": result["rows"], "masked": result.get("masked") or []}, rec

    # export: the same steps again, under the person's access today --------------------------------------------------
    def rerun(self, who, stored: dict) -> dict:
        dag = stored["dag"]
        sources = {}
        for s in dag["steps"]:
            if not who.can_read(s["workspace"]):
                raise Denied(403, "no_access", f"You no longer have access to {s['label']}.")
            sources[s["workspace"]] = self.svc.ws.get(s["workspace"])
        fixed = {r["id"]: r for r in stored.get("steps") or []}  # plans compiled again: today's row rules apply
        try:
            return self.execute(who, dag, stored.get("interpreted") or stored["question"], sources, [], fixed)
        except Stop as stop:
            raise Denied(409, "changed", f"This answer can't be recomputed now: {stop.message}") from None


def _ws(dag: dict, sid: str) -> str:
    return next(s["workspace"] for s in dag["steps"] if s["id"] == sid)
