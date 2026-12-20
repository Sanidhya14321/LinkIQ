"""LinkIQ HTTP API and web app: one process, one port.

Handlers are plain functions: FastAPI runs them in its thread pool, so a slow database, SIE or system call holds up
only its own request, never the server.

    LINKIQ_STATE         state folder (default .linkiq)          SQLite store + URL encryption key
    LINKIQ_DATASETS_URL  a Postgres URL LinkIQ may write to      enables Datasets (merge, CSV, ML prep)
    LINKIQ_SIE_URL       SIE server (default :8080)              embeddings, rerank, GLiNER, GLiClass
    LINKIQ_SIE_GEN_URL   SIE generation server (default :8081)   small LLM planner fallback
    LINKIQ_SYSTEMS_PRIVATE=1                                     allow systems on private/loopback addresses
"""
from __future__ import annotations

import csv
import datetime
import io
import json
import logging
import os
import re
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Body, Depends, FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException

from . import connectors, decisions
from .alliance import BILL, Alliances, apply_config, load_config
from .auth import Auth, Denied, Who, require
from .budgets import Budgets
from .datasets import Datasets, python_recipe
from .glue import Ledger, Sources
from .labels import Labeller
from .mcp_tools import McpTools
from .query import FILE_ENGINES
from .service import Service
from .sie import FEATURE, SIE, SPENT
from .slack import Slack
from .store import Store
from .watches import Watches
from .whatsapp import Waha, WhatsApp
from .workspaces import Workspaces

log = logging.getLogger("linkiq")
STATE = Path(os.environ.get("LINKIQ_STATE", ".linkiq"))
WEB = Path(__file__).resolve().parent.parent / "web"
COOKIE = "liq"

store = Store(STATE / "linkiq.db")
sie = SIE()
auth = Auth(store)
workspaces = Workspaces(store, STATE, sie)
service = Service(store, workspaces, sie)
mcp_tools = McpTools(store, workspaces, service, sie)
datasets = Datasets(Sources(workspaces), Ledger(store), None, url=os.environ.get("LINKIQ_DATASETS_URL", ""))
datasets.sie = sie
alliances = Alliances(store, workspaces)
if (_alliance_config := load_config()) is not None:  # F25: LINKIQ_ALLIANCE_CONFIG / LINKIQ_ALLIANCE_JSON, every start
    log.info("alliance config applied: %s", apply_config(store, _alliance_config))
files = connectors.Files(STATE)
http = connectors.Http()
# F33 (Meta), or F47 (WAHA on this machine) when LINKIQ_WAHA_KEY and LINKIQ_WAHA_HMAC are set; off without either
whatsapp = Waha(store, auth, service) if Waha.configured() else WhatsApp(store, auth, service)
service.approvals.notify = whatsapp.tell  # F35: a WhatsApp asker hears the owner's decision there
slack = Slack(store, auth, service)  # F39: off unless LINKIQ_SLACK_SIGNING_SECRET and LINKIQ_SLACK_BOT_TOKEN are set
service.approvals.notify_slack = slack.tell
watches = Watches(store, auth, service, whatsapp)  # F34
labeller = Labeller(store, workspaces, datasets, sie, after=service.index.build_async)  # F40
budgets = Budgets(store)  # F37: daily credit caps; over budget, a request's SIE calls take the SIE-off path
budgets.notify = whatsapp.tell
sie.budget = budgets


@asynccontextmanager
async def lifespan(_app):
    watches.start()  # one background thread per process runs the due watches
    yield
    watches.stop()


app = FastAPI(title="LinkIQ", docs_url="/api/docs", openapi_url="/api/openapi.json", lifespan=lifespan)


@app.exception_handler(Denied)
async def denied(_req: Request, exc: Denied):
    if exc.status >= 400:
        log.info("request failed code=%s status=%s", exc.code, exc.status)
    return JSONResponse({"error": {"code": exc.code, "message": exc.message}}, status_code=exc.status)


@app.exception_handler(RequestValidationError)
async def invalid(_req: Request, exc: RequestValidationError):
    """FastAPI's own checks (a body that isn't a JSON object, a missing or non-number query value) in LinkIQ's shape."""
    first = (exc.errors() or [{}])[0]
    where = ".".join(str(p) for p in first.get("loc", ()) if p not in ("body", "query", "path"))
    message = "Send a JSON object." if not where else f"Check '{where}': {str(first.get('msg', 'invalid')).lower()}."
    return JSONResponse({"error": {"code": "invalid_input", "message": message}}, status_code=422)


@app.exception_handler(HTTPException)
async def http_error(_req: Request, exc: HTTPException):
    code = {404: "not_found", 405: "method_not_allowed"}.get(exc.status_code, "http_error")
    message = {404: "There's nothing here.", 405: "That route doesn't take this method."}.get(exc.status_code, str(exc.detail))
    return JSONResponse({"error": {"code": code, "message": message}}, status_code=exc.status_code, headers=exc.headers)


@app.exception_handler(Exception)
async def crashed(_req: Request, exc: Exception):
    ref = uuid.uuid4().hex[:8]
    log.exception("unhandled error ref=%s", ref)
    return JSONResponse({"error": {"code": "internal", "message": f"Something went wrong on our side (ref {ref})."}}, status_code=500)


def body_limit(path: str) -> int:
    """Largest request body a route takes: uploads carry base64 files (4/3 of the file), everything else is small JSON."""
    if path == "/api/sqlite" or re.fullmatch(r"/api/workspaces/[^/]+/refresh", path):  # database files, new versions
        return connectors.MAX_SQLITE_BYTES * 4 // 3 + 64 * 1024
    if re.fullmatch(r"/api/datasets/(file|csv|sheets)", path):
        return connectors.MAX_FILE_BYTES * 4 // 3 + 64 * 1024
    return int(os.environ.get("LINKIQ_MAX_BODY_BYTES", str(2 * 1024 * 1024)))


class BodyLimit:
    """Refuses a request body over its route's limit before it is read into memory (checked on Content-Length, and
    counted while it streams in for chunked bodies). Runs before sign-in is checked, so it also bounds anonymous calls."""

    def __init__(self, inner):
        self.inner = inner

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.inner(scope, receive, send)
        limit = body_limit(scope.get("path", ""))
        declared = dict(scope.get("headers") or []).get(b"content-length")
        too_large = JSONResponse({"error": {"code": "too_large", "message": "That request is too large."}}, status_code=413)
        if declared is not None and (not declared.isdigit() or int(declared) > limit):
            return await too_large(scope, receive, send)
        seen = [0]

        async def counted():
            message = await receive()
            if message["type"] == "http.request":
                seen[0] += len(message.get("body", b""))
                if seen[0] > limit:
                    raise Denied(413, "too_large", "That request is too large.")
            return message

        return await self.inner(scope, counted, send)


app.add_middleware(BodyLimit)

FEATURES = [  # route -> the feature its SIE calls are billed to (first match wins)
    (r"^/api/workspaces/[^/]+/ask$", "ask (questions and follow-ups)"), (r"^/api/ask$", "ask everything"),
    (r"^/api/workspaces/[^/]+/search", "search"), (r"^/api/workspaces$", "connect a database (profiling, PII, types)"),
    (r"^/api/systems$", "connect a system"), (r"^/api/(sqlite$|datasets/(file|url|sheets)$|workspaces/[^/]+/refresh$)", "files, URLs and SQLite (F28)"), (r"^/api/workspaces/[^/]+/system/", "company systems"),
    (r"^/api/workspaces/[^/]+/(columns|values)$", "column and value lookups"),
    (r"^/api/workspaces/[^/]+/suggestions$", "suggested questions"), (r"^/api/workspaces/[^/]+/insights?$", "insights"),
    (r"^/api/workspaces/[^/]+/unlock$", "unlock tables"), (r"^/api/workspaces/[^/]+/labels", "column labels (F40)"), (r"^/api/datasets", "datasets and ML"),
    (r"^/api/mcp/", "MCP generated tools"), (r"^/api/models/warm$", "warm-up"),
    (r"^/api/conversations", "conversation summaries"), (r"^/api/workspaces/[^/]+/(selftest|glossary|learned|packs)", "quality (F27)"), (r"^/api/workspaces/[^/]+/(query|tools)", "saved tools and queries"),
    (r"^/api/(org|orgs|alliances|shares|join|keys)\b", "alliances"), (r"^/api/(watches|workspaces/[^/]+/watches)", "Watches (F34)"), (r"^/api/knowledge", "knowledge base (F30)"), (r"^/api/policies", "Policies (F46)"),
]


