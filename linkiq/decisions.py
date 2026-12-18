"""F38: one decision record per answer, refusal, ask-back, system tool call, approval decision and watch alert.

A record says who asked (user id, via), where, the question, the outcome, the plan, the compiled SQL or the tool name and
its argument names, which models ran (every SIE call made while answering), the trace steps (step, how, ms), which
columns were withheld or masked, the row count and a SHA-256 of the rows returned (already masked). Never the rows, and
never a personal or masked value: filter values on those columns, argument values that look personal and e-mail
addresses or phone numbers in the question are replaced.

Records are hash-chained per workspace: each stores the previous record's hash and its own SHA-256 over prev + the
record's canonical JSON, so editing, inserting or deleting a record breaks `verify` (deleting the newest records does
not: compare the last hash with an exported copy). Recording never breaks an answer: failures are logged.

OpenTelemetry (optional, off unless OTEL_EXPORTER_OTLP_ENDPOINT is set): each record also goes out as OTLP/HTTP JSON
spans, batched in a background thread (5 s timeout, dropped on failure), named with the GenAI semantic conventions
v1.37.0 (status "Development", so the names may change): gen_ai.operation.name, gen_ai.request.model,
gen_ai.provider.name, gen_ai.tool.name, gen_ai.agent.name. Spans carry no question, plan, SQL or values. The endpoint
goes through `systems.check_url` before each batch, unless its host is localhost/127.0.0.1/::1 (the operator set it).
"""
from __future__ import annotations

import functools
import hashlib
import inspect
import json
import logging
import os
import queue
import secrets
import threading
import time
from urllib.parse import unquote, urlsplit

from .auth import Denied
from .sie import CALLS

log = logging.getLogger("linkiq.decisions")
GENESIS = "0" * 64
SEMCONV = "1.37.0"  # OpenTelemetry semantic conventions version the GenAI attribute names follow (Development status)


