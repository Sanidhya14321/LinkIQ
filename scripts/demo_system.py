"""Wayfare Support: the made-up travel company's own support system, for trying LinkIQ's system connections locally.

Tickets are written for the demo; the cities, airports and airlines they mention are the real ones in Wayfare's
Flights and Stays data. The help centre is the support team's knowledge base.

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
_T = [  # id, subject, status, priority, team, city, airport, customer_email, notes
    (101, "Refund for cancelled stay in Alfama", "open", "high", "billing", "Lisbon", "LIS", "ana.souza@example.org",
     "Customer asked to be called on +55 11 91234 5678 about the refund."),
    (102, "Cannot reset password", "open", "medium", "accounts", None, None, "li.wei@example.org", "Reset link expired twice."),
    (103, "Invoice shows wrong VAT for Porto stay", "in progress", "high", "billing", "Porto", "OPO", "jonas@example.org",
     "Forwarded to finance, cc jonas@example.org."),
    (104, "Flight LIS to OPO delayed 4 hours, claim compensation", "open", "high", "flights", "Lisbon", "LIS",
     "marta.k@example.org", "EU 261 claim: 313 km, owed 250 euros. Passenger reachable at +351 912 345 678."),
    (105, "Missed connection in Barcelona", "in progress", "high", "flights", "Barcelona", "BCN", "dev@globex.example",
     "Rebooked on the next morning flight; hotel night approved."),
    (106, "Host cancelled two days before check-in", "open", "high", "stays", "Barcelona", "BCN", "sam@example.org",
     "Looking for a similar listing in Eixample."),
    (107, "Listing photos do not match the apartment", "closed", "medium", "stays", "Porto", "OPO", "lena@example.org",
     "Partial refund of 30% issued."),
    (108, "Charged in USD instead of EUR", "closed", "medium", "billing", None, None, "kofi@example.org",
     "Converted at the ECB rate of the booking day; difference refunded."),
    (109, "Delayed bag at Lisbon airport", "open", "medium", "flights", "Lisbon", "LIS", "ines@example.org",
     "Bag report filed with the airline; day 6 of 21."),
    (110, "Noise complaint, Bairro Alto", "closed", "low", "stays", "Lisbon", "LIS", "tom@example.org",
     "Host offered a late checkout."),
    (111, "Price match for Barcelona stay", "in progress", "medium", "billing", "Barcelona", "BCN", "aiko@example.org",
     "Cheaper by 18 euros on another site; travel credit pending."),
    (112, "Group booking for 12 guests in Porto", "open", "low", "stays", "Porto", "OPO", "events@initech.example",
     "Groups desk to answer within one working day."),
    (113, "Wheelchair access confirmation", "open", "medium", "stays", "Lisbon", "LIS", "r.mendes@example.org",
     "Asked the host to confirm step-free entry."),
    (114, "Weather warning, free date change", "closed", "low", "stays", "Porto", "OPO", "noor@example.org",
     "Storm warning; dates moved by two days at no cost."),
    (115, "Two-factor code never arrives", "open", "high", "accounts", None, None, "p.novak@example.org",
     "SMS to +420 601 234 567 fails; switched to the app."),
    (116, "Codeshare ticket refused at check-in", "in progress", "high", "flights", "Barcelona", "BCN", "omar@example.org",
     "Operating airline's conditions apply; escalated to the airline desk."),
    (117, "Wrong city tax on Lisbon booking", "open", "low", "billing", "Lisbon", "LIS", "f.costa@example.org",
     "City tax is 4 euros per night, charged 5."),
    (118, "Export of past trips is slow", "closed", "low", "product", None, None, "mira@example.org", "Fixed in release 4.2."),
    (119, "Feature request: price alerts for Porto", "open", "low", "product", "Porto", "OPO", "jules@example.org",
     "Added to the roadmap board."),
    (120, "Superhost badge missing on listing", "closed", "low", "stays", "Barcelona", "BCN", "host.relations@example.org",
     "Badge recalculated at month end."),
]
TICKETS = [dict(zip(("id", "subject", "status", "priority", "team", "city", "airport", "customer_email", "notes"), t, strict=True))
           for t in _T]
ARTICLES = [  # the help centre: the support team's knowledge base
    (1, "Change the dates of a booking", "Open the trip, choose Change dates and pick new nights. Flexible stays change "
     "for free until 48 hours before check-in; flights follow the airline's fare rules."),
    (2, "Use travel credit", "Travel credit is applied at payment automatically and lasts 12 months. It can't be paid out."),
    (3, "Claim compensation for a delayed flight", "Report the delay in the trip page within 30 days. Wayfare checks the "
     "flight's arrival time and distance and files the EU 261 claim: 250, 400 or 600 euros."),
    (4, "Report a delayed or damaged bag", "Report it to the airline at the airport first and keep the reference. Then add "
     "the reference to the trip; support follows up after 21 days."),
    (5, "Contact a host", "Messages go through Wayfare, so hosts never see your email or phone number."),
    (6, "Pay in another currency", "Choose a currency at payment. The euro price is converted at the European Central "
     "Bank's reference rate of the day, with no fee."),
    (7, "Book for a group", "More than 8 guests or 3 listings: use the group form; the groups desk holds prices for 72 hours."),
    (8, "When a host cancels", "Wayfare refunds the stay in full and offers similar listings nearby at the same price or less."),
]


def article(a: tuple) -> dict:
    return {"article_id": a[0], "title": a[1], "body": a[2]}


def search_articles(query: str) -> list[dict]:
    words = {w for w in query.lower().replace("?", " ").split() if len(w) > 2}
    scored = [(sum(w in (a[1] + " " + a[2]).lower() for w in words), a) for a in ARTICLES]
    return [article(a) for n, a in sorted(scored, key=lambda x: -x[0]) if n][:5]


def public(t: dict) -> dict:
    return dict(t)


def find(status: str | None = None, priority: str | None = None, team: str | None = None,
         city: str | None = None) -> list[dict]:
    return [public(t) for t in TICKETS if (not status or t["status"] == status) and (not priority or t["priority"] == priority)
            and (not team or t["team"] == team) and (not city or (t["city"] or "").lower() == city.lower())]


def counts() -> list[dict]:
    out: dict[str, int] = {}
    for t in TICKETS:
        out[t["status"]] = out.get(t["status"], 0) + 1
    return [{"status": s, "tickets": n} for s, n in sorted(out.items())]


# --- MCP ---------------------------------------------------------------------------------------------------------------
mcp = MCPServer("wayfare-support")
READ = ToolAnnotations(read_only_hint=True)


@mcp.tool(title="List tickets", annotations=READ)
def list_tickets(status: str | None = None, priority: str | None = None, team: str | None = None,
                 city: str | None = None) -> list[dict]:
    """List support tickets. Filter by status (open, in progress, closed), priority (low, medium, high), team
    (billing, accounts, flights, stays, product) or city (Lisbon, Porto, Barcelona)."""
    return find(status, priority, team, city)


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


@mcp.tool(title="Search the help centre", annotations=READ)
def search_help_articles(query: str) -> list[dict]:
    """Search the help centre's articles (the support team's knowledge base) by words in the question."""
    return search_articles(query)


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
app = FastAPI(title="Wayfare Support API", version="1.0", lifespan=lifespan, servers=[{"url": "/"}])


def api_key(x_api_key: str = Header(default="")):
    if x_api_key != KEY:
        raise HTTPException(401, "unauthorized")


class NewTicket(BaseModel):
    subject: str
    priority: str = "medium"


@app.get("/tickets", summary="List tickets", operation_id="listTickets", dependencies=[Depends(api_key)])
def rest_tickets(status: str | None = Query(None, description="open, in progress or closed"),
                 priority: str | None = Query(None, description="low, medium or high"),
                 team: str | None = Query(None, description="billing, accounts, flights, stays or product"),
                 city: str | None = Query(None, description="Lisbon, Porto or Barcelona")):
    """Support tickets, optionally filtered."""
    return {"data": find(status, priority, team, city)}


@app.get("/tickets/{ticket_id}", summary="Get a ticket", operation_id="getTicket", dependencies=[Depends(api_key)])
def rest_ticket(ticket_id: int):
    hit = next((t for t in TICKETS if t["id"] == ticket_id), None)
    if not hit:
        raise HTTPException(404, "no such ticket")
    return public(hit)


@app.get("/stats/status", summary="Ticket counts by status", operation_id="ticketCountsByStatus", dependencies=[Depends(api_key)])
def rest_counts():
    return counts()


@app.get("/help/articles", summary="Search help articles", operation_id="searchHelpArticles", dependencies=[Depends(api_key)])
def rest_articles(query: str = Query(..., description="words to look for")):
    """The help centre (knowledge base) articles that match the words."""
    return {"data": search_articles(query)}


@app.post("/tickets", summary="Create a ticket", operation_id="createTicket", dependencies=[Depends(api_key)])
def rest_create(t: NewTicket):
    row = {"id": max(x["id"] for x in TICKETS) + 1, "subject": t.subject, "status": "open", "priority": t.priority,
           "team": "product", "city": None, "airport": None, "customer_email": "", "notes": ""}
    TICKETS.append(row)
    return row


app.mount("/", Bearer(mcp_app))  # /mcp (registered last, so the REST routes above win)

if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=int(os.environ.get("DEMO_SYSTEM_PORT", "8400")), log_level="warning")