@app.middleware("http")
async def meter(request: Request, call_next):
    """Bill each request's SIE calls to its feature, and say what the request cost in a response header."""
    path = request.url.path
    FEATURE.set(next((name for pat, name in FEATURES if re.search(pat, path)), "other"))
    spent = [0.0, 0]
    SPENT.set(spent)
    m = re.match(r"^/api/workspaces/([^/]+)/", path)
    bill = {"ws": m.group(1) if m else ""}  # F25: filled in by `who` (the org) and by ask everything (the source)
    BILL.set(bill)
    response = await call_next(request)
    if path.startswith("/api/"):  # always, so an answer that called no model says so (0 credits: free)
        response.headers["x-linkiq-sie-calls"] = str(spent[1])
        response.headers["x-linkiq-sie-credits"] = f"{spent[0]:.3f}"
    elif path.startswith("/static/"):  # revalidate each load (ETag: 304 when unchanged), so a plain reload shows new UI
        response.headers["Cache-Control"] = "no-cache"
    if spent[1]:
        if bill.get("org"):
            await run_in_threadpool(alliances.bill, bill["org"], bill["ws"], FEATURE.get(), spent[1], spent[0])
    return response


def who(request: Request) -> Who:
    header = request.headers.get("authorization", "")
    secret = header[7:].strip() if header.lower().startswith("bearer ") else request.cookies.get(COOKIE)
    w = auth.who(secret)
    if (bill := BILL.get()) is not None:
        bill["org"] = w.org
        bill["user"] = w.email  # F37: the member's own daily cap
    return w


TYPES = {"plan": dict, "arguments": dict, "left": dict, "right": dict, "auth": dict, "pinned": bool} | {k: str for k in (
    "name", "email", "password", "label", "url", "question", "conversation", "title", "reason", "category", "tool", "role",
    "kind", "base_url", "schema", "content", "filename", "format", "sheet", "text", "workspace", "key")}


def body_of(data: dict, *keys: str) -> list:
    """Body fields by name; a field sent with the wrong JSON type is a 422 (missing fields are None)."""
    out = [data.get(k) for k in keys]
    for k, v in zip(keys, out):
        if v is not None and (want := TYPES.get(k)) and not isinstance(v, want):
            raise Denied(422, "invalid_input", f"'{k}' must be {({str: 'text', dict: 'an object', bool: 'true or false'})[want]}.")
    return out


JSON = Body(default_factory=dict)


def client_ip(request: Request) -> str:
    return request.client.host if request.client else ""


def owned(w: Who) -> set[str]:
    return {ws for ws, r in w.roles.items() if r == "owner"}


def signed_in(secret: str, status: int = 200) -> JSONResponse:
    resp = JSONResponse({"ok": True}, status_code=status)
    resp.set_cookie(COOKIE, secret, httponly=True, samesite="lax", max_age=14 * 86400, path="/")
    return resp


# --- account ----------------------------------------------------------------------------------------------------------
@app.post("/api/signup")
def signup(request: Request, data: dict = JSON):
    name, email, password = body_of(data, "name", "email", "password")
    secret = auth.signup(name or "", email or "", password or "", client_ip(request))
    alliances.claim(str(email))  # F25: a declared admin email or a registered email domain joins its org
    return signed_in(secret, 201)


@app.post("/api/login")
def login(request: Request, data: dict = JSON):
    email, password = body_of(data, "email", "password")
    secret = auth.login(email or "", password or "", client_ip(request))
    alliances.claim(str(email))
    return signed_in(secret)


@app.post("/api/invites/accept")
def accept_invite(request: Request, data: dict = JSON, w: Who = Depends(who)):
    code = str(data.get("code") or "")
    if code.startswith(("liq_org_", "liq_ally_")):  # F25: joining an organization, or an org joining an alliance
        return alliances.accept(w, code)
    if code.startswith("liq_key_"):  # F25: a join key pasted into the invite box
        return alliances.use_key(w, code, client_ip(request))
    return auth.accept_invite(w, code)


@app.post("/api/logout")
def logout(request: Request):
    if request.cookies.get(COOKIE):
        auth.logout(request.cookies[COOKIE])
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(COOKIE, path="/")
    return resp


@app.get("/api/me")
def me(w: Who = Depends(who)):
    org = {"id": w.org, "role": w.org_role} if w.org else None
    listed = workspaces.listing(w)
    for item in listed:  # F25: a partner counts the tables its agreement shares
        if item["role"] == "partner":
            seen = service.view(w, item["id"], workspaces.get(item["id"]))["meta"]
            item["tables"], item["tools"] = len(seen.get("shared", [])), len(seen.get("tools", []))
            item["shared_by"] = w.scopes[item["id"]].org_name
    # The workspace a source belongs to: the organization that owns it, "shared" for a partner's source, else personal
    held = {r["workspace"]: r for r in store.all(
        "SELECT s.workspace, o.id, o.name FROM org_sources s JOIN orgs o ON o.id=s.org WHERE s.workspace IN "
        f"({','.join('?' * len(listed))})", [i["id"] for i in listed])} if listed else {}
    for item in listed:
        if item["role"] == "partner":
            item["space"] = {"id": "shared", "label": "Shared with you"}
        elif item["id"] in held:
            item["space"] = {"id": f"org:{held[item['id']]['id']}", "label": held[item["id"]]["name"]}
        else:
            item["space"] = {"id": "personal", "label": "Personal"}
    return {"name": w.name, "email": w.email, "via": w.via, "workspaces": listed, "org": org,
            "datasets_enabled": datasets.enabled(), "sie": sie.status(), "approvals": service.approvals.pending_count(w)}


@app.get("/api/mcp/manifest")
def mcp_manifest(w: Who = Depends(who)):
    """F18: MCP tools generated for this person (tables, saved tools, read-only system tools), with a version hash."""
    out = mcp_tools.manifest(w)
    out.pop("_targets", None)
    return out


@app.post("/api/mcp/tools/{name}/call")
def mcp_call(name: str, data: dict = JSON, w: Who = Depends(who)):
    args = data.get("arguments")
    require(args is None or isinstance(args, dict), 422, "invalid_input", "Inputs must be an object.")
    return mcp_tools.call(w, name, args)


@app.post("/api/mcp/tools/{name}/wrong")
def mcp_wrong(name: str, data: dict = JSON, w: Who = Depends(who)):
    """F29: a generated MCP tool gave a wrong result: propose a tested fix (an owner applies it in the web app)."""
    args, reason, expected, category = body_of(data, "arguments", "reason", "expected", "category")
    return mcp_tools.wrong(w, name, args, reason or "", expected or None, category or None)


@app.post("/api/turns/{turn}/wrong")
def turn_wrong(turn: str, data: dict = JSON, w: Who = Depends(who)):
    """F29: this answer is wrong, because …: one small-LLM call proposes a fix, LinkIQ tests it, an owner applies it."""
    reason, expected, category, apply_ = body_of(data, "reason", "expected", "category", "apply")
    return service.corrections.propose(w, turn, reason or "", expected or None, category or None, bool(apply_))


@app.get("/api/workspaces/{ws}/corrections")
def corrections(ws: str, w: Who = Depends(who)):
    return {"corrections": service.corrections.list(w, ws), "test_cases": service.corrections.cases(w, ws)}


@app.post("/api/corrections/{cid}/{action}")
def correction_action(cid: str, action: str, w: Who = Depends(who)):
    require(action in ("apply", "reject", "rollback"), 404, "no_action", "Apply, reject or roll back a correction.")
    return getattr(service.corrections, action)(w, cid)


@app.get("/api/tokens")
def tokens(w: Who = Depends(who)):
    return auth.tokens(w)


@app.post("/api/tokens")
def make_token(data: dict = JSON, w: Who = Depends(who)):
    label = body_of(data, "label")[0] or "MCP client"
    return {"token": auth.create_token(w, label), "note": "Shown once. It can read and ask; it can't change anything."}


@app.delete("/api/tokens/{token_id}")
def drop_token(token_id: str, w: Who = Depends(who)):
    auth.revoke_token(w, token_id)
    return {"ok": True}


# --- workspaces -------------------------------------------------------------------------------------------------------
@app.post("/api/workspaces")
def connect(data: dict = JSON, w: Who = Depends(who)):
    label, url = body_of(data, "label", "url")
    out = workspaces.connect(w, label or "", (url or "").strip())
    service.index.build_async(out["id"])  # F3: search index builds in the background
    service.start_selftest(out["id"])  # F27: the self-test and glossary seeding run in the background too
    return out


