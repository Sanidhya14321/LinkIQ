"""Currencies in a question (F26): a fixed, tested mapping of names and symbols to ISO 4217 codes, and the direction of a
conversion ("from USD to EUR", "in euros", "USD→EUR", "convert to pounds").

Nothing here guesses. A name that stands for several currencies ("dollars", "pesos", "$", "¥") is never mapped: the
question asks back which one. "Pounds" counts as sterling only where the question is about money (a money word, another
currency, or a conversion), so "weight in pounds" stays a weight. The source currency is either stated, or read off a
column name (`amt_usd`, `price_eur`) when exactly one currency appears in the source's columns; otherwise LinkIQ asks.
"""
from __future__ import annotations

import re

# ISO codes LinkIQ knows (the ECB reference currencies plus a few common ones).
CODES = {"AUD", "BRL", "CAD", "CHF", "CNY", "CZK", "DKK", "EUR", "GBP", "HKD", "HUF", "IDR", "ILS", "INR", "ISK", "JPY",
         "KRW", "MXN", "MYR", "NOK", "NZD", "PHP", "PLN", "RON", "SEK", "SGD", "THB", "TRY", "USD", "ZAR", "AED", "SAR",
         "RUB", "TWD", "ARS", "CLP", "COP", "EGP", "NGN", "PKR", "VND", "KWD", "QAR", "BGN"}
# Lower-case codes that are also English words are only codes when written in capitals.
WORDS = {"try", "all", "cad", "ils", "php", "ron", "sar", "cop", "bgn"}
# Names and symbols, longest first when matching. Each maps to exactly one code.
NAMES = {
    "euro": "EUR", "euros": "EUR", "€": "EUR",
    "us dollar": "USD", "us dollars": "USD", "u.s. dollar": "USD", "u.s. dollars": "USD", "united states dollar": "USD",
    "united states dollars": "USD", "american dollar": "USD", "american dollars": "USD", "us$": "USD",
    "pound sterling": "GBP", "pounds sterling": "GBP", "sterling": "GBP", "british pound": "GBP", "british pounds": "GBP",
    "uk pound": "GBP", "uk pounds": "GBP", "£": "GBP",
    "yen": "JPY", "japanese yen": "JPY",
    "swiss franc": "CHF", "swiss francs": "CHF",
    "canadian dollar": "CAD", "canadian dollars": "CAD", "c$": "CAD",
    "australian dollar": "AUD", "australian dollars": "AUD", "a$": "AUD",
    "new zealand dollar": "NZD", "new zealand dollars": "NZD",
    "hong kong dollar": "HKD", "hong kong dollars": "HKD", "singapore dollar": "SGD", "singapore dollars": "SGD",
    "yuan": "CNY", "renminbi": "CNY", "chinese yuan": "CNY",
    "indian rupee": "INR", "indian rupees": "INR", "₹": "INR",
    "swedish krona": "SEK", "swedish kronor": "SEK", "norwegian krone": "NOK", "norwegian kroner": "NOK",
    "danish krone": "DKK", "danish kroner": "DKK",
    "mexican peso": "MXN", "mexican pesos": "MXN", "brazilian real": "BRL", "brazilian reais": "BRL",
    "south african rand": "ZAR", "rand": "ZAR", "zloty": "PLN", "polish zloty": "PLN", "turkish lira": "TRY",
    "korean won": "KRW", "south korean won": "KRW", "₩": "KRW",
}
# Money-only names: currencies only where the question is about money ("weight in pounds" is a weight).
MONEY_ONLY = {"pound": "GBP", "pounds": "GBP"}
# Names that stand for several currencies: never mapped, always asked.
AMBIGUOUS = {"dollar", "dollars", "$", "peso", "pesos", "franc", "francs", "rupee", "rupees", "krona", "krone", "kronor",
             "kroner", "¥"}
MONEY = re.compile(r"\b(revenue|sales?|price|prices|cost|costs|spend|spent|income|amount|amounts|amt|payment|payments|paid|"
                   r"turnover|earnings?|billing|fees?|salary|salaries|budget|gdp|invoice|invoices|freight|money|value|total)\b", re.I)
CONVERT = re.compile(r"\b(convert\w*|exchange|fx|forex|rate|rates)\b", re.I)
_DIR = r"(?:to|into|in|from)"


class Unclear(Exception):
    """The question names a currency LinkIQ won't map on its own (several currencies share the name)."""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


def _name_pattern(names) -> str:
    alts = sorted(names, key=len, reverse=True)
    return "|".join(re.escape(n) for n in alts)


