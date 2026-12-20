"""Industry starter packs (F44): the words a kind of business uses, bound to this source's own columns.

A pack is data: terms with candidate column names (in order of preference). Binding picks the first candidate that
exists in a shared table, then F27's `glossary.validate` compiles it, so a pack can never reach a personal, masked or
unknown column. Terms that don't bind are simply left out; nothing is guessed from values.
"""
from __future__ import annotations

from .auth import Denied
from .glossary import validate

# term, kind, op (measure) or None, candidate columns, aliases. Filters bind only to yes/no columns (value true).
PACKS: dict[str, dict] = {
    "retail": {"label": "Retail and e-commerce", "terms": [
        ("revenue", "measure", "sum", ["revenue", "total", "amount", "order_total", "grand_total", "net_amount"], ["sales"]),
        ("average order value", "measure", "avg", ["order_total", "total", "amount", "grand_total"], ["aov"]),
        ("units sold", "measure", "sum", ["quantity", "qty", "units"], []),
        ("returned", "filter", None, ["returned", "is_returned", "refunded"], ["returns"]),
        ("product category", "dimension", None, ["category", "product_category", "category_name"], []),
        ("channel", "dimension", None, ["channel", "sales_channel", "source"], []),
    ]},
    "saas": {"label": "SaaS and startups", "terms": [
        ("mrr", "measure", "sum", ["mrr", "monthly_revenue", "mrr_usd", "mrr_inr", "subscription_amount", "amount"], ["monthly recurring revenue"]),
        ("arpa", "measure", "avg", ["mrr", "monthly_revenue", "mrr_usd", "subscription_amount"], ["average revenue per account"]),
        ("seats", "measure", "sum", ["seats", "licenses", "users_count", "user_count"], ["licences"]),
        ("usage", "measure", "sum", ["events", "api_calls", "usage", "sessions", "requests"], []),
        ("churned", "filter", None, ["churned", "is_churned", "cancelled", "canceled"], ["churn"]),
        ("trial", "filter", None, ["is_trial", "trial", "on_trial"], ["trialing"]),
        ("plan", "dimension", None, ["plan", "plan_name", "tier", "pricing_plan"], ["tier"]),
        ("acquisition channel", "dimension", None, ["utm_source", "channel", "acquisition_channel", "source"], ["channel"]),
    ]},
    "travel": {"label": "Travel and hospitality", "terms": [
        ("nightly rate", "measure", "avg", ["price_eur", "price", "nightly_rate", "rate", "adr"], ["adr", "average rate"]),
        ("capacity", "measure", "sum", ["accommodates", "capacity", "seats", "guests"], ["guest capacity"]),
        ("guest rating", "measure", "avg", ["rating", "review_scores_rating", "review_score", "stars"], []),
        ("open nights", "measure", "sum", ["availability_365", "available_nights", "availability"], []),
        ("instant book", "filter", None, ["instant_bookable", "instant_book"], []),
        ("top host", "filter", None, ["superhost", "is_superhost", "top_host"], []),
        ("property kind", "dimension", None, ["property_type", "room_type", "hotel_type"], []),
    ]},
    "lending": {"label": "Lending and NBFC", "terms": [
        ("disbursed amount", "measure", "sum", ["disbursed_amount", "loan_amount", "principal", "sanctioned_amount"], ["disbursals"]),
        ("outstanding", "measure", "sum", ["outstanding", "outstanding_amount", "balance", "principal_outstanding"], ["book"]),
        ("average interest rate", "measure", "avg", ["interest_rate", "roi", "rate"], []),
        ("days past due", "measure", "avg", ["dpd", "days_past_due"], ["dpd"]),
        ("defaulted", "filter", None, ["defaulted", "is_default", "npa", "is_npa"], ["npa"]),
        ("branch", "dimension", None, ["branch", "branch_name", "branch_code"], []),
        ("product", "dimension", None, ["loan_type", "product", "scheme"], []),
    ]},
    "logistics": {"label": "Logistics and delivery", "terms": [
        ("shipped weight", "measure", "sum", ["weight_kg", "weight", "gross_weight"], ["tonnage"]),
        ("delivery time", "measure", "avg", ["delivery_days", "transit_days", "transit_time", "delivery_hours"], ["transit time"]),
        ("freight cost", "measure", "sum", ["freight_cost", "shipping_cost", "cost"], []),
        ("delayed", "filter", None, ["delayed", "is_delayed", "late"], ["late"]),
        ("carrier", "dimension", None, ["carrier", "courier", "transporter"], []),
        ("lane", "dimension", None, ["lane", "route", "origin_city"], []),
    ]},
    "clinics": {"label": "Clinics and healthcare", "terms": [
        ("billed amount", "measure", "sum", ["bill_amount", "amount", "fee", "charges", "total"], ["billing"]),
        ("wait time", "measure", "avg", ["wait_minutes", "wait_time", "waiting_time"], []),
        ("no-show", "filter", None, ["no_show", "is_no_show", "missed"], ["no show"]),
        ("department", "dimension", None, ["department", "speciality", "specialty"], []),
        ("clinic", "dimension", None, ["clinic", "clinic_name", "branch", "centre", "center"], []),
    ]},
}
FLAG = {"boolean", "smallint", "integer"}


def bind(meta: dict, pack: str) -> list[dict]:
    """The pack's terms that fit this source, as validated glossary entries (first matching column wins)."""
    cols = [(t, c["name"].lower(), c["type"]) for t in meta["shared"] for c in meta["tables"].get(t, [])]
    out = []
    for term, kind, op, candidates, aliases in PACKS[pack]["terms"]:
        for cand in candidates:
            hit = next(((t, n, ty) for t, n, ty in cols if n == cand and (kind != "filter" or ty in FLAG)), None)
            if not hit:
                continue
            d = {"table": hit[0], "column": hit[1]} | ({"op": op} if op else {})
            if kind == "filter":
                d |= {"op": "=", "value": True if hit[2] == "boolean" else 1}
            try:
                out.append(validate(meta, {"term": term, "kind": kind, "definition": d, "aliases": aliases,
                                           "note": f"From the {PACKS[pack]['label']} starter pack"}))
                break
            except Denied:  # personal, masked or not numeric: try the next candidate
                continue
    return out


def questions(entries: list[dict], limit: int = 4) -> list[str]:
    """Starter questions that use only terms that bound: a measure by a dimension, then a measure for a flag."""
    measures = [e["term"] for e in entries if e["kind"] == "measure"]
    dims = [e["term"] for e in entries if e["kind"] == "dimension"]
    flags = [e["term"] for e in entries if e["kind"] == "filter"]
    qs = [f"{m} by {d}" for d in dims for m in measures] + [f"{m} for {f}" for f in flags for m in measures[:1]]
    return qs[:limit]