@app.get("/api/workspaces/{ws}")
def workspace(ws: str, w: Who = Depends(who)):
    require(w.can_read(ws), 403, "no_access", "You don't have access to that workspace.")
    info = service.view(w, ws, workspaces.get(ws))  # F25: a partner sees only what the agreement shares
    meta = info["meta"]
    if info["kind"] == "system":
        from .systems import public
        return {"id": ws, "label": info["label"], "kind": "system", "role": w.role(ws), "system": meta["system"],
                "tools": [public(t) for t in meta["tools"]], "tables": [], "fks": [], "writable": False, "lineage": None,
                "unlockable": [], "members": workspaces.members(ws) if w.owns(ws) else None,
                "share": {"from": (p := w.scopes[ws]).org_name, "tools": p.tools, "fixed": p.fixed, "rows": [],
                          "aggregate_only": False, "k": p.k} if w.role(ws) == "partner" else None}
    tables = [{"table": t, "rows": meta["rows"].get(t), "view": t in meta.get("views", []), "columns": [
        {"name": c["name"], "type": c["type"], "withheld": c["name"] in meta["pii"].get(t, []),
         "masked": c["name"] in meta.get("mask", {}).get(t, [])} for c in meta["tables"][t]]}
        for t in meta["shared"]]
    partner = w.role(ws) == "partner"
    lineage = None if partner else datasets.lineage(ws)
    if lineage and isinstance(lineage.get("source"), dict):  # the encrypted source URL stays on the server
        lineage = lineage | {"source": {k: v for k, v in lineage["source"].items() if k != "secret"}}
    return {"id": ws, "label": info["label"], "kind": info["kind"], "role": w.role(ws), "tables": tables,
            "file": {k: v for k, v in meta["file"].items() if k != "secret"} | {"engine": meta.get("engine")} if meta.get("file") and not partner else None,
            "fks": meta.get("fks", []), "writable": bool(meta.get("writable")) and not partner, "lineage": lineage,
            "share": {"from": (p := w.scopes[ws]).org_name, "aggregate_only": p.aggregate_only, "k": p.k,
                      "rows": list(p)} if partner else None,
            "unlockable": workspaces.unlockable(ws) if w.owns(ws) else [],
            "members": workspaces.members(ws) if w.owns(ws) else None}


@app.post("/api/systems")
def connect_system(data: dict = JSON, w: Who = Depends(who)):
    label, kind, url, base_url, auth_, schema = body_of(data, "label", "kind", "url", "base_url", "auth", "schema")
    require(schema is None or isinstance(schema, str), 422, "invalid_schema", "Paste the schema as text.")
    out = service.systems.connect(w, label or "", kind or "", url or "", auth_, base_url or None, schema or None)
    service.corrections.capture(w, out["id"])  # F29: test cases for later corrections, recorded in the background
    return out


@app.post("/api/workspaces/{ws}/system/refresh")
def refresh_system(ws: str, w: Who = Depends(who)):
    return service.systems.refresh(w, ws)


@app.patch("/api/workspaces/{ws}/system/tools")
def set_system_tool(ws: str, data: dict = JSON, w: Who = Depends(who)):
    name, enabled, acknowledge = body_of(data, "name", "enabled", "acknowledge")
    return service.systems.set_tool(w, ws, str(name or ""), bool(enabled), bool(acknowledge))


@app.post("/api/workspaces/{ws}/system/call")
def call_system_tool(ws: str, data: dict = JSON, w: Who = Depends(who)):
    name, arguments, question, conversation, confirmed = body_of(data, "tool", "arguments", "question", "conversation", "confirmed")
    require(arguments is None or isinstance(arguments, dict), 422, "invalid_input", "Inputs must be an object.")
    return service.call_tool(w, ws, str(name or ""), arguments, (question or "").strip()[:500], conversation, bool(confirmed))


@app.delete("/api/workspaces/{ws}")
def remove_workspace(ws: str, w: Who = Depends(who)):
    if workspaces.get(ws)["kind"] == "dataset":
        require(w.owns(ws), 403, "owner_only", "Only the owner can remove it.")
        stored = ((datasets.lineage(ws) or {}).get("source") or {}).get("stored")
        datasets.remove(ws, w.id, uuid.uuid4().hex)
        if stored:
            files.document(stored).unlink(missing_ok=True)  # F41: the original document goes with the dataset
    else:
        sqlite_file = workspaces.url(ws) if workspaces.get(ws)["meta"].get("engine") in FILE_ENGINES else None
        workspaces.remove(w, ws)
        if sqlite_file:
            files.remove(sqlite_file)  # the stored copy goes with the workspace
    service.index.forget(ws)  # stored vectors go with the workspace
    service.drop_adaptation(ws)  # and its glossary and self-test report (F27)
    return {"ok": True}


@app.post("/api/workspaces/{ws}/unlock")
def unlock(ws: str, data: dict = JSON, w: Who = Depends(who)):
    out = workspaces.unlock(w, ws, data.get("table", ""))
    service.index.build_async(ws)
    return out


@app.post("/api/workspaces/{ws}/members")
def invite(ws: str, data: dict = JSON, w: Who = Depends(who)):
    email, role = body_of(data, "email", "role")
    return workspaces.invite(w, ws, email or "", role or "analyst")


@app.put("/api/workspaces/{ws}/members/{email}/scope")
def set_scope(ws: str, email: str, data: dict = JSON, w: Who = Depends(who)):
    """F20: limit an analyst to some rows (region, team, country...): {"rules": [{"table", "column", "values"}]}."""
    return service.set_scope(w, ws, email, data.get("rules") or [])


@app.delete("/api/workspaces/{ws}/members/{email}")
def uninvite(ws: str, email: str, w: Who = Depends(who)):
    workspaces.remove_member(w, ws, email)
    return {"ok": True}


@app.get("/api/workspaces/{ws}/activity")
def activity(ws: str, w: Who = Depends(who)):
    require(w.can_read(ws), 403, "no_access", "You don't have access to that workspace.")
    mine = "" if w.owns(ws) else " AND a.actor=?"
    args = (ws,) if w.owns(ws) else (ws, w.id)
    return store.all("SELECT a.seq, a.action, a.outcome, a.detail, a.created, u.name AS actor FROM audit a LEFT JOIN users u "
                     f"ON u.id=a.actor WHERE a.workspace=?{mine} ORDER BY a.seq DESC LIMIT 200", args)


@app.get("/api/workspaces/{ws}/analytics")
def analytics(ws: str, days: int = 14, w: Who = Depends(who)):
    """Deterministic dashboard analytics: owners see the workspace, others see only their own usage."""
    return service.analytics(w, ws, days)


# --- ask ----------------------------------------------------------------------------------------------------------------
@app.post("/api/workspaces/{ws}/ask")
def ask(ws: str, data: dict = JSON, w: Who = Depends(who)):
    question, conversation, choice = body_of(data, "question", "conversation", "choice")
    return service.ask(w, ws, question or "", conversation, choice if isinstance(choice, dict) else None)


@app.post("/api/ask")
def ask_everything(data: dict = JSON, w: Who = Depends(who)):
    """F19: one question across every source you can read; asks back when the source isn't clear."""
    question, conversation, ws = body_of(data, "question", "conversation", "workspace")
    out = service.ask_all(w, question or "", conversation, ws)
    if (bill := BILL.get()) is not None and out.get("workspace"):
        bill["ws"] = out["workspace"]  # bill the routed source (F25)
    return service.budget_note(out)


@app.post("/api/workspaces/{ws}/query")
def query(ws: str, data: dict = JSON, w: Who = Depends(who)):
    return service.run_plan(w, ws, body_of(data, "plan")[0] or {})


@app.get("/api/workspaces/{ws}/search")
def search(ws: str, q: str, mode: str = "hybrid", w: Who = Depends(who)):
    return service.search(w, ws, q, mode=mode)


@app.get("/api/workspaces/{ws}/search/status")
def search_status(ws: str, w: Who = Depends(who)):
    require(w.can_read(ws), 403, "no_access", "You don't have access to that workspace.")
    return service.index.status.get(ws) or {"state": "not built"}


@app.post("/api/workspaces/{ws}/search/build")
def search_build(ws: str, w: Who = Depends(who)):
    require(w.owns(ws), 403, "owner_only", "Only the owner can rebuild the index.")
    service.index.build_async(ws)
    return {"started": True}


@app.post("/api/workspaces/{ws}/feedback")
def feedback(ws: str, data: dict = JSON, w: Who = Depends(who)):
    question, plan, helpful = body_of(data, "question", "plan", "helpful")
    return service.feedback(w, ws, question or "", plan or {}, bool(helpful))


@app.post("/api/workspaces/{ws}/insight")
def insight(ws: str, data: dict = JSON, w: Who = Depends(who)):
    question, plan = body_of(data, "question", "plan")
    return service.insight(w, ws, question or "", plan or {})


