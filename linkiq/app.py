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
import io
import json
import logging
import os
import re
import time
import uuid
from pathlib import Path

from fastapi import Body, Depends, FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from .auth import Auth, Denied, Who, require
from .datasets import Datasets, python_recipe
from .glue import Ledger, Sources
from .mcp_tools import McpTools
from .service import Service
from .sie import FEATURE, SIE, SPENT
from .store import Store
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

app = FastAPI(title="LinkIQ", docs_url="/api/docs", openapi_url="/api/openapi.json")


@app.exception_handler(Denied)
async def denied(_req: Request, exc: Denied):
    if exc.status >= 400:
        log.info("request failed code=%s status=%s", exc.code, exc.status)
    return JSONResponse({"error": {"code": exc.code, "message": exc.message}}, status_code=exc.status)


@app.exception_handler(Exception)
async def crashed(_req: Request, exc: Exception):
    ref = uuid.uuid4().hex[:8]
    log.exception("unhandled error ref=%s", ref)
    return JSONResponse({"error": {"code": "internal", "message": f"Something went wrong on our side (ref {ref})."}}, status_code=500)


FEATURES = [  # route -> the feature its SIE calls are billed to (first match wins)
    (r"^/api/workspaces/[^/]+/ask$", "ask (questions and follow-ups)"), (r"^/api/ask$", "ask everything"),
    (r"^/api/workspaces/[^/]+/search", "search"), (r"^/api/workspaces$", "connect a database (profiling, PII, types)"),
    (r"^/api/systems$", "connect a system"), (r"^/api/workspaces/[^/]+/system/", "company systems"),
    (r"^/api/workspaces/[^/]+/(columns|values)$", "column and value lookups"),
    (r"^/api/workspaces/[^/]+/suggestions$", "suggested questions"), (r"^/api/workspaces/[^/]+/insights?$", "insights"),
    (r"^/api/workspaces/[^/]+/unlock$", "unlock tables"), (r"^/api/datasets", "datasets and ML"),
    (r"^/api/mcp/", "MCP generated tools"), (r"^/api/models/warm$", "warm-up"),
    (r"^/api/conversations", "conversation summaries"), (r"^/api/workspaces/[^/]+/(query|tools)", "saved tools and queries"),
]


@app.middleware("http")
async def meter(request: Request, call_next):
    """Bill each request's SIE calls to its feature, and say what the request cost in a response header."""
    path = request.url.path
    FEATURE.set(next((name for pat, name in FEATURES if re.search(pat, path)), "other"))
    spent = [0.0, 0]
    SPENT.set(spent)
    response = await call_next(request)
    if spent[1]:
        response.headers["x-linkiq-sie-calls"] = str(spent[1])
        response.headers["x-linkiq-sie-credits"] = f"{spent[0]:.3f}"
    return response


def who(request: Request) -> Who:
    header = request.headers.get("authorization", "")
    secret = header[7:].strip() if header.lower().startswith("bearer ") else request.cookies.get(COOKIE)
    return auth.who(secret)


def body_of(data: dict, *keys: str) -> list:
    return [data.get(k) for k in keys]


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
    return signed_in(auth.signup(name or "", email or "", password or "", client_ip(request)), 201)


@app.post("/api/login")
def login(request: Request, data: dict = JSON):
    email, password = body_of(data, "email", "password")
    return signed_in(auth.login(email or "", password or "", client_ip(request)))


@app.post("/api/invites/accept")
def accept_invite(data: dict = JSON, w: Who = Depends(who)):
    return auth.accept_invite(w, str(data.get("code") or ""))


@app.post("/api/logout")
def logout(request: Request):
    if request.cookies.get(COOKIE):
        auth.logout(request.cookies[COOKIE])
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(COOKIE, path="/")
    return resp


@app.get("/api/me")
def me(w: Who = Depends(who)):
    return {"name": w.name, "email": w.email, "via": w.via, "workspaces": workspaces.listing(w),
            "datasets_enabled": datasets.enabled(), "sie": sie.status()}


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


@app.get("/api/tokens")
def tokens(w: Who = Depends(who)):
    return auth.tokens(w)


@app.post("/api/tokens")
def make_token(data: dict = JSON, w: Who = Depends(who)):
    label = data.get("label") or "MCP client"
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
    return out


@app.get("/api/workspaces/{ws}")
def workspace(ws: str, w: Who = Depends(who)):
    require(w.can_read(ws), 403, "no_access", "You don't have access to that workspace.")
    info = workspaces.get(ws)
    meta = info["meta"]
    if info["kind"] == "system":
        from .systems import public
        return {"id": ws, "label": info["label"], "kind": "system", "role": w.role(ws), "system": meta["system"],
                "tools": [public(t) for t in meta["tools"]], "tables": [], "fks": [], "writable": False, "lineage": None,
                "unlockable": [], "members": workspaces.members(ws) if w.owns(ws) else None}
    tables = [{"table": t, "rows": meta["rows"].get(t), "columns": [
        {"name": c["name"], "type": c["type"], "withheld": c["name"] in meta["pii"].get(t, []),
         "masked": c["name"] in meta.get("mask", {}).get(t, [])} for c in meta["tables"][t]]}
        for t in meta["shared"]]
    return {"id": ws, "label": info["label"], "kind": info["kind"], "role": w.role(ws), "tables": tables,
            "fks": meta.get("fks", []), "writable": bool(meta.get("writable")), "lineage": datasets.lineage(ws),
            "unlockable": workspaces.unlockable(ws) if w.owns(ws) else [],
            "members": workspaces.members(ws) if w.owns(ws) else None}