_NAMES_RE = re.compile(rf"(?<![\w])({_name_pattern(NAMES)})(?![\w])", re.I)
_MONEY_ONLY_RE = re.compile(rf"\b{_DIR}\s+(?:the\s+)?(pounds?)\b", re.I)
_AMBIG_RE = re.compile(rf"(?:\b{_DIR}|→|->|=>)\s*(?:the\s+)?({_name_pattern(AMBIGUOUS)})(?![\w])", re.I)
_ARROW = re.compile(r"\s*(?:→|->|=>|⟶)\s*")


def code_of(token: str) -> str | None:
    t = token.strip()
    if t.upper() in CODES and (t.isupper() or t.lower() not in WORDS):
        return t.upper()
    return NAMES.get(t.lower())


def canonical(question: str, money: bool = False) -> tuple[str, list[str]]:
    """(the question with every currency name and symbol as its ISO code, [what was mapped]). Raises `Unclear` when a
    conversion names a currency several countries use ("in dollars"). `money`: the context is already about money (a
    follow-up on a converted answer), so "in pounds" is sterling."""
    text, mapped = question or "", []
    text = _ARROW.sub(" to ", text)
    if m := _AMBIG_RE.search(text):
        word = m.group(1)  # "to dollars" (but not "to US dollars": the direction word must come right before it)
        raise Unclear(f"“{word}” could be several currencies. Say which, for example USD, CAD or AUD."
                      if "dollar" in word.lower() or word == "$" else
                      f"“{word}” could be several currencies. Name it with its code (for example MXN, CHF, INR or SEK).")

    def name(m):
        code = NAMES[m.group(1).lower()]
        mapped.append(f"{m.group(1)} → {code}")
        return code
    text = _NAMES_RE.sub(name, text)
    if money or MONEY.search(text) or CONVERT.search(text) or found(text):
        def pound(m):
            mapped.append(f"{m.group(1)} → GBP")
            return m.group(0)[:m.start(1) - m.start(0)] + "GBP"
        text = _MONEY_ONLY_RE.sub(pound, text)
    # "€" stuck to a word or number ("in €", "€ revenue") is handled by NAMES; lower-case codes become upper case
    def lower_code(m):
        c = m.group(0)
        if c.lower() in WORDS or c.isupper():
            return c
        if c.upper() in CODES:
            mapped.append(f"{c} → {c.upper()}")
            return c.upper()
        return c
    text = re.sub(r"(?<![\w])[a-z]{3}(?![\w])", lower_code, text)
    return re.sub(r"\s+", " ", text).strip(), list(dict.fromkeys(mapped))


def found(text: str) -> list[str]:
    """ISO codes in a canonical question, in order."""
    return list(dict.fromkeys(c for c in re.findall(r"(?<![A-Za-z])([A-Z]{3})(?![A-Za-z])", text or "") if c in CODES))


def direction(text: str) -> tuple[str | None, str | None]:
    """(from, to) as a canonical question states them; None where it doesn't. Raises `Unclear` if it states two."""
    codes = found(text)
    if not codes:
        return None, None
    if m := re.search(r"\b([A-Z]{3})\s+(?:to|into)\s+\1\b", text):
        raise Unclear(f"The question converts {m.group(1)} to {m.group(1)}. Which currency should the amounts be in?")
    pair = re.findall(r"\b([A-Z]{3})\s+(?:to|into|in)\s+([A-Z]{3})\b", text)
    pair = [(a, b) for a, b in pair if a in CODES and b in CODES and a != b]
    frms = {a for a, _ in pair} | {c for c in re.findall(r"\bfrom\s+([A-Z]{3})\b", text) if c in CODES}
    tos = {b for _, b in pair}
    for c in re.findall(r"\b(?:to|into|in)\s+([A-Z]{3})\b", text):
        if c in CODES and c not in frms:
            tos.add(c)
    if len(frms) > 1 or len(tos) > 1:
        raise Unclear(f"The question names {', '.join(codes)}: say once which currency the amounts are in and which to "
                      "convert to, for example “from USD to EUR”.")
    frm, to = next(iter(frms), None), next(iter(tos), None)
    if frm and frm == to:
        raise Unclear(f"The question converts {frm} to {frm}. Which currency should the amounts be in?")
    stray = set(codes) - {frm, to}
    if stray:
        raise Unclear(f"The question names {', '.join(sorted(stray))} without saying how it's used. Say “from … to …”.")
    return frm, to


def in_columns(names: list[str]) -> dict[str, list[str]]:
    """{code: [columns]} for column names carrying a currency code as a word ("amt_usd", "price_eur", "usd_total")."""
    out: dict[str, list[str]] = {}
    for n in names:
        for part in re.split(r"[^a-z0-9]+", str(n).lower()):
            if part.upper() in CODES and part not in WORDS:
                out.setdefault(part.upper(), []).append(n)
    return out