@app.get("/api/workspaces/{ws}/insights")
def insights(ws: str, w: Who = Depends(who)):
    return service.insights(w, ws)


@app.get("/api/workspaces/{ws}/columns")
def find_columns(ws: str, q: str, w: Who = Depends(who)):
    return service.columns(w, ws, q)


@app.get("/api/workspaces/{ws}/values")
def match_values(ws: str, q: str, w: Who = Depends(who)):
    return service.values(w, ws, q)


@app.post("/api/datasets/joins")
def joins(data: dict = JSON, w: Who = Depends(who)):
    left, right = body_of(data, "left", "right")
    return service.joins(w, left or {}, right or {})


@app.get("/api/models")
def models(w: Who = Depends(who)):
    return service.models()


@app.get("/api/costs")
def costs(w: Who = Depends(who)):
    """What Superlinked SIE calls cost: per feature and per model since start, and the SIE Cloud balance."""
    return sie.costs() | {"balance": sie.balance()}


@app.post("/api/models/warm")
def warm(w: Who = Depends(who)):
    return service.warm()


@app.get("/api/workspaces/{ws}/suggestions")
def suggestions(ws: str, context: str = "", detail: bool = False, w: Who = Depends(who)):
    """detail=true: {questions, checked} so the UI can mark questions the self-test proved (F43)."""
    return service.suggestions(w, ws, context, detail)


@app.get("/api/conversations")
def conversations(ws: str | None = None, w: Who = Depends(who)):
    return service.conversations(w, ws)


@app.post("/api/conversations/cards")
def save_card(data: dict = JSON, w: Who = Depends(who)):
    """Keep an in-chat card (source map, policy answer, costs, sources, summary) in a conversation."""
    ws, conv, question, card, message, payload = body_of(data, "workspace", "conversation", "question", "card", "message", "data")
    return service.save_card(w, ws or "", conv, question or "", card or "", message or "", payload)


@app.get("/api/conversations/{cid}")
def conversation(cid: str, w: Who = Depends(who)):
    return service.conversation(w, cid)


@app.patch("/api/conversations/{cid}")
def update_conversation(cid: str, data: dict = JSON, w: Who = Depends(who)):
    title, pinned = body_of(data, "title", "pinned")
    service.update_conversation(w, cid, title, pinned)
    return {"ok": True}


@app.delete("/api/conversations/{cid}")
def delete_conversation(cid: str, w: Who = Depends(who)):
    service.delete_conversation(w, cid)
    return {"ok": True}


@app.get("/api/turns/{turn}/export")
def export_turn(turn: str, format: str = "csv", w: Who = Depends(who)):
    """An answer as csv, json or md, rows recomputed (up to 1,000) under your current access."""
    body, media, name = service.export_turn(w, turn, format)
    return PlainTextResponse(body, media_type=media, headers={"Content-Disposition": f'attachment; filename="{name}"'})


@app.get("/api/conversations/{cid}/export")
def export_conversation(cid: str, format: str = "md", w: Who = Depends(who)):
    body, media, name = service.export_conversation(w, cid, format)
    return PlainTextResponse(body, media_type=media, headers={"Content-Disposition": f'attachment; filename="{name}"'})


@app.get("/api/conversations/{cid}/summary")
def summary(cid: str, w: Who = Depends(who)):
    return service.summary(w, cid)


# --- F27: LinkIQ adapts to each source ------------------------------------------------------------------------------------
@app.get("/api/workspaces/{ws}/selftest")
def selftest(ws: str, w: Who = Depends(who)):
    """The self-test score (right / asked back / wrong); owners also get each question, its plans and the outcome."""
    return service.selftest_report(w, ws)


@app.post("/api/workspaces/{ws}/selftest")
def selftest_run(ws: str, w: Who = Depends(who)):
    return service.rerun_selftest(w, ws)


@app.get("/api/workspaces/{ws}/tools/suggested")
def tools_suggested(ws: str, w: Who = Depends(who)):
    return {"suggestions": service.suggested_tools(w, ws)}


# --- F30: the shared knowledge base ------------------------------------------------------------------------------------
@app.get("/api/knowledge")
def knowledge(w: Who = Depends(who)):
    return service.knowledge.overview(w)


@app.get("/api/knowledge/graph")
def knowledge_graph(w: Who = Depends(who)):
    """F45: sources as nodes (what each offers) and the value links between them, for the Connections page."""
    return service.knowledge.graph(w)


# --- F46: policies (access-controlled GraphRAG) ---------------------------------------------------------------------
@app.post("/api/policies/ask")
def policies_ask(data: dict = JSON, w: Who = Depends(who)):
    return service.policies.ask(w, data.get("question"))


@app.get("/api/policies/graph")
def policies_graph(w: Who = Depends(who)):
    return service.policies.overview(w)


@app.post("/api/knowledge/notes")
def knowledge_note(data: dict = JSON, w: Who = Depends(who)):
    return service.knowledge.add_note(w, str(data.get("workspace") or ""), data.get("text"), data.get("table") or None,
                                      data.get("column") or None)


@app.delete("/api/knowledge/notes/{note}")
def knowledge_note_delete(note: str, w: Who = Depends(who)):
    service.knowledge.delete_note(w, note)
    return {"ok": True}


# --- findings: results of a demo or check run, kept in the app to show ----------------------------------------------
@app.post("/api/findings")
def findings_add(data: dict = JSON, w: Who = Depends(who)):
    require(w.via == "session", 403, "session_only", "Findings are saved from a signed-in session.")
    title = " ".join(str(data.get("title") or "").split())[:120]
    items = data.get("items")
    require(title and isinstance(items, list) and isinstance(data.get("summary"), dict), 422, "invalid_findings",
            "Send a title, a summary object and a list of items.")
    fid = uuid.uuid4().hex[:12]
    with service.store.tx() as db:
        db.execute("INSERT INTO findings VALUES (?,?,?,?,?,?)", (fid, w.id, title, time.time(),
                   json.dumps(data["summary"], default=str), json.dumps(items[:500], default=str)))
    return {"id": fid}


@app.get("/api/findings")
def findings_list(w: Who = Depends(who)):
    rows = service.store.all("SELECT id, title, created, summary FROM findings WHERE user_id=? ORDER BY created DESC LIMIT 50", (w.id,))
    return {"findings": [r | {"summary": json.loads(r["summary"])} for r in rows]}


@app.get("/api/findings/{fid}")
def findings_get(fid: str, w: Who = Depends(who)):
    row = service.store.one("SELECT * FROM findings WHERE id=? AND user_id=?", (fid, w.id))
    require(row, 404, "no_findings", "No such findings.")
    return row | {"summary": json.loads(row["summary"]), "items": json.loads(row["items"])}


@app.get("/api/workspaces/{ws}/glossary")
def glossary(ws: str, w: Who = Depends(who)):
    return service.glossary_list(w, ws)


@app.put("/api/workspaces/{ws}/glossary")
def glossary_put(ws: str, data: dict = JSON, w: Who = Depends(who)):
    """{"entry": {term, kind, definition, aliases?, note?, active?}} | {"remove": term} | {"entries": [...]}."""
    return service.glossary_put(w, ws, data)


@app.post("/api/workspaces/{ws}/glossary/suggestions")
def glossary_suggest(ws: str, data: dict = JSON, w: Who = Depends(who)):
    """{"entry": {...}}: keep a definition given in a clarification (owners: saved; others: a suggestion for owners)."""
    return service.glossary_suggest(w, ws, data)


@app.get("/api/workspaces/{ws}/packs")
def packs(ws: str, w: Who = Depends(who)):
    """F44: industry starter packs, with the terms each would bind on this source."""
    return service.packs_list(w, ws)


@app.post("/api/workspaces/{ws}/packs/{pack}")
def pack_apply(ws: str, pack: str, w: Who = Depends(who)):
    return service.pack_apply(w, ws, pack)


@app.get("/api/workspaces/{ws}/learned")
def learned(ws: str, w: Who = Depends(who)):
    return service.learned(w, ws)


@app.delete("/api/workspaces/{ws}/learned/{item}")
def forget_learned(ws: str, item: int, w: Who = Depends(who)):
    service.forget_learned(w, ws, item)
    return {"ok": True}


# --- saved tools ----------------------------------------------------------------------------------------------------------
@app.get("/api/workspaces/{ws}/tools")
def tools(ws: str, w: Who = Depends(who)):
    return service.saved_tools(w, ws)


@app.post("/api/workspaces/{ws}/tools")
def save_tool(ws: str, data: dict = JSON, w: Who = Depends(who)):
    name, question, plan = body_of(data, "name", "question", "plan")
    return service.save_tool(w, ws, name or "", question or "", plan or {})


