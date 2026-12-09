"""Follow-up questions ("only Brazil", "by year instead", "top 5") become full questions using the last answer.

Deterministic, so the keyword rules and the model see the same complete question, and the person sees exactly how
LinkIQ understood them ("Understood as: ...").
"""
from __future__ import annotations

import re

BY = re.compile(r"\b(?:by|per)\s+[\w ]+?(?=\s+(?:for|in|where|only|from|during|since|top|limit)\b|[?.!]*$)", re.I)
TOP = re.compile(r"^\s*(?:show\s+)?(?:the\s+)?(top|bottom)\s+(\d{1,3})\b", re.I)


def _base(history: list[dict]) -> str | None:
    for turn in reversed(history or []):
        if turn.get("status") == "success" and turn.get("question"):
            return turn["question"].strip().rstrip("?.! ")
    return None


def expand(question: str, history: list[dict]) -> str | None:
    """The full question a follow-up stands for, or None when the question stands on its own."""
    base = _base(history)
    text = question.strip().rstrip("?.! ")
    if not base or not text or len(text.split()) > 8:
        return None
    lower = text.lower()
    # "by year instead", "now by country", "break it down by genre", "same but per month"
    if m := re.match(r"^(?:and\s+|now\s+|same\s+(?:thing\s+)?but\s+|instead\s+|break\s+(?:it|that|this)\s+down\s+|split\s+(?:it|that)\s+)?(by|per)\s+(.+?)(?:\s+instead)?$", lower):
        part = f"by {m.group(2)}"
        return BY.sub(part, base, count=1) if BY.search(base) else f"{base} {part}"
    # "top 5", "only the top 10", "bottom 3"
    if m := re.match(r"^(?:only\s+|just\s+|show\s+)?(?:the\s+)?(top|bottom)\s+(\d{1,3})(?:\s+only)?$", lower):
        rest = TOP.sub('', base).strip()
        return f"{m.group(1).capitalize()} {m.group(2)} {rest[:1].lower() + rest[1:]}"
    # "only Brazil", "just for 2024", "what about Canada", "and for Germany", "how about in 2023"
    if m := re.match(r"^(?:only|just|what\s+about|how\s+about|and(?:\s+what\s+about)?|same\s+(?:thing\s+)?for)\s+(?:for\s+|in\s+)?(.+?)(?:\s+only)?$", text, re.I):
        value = m.group(1).strip()
        if value.lower().startswith(("by ", "per ")):
            return expand(value, history)
        return f"{base} for {value}"
    return None
