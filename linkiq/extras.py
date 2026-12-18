"""Smaller Superlinked SIE features that sit around the core Ask loop.

F9  join_suggestions: which columns of two tables line up, by exact overlap and by meaning (encode), with value pairs.
F11 insights:         what people ask, clustered by meaning (encode), with how often each group was answered.
F12 verified_insight: a one-line takeaway from the small LLM, kept only if every number in it is in the result rows.
F13 translate:        a question in another language, read with the multilingual model and put into English by the LLM.
F16 find_columns / match_values: column and value lookup by meaning, for MCP clients.
"""
from __future__ import annotations

import json
import re

import numpy as np
import psycopg
from psycopg import sql as S

from .query import is_sqlite, lite_distinct

NUMBER = re.compile(r"-?\d[\d,]*(?:\.\d+)?")


# --- F9 ---------------------------------------------------------------------------------------------------------------
def _distinct(url: str, table: str, column: str, n: int = 300) -> list[str]:
    if is_sqlite(url):
        return lite_distinct(url, table, column, n)
    schema, name = table.split(".", 1)
    with psycopg.connect(url, connect_timeout=8) as conn:
        conn.execute("SET TRANSACTION READ ONLY")
        conn.execute("SET LOCAL statement_timeout = 10000")
        rows = conn.execute(S.SQL("SELECT DISTINCT {}::text FROM {}.{} WHERE {} IS NOT NULL LIMIT {}").format(
            S.Identifier(column), S.Identifier(schema), S.Identifier(name), S.Identifier(column), S.Literal(n))).fetchall()
    return [r[0] for r in rows if r[0] and r[0].strip()]


def join_suggestions(sie, a: dict, b: dict) -> list[dict]:
    """a/b: {"url", "table", "columns": [(name, type)], "pii": [...]}. Best column pairs first."""
    texty = lambda side: [c for c, k in side["columns"] if c not in side["pii"] and
                          (k in ("text", "character varying") or c.endswith("_id") or c == "id")]
    va = {c: _distinct(a["url"], a["table"], c) for c in texty(a)}
    vb = {c: _distinct(b["url"], b["table"], c) for c in texty(b)}
    out = []
    for ca, xa in va.items():
        for cb, xb in vb.items():
            if not xa or not xb:
                continue
            exact = len({x.lower() for x in xa} & {y.lower() for y in xb})
            share = exact / min(len(xa), len(xb))
            pairs, sem = [], 0.0
            if share < 0.9 and sie and sie.ready() and not (ca.endswith("_id") and cb.endswith("_id")):
                ea = sie.safe(sie.encode, xa[:150], is_query=False)
                eb = sie.safe(sie.encode, xb[:150], is_query=False)
                if ea is not None and eb is not None:
                    sims = ea @ eb.T
                    best = sims.argmax(axis=1)
                    hits = [(xa[i], xb[j], float(sims[i, j])) for i, j in enumerate(best) if sims[i, j] >= 0.8]
                    sem = len(hits) / min(len(xa[:150]), len(xb[:150]))
                    pairs = [{"left": l, "right": r, "similarity": round(s, 2)} for l, r, s in hits
                             if l.lower() != r.lower()][:10]
            score = max(share, sem)
            if score >= 0.2:
                out.append({"left": ca, "right": cb, "exact_share": round(share, 2), "meaning_share": round(sem, 2),
                            "score": round(score, 2), "map": pairs,
                            "how": "exact values" if share >= sem else "values matched by meaning (SIE encode)"})
    return sorted(out, key=lambda x: -x["score"])[:5]