@app.patch("/api/workspaces/{ws}/tools/{slug}")
def update_tool(ws: str, slug: str, data: dict = JSON, w: Who = Depends(who)):
    """Edit a saved tool: its name, the question it answers, and its plan or system-tool inputs (checked like a new one)."""
    name, question, plan = body_of(data, "name", "question", "plan")
    return service.update_tool(w, ws, slug, name, question, plan)


@app.post("/api/workspaces/{ws}/tools/{slug}/run")
def run_tool(ws: str, slug: str, w: Who = Depends(who)):
    return service.run_tool(w, ws, slug)


@app.delete("/api/workspaces/{ws}/tools/{slug}")
def delete_tool(ws: str, slug: str, w: Who = Depends(who)):
    service.delete_tool(w, ws, slug)
    return {"ok": True}


# --- datasets -------------------------------------------------------------------------------------------------------------
def _datasets_on():
    datasets.ensure()


@app.get("/api/datasets")
def list_datasets(w: Who = Depends(who)):
    if not datasets.enabled():
        return {"enabled": False, "datasets": [], "sources": []}
    return {"enabled": True, "datasets": datasets.mine(w.id, [ws for ws, r in w.roles.items() if r != "partner"]),
            "sources": datasets.catalog_for(sorted(owned(w)))}


@app.post("/api/datasets/preview")
def preview_dataset(data: dict = JSON, w: Who = Depends(who)):
    _datasets_on()
    return datasets.preview(data, owned(w))


@app.post("/api/datasets")
def create_dataset(data: dict = JSON, w: Who = Depends(who)):
    _datasets_on()
    require(w.via == "session", 403, "session_only", "Build datasets from the web app.")
    out = datasets.create(data, owned(w), w.id, w.email, uuid.uuid4().hex)
    if out.get("workspace"):
        service.start_selftest(out["workspace"])  # F27
    return out


@app.post("/api/datasets/csv")
def upload_csv(data: dict = JSON, w: Who = Depends(who)):
    _datasets_on()
    require(w.via == "session", 403, "session_only", "Upload from the web app.")
    out = datasets.import_csv(data.get("name") or "", data.get("text") or "", data.get("key"), w.id, w.email, uuid.uuid4().hex)
    if out.get("workspace"):
        service.start_selftest(out["workspace"])  # F27
    return out


# --- more source kinds (F28): files, file URLs, Google Sheets, SQLite/DuckDB/Parquet files ---------------------------
def _file_dataset(w: Who, name: str, data: bytes, fmt: str | None, hint: str, sheet, key, source: dict | None, sheets=None):
    fmt = connectors.doc_format(data, fmt, hint) or fmt or connectors.detect(data, hint)
    if fmt in connectors.DOC_FORMATS:
        return _document_dataset(w, name, data, fmt, hint, key, source)
    require(fmt not in ("sqlite", "duckdb", "parquet"), 422, "is_sqlite",
            f"That's a {dict(sqlite='SQLite', duckdb='DuckDB', parquet='Parquet').get(fmt)} file: connect it as a database file instead.")
    if sheets is not None:  # several sheets of one workbook: a table each, in one dataset
        require(fmt == "xlsx", 422, "invalid_format", "Choosing sheets works for Excel (.xlsx) files.")
        parts = connectors.xlsx_csvs(data, sheets)
        info = {"sheets": [s for s, _, _ in parts]}
        made = datasets.import_tables(name, [(s, text) for s, text, _ in parts], key, w.id, w.email, uuid.uuid4().hex,
                                      source=source or {"type": "upload", "format": fmt, "file": str(hint)[:120], **info})
    else:
        text, info = connectors.to_csv(data, fmt, str(sheet) if sheet else None)
        made = datasets.import_csv(name, text, key, w.id, w.email, uuid.uuid4().hex,
                                   source=source or {"type": "upload", "format": fmt, "file": str(hint)[:120], **info})
    store.audit(made["workspace"], w.id, "file.import", format=fmt, rows=made["dataset"]["rows"], via="url" if source else "upload")
    service.index.build_async(made["workspace"])
    return made | {"format": fmt, **info}


def _document_dataset(w: Who, name: str, data: bytes, fmt: str, hint: str, key, source: dict | None):
    """F41: each table Docling finds in a PDF or page image becomes a dataset table `<file>_<n>` (the same import, so
    personal data is withheld or masked as for any file). The original is kept under files/ for refresh."""
    from .guard import kept_note
    trace: list = []
    tables, model, flags = connectors.read_document(sie, data, fmt, trace)
    stem = re.sub(r"[^a-z0-9]+", "_", Path(str(hint).split("?")[0]).stem.lower()).strip("_")[:20] or "document"
    labels = [f"{stem}_{t['index']}" for t in tables]
    stored = files.store_document(data, fmt)
    source = (source or {"type": "upload", "file": str(hint)[:120]}) | {
        "format": fmt, "stored": stored, "model": model, "extracted": time.time(), "guard": flags[:50],
        "provenance": [{"sheet": label, "page": t["page"], "index": t["index"], "model": model, "rows": len(t["rows"])}
                       for label, t in zip(labels, tables)]}
    try:
        made = datasets.import_tables(name, [(label, connectors.table_csv(t)) for label, t in zip(labels, tables)], key,
                                      w.id, w.email, uuid.uuid4().hex, source=source)
    except Exception:
        files.document(stored).unlink(missing_ok=True)
        raise
    store.audit(made["workspace"], w.id, "file.import", format=fmt, rows=made["dataset"]["rows"], via="url" if "secret" in source else "upload",
                tables=len(tables), model=model)
    service.index.build_async(made["workspace"])
    return made | {"format": fmt, "trace": trace, "tables": source["provenance"],
                   **({"guard": {"flags": flags, "note": kept_note(flags)}} if flags else {})}


def _refresh_document(w: Who, ws: str, found: dict, source: dict) -> dict:
    """F41: read the document again (fetched again when it came from a URL) and replace each table in place."""
    if source.get("secret"):
        _, _, raw = connectors.fetch(http, workspaces.fernet.decrypt(source["secret"].encode()).decode(), connectors.MAX_FILE_BYTES)
    else:
        raw = files.document(source["stored"]).read_bytes()
    fmt = connectors.doc_format(raw, source["format"])
    trace: list = []
    tables, model, flags = connectors.read_document(sie, raw, fmt, trace)
    labels = [p["sheet"] for p in source.get("provenance") or []]
    require(len(tables) == len(labels), 422, "document_changed", f"The document now reads as {len(tables)} table(s), not "
            f"{len(labels)}. Import it again as a new dataset.")
    if source.get("secret"):
        files.store_document(raw, fmt, source["stored"])
    fresh = source | {"fetched": time.time(), "extracted": time.time(), "model": model, "guard": flags[:50],
                      "provenance": [{"sheet": label, "page": t["page"], "index": t["index"], "model": model, "rows": len(t["rows"])}
                                     for label, t in zip(labels, tables)]}
    by_sheet = {t["sheet"]: t["table"] for t in found.get("tables") or []}
    for label, t in zip(labels, tables):
        out = datasets.replace_csv(ws, connectors.table_csv(t), fresh, w.id, uuid.uuid4().hex, table=by_sheet.get(label))
    return out | {"trace": trace, "tables": fresh["provenance"]}


def _sheets_arg(sheets):
    require(sheets is None or (isinstance(sheets, list) and all(isinstance(s, str) for s in sheets)), 422, "no_sheet",
            "Sheets must be a list of sheet names.")
    return sheets or None


@app.post("/api/datasets/sheets")
def list_sheets(data: dict = JSON, w: Who = Depends(who)):
    """The worksheets of an Excel workbook (base64 `content`, or a public `url`), to choose which ones to import."""
    _datasets_on()
    require(w.via == "session", 403, "session_only", "Upload from the web app.")
    content, url = body_of(data, "content", "url")
    if url:
        _, _, raw = connectors.fetch(http, str(url).strip(), connectors.MAX_FILE_BYTES)
    else:
        raw = connectors.decode(content, connectors.MAX_FILE_BYTES)
    require(connectors.detect(raw) == "xlsx", 422, "invalid_format", "That isn't an Excel (.xlsx) workbook.")
    return {"sheets": connectors.xlsx_sheets(raw)}


