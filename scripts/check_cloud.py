"""Check LinkIQ against Superlinked SIE Cloud: which of its models the hosted catalogue offers, then one 1-item call
per role (a few cents at most). Needs LINKIQ_SIE_API_KEY (or SIE_API_KEY). Writes eval/cloud.json; never the key."""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

from linkiq.sie import SIE


def main() -> int:
    sie = SIE()
    if not sie.cloud:
        print("Set LINKIQ_SIE_API_KEY (in .env or the environment) first.")
        return 2
    print(f"SIE Cloud at {sie.url}")
    try:
        offered = {m["name"]: m["outputs"] for m in sie.catalogue()}
    except Exception as exc:  # noqa: BLE001
        print(f"Model list failed: {type(exc).__name__}: {str(exc)[:200]}")
        return 1
    print(f"{len(offered)} models offered")
    probes = {
        "embed": lambda: sie.encode(["revenue by country"], is_query=True),
        "sparse": lambda: sie.sparse(["AC/DC"]),
        "multilingual": lambda: sie.encode(["ingresos por país"], model=sie.models["multilingual"]),
        "rerank": lambda: sie.rerank("revenue", ["invoice totals", "track names"]),
        "entities": lambda: sie.entities("sales in Brazil in 2023", ["country", "year"]),
        "pii": lambda: sie.entities("mail ana@example.com", ["email"], model=sie.models["pii"]),
        "slots": lambda: sie.structured("count of tracks by genre",
                                        {"type": "object", "properties": {"measure": {"type": "string"}}}),
        "classify": lambda: sie.classify("total sales by month", ["data question", "chit-chat"]),
        "types": lambda: sie.classify_many(["Brazil"], ["country", "money"], model=sie.models["types"]),
        "llm": lambda: sie.chat_text("Answer in one word.", "Say ok."),
    }
    report = {"server": sie.url, "offered": len(offered), "roles": {}}
    for role, call in probes.items():
        model = sie.models[role]
        listed = model in offered
        started = time.perf_counter()
        try:
            out = call()
            ok, err = out is not None, None
        except Exception as exc:  # noqa: BLE001
            ok, err = False, f"{type(exc).__name__}: {str(exc)[:160]}"
        ms = round((time.perf_counter() - started) * 1000)
        report["roles"][role] = {"model": model, "listed": listed, "ok": ok, "ms": ms, "error": err}
        print(f"{'OK ' if ok else 'NO '} {role:12} {model:55} listed={listed} {ms} ms {err or ''}")
    if sie.account_error:
        print(sie.account_error)
    Path("eval/cloud.json").write_text(json.dumps(report, indent=2) + "\n")
    return 0 if all(r["ok"] for r in report["roles"].values()) else 1


if __name__ == "__main__":
    sys.exit(main())
