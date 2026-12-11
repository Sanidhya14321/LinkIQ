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