@app.post("/api/datasets/file")
def upload_file(data: dict = JSON, w: Who = Depends(who)):
    """A CSV, Excel (.xlsx) or JSON file (base64 in `content`, or CSV/JSON as `text`) as a dataset table. `sheets`: several
    sheets of a workbook, a table each."""
    _datasets_on()
    require(w.via == "session", 403, "session_only", "Upload from the web app.")
    name, fmt, filename, text, content, sheet, key, sheets = body_of(data, "name", "format", "filename", "text", "content", "sheet", "key", "sheets")
    require(fmt in (None, "", *connectors.FORMATS, *connectors.DOC_FORMATS), 422, "invalid_format",
            "Import a CSV, Excel (.xlsx), JSON, PDF, PNG or JPEG file.")
    raw = str(text).encode() if text else connectors.decode(content, connectors.MAX_FILE_BYTES)
    require(len(raw) <= connectors.MAX_FILE_BYTES, 413, "too_large", "Files up to 20 MB.")
    return _file_dataset(w, name or "", raw, fmt or None, filename or "", sheet, key, None, _sheets_arg(sheets))


@app.post("/api/datasets/url")
def import_url(data: dict = JSON, w: Who = Depends(who)):
    """A public CSV, Excel or JSON URL, or a Google Sheet shared by link, as a dataset table that can be refreshed."""
    _datasets_on()
    require(w.via == "session", 403, "session_only", "Import from the web app.")
    name, url, fmt, sheet, key, sheets = body_of(data, "name", "url", "format", "sheet", "key", "sheets")
    require(fmt in (None, "", *connectors.FORMATS, *connectors.DOC_FORMATS), 422, "invalid_format",
            "Import a CSV, Excel (.xlsx), JSON, PDF, PNG or JPEG file.")
    sheets = _sheets_arg(sheets)
    url = str(url or "").strip()
    target = connectors.sheets_url(url) or url
    final, ctype, raw = connectors.fetch(http, target, connectors.MAX_FILE_BYTES)
    fmt = fmt or ("csv" if target != url else connectors.detect(raw, f"{final} {ctype}"))
    require(not (target != url and raw.lstrip()[:15].lower().startswith((b"<!doctype", b"<html"))), 422, "sheet_private",
            "Google answered with a web page, not the sheet: share it as \"Anyone with the link\" (Viewer) and try again.")
    source = connectors.source_of(url, final, fmt, {"sheets": sheets} if sheets else {"sheet": sheet} if sheet else {}, workspaces.encrypt)
    return _file_dataset(w, name or "", raw, fmt, final, sheet, key, source, sheets)


def _db_parts(content, files_, url, filename=None) -> tuple[list[tuple[str, bytes]], dict]:
    """The bytes of a database file from a URL, one upload (`content`) or several Parquet uploads (`files`)."""
    if url:
        url = str(url).strip()
        final, _, raw = connectors.fetch(http, url, connectors.MAX_SQLITE_BYTES)
        return [(final.rsplit("/", 1)[-1].split("?")[0] or "table", raw)], {"url": connectors.display_url(url), "secret": workspaces.encrypt(url)}
    if files_:
        require(isinstance(files_, list) and len(files_) <= connectors.MAX_PARQUET_FILES and all(isinstance(f, dict) for f in files_),
                422, "no_file", f"Choose 1 to {connectors.MAX_PARQUET_FILES} files.")
        parts = [(str(f.get("filename") or f"table_{i + 1}")[:120], connectors.decode(f.get("content"), connectors.MAX_SQLITE_BYTES))
                 for i, f in enumerate(files_)]
        require(sum(len(b) for _, b in parts) <= connectors.MAX_SQLITE_BYTES, 413, "too_large", "Files up to 200 MB together.")
        return parts, {}
    return [(str(filename or "table")[:120], connectors.decode(content, connectors.MAX_SQLITE_BYTES))], {}


def _store_db(parts: list[tuple[str, bytes]], replace: str | None = None) -> tuple[str, dict]:
    """A SQLite or DuckDB file as it is, or Parquet files as one DuckDB file (a table each)."""
    kinds = {connectors.db_kind(raw) for _, raw in parts}
    if kinds == {"parquet"}:
        return files.store_parquet(parts, replace)
    require(len(parts) == 1, 422, "invalid_file", "Several files work for Parquet; a database is one SQLite or DuckDB file.")
    return files.store(parts[0][1], replace)


def _refresh_file(w: Who, ws: str, found: dict, source: dict) -> dict:
    """A URL import or Google Sheet, fetched again."""
    require(source.get("secret"), 422, "not_refreshable", "Only datasets imported from a URL, a Google Sheet or a document can be refreshed.")
    url = workspaces.fernet.decrypt(source["secret"].encode()).decode()
    final, ctype, raw = connectors.fetch(http, connectors.sheets_url(url) or url, connectors.MAX_FILE_BYTES)
    fresh = source | {"fetched": time.time()}
    if source.get("sheets"):  # several sheets of one workbook: each table again
        by_sheet = {t["sheet"]: t["table"] for t in found.get("tables") or []}
        for sheet, text, _ in connectors.xlsx_csvs(raw, source["sheets"]):
            out = datasets.replace_csv(ws, text, fresh, w.id, uuid.uuid4().hex, table=by_sheet.get(sheet))
    else:
        text, extra = connectors.to_csv(raw, source.get("format") or "csv", source.get("sheet"))
        out = datasets.replace_csv(ws, text, fresh, w.id, uuid.uuid4().hex)
    return out


@app.post("/api/workspaces/{ws}/refresh")
def refresh_source(ws: str, data: dict = JSON, w: Who = Depends(who)):
    """Fetch a URL import or Google Sheet again (or a database file from its URL) and replace its rows in place. For a
    database file, a new version can be uploaded instead (`content`, or Parquet `files`): same workspace, members and
    row rules, profiled again."""
    require(w.owns(ws), 403, "owner_only", "Only the owner can refresh a source.")
    require(w.via == "session", 403, "session_only", "Refresh from the web app.")
    content, files_, filename = body_of(data, "content", "files", "filename")
    info = workspaces.get(ws)
    if info["kind"] == "dataset":
        require(not content and not files_, 422, "not_refreshable", "Upload a new version of database files only; import a new file as a new dataset.")
        found = datasets.lineage(ws) or {}
        source = found.get("source") or {}
        if source.get("format") in connectors.DOC_FORMATS and source.get("stored"):
            out = _refresh_document(w, ws, found, source)
        else:
            out = _refresh_file(w, ws, found, source)
    else:
        file = info["meta"].get("file") or {}
        require(info["meta"].get("engine") in FILE_ENGINES, 422, "not_refreshable", "Only files and URL imports can be refreshed.")
        if content or files_:  # a new version, uploaded
            parts, _ = _db_parts(content, files_, None, filename)
            file = {k: v for k, v in file.items() if k not in ("url", "secret")} | ({"name": str(filename)[:120]} if filename else {})
        else:
            require(file.get("secret"), 422, "not_refreshable", "Upload a new version of the file: it wasn't imported from a URL.")
            parts, _ = _db_parts(None, None, workspaces.fernet.decrypt(file["secret"].encode()).decode())
        _, facts = _store_db(parts, replace=re.sub(r"^(sqlite|duckdb)://", "", workspaces.url(ws)))
        info["meta"]["file"] = {k: v for k, v in file.items() if k != "parquet"} | facts
        workspaces.save_meta(ws, info["meta"])
        out = {"workspace": ws, **{k: v for k, v in facts.items() if k != "sha256"}}
    reloaded = workspaces.reload(ws)
    store.audit(ws, w.id, "source.refresh", rows=sum(reloaded["rows"].values()), via="upload" if content or files_ else "url")
    service.index.build_async(ws)
    return out | {"withheld": reloaded["withheld"], "masked": reloaded["masked"], "rows": reloaded["rows"],
                  "unlockable": workspaces.unlockable(ws) if info["kind"] != "dataset" else []}


@app.post("/api/sqlite")
def connect_sqlite(data: dict = JSON, w: Who = Depends(who)):
    """A database file as a read-only database workspace: a SQLite or DuckDB file (base64 in `content`, or a public
    `url`), or Parquet files (`files`: [{filename, content}], or one by `url`), stored as one DuckDB file."""
    require(w.via == "session", 403, "session_only", "Connect databases from the web app.")
    label, content, url, filename, files_ = body_of(data, "label", "content", "url", "filename", "files")
    workspaces.check_label(label or "")
    parts, file = _db_parts(content, files_, url, filename)
    file = {"name": str(filename or (parts[0][0] if url else ""))[:120]} | file
    path, facts = _store_db(parts)
    try:
        out = workspaces.connect(w, label or "", path, file=file | facts)
    except Exception:
        files.remove(path)
        raise
    service.index.build_async(out["id"])
    return out | {"engine": facts["engine"], "parquet": facts.get("parquet")}


