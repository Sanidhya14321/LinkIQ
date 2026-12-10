"""LinkIQ HTTP API and web app: one process, one port.

    LINKIQ_STATE         state folder (default .linkiq)          SQLite store + URL encryption key
    LINKIQ_DATASETS_URL  a Postgres URL LinkIQ may write to      enables Datasets (merge, CSV, ML prep)
    LINKIQ_SIE_URL       SIE server (default :8080)              embeddings, rerank, GLiNER, GLiClass
    LINKIQ_SIE_GEN_URL   SIE generation server (default :8081)   small LLM planner fallback
"""
from __future__ import annotations

import logging
import os
import uuid
from pathlib import Path

from fastapi import Depends, FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from .auth import Auth, Denied, Who, require
from .datasets import Datasets, python_recipe
from .glue import Ledger, Sources
from .service import Service
from .sie import SIE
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


def who(request: Request) -> Who:
    header = request.headers.get("authorization", "")
    secret = header[7:].strip() if header.lower().startswith("bearer ") else request.cookies.get(COOKIE)
    return auth.who(secret)


def body_of(data: dict, *keys: str) -> list:
    return [data.get(k) for k in keys]


def owned(w: Who) -> set[str]:
    return {ws for ws, r in w.roles.items() if r == "owner"}


def signed_in(secret: str, status: int = 200) -> JSONResponse:
    resp = JSONResponse({"ok": True}, status_code=status)
    resp.set_cookie(COOKIE, secret, httponly=True, samesite="lax", max_age=14 * 86400, path="/")
    return resp


# --- account ----------------------------------------------------------------------------------------------------------
@app.post("/api/signup")
async def signup(request: Request):
    name, email, password = body_of(await request.json(), "name", "email", "password")
    return signed_in(auth.signup(name or "", email or "", password or ""), 201)


@app.post("/api/login")
async def login(request: Request):
    email, password = body_of(await request.json(), "email", "password")
    return signed_in(auth.login(email or "", password or ""))


@app.post("/api/logout")
async def logout(request: Request):
    if request.cookies.get(COOKIE):
        auth.logout(request.cookies[COOKIE])
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(COOKIE, path="/")
    return resp


@app.get("/api/me")
def me(w: Who = Depends(who)):
    return {"name": w.name, "email": w.email, "via": w.via, "workspaces": workspaces.listing(w),
            "datasets_enabled": datasets.enabled(), "sie": sie.status()}


@app.get("/api/tokens")
def tokens(w: Who = Depends(who)):
    return auth.tokens(w)


@app.post("/api/tokens")
async def make_token(request: Request, w: Who = Depends(who)):
    label = (await request.json()).get("label") or "MCP client"
    return {"token": auth.create_token(w, label), "note": "Shown once. It can read and ask; it can't change anything."}


@app.delete("/api/tokens/{token_id}")
def drop_token(token_id: str, w: Who = Depends(who)):
    auth.revoke_token(w, token_id)
    return {"ok": True}


# --- workspaces -------------------------------------------------------------------------------------------------------
@app.post("/api/workspaces")
async def connect(request: Request, w: Who = Depends(who)):
    label, url = body_of(await request.json(), "label", "url")
    out = workspaces.connect(w, label or "", (url or "").strip())
    service.index.build_async(out["id"])  # F3: search index builds in the background
    return out


@app.get("/api/workspaces/{ws}")
def workspace(ws: str, w: Who = Depends(who)):
    require(w.can_read(ws), 403, "no_access", "You don't have access to that workspace.")
    info = workspaces.get(ws)
    meta = info["meta"]
    tables = [{"table": t, "rows": meta["rows"].get(t), "columns": [
        {"name": c["name"], "type": c["type"], "withheld": c["name"] in meta["pii"].get(t, [])} for c in meta["tables"][t]]}
        for t in meta["shared"]]
    return {"id": ws, "label": info["label"], "kind": info["kind"], "role": w.role(ws), "tables": tables,
            "fks": meta.get("fks", []), "writable": bool(meta.get("writable")), "lineage": datasets.lineage(ws),
            "unlockable": workspaces.unlockable(ws) if w.owns(ws) else [],
            "members": workspaces.members(ws) if w.owns(ws) else None}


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
async def unlock(ws: str, request: Request, w: Who = Depends(who)):
    out = workspaces.unlock(w, ws, (await request.json()).get("table", ""))
    service.index.build_async(ws)
    return out


@app.post("/api/workspaces/{ws}/members")
async def invite(ws: str, request: Request, w: Who = Depends(who)):
    email, role = body_of(await request.json(), "email", "role")
    return workspaces.invite(w, ws, email or "", role or "analyst")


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
async def ask(ws: str, request: Request, w: Who = Depends(who)):
    question, conversation, choice = body_of(await request.json(), "question", "conversation", "choice")
    return service.ask(w, ws, question or "", conversation, choice if isinstance(choice, dict) else None)


