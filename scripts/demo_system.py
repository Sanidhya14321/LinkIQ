"""Acme Helpdesk: a stand-in for a company's existing system, for trying LinkIQ's system connections locally.

One process serves the same data two ways:
  REST + OpenAPI   http://127.0.0.1:8400/openapi.json      (API key in the X-API-Key header)
  MCP              http://127.0.0.1:8400/mcp               (bearer token)

    .venv/bin/python -m scripts.demo_system          # or: make demo-system
Both need the key `demo-key`. LinkIQ must run with LINKIQ_SYSTEMS_PRIVATE=1 to call localhost (make dev sets it).
"""
from __future__ import annotations

import contextlib
import os

import uvicorn
from fastapi import Depends, FastAPI, Header, HTTPException, Query
from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from pydantic import BaseModel

KEY = os.environ.get("DEMO_SYSTEM_KEY", "demo-key")
TICKETS = [
    {"id": 101, "subject": "Refund for order 7731", "status": "open", "priority": "high", "team": "billing",
     "customer_email": "ana.souza@example.org", "notes": "Customer asked to be called on +55 11 91234 5678 about the refund."},
    {"id": 102, "subject": "Cannot reset password", "status": "open", "priority": "medium", "team": "accounts",
     "customer_email": "li.wei@example.org", "notes": "Reset link expired twice."},
    {"id": 103, "subject": "Invoice shows wrong VAT", "status": "in progress", "priority": "high", "team": "billing",
     "customer_email": "jonas@example.org", "notes": "Forwarded to finance, cc jonas@example.org."},
    {"id": 104, "subject": "Export to CSV is slow", "status": "closed", "priority": "low", "team": "product",
     "customer_email": "mira@example.org", "notes": "Fixed in release 4.2."},
    {"id": 105, "subject": "SSO login loop", "status": "open", "priority": "high", "team": "accounts",
     "customer_email": "dev@globex.example", "notes": "Affects all Globex users."},
    {"id": 106, "subject": "Feature request: dark mode", "status": "closed", "priority": "low", "team": "product",
     "customer_email": "sam@example.org", "notes": "Shipped."},
]


def public(t: dict) -> dict:
    return dict(t)


def find(status: str | None = None, priority: str | None = None, team: str | None = None) -> list[dict]:
    return [public(t) for t in TICKETS if (not status or t["status"] == status) and (not priority or t["priority"] == priority)
            and (not team or t["team"] == team)]


def counts() -> list[dict]:
    out: dict[str, int] = {}
    for t in TICKETS:
        out[t["status"]] = out.get(t["status"], 0) + 1
    return [{"status": s, "tickets": n} for s, n in sorted(out.items())]


# --- MCP ---------------------------------------------------------------------------------------------------------------
mcp = MCPServer("acme-helpdesk")
READ = ToolAnnotations(read_only_hint=True)


@mcp.tool(title="List tickets", annotations=READ)
def list_tickets(status: str | None = None, priority: str | None = None, team: str | None = None) -> list[dict]:
    """List support tickets. Filter by status (open, in progress, closed), priority (low, medium, high) or team
    (billing, accounts, product)."""
    return find(status, priority, team)


@mcp.tool(title="Ticket counts by status", annotations=READ)
def ticket_counts_by_status() -> list[dict]:
    """How many tickets there are in each status."""
    return counts()


@mcp.tool(title="Get a ticket", annotations=READ)
def get_ticket(ticket_id: int) -> dict:
    """One ticket by its number."""
    hit = next((t for t in TICKETS if t["id"] == ticket_id), None)
    if not hit:
        raise ValueError(f"No ticket {ticket_id}")
    return public(hit)


@mcp.tool(title="Close a ticket")
def close_ticket(ticket_id: int) -> dict:
    """Close a ticket (changes data)."""
    hit = next((t for t in TICKETS if t["id"] == ticket_id), None)
    if not hit:
        raise ValueError(f"No ticket {ticket_id}")
    hit["status"] = "closed"
    return public(hit)


class Bearer:
    """Requires `Authorization: Bearer <key>` on the MCP endpoint."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            auth = dict(scope["headers"]).get(b"authorization", b"").decode()
            if auth != f"Bearer {KEY}":
                await send({"type": "http.response.start", "status": 401, "headers": [(b"content-type", b"text/plain")]})
                await send({"type": "http.response.body", "body": b"unauthorized"})
                return
        await self.app(scope, receive, send)


mcp_app = mcp.streamable_http_app(json_response=False)


@contextlib.asynccontextmanager
async def lifespan(_app):
    async with mcp_app.router.lifespan_context(mcp_app):
        yield


# --- REST + OpenAPI ----------------------------------------------------------------------------------------------------
app = FastAPI(title="Acme Helpdesk API", version="1.0", lifespan=lifespan, servers=[{"url": "/"}])


def api_key(x_api_key: str = Header(default="")):
    if x_api_key != KEY:
        raise HTTPException(401, "unauthorized")


class NewTicket(BaseModel):
    subject: str
    priority: str = "medium"


@app.get("/tickets", summary="List tickets", operation_id="listTickets", dependencies=[Depends(api_key)])
def rest_tickets(status: str | None = Query(None, description="open, in progress or closed"),
                 priority: str | None = Query(None, description="low, medium or high"),
                 team: str | None = Query(None, description="billing, accounts or product")):
    """Support tickets, optionally filtered."""
    return {"data": find(status, priority, team)}


@app.get("/tickets/{ticket_id}", summary="Get a ticket", operation_id="getTicket", dependencies=[Depends(api_key)])
def rest_ticket(ticket_id: int):
    hit = next((t for t in TICKETS if t["id"] == ticket_id), None)
    if not hit:
        raise HTTPException(404, "no such ticket")
    return public(hit)


@app.get("/stats/status", summary="Ticket counts by status", operation_id="ticketCountsByStatus", dependencies=[Depends(api_key)])
def rest_counts():
    return counts()


@app.post("/tickets", summary="Create a ticket", operation_id="createTicket", dependencies=[Depends(api_key)])
def rest_create(t: NewTicket):
    row = {"id": max(x["id"] for x in TICKETS) + 1, "subject": t.subject, "status": "open", "priority": t.priority,
           "team": "product", "customer_email": "", "notes": ""}
    TICKETS.append(row)
    return row


app.mount("/", Bearer(mcp_app))  # /mcp (registered last, so the REST routes above win)

if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=int(os.environ.get("DEMO_SYSTEM_PORT", "8400")), log_level="warning")
