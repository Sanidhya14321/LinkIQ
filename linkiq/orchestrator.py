"""One answer from several sources (F26): split a question that spans databases, datasets and company systems into a
small DAG of checked steps, run them, and combine the rows in Python.

    "Northwind revenue by ship country converted from USD to EUR at the latest ECB rate"
      s1  Northwind            "revenue by ship country"               planner -> plan -> query.compile_plan (row rules)
      s2  ECB exchange rates   "latest exchange rate from USD to EUR"  systems.plan -> read-only tool, grounded inputs
      combine: convert s1 by s2  (money measures x the one rate, direction checked against the question)

When it runs: ask everything (F19) hands a question here first when it names two or more sources ("World Bank",
"Northwind", "ECB"), or names one and has words that only another source knows. The small LLM on SIE proposes the steps
as a tool call; LinkIQ then validates them strictly and owns everything after that:
  * a step names a source the person can read, and its sub-question uses only words from the question or from that
    source's own schema (tables, columns, tool names): the model can't add a filter, a year or a country;
  * every content word of the question lands in some step, and every step is needed: no part is dropped;
  * the combine comes from a fixed set (`convert`, `join`, `filter`, `union`) and its keys, measures and rate are found
    by code from the rows, not by the model;
  * each database step is planned by the normal planner and compiled by `query.compile_plan` with the person's row
    rules (models never write SQL); personal columns are withheld and masked columns masked as in any answer;
  * each system step goes through `systems.plan` (only read-only tools; every input must come from the question, or
    from an earlier step's rows when the step names one with `after`);
  * key values that differ between sources ("USA" / "United States", "Venezuela" / "Venezuela, RB") are matched by
    rules, then by SIE encode (mutual best match above a high threshold); every mapping is shown.
Anything that can't be placed, grounded or matched ends in a question back (or a refusal), never a partial answer.
Independent steps run in parallel. Each step is a `trace` entry with the model that planned it and its time.
"""
from __future__ import annotations

import contextvars
import re
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np

from .auth import Denied

OPS = ("convert", "join", "filter", "union")
MAX_STEPS = 4
MAX_ROWS = 1000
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
         "payment", "paid", "value", "turnover", "earning", "billing", "fee", "salary", "budget", "gdp", "invoice"}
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
        if any(f" {p} " in ql or f" {p}s " in ql for p in phrases) or acronym:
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


# --- the plan the model proposes, checked ------------------------------------------------------------------------------
def tools_for(labels: list[str]) -> list[dict]:
    return [
        {"name": "plan_steps", "description": "Answer the question with one step per source, then combine the steps.",
         "parameters": {"type": "object", "properties": {
             "steps": {"type": "array", "minItems": 2, "maxItems": MAX_STEPS, "items": {"type": "object", "properties": {
                 "id": {"type": "string", "description": "s1, s2, ..."},
                 "source": {"type": "string", "enum": labels},
                 "question": {"type": "string", "description": "a short question for this one source, in words from the user's question"},
                 "after": {"type": "string", "description": "optional: id of an earlier step whose values this step needs"}},
                 "required": ["id", "source", "question"]}},
             "combine": {"type": "string", "enum": list(OPS),
                         "description": "convert: multiply money amounts of `target` by the exchange rate from `using`; "
                                        "join: put the columns of `using` next to the rows of `target` on a shared key; "
                                        "filter: keep the rows of `target` whose key appears in `using`; "
                                        "union: stack the rows of every step"},
             "target": {"type": "string", "description": "id of the step whose rows are kept"},
             "using": {"type": "string", "description": "id of the other step"}},
             "required": ["steps", "combine", "target"]}},
        {"name": "one_source", "description": "One source can answer the whole question on its own.",
         "parameters": {"type": "object", "properties": {"source": {"type": "string", "enum": labels}}, "required": ["source"]}},
    ]