@app.post("/api/workspaces/{ws}/query")
async def query(ws: str, request: Request, w: Who = Depends(who)):
    return service.run_plan(w, ws, (await request.json()).get("plan") or {})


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
async def feedback(ws: str, request: Request, w: Who = Depends(who)):
    question, plan, helpful = body_of(await request.json(), "question", "plan", "helpful")
    return service.feedback(w, ws, question or "", plan or {}, bool(helpful))


@app.post("/api/workspaces/{ws}/insight")
async def insight(ws: str, request: Request, w: Who = Depends(who)):
    question, plan = body_of(await request.json(), "question", "plan")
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
async def joins(request: Request, w: Who = Depends(who)):
    left, right = body_of(await request.json(), "left", "right")
    return service.joins(w, left or {}, right or {})


@app.get("/api/models")
def models(w: Who = Depends(who)):
    return service.models()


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
async def update_conversation(cid: str, request: Request, w: Who = Depends(who)):
    title, pinned = body_of(await request.json(), "title", "pinned")
    service.update_conversation(w, cid, title, pinned)
    return {"ok": True}


@app.delete("/api/conversations/{cid}")
def delete_conversation(cid: str, w: Who = Depends(who)):
    service.delete_conversation(w, cid)
    return {"ok": True}


@app.get("/api/conversations/{cid}/summary")
def summary(cid: str, w: Who = Depends(who)):
    return service.summary(w, cid)


# --- saved tools ----------------------------------------------------------------------------------------------------------
@app.get("/api/workspaces/{ws}/tools")
def tools(ws: str, w: Who = Depends(who)):
    return service.saved_tools(w, ws)


@app.post("/api/workspaces/{ws}/tools")
async def save_tool(ws: str, request: Request, w: Who = Depends(who)):
    name, question, plan = body_of(await request.json(), "name", "question", "plan")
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
async def preview_dataset(request: Request, w: Who = Depends(who)):
    _datasets_on()
    return datasets.preview(await request.json(), owned(w))


@app.post("/api/datasets")
async def create_dataset(request: Request, w: Who = Depends(who)):
    _datasets_on()
    require(w.via == "session", 403, "session_only", "Build datasets from the web app.")
    return datasets.create(await request.json(), owned(w), w.id, w.email, uuid.uuid4().hex)


@app.post("/api/datasets/csv")
async def upload_csv(request: Request, w: Who = Depends(who)):
    _datasets_on()
    require(w.via == "session", 403, "session_only", "Upload from the web app.")
    data = await request.json()
    return datasets.import_csv(data.get("name") or "", data.get("text") or "", data.get("key"), w.id, w.email, uuid.uuid4().hex)


@app.get("/api/datasets/{ws}/profile")
def profile(ws: str, table: str, w: Who = Depends(who)):
    require(w.owns(ws), 403, "owner_only", "Prepare datasets you own.")
    return datasets.profile(ws, table)


@app.post("/api/datasets/{ws}/recipe")
async def recipe(ws: str, request: Request, w: Who = Depends(who)):
    require(w.owns(ws), 403, "owner_only", "Prepare datasets you own.")
    data = await request.json()
    prof = datasets.profile(ws, data.get("table") or "")
    return datasets.recipe(prof, data.get("target"), data.get("exclude"), int(data.get("test_share") or 20))


@app.post("/api/datasets/{ws}/prepare")
async def prepare(ws: str, request: Request, w: Who = Depends(who)):
    require(w.owns(ws), 403, "owner_only", "Prepare datasets you own.")
    result = datasets.apply_recipe(ws, (await request.json()).get("recipe") or {}, w.id, uuid.uuid4().hex)
    workspaces.refresh(ws)
    return result


@app.get("/api/datasets/{ws}/recipe.py", response_class=PlainTextResponse)
def recipe_py(ws: str, table: str, w: Who = Depends(who)):
    require(w.can_read(ws), 403, "no_access", "You don't have access to that dataset.")
    found = datasets.lineage(ws) or {}
    stored = found.get(f"recipe:{table}")
    require(stored, 404, "no_recipe", "That table wasn't prepared by LinkIQ.")
    return python_recipe(stored)


@app.get("/api/workspaces/{ws}/export")
def export(ws: str, table: str, w: Who = Depends(who)):
    require(w.can_read(ws), 403, "no_access", "You don't have access to that workspace.")
    require(table in workspaces.get(ws)["meta"]["shared"], 404, "unknown_table", "That table isn't shared.")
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
