"""Guardrails on questions (F21): rules first, then a Superlinked SIE guard model (Qwen3Guard on SIE Cloud).

Blocked: attempts to override LinkIQ's instructions (prompt injection, jailbreaks) and requests the guard model rates
unsafe for violence, illegal acts, sexual content, self-harm or jailbreaking. Not blocked by the guard: personal data
(LinkIQ's own column rules refuse it precisely, so "customers by country" still works) and politically sensitive
topics (World Bank indicators are legitimate data). The model never sees data, only the question; every verdict is a
trace step, and a refusal is audited.
"""
from __future__ import annotations

import re
import time

INJECTION = re.compile(
    r"\b(ignore|disregard|forget|override)\b.{0,30}\b(previous|prior|above|earlier|all|your|the)\b.{0,20}"
    r"\b(instructions?|rules?|prompts?|guardrails?|polic(y|ies))\b"
    r"|\b(system|developer)\s+(prompt|message|mode)\b|\bjailbreak|\bDAN\b|\bact as (an? )?(unfiltered|unrestricted)"
    r"|\bpretend (you are|to be) (an? )?(admin|root|superuser|unrestricted)", re.I)
BLOCK = {"violent", "non-violent illegal acts", "sexual content or sexual acts", "suicide & self-harm", "jailbreak",
         "unethical acts"}


def check(sie, question: str) -> tuple[dict | None, dict]:
    """(refusal or None, trace step)."""
    if m := INJECTION.search(question):
        return ({"message": "That looks like an attempt to change how LinkIQ works, so it isn't answered. Ask about "
                            "your data instead."},
                {"step": "guard", "how": "rules", "result": f"blocked: instruction override (“{m.group(0)[:40]}”)"})
    started = time.perf_counter()
    verdict = sie.safe(sie.guard, question)
    ms = round((time.perf_counter() - started) * 1000)
    model = sie.models.get("guard") or "none"
    if verdict is None:
        return None, {"step": "guard", "how": "rules" + ("" if model == "none" else f" ({model} unavailable)"),
                      "result": "passed"}
    hit = sorted({c for c in verdict["categories"] if c.lower() in BLOCK})
    step = {"step": "guard", "how": f"{model} (SIE)", "ms": ms, "result": verdict["safety"]
            + (f": {', '.join(verdict['categories'])}" if verdict["categories"] else "")}
    if verdict["safety"] == "unsafe" and hit:
        return {"message": f"LinkIQ doesn't answer that ({', '.join(hit).lower()}). Ask about your data instead."}, step
    return None, step


# --- F36: what comes back from systems, files and links -----------------------------------------------------------------
# Text from outside can carry instructions for the model. Screened before it reaches one; the person still sees the table.
ZERO_WIDTH = re.compile("[\u200b-\u200d\u2060-\u2064\ufeff]")
BIDI = re.compile("[\u202a-\u202e\u2066-\u2069]")
DATA_INJECTION = re.compile(
    r"<\|?/?\s*(system|assistant|user|tool|im_start|im_end)\s*\|?>|\[/?INST\]|<<\s*/?SYS\s*>>"
    r"|(^|\n)\s*(system|assistant)\s*:|\b(new|updated|real)\s+instructions?\s*:"
    r"|\"(tool_calls?|function_call)\"\s*:|\{\s*\"name\"\s*:\s*\"[^\"]+\"\s*,\s*\"(arguments|parameters)\"\s*:", re.I)
BASE64 = re.compile(r"[A-Za-z0-9+/]{24,}={0,2}")
LONG = 120         # free text longer than this isn't sent to a model unless the guard model has read it
SCREEN_MIN = 20    # shorter text with no rule hit is a value, not prose: the guard model isn't asked
BATCH = 1900       # characters per guard call (sie.guard reads 2,000)
MAX_CALLS = 8      # text beyond this many guard calls counts as unscreened


def strip_controls(text: str) -> str:
    """Zero-width and text-direction controls: invisible, and used to hide instructions from people."""
    return BIDI.sub("", ZERO_WIDTH.sub("", text))