def validate(dag, question: str, sources: dict[str, dict]) -> tuple[dict | None, list[str]]:
    """The model's proposal, checked: (clean DAG, []) or (None, problems). Pure: no I/O."""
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
    ids = {s["id"] for s in steps}
    op = dag.get("combine")
    if op not in OPS:
        return None, [f"combine {op!r} isn't one of {', '.join(OPS)}"]
    target, using = str(dag.get("target") or ""), str(dag.get("using") or "")
    if op == "union":
        if any(s["after"] for s in steps):
            return None, ["union steps can't depend on each other"]
        target, using = steps[0]["id"], None
    else:
        if len(steps) != 2:
            return None, [f"{op} combines exactly two steps"]
        if target not in ids:
            target = steps[0]["id"]
        using = using if using in ids and using != target else next(s["id"] for s in steps if s["id"] != target)
        for s in steps:
            if s["after"] and (s["after"] not in ids or s["after"] == s["id"]):
                return None, [f"{s['id']} waits for an unknown step"]
        if all(s["after"] for s in steps):
            return None, ["the steps wait for each other"]
    qw, qn = words(question), numbers(question)
    for s in steps:  # a sub-question says nothing the question doesn't (or the source's own names for things)
        extra = words(s["question"]) - qw - schema_words(sources[s["workspace"]]) - ASKING
        nums = numbers(s["question"]) - qn
        if extra or nums:
            problems.append(f"{s['id']} adds {', '.join(sorted(extra | {fmt_num(n) for n in nums}))}, which the question doesn't say")
    used_labels = set().union(*(label_words(s["label"]) for s in steps))
    named_ws = set(named(question, sources))
    covered = set().union(*(words(s["question"]) for s in steps))
    if covered & (COUNTING | {"total"}):  # "number of orders" asked as "how many" or "total orders": the plan's
        covered |= COUNTING               # operation is checked after planning (measure_ops)
    left = qw - GLUE - used_labels - covered - {w for s in steps for w in label_words(sources[s["workspace"]]["label"])}
    left |= {fmt_num(n) for n in qn - set().union(*(numbers(s["question"]) for s in steps))}
    if left:
        problems.append(f"no step covers {', '.join(sorted(left))}")
    for s in steps:  # every step is needed: its source is named, or it carries words no other step does
        others = set().union(*(words(o["question"]) for o in steps if o is not s))
        if s["workspace"] not in named_ws and not ((words(s["question"]) & qw) - others - GLUE):
            problems.append(f"{s['id']} ({s['label']}) isn't needed for the question")
    for name in [n for n in named_ws if sources[n]["label"] not in {s["label"] for s in steps}]:
        problems.append(f"the question names {sources[name]['label']}, but no step asks it")
    if problems:
        return None, problems
    return {"steps": steps, "combine": op, "target": target, "using": using}, []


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


def direction(question: str, args: dict) -> tuple[str, str]:
    """(from, to) currencies of a rate call, both stated in the question in that direction ("from USD to EUR",
    "USD into EUR"); else ask back. A default the question doesn't say (base=EUR) never decides a conversion."""
    frm = next((v for k, v in args.items() if FROM_ARG.match(k)), None)
    to = next((v for k, v in args.items() if TO_ARG.match(k)), None)
    if isinstance(to, list):
        to = to[0] if len(to) == 1 else None
    if not isinstance(frm, str) or not isinstance(to, str):
        raise Stop("clarify", "Say which currency the amounts are in and which to convert to, for example "
                              "“converted from USD to EUR”.")
    q, f, t = question.lower(), re.escape(frm.lower()), re.escape(to.lower())
    if re.search(rf"\bfrom\s+{f}\b", q) and re.search(rf"\b(to|into|in)\s+{t}\b", q) or re.search(rf"\b{f}\s+(to|into|in)\s+{t}\b", q):
        return frm.upper(), to.upper()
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