@app.post("/api/workspaces/{ws}/system/snapshot")
def snapshot_system(ws: str, data: dict = JSON, w: Who = Depends(who)):
    """A system tool's result, saved as a dataset table: joinable with databases, askable, exportable, an MCP tool.
    Runs the read-only tool exactly as a call would (URL checks, schema, personal data withheld or masked); the new
    dataset is profiled again like any upload. Refresh it by taking a new snapshot."""
    require(w.via == "session", 403, "session_only", "Take snapshots from the web app.")
    # like datasets built from databases, a copy of a system's rows is made only by its owner: the copy is owned by
    # whoever takes it, and an owner can invite people and share it with an alliance (systems can't be shared)
    require(w.owns(ws), 403, "owner_only", "Only the system's owner can save its rows as a dataset.")
    _datasets_on()
    name, tool, arguments = body_of(data, "name", "tool", "arguments")
    require(arguments is None or isinstance(arguments, dict), 422, "invalid_input", "Inputs must be an object.")
    require(workspaces.get(ws) and workspaces.get(ws)["kind"] == "system", 404, "not_a_system", "That isn't a connected system.")
    result = service.systems.call(w, ws, str(tool or ""), arguments or {})
    require(result["rows"], 422, "empty", "That call returned no rows, so there's nothing to save.")
    buf = io.StringIO()
    out = csv.DictWriter(buf, fieldnames=result["columns"], extrasaction="ignore")
    out.writeheader()
    for row in result["rows"]:
        out.writerow({k: (json.dumps(v) if isinstance(v, (dict, list)) else v) for k, v in row.items()})
    source = {"system": ws, "label": workspaces.get(ws)["label"], "tool": tool, "arguments": arguments or {},
              "call": result.get("call"), "rows": len(result["rows"]), "taken": time.time()}
    made = datasets.import_csv(name or "", buf.getvalue(), None, w.id, w.email, uuid.uuid4().hex, source=source)
    store.audit(ws, w.id, "system.snapshot", tool=tool, rows=len(result["rows"]), dataset=made.get("workspace"))
    service.index.build_async(made["workspace"])
    service.start_selftest(made["workspace"])  # F27
    return made | {"source": source, "withheld_columns": result.get("withheld_columns"), "masked": result.get("masked")}


@app.get("/api/datasets/{ws}/profile")
def profile(ws: str, table: str, w: Who = Depends(who)):
    require(w.owns(ws), 403, "owner_only", "Prepare datasets you own.")
    return datasets.profile(ws, table)


@app.post("/api/datasets/{ws}/recipe")
def recipe(ws: str, data: dict = JSON, w: Who = Depends(who)):
    require(w.owns(ws), 403, "owner_only", "Prepare datasets you own.")
    share = str(data.get("test_share") or 20)
    require(share.isdigit() and 0 < int(share) < 100, 422, "invalid_input", "'test_share' must be a whole percent (1–99).")
    prof = datasets.profile(ws, data.get("table") or "")
    return datasets.recipe(prof, data.get("target"), data.get("exclude"), int(share))


@app.post("/api/datasets/{ws}/prepare")
def prepare(ws: str, data: dict = JSON, w: Who = Depends(who)):
    require(w.owns(ws), 403, "owner_only", "Prepare datasets you own.")
    recipe = data.get("recipe")
    require(isinstance(recipe, dict) and isinstance(recipe.get("table"), str) and "." in recipe["table"], 422,
            "invalid_recipe", "Send the recipe LinkIQ made for one of this dataset's tables.")
    result = datasets.apply_recipe(ws, recipe, w.id, uuid.uuid4().hex)
    workspaces.refresh(ws)
    return result


@app.get("/api/workspaces/{ws}/labels")
def label_jobs(ws: str, w: Who = Depends(who)):
    """F40: the label jobs of a dataset, with progress (poll while one is running)."""
    return {"jobs": labeller.jobs(w, ws)}


@app.post("/api/workspaces/{ws}/labels")
def start_labels(ws: str, data: dict = JSON, w: Who = Depends(who)):
    """F40: {table, column, labels: [name or {name, description}], threshold?}. Starts (or resumes) the job."""
    _datasets_on()
    return labeller.start(w, ws, data)


@app.post("/api/workspaces/{ws}/labels/{job}/cancel")
def cancel_labels(ws: str, job: str, w: Who = Depends(who)):
    return labeller.cancel(w, ws, job)


@app.get("/api/datasets/{ws}/recipe.py", response_class=PlainTextResponse)
def recipe_py(ws: str, table: str, w: Who = Depends(who)):
    require(w.can_read(ws) and w.role(ws) != "partner", 403, "no_access", "You don't have access to that dataset.")
    found = datasets.lineage(ws) or {}
    stored = found.get(f"recipe:{table}") or found.get(f"recipe:{table.split('.', 1)[-1]}")  # the UI links schema.table
    require(stored, 404, "no_recipe", "That table wasn't prepared by LinkIQ.")
    return python_recipe(stored)


@app.get("/api/workspaces/{ws}/export")
def export(ws: str, table: str, w: Who = Depends(who)):
    require(w.can_read(ws), 403, "no_access", "You don't have access to that workspace.")
    require(table in workspaces.get(ws)["meta"]["shared"], 404, "unknown_table", "That table isn't shared.")
    require(not w.scopes.get(ws), 403, "scoped", "Your access covers only some rows here, so whole-table export is off.")
    withheld = set(workspaces.withheld(ws).get(table, []))
    store.audit(ws, w.id, "export", table=table, via=w.via)
    name = table.replace(".", "_") + ".csv"
    return StreamingResponse(datasets.export_csv(ws, table, withheld), media_type="text/csv",
                             headers={"Content-Disposition": f'attachment; filename="{name}"'})


# --- organizations and alliances (F25) ------------------------------------------------------------------------------------
@app.get("/api/org")
def org_overview(w: Who = Depends(who)):
    """Your organization: members, sources, alliances, sharing agreements (outgoing, for admins) and shares you get."""
    return alliances.overview(w)


@app.post("/api/orgs")
def create_org(data: dict = JSON, w: Who = Depends(who)):
    return alliances.create_org(w, str(data.get("name") or ""))


@app.post("/api/org/members")
def invite_org_member(data: dict = JSON, w: Who = Depends(who)):
    email, role = body_of(data, "email", "role")
    return alliances.invite_member(w, str(email or ""), str(role or "member"))


@app.delete("/api/org/members/{email}")
def remove_org_member(email: str, w: Who = Depends(who)):
    alliances.remove_member(w, email)
    return {"ok": True}


@app.post("/api/org/sources")
def add_org_source(data: dict = JSON, w: Who = Depends(who)):
    return alliances.add_source(w, str(data.get("workspace") or ""))


@app.get("/api/org/audit")
def org_audit(w: Who = Depends(who)):
    """Who, from which org, queried your org's sources; SIE cost per org."""
    return alliances.audit(w)


@app.post("/api/alliances")
def create_alliance(data: dict = JSON, w: Who = Depends(who)):
    return alliances.create_alliance(w, str(data.get("name") or ""))


@app.post("/api/alliances/{alliance}/invites")
def invite_to_alliance(alliance: str, data: dict = JSON, w: Who = Depends(who)):
    """Invite another organization by its admin's email: a one-time link only that email can accept."""
    return alliances.invite_org(w, alliance, str(data.get("email") or ""))


@app.delete("/api/alliances/{alliance}/orgs/{org}")
def remove_from_alliance(alliance: str, org: str, w: Who = Depends(who)):
    alliances.remove_org(w, alliance, org)
    return {"ok": True}


@app.post("/api/shares")
def create_share(data: dict = JSON, w: Who = Depends(who)):
    """{workspace, alliance, org?, tables?, columns?, rows?, aggregate_only?, k?, expires?}"""
    return alliances.share(w, data)


@app.patch("/api/shares/{sid}")
def update_share(sid: str, data: dict = JSON, w: Who = Depends(who)):
    return alliances.update_share(w, sid, data)


@app.delete("/api/shares/{sid}")
def revoke_share(sid: str, w: Who = Depends(who)):
    alliances.revoke(w, sid)
    return {"ok": True}


# Joining without email invitations (F25): join keys, partner orgs and their email domains, approvals.
@app.post("/api/join")
def use_join_key(request: Request, data: dict = JSON, w: Who = Depends(who)):
    """{key}: an org key makes you a member; an alliance key brings your org (you're its admin) into the alliance."""
    return alliances.use_key(w, str(data.get("key") or ""), client_ip(request))


@app.post("/api/org/keys")
def create_join_key(data: dict = JSON, w: Who = Depends(who)):
    """{kind: org | alliance, alliance?, expires?, max_uses?, domain?, label?}. The key is in this answer only."""
    return alliances.create_key(w, data)


@app.delete("/api/keys/{kid}")
def revoke_join_key(kid: str, w: Who = Depends(who)):
    alliances.revoke_key(w, kid)
    return {"ok": True}