@app.post("/api/systems")
def connect_system(data: dict = JSON, w: Who = Depends(who)):
    label, kind, url, base_url, auth_ = body_of(data, "label", "kind", "url", "base_url", "auth")
    return service.systems.connect(w, label or "", kind or "", url or "", auth_, base_url or None)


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
        datasets.remove(ws, w.id, uuid.uuid4().hex)
    else:
        workspaces.remove(w, ws)
    service.index.forget(ws)  # stored vectors go with the workspace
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


# --- ask ----------------------------------------------------------------------------------------------------------------
@app.post("/api/workspaces/{ws}/ask")
def ask(ws: str, data: dict = JSON, w: Who = Depends(who)):
    question, conversation, choice = body_of(data, "question", "conversation", "choice")
    return service.ask(w, ws, question or "", conversation, choice if isinstance(choice, dict) else None)


@app.post("/api/ask")
def ask_everything(data: dict = JSON, w: Who = Depends(who)):
    """F19: one question across every source you can read; asks back when the source isn't clear."""
    question, conversation, ws = body_of(data, "question", "conversation", "workspace")
    return service.ask_all(w, question or "", conversation, ws)


@app.post("/api/workspaces/{ws}/query")
def query(ws: str, data: dict = JSON, w: Who = Depends(who)):
    return service.run_plan(w, ws, data.get("plan") or {})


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
def suggestions(ws: str, context: str = "", w: Who = Depends(who)):
    return service.suggestions(w, ws, context)


@app.get("/api/conversations")
def conversations(ws: str | None = None, w: Who = Depends(who)):
    return service.conversations(w, ws)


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


# --- saved tools ----------------------------------------------------------------------------------------------------------
@app.get("/api/workspaces/{ws}/tools")
def tools(ws: str, w: Who = Depends(who)):
    return service.saved_tools(w, ws)


@app.post("/api/workspaces/{ws}/tools")
def save_tool(ws: str, data: dict = JSON, w: Who = Depends(who)):
    name, question, plan = body_of(data, "name", "question", "plan")
    return service.save_tool(w, ws, name or "", question or "", plan or {})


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
    return {"enabled": True, "datasets": datasets.mine(w.id, list(w.roles)),
            "sources": datasets.catalog_for(sorted(owned(w)))}


@app.post("/api/datasets/preview")
def preview_dataset(data: dict = JSON, w: Who = Depends(who)):
    _datasets_on()
    return datasets.preview(data, owned(w))


@app.post("/api/datasets")
def create_dataset(data: dict = JSON, w: Who = Depends(who)):
    _datasets_on()
    require(w.via == "session", 403, "session_only", "Build datasets from the web app.")
    return datasets.create(data, owned(w), w.id, w.email, uuid.uuid4().hex)


@app.post("/api/datasets/csv")
def upload_csv(data: dict = JSON, w: Who = Depends(who)):
    _datasets_on()
    require(w.via == "session", 403, "session_only", "Upload from the web app.")
    return datasets.import_csv(data.get("name") or "", data.get("text") or "", data.get("key"), w.id, w.email, uuid.uuid4().hex)


@app.post("/api/workspaces/{ws}/system/snapshot")
def snapshot_system(ws: str, data: dict = JSON, w: Who = Depends(who)):
    """A system tool's result, saved as a dataset table: joinable with databases, askable, exportable, an MCP tool.
    Runs the read-only tool exactly as a call would (URL checks, schema, personal data withheld or masked); the new
    dataset is profiled again like any upload. Refresh it by taking a new snapshot."""
    _datasets_on()
    require(w.via == "session", 403, "session_only", "Take snapshots from the web app.")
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
    return made | {"source": source, "withheld_columns": result.get("withheld_columns"), "masked": result.get("masked")}


@app.get("/api/datasets/{ws}/profile")
def profile(ws: str, table: str, w: Who = Depends(who)):
    require(w.owns(ws), 403, "owner_only", "Prepare datasets you own.")
    return datasets.profile(ws, table)


@app.post("/api/datasets/{ws}/recipe")
def recipe(ws: str, data: dict = JSON, w: Who = Depends(who)):
    require(w.owns(ws), 403, "owner_only", "Prepare datasets you own.")
    prof = datasets.profile(ws, data.get("table") or "")
    return datasets.recipe(prof, data.get("target"), data.get("exclude"), int(data.get("test_share") or 20))


@app.post("/api/datasets/{ws}/prepare")
def prepare(ws: str, data: dict = JSON, w: Who = Depends(who)):
    require(w.owns(ws), 403, "owner_only", "Prepare datasets you own.")
    result = datasets.apply_recipe(ws, data.get("recipe") or {}, w.id, uuid.uuid4().hex)
    workspaces.refresh(ws)
    return result


@app.get("/api/datasets/{ws}/recipe.py", response_class=PlainTextResponse)
def recipe_py(ws: str, table: str, w: Who = Depends(who)):
    require(w.can_read(ws), 403, "no_access", "You don't have access to that dataset.")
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


# --- status and the web app ----------------------------------------------------------------------------------------------
@app.get("/api/health")
def health():
    return {"ok": True, "sie": sie.status(), "datasets": datasets.enabled()}


app.mount("/static", StaticFiles(directory=WEB), name="static")


@app.get("/{path:path}")
def web(path: str):
    return FileResponse(WEB / "index.html", headers={"Cache-Control": "no-store"})