# --- F11 --------------------------------------------------------------------------------------------------------------
def insights(sie, turns: list[dict], k: int | None = None) -> dict:
    """turns: [{"question", "kind"}]. Groups of similar questions, biggest first."""
    qs = [t for t in turns if t["question"].strip()]
    if len(qs) < 2:
        return {"groups": [], "questions": len(qs)}
    vecs = sie.encode([t["question"] for t in qs], is_query=True)
    # greedy grouping by meaning: a question joins the first group whose centre is within reach
    groups: list[dict] = []
    for i, v in enumerate(vecs):
        best = max(groups, key=lambda g: float(g["centre"] @ v), default=None)
        if best is not None and float(best["centre"] @ v) >= 0.7:
            best["members"].append(i)
            c = vecs[best["members"]].mean(axis=0)
            best["centre"] = c / (np.linalg.norm(c) or 1)
        else:
            groups.append({"members": [i], "centre": v})
    out = []
    for g in sorted(groups, key=lambda g: -len(g["members"]))[: k or 8]:
        members = [qs[i] for i in g["members"]]
        label = max(members, key=lambda t: float(vecs[qs.index(t)] @ g["centre"]))["question"]
        answered = sum(t["kind"] == "answer" for t in members)
        out.append({"label": label, "count": len(members), "answered": answered,
                    "examples": list(dict.fromkeys(t["question"] for t in members))[:4]})
    return {"groups": out, "questions": len(qs), "how": "questions embedded with SIE encode, grouped by cosine ≥ 0.7"}


# --- F12 --------------------------------------------------------------------------------------------------------------
def _numbers(text: str) -> set[float]:
    return {float(x.replace(",", "")) for x in NUMBER.findall(text)}


def verified_insight(sie, question: str, rows: list[dict], trace: list | None = None) -> dict | None:
    from .guard import kept_note, screen
    if not rows or not sie.gen_ready():
        return None
    trace = [] if trace is None else trace
    shown, flags = screen(sie, rows[:20], trace)  # F36: flagged or unscreened text never reaches the model
    guarded = {"guard": {"flags": flags, "note": kept_note(flags)}} if flags else {}
    data = json.dumps(shown, default=str)
    allowed = set()
    for r in shown:
        for v in r.values():
            if isinstance(v, (int, float)):
                allowed |= {round(float(v), 2), round(float(v), 1), round(float(v)), float(v)}
            elif isinstance(v, str):
                allowed |= _numbers(v)
    allowed |= _numbers(question) | {float(len(rows)), float(len(shown))}
    for attempt in range(2):
        text = sie.chat_text("Write one short sentence with the most useful takeaway from these query results. "
                             "Copy numbers exactly as they appear; do not compute new ones (no percentages, no sums).",
                             f"Question: {question}\nResults: {data}", max_tokens=80)
        if not text:
            return None
        text = text.strip().split("\n")[0]
        bad = [n for n in _numbers(text) if not any(abs(n - a) < 0.006 for a in allowed)]
        if not bad:
            return {"text": text, "verified": True, "how": "small LLM on SIE; every number checked against the rows", **guarded}
    return {"text": None, "verified": False, "dropped": f"numbers not in the result: {bad[:3]}", **guarded}


# --- F13 --------------------------------------------------------------------------------------------------------------
ENGLISH = set("the a an of by in for to what which how many much is are show me list top total average per each and with "
              "from count number most least revenue sales about there have has do does was were me give tell all their it on at as be "
              "can i you each every year month day week quarter country city customers tracks only than more less who when where "
              "why this that these those last first top bottom best worst highest lowest sum avg mean median by".split())


SWAPS = [["year", "quarter", "month", "week", "day"], ["country", "city", "state"], ["genre", "gender"],
         ["yearly", "quarterly", "monthly", "weekly", "daily"],
         # money words: a translator may write "payout" for "ingresos"/"राजस्व", which names a different measure
         ["revenue", "income", "sales", "payout", "payouts", "earnings"]]


def looks_english(text: str, known: set[str] = frozenset()) -> bool:
    """English, or names from the data. `known`: lowercase words of the workspace's values."""
    if known:
        # drop only accented name words found in the data ("Antônio", "São"): plain words stay and are judged
        text = " ".join(w for w in re.findall(r"\S+", text)
                        if w.isascii() or re.sub(r"\W", "", w.lower()) not in known) or "data"
    if re.search(r"[^\x00-\x7F]", re.sub(r"[’‘“”–—…]", "", text)) and not re.fullmatch(r"[\w\s'?.,!-]+", text, re.A):
        # letters outside ASCII (ñ, é, Devanagari ...): English only if most words are English words
        words = re.findall(r"\w+", text.lower())
        return bool(words) and sum(w in ENGLISH for w in words) / len(words) >= 0.5
    words = re.findall(r"[a-zA-Z']+", text.lower())
    if not words or any(ord(ch) > 0x24F for ch in text):
        return not words and not any(ord(ch) > 0x24F for ch in text)
    return sum(w in ENGLISH for w in words) / len(words) >= 0.25 or len(words) <= 1 and text.isascii()