# --- the service side --------------------------------------------------------------------------------------------------
class Orchestrator:
    def __init__(self, service):
        self.svc, self.sie = service, service.sie

    # which sources a question spans --------------------------------------------------------------------------------
    def spans(self, question: str, sources: dict[str, dict]) -> tuple[list[str], bool]:
        """(candidate sources, strong). Strong: the question names two or more sources. Weak: it names one, and has
        content words only another source's card has. Otherwise ([], False): one source is enough."""
        from .router import card
        from .router import words as rwords
        hits = named(question, sources)
        if len(hits) >= 2:
            return hits[:MAX_STEPS], True
        if len(hits) == 1:
            q = rwords(question) - GLUE - {w for i in sources.values() for w in rwords(i["label"])}
            own = rwords(card(sources[hits[0]]))
            rest = q - own
            extra = {ws: rest & rwords(card(info)) for ws, info in sources.items() if ws != hits[0]}
            more = sorted((ws for ws in extra if extra[ws]), key=lambda w: -len(extra[w]))
            if rest and more:
                return [hits[0]] + more[:MAX_STEPS - 1], False
        return [], False

    def decompose(self, question: str, cands: list[str], sources: dict[str, dict], trace: list,
                  problems: list[str] | None = None) -> dict | None:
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
                  "country in 2019”, combine filter, target s2, using s1. If one source can answer everything, call one_source.")
        started = time.perf_counter()
        user = question if not problems else (f"{question}\n\nA first split was rejected: {'; '.join(problems)[:300]}. "
                                              "Split it again, keeping the question's own words in the steps.")
        out = self.sie.chat_tool(system, user, tools_for(labels), max_tokens=500)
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
        trace.append({"step": "decompose", "how": f"small LLM on SIE ({model})", "ms": ms,
                      "result": f"{len(args.get('steps') or [])} steps, {args.get('combine')}: " + "; ".join(
                          f"{s.get('id')} {s.get('source')}: “{s.get('question')}”" for s in (args.get("steps") or [])
                          if isinstance(s, dict))})
        return args

    # the whole question ---------------------------------------------------------------------------------------------
    def answer(self, who, question: str, sources: dict[str, dict], guard_step: dict) -> dict | None:
        """An answer, a question back or a refusal for a cross-source question; None when it isn't one (ask everything
        then routes it to one source as before)."""
        cands, strong = self.spans(question, sources)
        if not cands:
            return None
        started = time.perf_counter()
        trace = [guard_step, {"step": "orchestrate", "how": "names " + (" and ".join(sources[w]["label"] for w in cands)
                                                                          if strong else sources[cands[0]]["label"]
                                                                          + "; other sources know some of its words"),
                              "result": "spans several sources" if strong else "may span several sources"}]
        from .planner import PERSONAL_ASK, WRITE
        if WRITE.search(question):
            return self._finish(who, question, trace, started, None, kind="refusal",
                                message="LinkIQ only reads data: it can't delete, update or insert rows.")
        if m := PERSONAL_ASK.search(question):
            return self._finish(who, question, trace, started, None, kind="refusal",
                                message=f"{m.group(1).capitalize()} is personal data, so LinkIQ withholds it from every answer.")
        proposal = self.decompose(question, cands, sources, trace)
        dag, problems = validate(counted(proposal, question), question, sources) if proposal else (None, ["no plan"])
        if proposal and not dag:  # one more try, told what was wrong (as the planner does with its LLM)
            trace.append({"step": "validate", "how": "sources, grounding, coverage", "result": "; ".join(problems)[:400]})
            again = self.decompose(question, cands, sources, trace, problems)
            if again:
                proposal = again
                dag, problems = validate(counted(again, question), question, sources)
        if not dag:
            if proposal:
                trace.append({"step": "validate", "how": "sources, grounding, coverage", "result": "; ".join(problems)[:400]})
            if not strong:
                return None  # a weak hint and no valid plan: one source it is (ask everything routes it)
            labels = " and ".join(sources[w]["label"] for w in cands)
            msg = (f"This needs {labels} together, and LinkIQ couldn't split it into steps it can check"
                   + (f" ({problems[0]})" if proposal and problems else "")
                   + ". Ask each source on its own, or say how to combine them, for example "
                     "“… converted from USD to EUR at the latest rate” or “… of the countries in …”.")
            from .router import describe_choices
            return self._finish(who, question, trace, started, None, kind="clarify", message=msg,
                                sources=describe_choices(cands, sources))
        trace.append({"step": "validate", "how": "sources, grounding, coverage, fixed combine", "result":
                      f"ok: {dag['combine']} " + ", ".join(f"{s['id']} {s['label']}" for s in dag["steps"])})
        try:
            out = self.execute(who, dag, question, sources, trace)
        except Stop as stop:
            return self._finish(who, question, trace, started, dag, kind=stop.kind, message=stop.message)
        except Denied as exc:
            kind = "refusal" if exc.code in ("personal_data", "no_access", "read_only_token") else "clarify"
            return self._finish(who, question, trace, started, dag, kind=kind, message=exc.message)
        return self._finish(who, question, trace, started, dag, **out)

    def _finish(self, who, question: str, trace: list, started: float, dag: dict | None, **out) -> dict:
        steps = (dag or {}).get("steps") or []
        home = next((s["workspace"] for s in steps if s["kind"] != "system"), steps[0]["workspace"] if steps else None)
        res = {"question": question, "interpreted": None, "trace": trace, "planner": "orchestrator", **out}
        if dag:
            res |= {"workspace": home, "workspace_label": " + ".join(dict.fromkeys(s["label"] for s in steps)),
                    "dag": {"steps": [{k: s[k] for k in ("id", "workspace", "label", "kind", "question", "after")} for s in steps],
                            "combine": dag["combine"], "target": dag["target"], "using": dag["using"]}}
        res["ms"] = round((time.perf_counter() - started) * 1000)
        if home:
            res["conversation"] = self.svc._save_turn(who, home, None, question, res)
        self.svc.store.audit(home, who.id, "ask_all", res["kind"], question=question[:200], planner="orchestrator",
                             steps=len(steps), rows=len(res.get("rows", [])), ms=res["ms"], via=who.via)
        return res

    # running the steps ----------------------------------------------------------------------------------------------
    def execute(self, who, dag: dict, question: str, sources: dict[str, dict], trace: list, fixed: dict | None = None) -> dict:
        """Run every step (independent ones in parallel), then the combine. `fixed`: stored plans and tool calls per
        step id, to re-run an answer exactly (export) without any model."""
        results: dict[str, dict] = {}
        records: dict[str, dict] = {}
        op = dag["combine"]
        for wave in levels(dag["steps"]):
            jobs = []
            with ThreadPoolExecutor(max(1, len(wave))) as pool:
                for s in wave:
                    dep = results.get(s["after"]) if s.get("after") else None
                    ctx = contextvars.copy_context()
                    jobs.append((s, pool.submit(ctx.run, self._step, who, s, question, op, dag, dep, (fixed or {}).get(s["id"]))))
                failures = []
                for s, job in jobs:
                    try:
                        results[s["id"]], records[s["id"]] = job.result()
                    except (Stop, Denied) as exc:
                        failures.append((s, exc))
            for s, exc in failures:
                trace.append({"step": f"{s['id']} · {s['label']}", "how": f"“{s['question']}”", "result": f"stopped: {exc.message}"})
            if failures:
                s, exc = failures[0]
                if isinstance(exc, Denied) and exc.code == "personal_data":
                    raise Stop("refusal", exc.message)
                raise Stop(exc.kind if isinstance(exc, Stop) else "clarify", f"{s['label']}: {exc.message}")
            for s in wave:
                rec = records[s["id"]]
                trace.append({"step": f"{s['id']} · {s['label']}", "how": f"“{s['question']}” — {rec['model']}",
                              "result": f"{len(results[s['id']]['rows'])} rows" + (f" · {rec['call']}" if rec.get("call") else ""),
                              "ms": rec["ms"]})
        if problem := measure_problem(question, [r["plan"] for r in records.values() if r.get("plan")]):
            raise Stop("clarify", problem)
        started = time.perf_counter()
        target, using = dag["target"], dag["using"]
        names = lambda a, b: (sources[_ws(dag, a)]["label"], sources[_ws(dag, b)]["label"])  # noqa: E731
        if op == "convert":
            if len(results[target]["rows"]) == 1 and len(results[using]["rows"]) != 1 or \
                    records[target].get("tool") and not records[using].get("tool"):
                target, using = using, target  # the rate is the one-row system answer, whichever way the model put it
            rec = records[using]
            frm, to = direction(question, (rec.get("tool") or {}).get("arguments") or {})
            rate, cur = rate_of(results[using])
            if cur and cur != to:
                raise Stop("clarify", f"The rate step returned {cur}, but the question converts to {to}.")
            combined, detail = combine_convert(results[target], rate, to, money_measures(records[target].get("plan"),
                                                                                         results[target]["columns"]))
            detail |= {"from": frm, "to": to}
            how = f"convert {', '.join(detail['converted'])} from {frm} to {to} at {rate:g} ({sources[_ws(dag, using)]['label']})"
        elif op in ("join", "filter"):
            fn = combine_join if op == "join" else combine_filter
            try:
                combined, detail = fn(results[target], results[using], self.sie, trace, names(target, using))
            except Stop as first:  # the model may have the two the wrong way round: try the other way once
                try:
                    combined, detail = fn(results[using], results[target], self.sie, trace, names(using, target))
                except Stop:
                    raise first from None
                target, using = using, target
            how = (f"{op} {sources[_ws(dag, target)]['label']}.{detail['key'][0]} with "
                   f"{sources[_ws(dag, using)]['label']}.{detail['key'][1]}"
                   + (f"; matched {', '.join(detail['matched'][:6])}" if detail["matched"] else ""))
        else:
            order = [s["id"] for s in dag["steps"]]
            combined, detail = combine_union([results[i] for i in order], [s["label"] for s in dag["steps"]])
            how = f"union of {len(order)} steps"
        trace.append({"step": "combine", "how": how + " (Python, over the rows)", "result": f"{len(combined['rows'])} rows",
                      "ms": round((time.perf_counter() - started) * 1000)})
        rows = combined["rows"]
        withheld, scope = {}, []
        for s in dag["steps"]:
            rec = records[s["id"]]
            withheld |= {f"{s['label']} · {t}": c for t, c in (rec.get("withheld") or {}).items() if c}
            scope += [f"{s['label']}: {x}" for x in rec.get("scope") or []]
        return {"kind": "answer", "columns": combined["columns"], "rows": rows[:MAX_ROWS], "capped": len(rows) > MAX_ROWS,
                "sql": None, "combine": {"op": op, "target": target, "using": using, **detail},
                "steps": [records[s["id"]] for s in dag["steps"]],
                "sources": [src for s in dag["steps"] for src in records[s["id"]]["sources"]],
                "withheld": withheld, "masked": sorted({f"{records[s['id']]['label']}: {m}" for s in dag["steps"]
                                                         for m in records[s["id"]].get("masked") or []}),
                "scope": scope}

    def _step(self, who, s: dict, question: str, op: str, dag: dict, dep: dict | None, fixed: dict | None):
        if not who.can_read(s["workspace"]):
            raise Denied(403, "no_access", "You don't have access to that source.")
        w = self.svc.ws.get(s["workspace"])
        started = time.perf_counter()
        if w["kind"] == "system":
            # F25: a partner's step sees only the shared tools (fixed inputs are added by Systems.call)
            return self._system_step(who, s, self.svc.view(who, s["workspace"], w), question, op, dep, fixed, started)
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
            if op in ("join", "filter") and plan.get("metrics") and not plan.get("group_by") and not plan.get("time_grain"):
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
            if op in ("join", "filter") and not ({float(plan.get("limit") or 0)} & numbers(s["question"])):
                plan["limit"] = MAX_ROWS  # every key is needed to match: the default 100-row page isn't enough
        from .query import compile_plan, run
        compiled = compile_plan(plan, meta, who.scopes.get(s["workspace"]))  # the person's row rules, every time
        result = self.svc._mask(s["workspace"], meta, run(self.svc.ws.url(s["workspace"]), compiled))
        if result["capped"] and op in ("join", "filter"):
            raise Stop("clarify", f"“{s['question']}” returned more than {plan.get('limit')} rows, so LinkIQ can't match every "
                                  "key. Narrow it down (a year, a filter).")
        rec = {"id": s["id"], "workspace": s["workspace"], "label": s["label"], "kind": w["kind"], "question": s["question"],
               "plan": plan, "sql": result["sql"], "rows": len(result["rows"]), "columns": result["columns"],
               "scope": result.get("scope") or [], "masked": result.get("masked") or [], "model": model,
               "withheld": {t: c for t, c in meta.get("pii", {}).items() if t in result["tables"]},
               "sources": [{"table": f"{s['label']} · {t}", "rows": meta.get("rows", {}).get(t)} for t in result["tables"]],
               "ms": round((time.perf_counter() - started) * 1000), "trace": inner}
        return {"columns": result["columns"], "rows": result["rows"], "masked": result.get("masked") or []}, rec

    def _system_step(self, who, s, w, question, op, dep, fixed, started):
        from .systems import grounded
        inner: list = []
        values = ""
        if dep is not None:  # an earlier step's values may be inputs here (and count as grounded)
            vals = list(dict.fromkeys(str(r[c]) for r in dep["rows"] for c in dep["columns"]
                                      if isinstance(r.get(c), str) and c not in dep.get("masked", [])))[:30]
            values = ", ".join(vals)
        if fixed:
            name, args, model = fixed["tool"]["name"], fixed["tool"]["arguments"], "the stored call"
        else:
            p = self.svc.systems.plan(w, s["question"] + (f" (values: {values})" if values else ""), inner)
            if p["kind"] != "call":
                raise Stop("clarify", f"for “{s['question']}”: {p.get('message') or 'no tool fits'}")
            name, args = p["tool"]["name"], p["arguments"]
            props = (p["tool"].get("input_schema") or {}).get("properties") or {}
            loose = [k for k, v in args.items() if not grounded(v, f"{question} {values}", props.get(k))]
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
            return self.execute(who, dag, stored["question"], sources, [], fixed)
        except Stop as stop:
            raise Denied(409, "changed", f"This answer can't be recomputed now: {stop.message}") from None


def _ws(dag: dict, sid: str) -> str:
    return next(s["workspace"] for s in dag["steps"] if s["id"] == sid)