def canonical(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def rows_hash(columns, rows: list) -> str:
    return hashlib.sha256(canonical({"columns": columns or [], "rows": rows}).encode()).hexdigest()


def _hidden(meta: dict) -> set[str]:
    return {c for part in ("pii", "mask") for cols in (meta.get(part) or {}).values() for c in cols}


def redact_plan(plan, meta: dict) -> tuple[dict | None, bool]:
    """The plan with filter values on personal or masked columns replaced; True if any was."""
    if not isinstance(plan, dict):
        return None, False
    hidden, redacted, filters = _hidden(meta), False, []
    for f in plan.get("filters") or []:
        if isinstance(f, dict) and str(f.get("column", "")).split(".")[-1] in hidden:
            f, redacted = f | {"value": "[withheld]"}, True
        filters.append(f)
    return (plan | {"filters": filters} if "filters" in plan else plan), redacted


def tool_arguments(args) -> dict:
    """Argument names, with values only when neither the name nor the value looks personal."""
    from .profiling import regex_hits
    from .systems import _snake
    from .workspaces import personal
    out = {}
    for k, v in (args or {}).items() if isinstance(args, dict) else ():
        keep = isinstance(v, (int, float, bool)) or (isinstance(v, str) and len(v) <= 200 and not regex_hits(v))
        out[k] = v if keep and not personal(_snake(str(k))) else None
    return out


def clean_question(q) -> str | None:
    from .profiling import mask_text, regex_hits
    if not isinstance(q, str):
        return None
    q = q[:600]  # cut before masking: the regexes are slow on huge input, and asks over 500 chars are refused anyway
    return mask_text(q, regex_hits(q))[:500]


def fields(meta: dict, out: dict, args: dict | None = None) -> dict:
    """What a record keeps of one answer (or one step of a cross-source answer)."""
    args = args or {}
    plan, redacted = redact_plan(out.get("plan") or args.get("plan") or args.get("choice"), meta)
    tool = out.get("tool") if isinstance(out.get("tool"), dict) else {}
    pending = out.get("approval") or {}
    name = tool.get("name") or pending.get("tool") or (out.get("tool") if isinstance(out.get("tool"), str) else None) \
        or args.get("name")
    rows = out.get("rows") if isinstance(out.get("rows"), list) else None
    f = {"plan": plan, "sql": None if redacted else out.get("sql"), "tool": name,
         "arguments": tool_arguments(tool.get("arguments", pending.get("arguments", out.get("arguments", args.get("args")))))
         if name else None,
         "withheld": out.get("withheld") or None, "masked": out.get("masked") or None,
         "rows": len(rows) if rows is not None else out.get("rows") if isinstance(out.get("rows"), int) else None,
         "rows_sha256": rows_hash(out.get("columns"), rows) if rows is not None else None}
    if redacted:
        f["sql_withheld"] = "a filter on a personal or masked column"
    return {k: v for k, v in f.items() if v is not None}


def record(store, ws: str | None, user: str | None, via: str | None, op: str, kind: str, calls: list | None = None,
           **data) -> dict | None:
    """Append one record to the workspace's chain. Never raises: a failure is logged and the answer goes on."""
    try:
        rec = {"time": time.time(), "workspace": ws or "", "who": {"user": user, "via": via}, "op": op, "kind": kind}
        rec |= {k: v for k, v in data.items() if v is not None}
        if calls:
            rec["sie_calls"] = [{"model": m, "kind": k, "ms": ms} for m, k, _, ms in calls]
            rec["models"] = sorted({m for m, *_ in calls} | set(rec.get("models") or []))
        text = canonical(rec)
        with store.tx() as db:
            last = db.execute("SELECT hash FROM decisions WHERE ws=? ORDER BY seq DESC LIMIT 1", (ws or "",)).fetchone()
            prev = last[0] if last else GENESIS
            digest = hashlib.sha256((prev + text).encode()).hexdigest()
            db.execute("INSERT INTO decisions (ws, created, record, prev, hash) VALUES (?,?,?,?,?)",
                       (ws or "", rec["time"], text, prev, digest))
        if (exp := exporter()) is not None:
            exp.put(spans(rec, digest, calls or []))
        return rec | {"hash": digest, "prev": prev}
    except Exception:  # noqa: BLE001 - the record is lost, the answer is not
        log.exception("decision record not written (%s %s)", op, kind)
        return None


def verify(store, ws: str) -> dict:
    """{ok, records, broken_at}: every record links to the one before and hashes to what it stores."""
    prev, n = GENESIS, 0
    for r in store.all("SELECT seq, record, prev, hash FROM decisions WHERE ws=? ORDER BY seq", (ws,)):
        n += 1
        if r["prev"] != prev or hashlib.sha256((prev + r["record"]).encode()).hexdigest() != r["hash"]:
            return {"ok": False, "records": n, "broken_at": r["seq"]}
        prev = r["hash"]
    return {"ok": True, "records": n, "broken_at": None, "last_hash": prev}


def export(store, ws: str, start: float, end: float) -> str:
    """JSONL, one record per line with its seq, prev and hash, created in [start, end)."""
    rows = store.all("SELECT seq, record, prev, hash FROM decisions WHERE ws=? AND created>=? AND created<? ORDER BY seq",
                     (ws, start, end))
    return "".join(canonical({"seq": r["seq"], "prev": r["prev"], "hash": r["hash"], "record": json.loads(r["record"])})
                   + "\n" for r in rows)


# --- the choke points: Service.ask_all / ask / run_plan / call_tool -------------------------------------------------
def recorded(op: str):
    """Record the outermost of these calls once (nested ones, e.g. ask inside ask_all, are part of its answer). The
    SIE calls made meanwhile, in this thread or pools started with copy_context, are collected through `sie.CALLS`."""
    def wrap(fn):
        sig = inspect.signature(fn)

        @functools.wraps(fn)
        def inner(svc, *a, **kw):
            if CALLS.get() is not None:
                return fn(svc, *a, **kw)
            calls: list = []
            token, started = CALLS.set(calls), time.time()
            try:
                out = fn(svc, *a, **kw)
            except Denied as exc:
                CALLS.reset(token)
                _answered(svc, op, sig.bind(svc, *a, **kw).arguments, {"kind": "refusal", "code": exc.code,
                                                                       "message": exc.message}, calls, started)
                raise
            CALLS.reset(token)
            _answered(svc, op, sig.bind(svc, *a, **kw).arguments, out, calls, started)
            return out
        return inner
    return wrap


def _answered(svc, op: str, args: dict, out: dict, calls: list, started: float) -> None:
    try:
        who = args["who"]
        ws = out.get("workspace") or args.get("ws") or args.get("workspace")
        if ws and not who.can_read(ws):
            return  # a request for a source the person can't read: nothing about it is recorded there
        meta = lambda w: ((svc.ws.get(w) if w else None) or {}).get("meta") or {}  # noqa: E731
        trace = [{k: t[k] for k in ("step", "how", "model", "ms") if t.get(k) is not None}
                 for t in out.get("trace") or [] if isinstance(t, dict)]
        for t in trace:
            if isinstance(t.get("how"), str):
                t["how"] = t["how"][:200]
        steps = [{"workspace": s.get("workspace"), **fields(meta(s.get("workspace")), s)}
                 for s in out.get("steps") or [] if isinstance(s, dict)] if out.get("dag") else []
        models = {t["model"] for t in trace if isinstance(t.get("model"), str)}
        models |= {s["model"] for s in out.get("steps") or [] if isinstance(s, dict) and isinstance(s.get("model"), str)}
        data = {"question": clean_question(out.get("question") or args.get("question") or args.get("name")),
                **fields(meta(ws), out, args), "steps": steps or None, "trace": trace or None,
                "models": sorted(models) or None, "code": out.get("code"),
                "ms": out.get("ms") if isinstance(out.get("ms"), (int, float)) else round((time.time() - started) * 1000)}
        for w in sorted({s["workspace"] for s in steps if s.get("workspace")}) or [ws]:  # each source's owners see it
            record(svc.store, w, who.id, who.via, op, out.get("kind") or "answer", calls, **data)
    except Exception:  # noqa: BLE001
        log.exception("decision record not built (%s)", op)


# --- OpenTelemetry (OTLP/HTTP JSON) ----------------------------------------------------------------------------------
def _attr(key: str, value) -> dict:
    if isinstance(value, bool):
        return {"key": key, "value": {"boolValue": value}}
    if isinstance(value, int):
        return {"key": key, "value": {"intValue": str(value)}}
    if isinstance(value, float):
        return {"key": key, "value": {"doubleValue": value}}
    return {"key": key, "value": {"stringValue": str(value)}}


OPERATION = {"encode": "embeddings", "sparse": "embeddings", "chat": "chat", "guard": "chat"}


def spans(rec: dict, digest: str, calls: list) -> list[dict]:
    """One root span for the decision, a child per SIE call and one for a system tool call."""
    trace_id, root = secrets.token_hex(16), secrets.token_hex(8)
    end = int(rec["time"] * 1e9)
    start = end - int((rec.get("ms") or 0) * 1e6)
    attrs = {"gen_ai.operation.name": "invoke_agent", "gen_ai.agent.name": "LinkIQ", "linkiq.decision.op": rec["op"],
             "linkiq.decision.kind": rec["kind"], "linkiq.decision.hash": digest, "linkiq.workspace": rec["workspace"]}
    if "rows" in rec:
        attrs["linkiq.rows"] = rec["rows"]
    out = [{"traceId": trace_id, "spanId": root, "name": "invoke_agent LinkIQ", "kind": 1, "startTimeUnixNano": str(start),
            "endTimeUnixNano": str(end), "attributes": [_attr(k, v) for k, v in attrs.items()]}]
    for model, kind, began, ms in calls:
        operation = OPERATION.get(kind, kind)
        out.append({"traceId": trace_id, "spanId": secrets.token_hex(8), "parentSpanId": root, "name": f"{operation} {model}",
                    "kind": 3, "startTimeUnixNano": str(int(began * 1e9)), "endTimeUnixNano": str(int((began + ms / 1000) * 1e9)),
                    "attributes": [_attr("gen_ai.operation.name", operation), _attr("gen_ai.request.model", model),
                                   _attr("gen_ai.provider.name", "superlinked.sie")]})
    if rec.get("tool"):
        out.append({"traceId": trace_id, "spanId": secrets.token_hex(8), "parentSpanId": root,
                    "name": f"execute_tool {rec['tool']}", "kind": 1, "startTimeUnixNano": str(start),
                    "endTimeUnixNano": str(end), "attributes": [_attr("gen_ai.operation.name", "execute_tool"),
                                                                _attr("gen_ai.tool.name", rec["tool"])]})
    return out


def payload(span_list: list[dict]) -> dict:
    return {"resourceSpans": [{"resource": {"attributes": [_attr("service.name", os.environ.get("OTEL_SERVICE_NAME", "linkiq"))]},
                               "scopeSpans": [{"scope": {"name": "linkiq.decisions"},
                                               "schemaUrl": f"https://opentelemetry.io/schemas/{SEMCONV}", "spans": span_list}]}]}


LOCAL = {"localhost", "127.0.0.1", "::1"}


class Exporter:
    """A bounded queue and one daemon thread: batches of spans every 2 s (or 256 spans); a failed batch is dropped."""

    def __init__(self, endpoint: str, headers: dict | None = None, send=None, wait: float = 2.0):
        self.url = endpoint.rstrip("/") + "/v1/traces"
        self.headers, self.send, self.wait = headers or {}, send or self._post, wait
        self.q: queue.Queue = queue.Queue(maxsize=1000)
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    def put(self, span_list: list[dict]) -> None:
        try:
            self.q.put_nowait(span_list)
        except queue.Full:
            return  # the collector is behind: drop rather than slow an answer
        with self._lock:
            if self._thread is None:
                self._thread = threading.Thread(target=self._loop, name="otel-export", daemon=True)
                self._thread.start()

    def _loop(self) -> None:
        while True:
            batch = self.q.get()
            deadline = time.monotonic() + self.wait
            while len(batch) < 256 and (left := deadline - time.monotonic()) > 0:
                try:
                    batch = batch + self.q.get(timeout=left)
                except queue.Empty:
                    break
            self.flush(batch)

    def flush(self, span_list: list[dict]) -> bool:
        try:
            self.send(self.url, payload(span_list))
            return True
        except Exception as exc:  # noqa: BLE001 - telemetry never affects LinkIQ
            log.warning("OpenTelemetry export dropped %d spans: %s", len(span_list), getattr(exc, "message", type(exc).__name__))
            return False

    def _post(self, url: str, body: dict) -> None:
        import httpx
        if (urlsplit(url).hostname or "").lower() not in LOCAL:
            from .systems import check_url
            check_url(url)
        httpx.post(url, json=body, headers=self.headers, timeout=5.0).raise_for_status()


_exporter: Exporter | None = None
_exporter_lock = threading.Lock()


def exporter() -> Exporter | None:
    """The exporter, if OTEL_EXPORTER_OTLP_ENDPOINT is set (OTEL_EXPORTER_OTLP_HEADERS: k=v,k2=v2, URL-encoded)."""
    global _exporter
    endpoint = os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip()
    if not endpoint:
        return None
    with _exporter_lock:
        if _exporter is None or not _exporter.url.startswith(endpoint.rstrip("/")):
            headers = dict(unquote(p).split("=", 1) for p in os.environ.get("OTEL_EXPORTER_OTLP_HEADERS", "").split(",")
                           if "=" in p)
            _exporter = Exporter(endpoint, {k.strip(): v.strip() for k, v in headers.items()})
        return _exporter