def translate(sie, text: str, glossary: list[str], schema_words: list[str] = (), known: set[str] = frozenset()) -> dict | None:
    """English version of a question. Names from the data (glossary) are kept as written."""
    if looks_english(text, known) or not sie.gen_ready():
        return None
    # the multilingual embedder confirms which data names the question refers to, across languages
    names = []
    vecs = sie.safe(sie.encode, [text] + glossary[:400], is_query=None, model=sie.models["multilingual"])
    if vecs is not None and len(glossary):
        sims = vecs[1:] @ vecs[0]
        names = [glossary[i] for i in np.argsort(-sims)[:6] if sims[i] >= 0.6]
    out = sie.chat_text("Translate the user's data question into plain English. Output only the question. "
                        "Keep proper names, numbers and years exactly. The database has these tables and columns: "
                        + ", ".join(schema_words[:60]) + ". Prefer those words (e.g. a music genre is 'genre', not 'gender'). "
                        + ("Data values that may be meant: " + ", ".join(names) if names else ""),
                        text, max_tokens=60)
    if not out:
        return None
    english = out.strip().strip('"').split("\n")[0]
    if not looks_english(english, known):
        return {"english": None, "names": names, "how": "translation failed"}
    # small models swap near-synonyms ("year" -> "quarter"): try each alternative and keep the one the
    # multilingual embedder finds closest to the original question
    variants = [english]
    for group in SWAPS:  # every combination: "payouts by gender" needs both words swapped at once
        hit = next((w for w in group if re.search(rf"\b{w}\b", english, re.I)), None)
        if hit:
            variants = [re.sub(rf"\b{hit}\b", alt, v, flags=re.I) for v in variants for alt in group][:120]
    picked = english
    if len(variants) > 1:
        vecs = sie.safe(sie.encode, [text] + variants, model=sie.models["multilingual"])
        if vecs is not None:
            picked = variants[int(np.argmax(vecs[1:] @ vecs[0]))]
    return {"english": picked, "names": names, "checked": picked != english and english,
            "how": f"{sie.models['llm']} translates; {sie.models['multilingual']} checks the wording against the original"}


# --- F16 --------------------------------------------------------------------------------------------------------------
def find_columns(sie, meta: dict, text: str, k: int = 8) -> list[dict]:
    docs, refs = [], []
    for t in meta["shared"]:
        for c in meta["tables"][t]:
            if c["name"] in meta["pii"].get(t, []):
                continue
            typ = meta.get("types", {}).get(t, {}).get(c["name"], {}).get("type", "")
            docs.append(f"{t.split('.')[-1].replace('_', ' ')} {c['name'].replace('_', ' ')} {typ}".strip())
            refs.append({"table": t, "column": c["name"], "type": c["type"], "means": typ or None})
    if not docs:
        return []
    vecs = np.vstack([sie.encode(docs[i:i + 256], is_query=False) for i in range(0, len(docs), 256)])
    q = sie.encode([text], is_query=True)[0]
    sims = vecs @ q
    return [refs[i] | {"score": round(float(sims[i]), 3)} for i in np.argsort(-sims)[:k]]


def match_values(sie, meta: dict, text: str, k: int = 8) -> list[dict]:
    from .workspaces import hidden
    items = [(t, c, v) for t, cols in meta.get("values", {}).items() for c, vals in cols.items()
             if c not in hidden(meta, t) for v in vals]
    if not items:
        return []
    exact = [i for i in items if i[2].lower() == text.lower()]
    items = items[:3000]
    vecs = np.vstack([sie.encode([v for _, _, v in items[i:i + 256]], is_query=False) for i in range(0, len(items), 256)])
    q = sie.encode([text], is_query=True)[0]
    sims = vecs @ q
    ranked = [items[i] + (float(sims[i]),) for i in np.argsort(-sims)[:k]]
    seen, out = set(), []
    for t, c, v, *s in [e + (1.0,) for e in exact] + ranked:
        if (t, c, v) not in seen:
            seen.add((t, c, v))
            out.append({"table": t, "column": c, "value": v, "score": round(s[0], 3)})
    return out[:k]