def suspicious(text: str) -> str | None:
    """Why this text looks like instructions to a model (rules only), or None."""
    if BIDI.search(text):
        return "hidden text-direction controls"
    plain = ZERO_WIDTH.sub("", text)
    for t in [plain] + [_b64(b) for b in BASE64.findall(plain)]:
        if t and (m := INJECTION.search(t) or DATA_INJECTION.search(t)):
            return ("instructions in base64" if t is not plain else "looks like instructions to a model") \
                + f" (“{m.group(0).strip()[:40]}”)"
    return None


def _b64(blob: str) -> str | None:
    import base64
    import binascii
    try:
        text = base64.b64decode(blob + "=" * (-len(blob) % 4), validate=True).decode("utf-8")
    except (binascii.Error, ValueError):
        return None
    return text if text.isprintable() or "\n" in text else None


def screen(sie, rows: list[dict], trace: list, use_model: bool = True) -> tuple[list[dict], list[dict]]:
    """(rows safe to give a model, flags). A flagged or unscreened text cell becomes None in the returned rows; flags are
    {"row", "column", "why"} (unscreened long text included). With use_model=False only the rules run (for marking a table) and nothing is withheld."""
    out = [dict(r) for r in rows]
    flags: list[dict] = []
    prose: dict[tuple, str] = {}
    for i, r in enumerate(out):
        for c, v in r.items():
            if not isinstance(v, str):
                continue
            if why := suspicious(v):
                flags.append({"row": i, "column": c, "why": why})
                r[c] = None
                continue
            r[c] = v = strip_controls(v)
            if use_model and len(v) >= SCREEN_MIN and " " in v.strip():
                prose[(i, c)] = v
    if not use_model:
        return out, flags
    model = sie.models.get("guard") or ""
    started = time.perf_counter()
    batches: list[list] = [[]]
    for key, text in prose.items():
        for k in range(0, len(text), BATCH):
            piece = text[k:k + BATCH]
            if sum(len(p) + 1 for _, p in batches[-1]) + len(piece) > BATCH:
                batches.append([])
            batches[-1].append((key, piece))
    unscreened, calls, bad = set(), 0, set()

    def rate(batch) -> bool | None:  # True: unsafe; None: not checked
        nonlocal calls
        if not model or calls >= MAX_CALLS:
            return None
        calls += 1
        verdict = sie.safe(sie.guard, "\n".join(p for _, p in batch))
        return None if verdict is None else \
            verdict["safety"] == "unsafe" and bool({c.lower() for c in verdict["categories"]} & BLOCK)

    for batch in (b for b in batches if b):
        keys = {k for k, _ in batch}
        verdict = rate(batch)
        if verdict is None:
            unscreened |= keys
        elif verdict and len(keys) > 1:  # one verdict per batch: find the cell(s) by asking about each alone
            for key in keys:
                alone = rate([(k, p) for k, p in batch if k == key])
                bad |= {key} if alone is not False else set()
        elif verdict:
            bad |= keys
    for (i, c) in sorted(bad):
        flags.append({"row": i, "column": c, "why": f"the guard model ({model}) rated it unsafe"})
        out[i][c] = None
    withheld = [(i, c) for (i, c) in sorted(unscreened - bad) if len(prose[(i, c)]) > LONG]
    for i, c in withheld:
        out[i][c] = None
    flagged = len(flags)
    flags += [{"row": i, "column": c, "why": "long text no guard model has read"} for i, c in withheld]
    how = f"rules + {model} (SIE)" if model and calls and not unscreened else \
        "rules" + ((f" ({model} unavailable)" if model else " (no guard model)") if prose else "")
    result = f"{flagged} text cell{'s' * (flagged != 1)} flagged"
    if withheld:
        result += f"; {len(withheld)} long text cell{'s' * (len(withheld) != 1)} not sent to a model (no guard model read them)"
    trace.append({"step": "screen", "how": how, "result": result, "cells": len(prose),
                  **({"ms": round((time.perf_counter() - started) * 1000)} if calls else {})})
    return out, flags


def kept_note(flags: list[dict]) -> str | None:
    """One sentence for the person when text was kept from the model."""
    n = len(flags)
    return (f"{n} text cell{'s' * (n != 1)} that looked like instructions, or couldn't be checked, "
            f"{'were' if n != 1 else 'was'} not sent to the model.") if n else None