@app.post("/api/org/members/{email}/approve")
def approve_org_member(email: str, w: Who = Depends(who)):
    return alliances.approve(w, email)


@app.patch("/api/org/domains/{domain}")
def set_domain_join(domain: str, data: dict = JSON, w: Who = Depends(who)):
    """{join: off | pending | auto}: how people with this email domain join your organization."""
    return alliances.set_join(w, domain, str(data.get("join") or ""))


@app.post("/api/alliances/{alliance}/orgs")
def register_partner_org(alliance: str, data: dict = JSON, w: Who = Depends(who)):
    """Alliance admins: {name, domains?, admins?, join?} registers a partner organization new to LinkIQ."""
    return alliances.register_org(w, alliance, data)


@app.post("/api/alliances/{alliance}/domains")
def add_partner_domain(alliance: str, data: dict = JSON, w: Who = Depends(who)):
    """Alliance admins: {org, domain, join?} adds a verified email domain to an org in the alliance."""
    return alliances.add_domain(w, alliance, str(data.get("org") or ""), str(data.get("domain") or ""),
                                str(data.get("join") or "pending"))


@app.delete("/api/alliances/{alliance}/domains/{domain}")
def remove_partner_domain(alliance: str, domain: str, w: Who = Depends(who)):
    alliances.remove_domain(w, alliance, domain)
    return {"ok": True}


# --- WhatsApp (F33) ------------------------------------------------------------------------------------------------------
@app.get("/api/whatsapp/webhook")
def whatsapp_verify(mode: str = Query("", alias="hub.mode"), token: str = Query("", alias="hub.verify_token"),
                    challenge: str = Query("", alias="hub.challenge")):
    return PlainTextResponse(whatsapp.verify(mode, token, challenge))


@app.post("/api/whatsapp/webhook")
async def whatsapp_webhook(request: Request):
    """Async only to read the raw body (the signature covers its exact bytes); the work runs in the thread pool."""
    raw = await request.body()
    return await run_in_threadpool(whatsapp.receive, raw, request.headers.get("x-hub-signature-256", ""))


@app.post("/api/waha/webhook")
async def waha_webhook(request: Request):
    """F47: WAHA's webhook (WHATSAPP_HOOK_URL), signed with HMAC-SHA512 in X-Webhook-Hmac."""
    require(isinstance(whatsapp, Waha), 404, "not_found", "Not found.")
    raw = await request.body()
    return await run_in_threadpool(whatsapp.receive, raw, request.headers.get("x-webhook-hmac", ""))


@app.get("/api/whatsapp")
def whatsapp_links(w: Who = Depends(who)):
    return {"links": whatsapp.links(w)}


@app.post("/api/whatsapp/code")
def whatsapp_code(w: Who = Depends(who)):
    """A one-time code (10 minutes): send "link <code>" from WhatsApp to bind that number to you."""
    return whatsapp.new_code(w)


# --- Approvals (F35) -------------------------------------------------------------------------------------------------
@app.get("/api/approvals")
def approvals_list(w: Who = Depends(who)):
    """Data-changing tool calls waiting for an owner: those in sources you own, and your own requests."""
    return service.approvals.listing(w)


@app.post("/api/approvals/{aid}/approve")
def approvals_approve(aid: str, w: Who = Depends(who)):
    """Owners only, from the web app: runs the frozen call once."""
    return service.approvals.approve(w, aid)


@app.post("/api/approvals/{aid}/reject")
def approvals_reject(aid: str, data: dict = JSON, w: Who = Depends(who)):
    (reason,) = body_of(data, "reason")
    return service.approvals.reject(w, aid, reason or "")


# --- Watches (F34) -------------------------------------------------------------------------------------------------------
@app.get("/api/watches")
def watch_list(workspace: str | None = None, w: Who = Depends(who)):
    return {"watches": watches.list(w, workspace)}


@app.post("/api/workspaces/{ws}/watches")
def watch_create(ws: str, data: dict = JSON, w: Who = Depends(who)):
    """Watch a saved tool ({tool}) or a plan ({plan}): schedule hourly|daily|weekly, condition change|above|below|change_pct
    with a threshold, optional webhook (an https URL) and whatsapp (true to send to your linked number)."""
    body_of(data, "name", "tool", "plan")
    return watches.create(w, ws, data)


@app.post("/api/watches/{wid}/pause")
def watch_pause(wid: str, w: Who = Depends(who)):
    return watches.set_active(w, wid, False)


@app.post("/api/watches/{wid}/resume")
def watch_resume(wid: str, w: Who = Depends(who)):
    return watches.set_active(w, wid, True)


@app.delete("/api/watches/{wid}")
def watch_delete(wid: str, w: Who = Depends(who)):
    watches.delete(w, wid)
    return {"ok": True}


# --- Slack (F39) ---------------------------------------------------------------------------------------------------------
@app.post("/api/slack/events")
async def slack_events(request: Request):
    """Async only to read the raw body (the signature covers its exact bytes); the work runs in the thread pool."""
    raw = await request.body()
    h = request.headers
    return await run_in_threadpool(slack.receive, raw, h.get("x-slack-request-timestamp", ""), h.get("x-slack-signature", ""))


@app.get("/api/slack")
def slack_links(w: Who = Depends(who)):
    return {"links": slack.links(w)}


@app.post("/api/slack/code")
def slack_code(w: Who = Depends(who)):
    """A one-time code (10 minutes): DM "link <code>" to the LinkIQ Slack app to bind your Slack account to you."""
    return slack.new_code(w)


# --- Budgets (F37) -------------------------------------------------------------------------------------------------------
@app.get("/api/budgets")
def budgets_view(w: Who = Depends(who)):
    """Today's (UTC) model credits against the cap, for the workspaces you own (and their members) and your org if admin."""
    return budgets.overview(w)


@app.put("/api/budgets")
def budgets_set(data: dict = JSON, w: Who = Depends(who)):
    """{workspace, cap} or {workspace, email, cap} (owners) or {org: true, cap} (org admins); cap null removes it.
    From the web app only."""
    body_of(data, "workspace", "email")
    return budgets.set(w, data)


# --- Decision records (F38) ----------------------------------------------------------------------------------------------
def _decision_owner(w: Who, ws: str) -> None:
    require(w.via == "session", 403, "session_only", "Decision records are read from the LinkIQ web app.")
    require(w.owns(ws), 403, "owner_only", "Only an owner of this source can read its decision records.")


@app.get("/api/workspaces/{ws}/decisions/verify")
def decisions_verify(ws: str, w: Who = Depends(who)):
    """Owners, from the web app: whether the hash chain of this source's decision records is intact."""
    _decision_owner(w, ws)
    return decisions.verify(store, ws)


@app.get("/api/workspaces/{ws}/decisions/export")
def decisions_export(ws: str, start: str = "", end: str = "", w: Who = Depends(who)):
    """Owners, from the web app: decision records created from `start` up to and including `end` (YYYY-MM-DD, UTC) as JSONL."""
    _decision_owner(w, ws)
    try:
        lo = datetime.date.fromisoformat(start) if start else datetime.date(1970, 1, 1)
        hi = (datetime.date.fromisoformat(end) if end else datetime.datetime.now(datetime.UTC).date()) + datetime.timedelta(days=1)
    except ValueError:
        raise Denied(422, "bad_date", "Give dates as YYYY-MM-DD.") from None
    epoch = lambda d: datetime.datetime(d.year, d.month, d.day, tzinfo=datetime.UTC).timestamp()  # noqa: E731
    body = decisions.export(store, ws, epoch(lo), epoch(hi))
    store.audit(ws, w.id, "export.decisions", start=str(lo), end=str(hi - datetime.timedelta(days=1)), via=w.via)
    return PlainTextResponse(body, media_type="application/x-ndjson",
                             headers={"Content-Disposition": f'attachment; filename="decisions-{ws}-{lo}-{hi - datetime.timedelta(days=1)}.jsonl"'})


# --- status and the web app ----------------------------------------------------------------------------------------------
@app.get("/api/health")
def health():
    return {"ok": True, "sie": sie.status(), "datasets": datasets.enabled()}


app.mount("/static", StaticFiles(directory=WEB), name="static")


@app.get("/guide")
def guide_page():
    """The user guide, public: every feature and how to use it (web/guide.js renders it, as in the app)."""
    return FileResponse(WEB / "guide.html", headers={"Cache-Control": "no-store"})


@app.get("/{path:path}")
def web(path: str):
    require(not path.startswith("api/"), 404, "not_found", "There's no such API route.")
    return FileResponse(WEB / "index.html", headers={"Cache-Control": "no-store"})
