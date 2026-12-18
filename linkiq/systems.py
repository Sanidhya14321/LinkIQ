"""Company systems over HTTPS: connect a remote MCP server or an OpenAPI (REST) service and use the tools it already has.

A *system* is a workspace, like a database. Connecting discovers its tools:
  * MCP over Streamable HTTP: `tools/list`. A tool counts as read-only when the server marks it `readOnlyHint`.
  * OpenAPI 3 (JSON): every operation becomes a tool. GET and HEAD operations are read-only.

The rules match the rest of LinkIQ:
  * HTTPS only, no credentials inside the URL, redirects never followed, answers capped at 2 MB. Every request checks
    the address it is about to call: link-local and cloud-metadata addresses are always refused, private and loopback
    addresses only when LinkIQ runs inside the company network (LINKIQ_SYSTEMS_PRIVATE=1). Plain http is allowed only
    for loopback in that mode (local development).
  * Credentials (bearer token, API-key header, basic auth) are stored encrypted, like database URLs, never shown again.
  * Read-only tools are enabled at connect. Tools that may change data start disabled; an owner can enable them, and
    every call to one needs a person to confirm it in the web app. Personal tokens (Claude/Cursor) only run read-only
    tools.
  * The small LLM picks the tool and fills its arguments. LinkIQ validates them against the tool's JSON schema and
    calls the tool directly only if every argument value comes from the question (or is the schema default).
    Otherwise it shows the filled-in form to check first. A tool never runs with a value the model made up.
  * Results become rows. Columns named like personal data are withheld; emails, phone numbers and similar spans in
    text are masked (regex + GLiNER PII on SIE), the same as database answers.
"""
from __future__ import annotations

import base64
import ipaddress
import json
import os
import re
import socket
import threading
import time
from dataclasses import dataclass
from urllib.parse import quote, urljoin, urlsplit

import httpx
import jsonschema
import numpy as np

from .auth import Denied, Who, require

KINDS = {"mcp": "MCP server", "openapi": "OpenAPI (REST) service", "graphql": "GraphQL service"}
AUTH_TYPES = ("none", "bearer", "header", "basic")
MAX_SYSTEMS = 20
MAX_TOOLS = 200
MAX_BYTES = 2 * 1024 * 1024
MAX_ROWS = 1000
MAX_COLUMNS = 50
TIMEOUT = httpx.Timeout(20.0, connect=5.0)
DEADLINE = 60.0  # seconds for a whole answer
PROTOCOL = "2025-06-18"
HEADER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,63}$")
RESERVED_HEADERS = {"host", "content-length", "content-type", "accept", "connection", "transfer-encoding", "mcp-session-id",
                    "mcp-protocol-version", "cookie"}
NUMBER = re.compile(r"-?\d[\d,]*(?:\.\d+)?")


def private_allowed() -> bool:
    return os.environ.get("LINKIQ_SYSTEMS_PRIVATE") == "1"


def http_hosts() -> set[str]:
    """Hosts an admin allows over plain http (LINKIQ_SYSTEMS_HTTP_HOSTS=intranet.local,10.0.0.5), e.g. inside a company
    network. Exact host names only; every other host still needs https."""
    return {h.strip().lower().rstrip(".") for h in os.environ.get("LINKIQ_SYSTEMS_HTTP_HOSTS", "").split(",") if h.strip()}


NAT64 = ipaddress.ip_network("64:ff9b::/96")
# Cloud metadata services outside link-local space (Alibaba; AWS over IPv6): never called, even inside a network.
METADATA = {ipaddress.ip_address("100.100.100.200"), ipaddress.ip_address("fd00:ec2::254")}


def _addresses(host: str, port: int) -> list:
    """Every address the host resolves to, in the resolver's order (the first is the one connected to)."""
    out = []
    for info in socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP):
        a = ipaddress.ip_address(info[4][0].split("%")[0])
        if a not in out:
            out.append(a)
    return out


def _judged(a):
    """An IPv4 address inside IPv6 (mapped, 6to4, NAT64) is judged as that IPv4 address."""
    if a.version == 6:
        return a.ipv4_mapped or a.sixtofour or (ipaddress.IPv4Address(int(a) & 0xFFFFFFFF) if a in NAT64 else a)
    return a


def _vet(url: str) -> tuple[str, list]:
    """(the URL, the addresses it resolved to) if LinkIQ may call it; Denied otherwise."""
    url = (url or "").strip()
    parts = urlsplit(url)
    require(parts.scheme in ("https", "http") and parts.hostname, 422, "invalid_url", "Paste an https:// URL.")
    require(not parts.username and not parts.password, 422, "invalid_url",
            "Put credentials in the authentication fields, not in the URL.")
    try:
        found = list(_addresses(parts.hostname, parts.port or (443 if parts.scheme == "https" else 80)))
    except (socket.gaierror, UnicodeError, ValueError):
        raise Denied(422, "unreachable", f"Couldn't find {parts.hostname}.") from None
    require(found, 422, "unreachable", f"Couldn't find {parts.hostname}.")
    addrs = {_judged(a) for a in found}
    require(not any(a.is_link_local or a.is_multicast or a.is_unspecified or a.is_reserved or a in METADATA for a in addrs), 422,
            "blocked_address", f"{parts.hostname} points at a link-local or reserved address, which LinkIQ never calls.")
    internal = any(not a.is_global for a in addrs)  # private, loopback, shared (100.64/10) and other non-public ranges
    require(not internal or private_allowed(), 422, "private_address",
            f"{parts.hostname} is a private or local address. LinkIQ calls these only when it runs inside your network "
            "(set LINKIQ_SYSTEMS_PRIVATE=1).")
    plain_ok = (private_allowed() and all(a.is_loopback for a in addrs)) or parts.hostname.lower().rstrip(".") in http_hosts()
    require(parts.scheme == "https" or plain_ok, 422, "https_only",
            "Use https://. Plain http is allowed only for localhost during development, or for hosts an admin lists in "
            "LINKIQ_SYSTEMS_HTTP_HOSTS.")
    return url, found


def check_url(url: str) -> str:
    """The URL, if LinkIQ may call it; Denied otherwise. Runs before every request, not only at connect."""
    return _vet(url)[0]


class Pinned(httpx.BaseTransport):
    """Connects to the address that passed the checks, not to a second DNS answer (DNS rebinding): each request resolves
    once (`_vet`), then connects to that IP. The Host header and TLS SNI/certificate checks keep the hostname."""

    def __init__(self):
        self._pools: dict = {}  # one pool per origin, so a connection made for one hostname never carries another's
        self._lock = threading.Lock()

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        ip = _vet(str(url))[1][0]
        key = (url.scheme, url.host, url.port)
        with self._lock:
            if key not in self._pools and len(self._pools) >= 64:
                # shortcut: forget all pools past 64 origins (not closed: in-flight requests keep theirs; GC closes idle
                # sockets); use an LRU if many origins become normal
                self._pools.clear()
            pool = self._pools.setdefault(key, httpx.HTTPTransport())
        request.url = url.copy_with(host=str(ip))  # Host header was set from the original URL and stays
        request.extensions = {**request.extensions, "sni_hostname": url.host}
        return pool.handle_request(request)

    def close(self) -> None:
        with self._lock:
            for pool in self._pools.values():
                pool.close()
            self._pools.clear()


def clean_auth(auth: dict | None) -> dict:
    """Validated credentials: {"type": none|bearer|header|basic, ...}."""
    auth = auth if isinstance(auth, dict) else {}
    kind = auth.get("type") or "none"
    require(kind in AUTH_TYPES, 422, "invalid_auth", "Authentication is none, bearer, header or basic.")

    def value(key: str, label: str) -> str:
        v = str(auth.get(key) or "")
        require(v and len(v) <= 4096 and not re.search(r"[\r\n\x00]", v), 422, "invalid_auth", f"Fill in the {label}.")
        return v

    if kind == "bearer":
        return {"type": "bearer", "token": value("token", "token")}
    if kind == "header":
        name = value("header", "header name")
        require(HEADER.fullmatch(name) and name.lower() not in RESERVED_HEADERS, 422, "invalid_auth",
                "Use a plain header name such as X-API-Key.")
        return {"type": "header", "header": name, "value": value("value", "header value")}
    if kind == "basic":
        return {"type": "basic", "username": value("username", "username"), "password": value("password", "password")}
    return {"type": "none"}


def auth_headers(auth: dict) -> dict:
    kind = auth.get("type")
    if kind == "bearer":
        return {"Authorization": f"Bearer {auth['token']}"}
    if kind == "header":
        return {auth["header"]: auth["value"]}
    if kind == "basic":
        return {"Authorization": "Basic " + base64.b64encode(f"{auth['username']}:{auth['password']}".encode()).decode()}
    return {}


def display_url(url: str) -> str:
    """Scheme, host and path only (never a query string, which can carry keys)."""
    p = urlsplit(url)
    return f"{p.scheme}://{p.hostname}{f':{p.port}' if p.port else ''}{p.path}"


# --- HTTP ---------------------------------------------------------------------------------------------------------------
@dataclass
class Reply:
    status: int
    headers: httpx.Headers
    body: bytes

    @property
    def type(self) -> str:
        return self.headers.get("content-type", "").split(";")[0].strip().lower()

    def text(self) -> str:
        return self.body.decode("utf-8", "replace")

    def json(self):
        try:
            return json.loads(self.body)
        except (ValueError, RecursionError):
            raise Denied(502, "bad_reply", "The system didn't answer with JSON.") from None


class Http:
    """Checked, size-capped requests that never follow redirects."""

    def __init__(self, transport: httpx.BaseTransport | None = None):
        self.client = httpx.Client(timeout=TIMEOUT, follow_redirects=False, transport=transport or Pinned(),
                                   headers={"User-Agent": "LinkIQ (+https://github.com/Sanidhya14321/LinkIQ)"})

    def request(self, method: str, url: str, limit: int = MAX_BYTES, redirect: bool = False, raw: bool = False, **kw) -> Reply:
        """`redirect=True` hands a 3xx reply back so the caller can check the next address itself (file URLs, F28);
        `raw=True` hands back every status for the caller to explain."""
        check_url(url)
        deadline = time.monotonic() + DEADLINE  # the read timeout is per chunk: a slow drip could last forever
        try:
            with self.client.stream(method, url, **kw) as r:
                body = bytearray()
                for chunk in r.iter_bytes():
                    body += chunk
                    if len(body) > limit:
                        raise Denied(502, "too_large", f"The answer is larger than {limit // (1024 * 1024)} MB.")
                    if time.monotonic() > deadline:
                        raise Denied(504, "too_slow", f"The answer took longer than {DEADLINE:g} seconds.")
                reply = Reply(r.status_code, r.headers, bytes(body))
        except httpx.HTTPError as exc:
            raise Denied(502, "system_unreachable", f"Couldn't reach the system ({type(exc).__name__}).") from None
        if raw or (redirect and 300 <= reply.status < 400 and reply.headers.get("location")):
            return reply
        if 300 <= reply.status < 400:
            raise Denied(502, "redirect", "The system answered with a redirect. LinkIQ doesn't follow redirects: use the final URL.")
        if reply.status in (401, 403):
            raise Denied(502, "system_auth", f"The system refused the credentials (HTTP {reply.status}).")
        if reply.status >= 400:
            detail = re.sub(r"\s+", " ", reply.text())[:200]
            raise Denied(502, "system_error", f"The system answered HTTP {reply.status}: {detail}")
        return reply


# --- MCP over Streamable HTTP ---------------------------------------------------------------------------------------
def _sse_messages(text: str) -> list[dict]:
    out, data = [], []
    for line in text.splitlines() + [""]:
        if line.startswith("data:"):
            data.append(line[5:].lstrip())
        elif not line.strip() and data:
            try:
                out.append(json.loads("\n".join(data)))
            except (ValueError, RecursionError):
                pass
            data = []
    return out


class MCPClient:
    """The client half of MCP's Streamable HTTP transport: initialize, tools/list, tools/call."""

    def __init__(self, http: Http, url: str, headers: dict):
        self.http, self.url, self.headers = http, url, headers
        self.session: str | None = None
        self.version: str | None = None
        self._id = 0

    def _send(self, method: str, params: dict | None = None, notify: bool = False) -> dict | None:
        msg: dict = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        if not notify:
            self._id += 1
            msg["id"] = self._id
        headers = {**self.headers, "Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
        if self.version:
            headers["MCP-Protocol-Version"] = self.version
        if self.session:
            headers["Mcp-Session-Id"] = self.session
        reply = self.http.request("POST", self.url, content=json.dumps(msg), headers=headers)
        if sid := reply.headers.get("mcp-session-id"):
            self.session = sid
        if notify:
            return None
        found = _sse_messages(reply.text()) if reply.type == "text/event-stream" else [reply.json()]
        answer = next((m for m in found if isinstance(m, dict) and m.get("id") == msg["id"]), None)
        require(answer is not None, 502, "bad_reply", f"The MCP server sent no answer to {method}.")
        if "error" in answer:
            err = answer["error"]
            raise Denied(502, "system_error", f"The MCP server refused {method}: {str(err.get('message') if isinstance(err, dict) else err)[:200]}")
        result = answer.get("result") or {}
        require(isinstance(result, dict), 502, "bad_reply", f"The MCP server's answer to {method} isn't an object.")
        return result

    def open(self) -> dict:
        res = self._send("initialize", {"protocolVersion": PROTOCOL, "capabilities": {},
                                        "clientInfo": {"name": "LinkIQ", "version": "0.2.0"}})
        self.version = res.get("protocolVersion") or PROTOCOL
        self._send("notifications/initialized", notify=True)
        return res

    def tools(self) -> list[dict]:
        out, cursor = [], None
        for _ in range(20):
            res = self._send("tools/list", {"cursor": cursor} if cursor else {})
            out += [t for t in res.get("tools", []) if isinstance(t, dict) and t.get("name")]
            cursor = res.get("nextCursor")
            if not cursor or len(out) >= MAX_TOOLS:
                break
        return out[:MAX_TOOLS]

    def call(self, name: str, arguments: dict) -> dict:
        return self._send("tools/call", {"name": name, "arguments": arguments})

    def close(self) -> None:
        if self.session:
            try:
                self.http.request("DELETE", self.url, headers={**self.headers, "Mcp-Session-Id": self.session})
            except Denied:
                pass  # servers may not support ending sessions


# --- OpenAPI ---------------------------------------------------------------------------------------------------------
def _inline(node, spec: dict, depth: int = 0):
    """`$ref`s inlined (local refs only, to a limited depth) so a tool schema stands on its own."""
    if isinstance(node, dict):
        if "$ref" in node:
            ref = str(node["$ref"])
            if not ref.startswith("#/") or depth > 5:
                return {}
            target = spec
            for part in ref[2:].split("/"):
                target = target.get(part.replace("~1", "/").replace("~0", "~"), {}) if isinstance(target, dict) else {}
            return _inline(target, spec, depth + 1)
        return {k: _inline(v, spec, depth) for k, v in node.items() if k not in ("example", "examples", "xml")}
    if isinstance(node, list):
        return [_inline(x, spec, depth) for x in node]
    return node


def _fn_name(text: str) -> str:
    return re.sub(r"_+", "_", re.sub(r"[^A-Za-z0-9_-]", "_", text)).strip("_")[:64] or "tool"


def from_swagger2(spec: dict, spec_url: str) -> dict:
    """Swagger 2.0 as the OpenAPI 3 subset LinkIQ reads: servers from host/basePath/schemes, parameter types into
    `schema`, a JSON `body` parameter into `requestBody`, definitions into components. formData is dropped (not JSON)."""
    import copy
    spec = json.loads(json.dumps(spec).replace('"#/definitions/', '"#/components/schemas/'))
    fetched = urlsplit(spec_url)
    schemes = spec.get("schemes") or [fetched.scheme or "https"]
    scheme = fetched.scheme if fetched.scheme in schemes else schemes[0]  # the scheme the spec was read over, if offered
    host = spec.get("host") or fetched.netloc
    out = {"openapi": "3.0.0", "info": spec.get("info") or {}, "servers": [{"url": f"{scheme}://{host}{spec.get('basePath') or ''}"}],
           "components": {"schemas": spec.get("definitions") or {}, "parameters": {}}, "paths": {}}

    def param(p):
        if not isinstance(p, dict) or p.get("in") in ("formData", "body"):
            return p
        p = copy.copy(p)
        if p.get("type") == "array" and p.get("in") == "query":  # Swagger 2 arrays are comma-joined unless "multi"
            p.setdefault("explode", p.pop("collectionFormat", "csv") == "multi")
        p.setdefault("schema", {k: p.pop(k) for k in ("type", "format", "enum", "items", "default") if k in p} or {"type": "string"})
        return p
    for name, p in (spec.get("parameters") or {}).items():
        out["components"]["parameters"][name] = param(p)
    for path, item in (spec.get("paths") or {}).items():
        if not isinstance(item, dict):
            continue
        new = {"parameters": [param(p) for p in item.get("parameters") or []]}
        for method, op in item.items():
            if method == "parameters" or not isinstance(op, dict):
                continue
            op = copy.copy(op)
            params = op.get("parameters") or []
            bodies = [p for p in params if isinstance(p, dict) and p.get("in") == "body"]
            op["parameters"] = [param(p) for p in params if not (isinstance(p, dict) and p.get("in") in ("body", "formData"))]
            if bodies:
                op["requestBody"] = {"required": bool(bodies[0].get("required")),
                                     "content": {"application/json": {"schema": bodies[0].get("schema") or {}}}}
            new[method] = op
        out["paths"][path] = new
    return json.loads(json.dumps(out).replace('"#/parameters/', '"#/components/parameters/'))


def parse_spec(reply) -> dict:
    """An OpenAPI document as JSON or YAML (many services publish only YAML). YAML is read with safe_load: plain data,
    never objects."""
    try:
        return json.loads(reply.body) if hasattr(reply, "body") else reply.json()
    except ValueError:
        pass
    import yaml
    try:
        spec = yaml.safe_load(reply.text())
    except yaml.YAMLError:
        spec = None
    require(isinstance(spec, dict), 422, "invalid_spec", "That isn't an OpenAPI 3 or Swagger 2.0 document (JSON or YAML).")
    return json.loads(json.dumps(spec, default=str))  # YAML dates as text, like JSON


def openapi_tools(spec: dict, spec_url: str, base_url: str | None = None) -> tuple[str, list[dict]]:
    """(base URL, tools) from an OpenAPI 3 document (Swagger 2.0 is converted first)."""
    if isinstance(spec, dict) and str(spec.get("swagger", "")).startswith("2"):
        spec = from_swagger2(spec, spec_url)
    require(isinstance(spec, dict) and str(spec.get("openapi", "")).startswith("3"), 422, "invalid_spec",
            "That isn't an OpenAPI 3 or Swagger 2.0 document.")
    base = base_url or ((spec.get("servers") or [{}])[0].get("url") or "/")
    base = urljoin(spec_url, base)
    tools, seen = [], set()
    for path, item in (spec.get("paths") or {}).items():
        if not isinstance(item, dict):
            continue
        shared = item.get("parameters") or []
        for method in ("get", "head", "post", "put", "patch", "delete"):
            op = item.get(method)
            if not isinstance(op, dict):
                continue
            props, required, params = {}, [], []
            for p in [_inline(x, spec) for x in shared + (op.get("parameters") or [])]:
                if not isinstance(p, dict) or p.get("in") not in ("path", "query") or not p.get("name"):
                    continue
                schema = _inline(p.get("schema") or {"type": "string"}, spec)
                if p.get("description"):
                    schema = {**schema, "description": str(p["description"])[:200]}
                props[p["name"]] = schema
                if p.get("required") or p["in"] == "path":
                    required.append(p["name"])
                explode = p.get("explode", (p.get("style") or "form") == "form") if p["in"] == "query" else False
                params.append({"name": p["name"], "in": p["in"], "explode": bool(explode)})
            body = _inline(op.get("requestBody") or {}, spec)
            json_body = (body.get("content") or {}).get("application/json") if isinstance(body, dict) else None
            if json_body is not None:
                props["body"] = _inline(json_body.get("schema") or {}, spec)
                if body.get("required"):
                    required.append("body")
            name = _fn_name(op.get("operationId") or f"{method}_{path}")
            while name in seen:
                name += "_2"
            seen.add(name)
            summary = str(op.get("summary") or "").strip()
            own = op.get("servers") or item.get("servers")  # OpenAPI lets a path or an operation name its own server
            own_base = urljoin(spec_url, own[0].get("url") or "/") if not base_url and own and isinstance(own[0], dict) else None
            tools.append({"name": name, "title": summary or name.replace("_", " "),
                          "description": " ".join(x for x in (summary, str(op.get("description") or "").strip()) if x)[:600],
                          "input_schema": {"type": "object", "properties": props, "required": sorted(set(required))},
                          "read_only": method in ("get", "head"),
                          "call": {"method": method.upper(), "path": path, "params": params, "body": json_body is not None}
                                  | ({"base": own_base} if own_base else {})})
            if len(tools) >= MAX_TOOLS:
                return base, tools
    return base, tools


def openapi_request(base: str, tool: dict, args: dict) -> tuple[str, str, dict, object]:
    """(method, url, query, json body) for one operation. Path values are escaped, so they can't change the path."""
    path, query = tool["call"]["path"], {}
    for p in tool["call"]["params"]:
        if p["name"] not in args or args[p["name"]] is None:
            continue
        v = args[p["name"]]
        if isinstance(v, bool):
            v = "true" if v else "false"
        if isinstance(v, (list, tuple)):  # OpenAPI: path arrays are comma-joined; query arrays repeat unless explode is false
            v = [("true" if x else "false") if isinstance(x, bool) else x for x in v]
            if p["in"] == "path" or not p.get("explode", True):
                v = ",".join(map(str, v))
        if p["in"] == "path":
            path = path.replace("{" + p["name"] + "}", quote(str(v), safe=""))
        else:
            query[p["name"]] = v
    require("{" not in path, 422, "missing_input", "Fill in every path input.")
    url = (tool["call"].get("base") or base).rstrip("/") + "/" + path.lstrip("/")
    return tool["call"]["method"], url, query, args.get("body") if tool["call"]["body"] else None


# --- GraphQL (F28) -------------------------------------------------------------------------------------------------
# Introspection reads the schema; every Query field becomes a read-only tool and every Mutation field a tool that changes
# data (off until an owner enables it, and confirmed on every call). A tool's inputs are the field's arguments as JSON
# schema; its selection set is the return type's scalar fields plus those of nested objects (depth 2, capped). The query
# text is written by LinkIQ from the schema, never by a model, and values travel only as GraphQL variables.
GQL_TYPE = "kind name ofType { kind name ofType { kind name ofType { kind name } } }"  # [Type!]! needs three levels
# Two small queries instead of the usual deep one: public services cap query depth (countries.trevorblades.com at 7).
INTROSPECTION = ("query LinkIQIntrospection { __schema { queryType { name } mutationType { name } types { kind name "
                 "fields { name description isDeprecated args { name defaultValue type { kind } } type { " + GQL_TYPE + " } } "
                 "inputFields { name description defaultValue type { " + GQL_TYPE + " } } enumValues { name } } } }")
INTROSPECT_ROOT = ("query LinkIQRoot($name: String!) { __type(name: $name) { fields { name args { name description defaultValue "
                   "type { " + GQL_TYPE + " } } } } }")
GQL_SCALARS = {"Int": {"type": "integer"}, "Float": {"type": "number"}, "Boolean": {"type": "boolean"},
               "String": {"type": "string"}, "ID": {"type": ["string", "integer"]}}
GQL_NAME = re.compile(r"^[_A-Za-z][_0-9A-Za-z]{0,127}$")
MAX_SELECTED = 30
MAX_EXTRAS = 6  # fields of a result that take arguments, offered as optional tool inputs
MAX_SCHEMA_BYTES = 1024 * 1024  # a pasted schema


def _gql_named(ref: dict) -> dict:
    while isinstance(ref, dict) and ref.get("ofType") and ref.get("kind") in ("NON_NULL", "LIST"):
        ref = ref["ofType"]
    return ref or {}


def _gql_type_text(ref: dict) -> str:
    """`[String!]!` from an introspection type reference (names checked, so they can't change the query)."""
    kind = ref.get("kind")
    if kind == "NON_NULL":
        return _gql_type_text(ref.get("ofType") or {}) + "!"
    if kind == "LIST":
        return "[" + _gql_type_text(ref.get("ofType") or {}) + "]"
    name = str(ref.get("name") or "")
    require(GQL_NAME.fullmatch(name), 422, "invalid_spec", "The GraphQL schema has a type LinkIQ can't read.")
    return name


def _gql_schema(ref: dict, types: dict, depth: int = 0) -> dict:
    kind = ref.get("kind")
    if kind == "NON_NULL":
        return _gql_schema(ref.get("ofType") or {}, types, depth)
    if kind == "LIST":
        return {"type": "array", "items": _gql_schema(ref.get("ofType") or {}, types, depth)}
    t = types.get(ref.get("name")) or {}
    if kind == "ENUM":
        return {"type": "string", "enum": [e["name"] for e in t.get("enumValues") or []][:100]}
    if kind == "INPUT_OBJECT" and depth < 3:
        fields = (t.get("inputFields") or [])[:40]
        props = {f["name"]: _gql_schema(f["type"], types, depth + 1) | ({"description": str(f["description"])[:200]} if f.get("description") else {})
                 for f in fields}
        return {"type": "object", "properties": props, "additionalProperties": False,
                "required": [f["name"] for f in fields if (f.get("type") or {}).get("kind") == "NON_NULL" and f.get("defaultValue") is None]}
    return dict(GQL_SCALARS.get(ref.get("name"), {}))  # custom scalars (DateTime, JSON): any value


def _gql_selection(ref: dict, types: dict, depth: int = 0) -> str:
    """The scalar fields of the return type, then nested objects' scalar fields (depth 2), at most MAX_SELECTED."""
    t = types.get(_gql_named(ref).get("name")) or {}
    if t.get("kind") in ("SCALAR", "ENUM"):
        return ""
    if t.get("kind") == "UNION":
        return "{ __typename }"
    plain, nested = [], []
    for f in t.get("fields") or []:
        if f.get("isDeprecated") or not GQL_NAME.fullmatch(str(f.get("name") or "")) or any(
                (a.get("type") or {}).get("kind") == "NON_NULL" and a.get("defaultValue") is None for a in f.get("args") or []):
            continue  # fields that need inputs of their own are left out (they become tool inputs: _gql_extras)
        inner = types.get(_gql_named(f.get("type") or {}).get("name")) or {}
        if inner.get("kind") in ("SCALAR", "ENUM"):
            plain.append(f["name"])
        elif depth < 1 and inner.get("kind") in ("OBJECT", "INTERFACE"):
            nested.append(f)
    picked = plain[:MAX_SELECTED if depth == 0 else 8]
    for f in nested:
        if len(picked) >= MAX_SELECTED:
            break
        sub = _gql_selection(f["type"], types, depth + 1)
        if sub and sub != "{ __typename }":
            picked.append(f"{f['name']} {sub}")
    return "{ " + " ".join(picked or ["__typename"]) + " }"


def _gql_extras(ref: dict, types: dict, taken: set[str]) -> tuple[list[dict], dict]:
    """Fields of the result that take arguments (`translate(lang:)`, `posts(first:)`), as optional tool inputs named
    `<field>_<argument>`. A field is added to the query only when its required arguments are filled; one that is already
    selected without arguments gets an alias (`name_lang: name(lang: $name_lang)`), so both come back."""
    t = types.get(_gql_named(ref).get("name")) or {}
    extras, props = [], {}
    for f in t.get("fields") or []:
        name = str(f.get("name") or "")
        args = [a for a in f.get("args") or [] if GQL_NAME.fullmatch(str(a.get("name") or ""))]
        if not args or f.get("isDeprecated") or not GQL_NAME.fullmatch(name) or len(extras) >= MAX_EXTRAS or len(args) > 4:
            continue
        try:
            variables = {f"{name}_{a['name']}": [a["name"], _gql_type_text(a["type"])] for a in args}
        except Denied:
            continue  # argument types that weren't introspected in full
        if taken & set(variables) or not all(GQL_NAME.fullmatch(v) for v in variables):
            continue
        inner = types.get(_gql_named(f.get("type") or {}).get("name")) or {}
        if inner.get("kind") not in ("SCALAR", "ENUM", "OBJECT", "INTERFACE"):
            continue
        sub = "" if inner.get("kind") in ("SCALAR", "ENUM") else _gql_selection(f["type"], types, 1)
        needs = [f"{name}_{a['name']}" for a in args if (a.get("type") or {}).get("kind") == "NON_NULL" and a.get("defaultValue") is None]
        extras.append({"field": name, "sub": sub, "variables": variables, "needs": needs, "aliased": not needs,
                       "list": _gql_is_list(f.get("type") or {})})
        for a in args:
            note = f"Only for the {name} field of each result" + (f": {str(a['description'])[:160]}" if a.get("description") else ".")
            props[f"{name}_{a['name']}"] = _gql_schema(a["type"], types) | {"description": note}
        taken |= set(variables)
    return extras, props


def _gql_is_list(ref: dict) -> bool:
    while ref.get("kind") == "NON_NULL":
        ref = ref.get("ofType") or {}
    return ref.get("kind") == "LIST"


def _gql_enrich(post, schema: dict, types: dict) -> None:
    """Full argument types for the fields of root fields' result types (the first introspection query only reads
    argument kinds, to stay under services' depth limits): one small query per type that has fields with arguments."""
    roots = [(schema.get(r) or {}).get("name") for r in ("queryType", "mutationType")]
    wanted = []
    for root in roots:
        for f in (types.get(root) or {}).get("fields") or []:
            name = _gql_named(f.get("type") or {}).get("name")
            t = types.get(name) or {}
            if name not in roots and name not in wanted and t.get("kind") in ("OBJECT", "INTERFACE") and any(
                    x.get("args") for x in t.get("fields") or []):
                wanted.append(name)
    for name in wanted[:20]:
        try:
            found = post({"query": INTROSPECT_ROOT, "variables": {"name": name}, "operationName": "LinkIQRoot"})
        except Denied:
            continue
        fields = ((found.get("data") or {}).get("__type") or {}).get("fields") or [] if isinstance(found, dict) else []
        args = {f.get("name"): f.get("args") or [] for f in fields if isinstance(f, dict)}
        for f in types[name].get("fields") or []:
            if f.get("name") in args:
                f["args"] = args[f["name"]]


NO_INTROSPECTION = ("That GraphQL service turns off schema introspection (common in production), so LinkIQ can't read "
                    "its queries by itself. Paste its schema instead: the SDL (type Query { ... }) or an introspection "
                    "result (JSON).")


def graphql_schema(post) -> dict:
    """The schema by introspection; `post(body)` sends one GraphQL request and returns its JSON."""
    reply = post({"query": INTROSPECTION, "operationName": "LinkIQIntrospection"})
    schema = reply["data"].get("__schema") if isinstance(reply, dict) and isinstance(reply.get("data"), dict) else None
    require(isinstance(schema, dict), 422, "no_introspection", NO_INTROSPECTION)
    types = {t.get("name"): t for t in schema.get("types") or [] if isinstance(t, dict)}
    for root in ("queryType", "mutationType"):
        name = (schema.get(root) or {}).get("name")
        if not name or name not in types:
            continue
        found = post({"query": INTROSPECT_ROOT, "variables": {"name": name}, "operationName": "LinkIQRoot"})
        fields = ((found.get("data") or {}).get("__type") or {}).get("fields") or [] if isinstance(found, dict) else []
        args = {f.get("name"): f.get("args") or [] for f in fields if isinstance(f, dict)}
        for f in types[name].get("fields") or []:
            f["args"] = args.get(f.get("name"), [])
    _gql_enrich(post, schema, types)
    return schema


# --- a pasted schema: introspection JSON or SDL --------------------------------------------------------------------
SDL_TOKEN = re.compile(r'"""(?:[^"\\]|\\.|"(?!""))*"""|"(?:[^"\\\n]|\\.)*"|#[^\n]*|[A-Za-z_][A-Za-z0-9_]*|-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?'
                       r'|\.\.\.|[{}()\[\]:!=@|&$,]|\s+', re.S)
BUILTIN_SCALARS = ("String", "Int", "Float", "Boolean", "ID")
SDL_WORDS = ("type", "interface", "input", "enum", "scalar", "union", "schema", "extend", "directive")


def _sdl_tokens(text: str) -> list[str]:
    out, pos = [], 0
    while pos < len(text):
        m = SDL_TOKEN.match(text, pos)
        require(m, 422, "invalid_schema", f"The schema can't be read near {text[pos:pos + 30]!r}.")
        tok = m.group()
        pos = m.end()
        if not tok.isspace() and tok != "," and not tok.startswith("#"):
            out.append(tok)
    return out


class _SDL:
    """A small reader for GraphQL SDL: type, interface, input, enum, scalar, union, schema and extend. Directives and
    default values are skipped over; `@deprecated` marks a field deprecated. The result has the introspection shape."""

    def __init__(self, text: str):
        self.t, self.i = _sdl_tokens(text), 0
        self.types: dict[str, dict] = {}
        self.roots = {"query": None, "mutation": None}

    def peek(self, k: int = 0) -> str | None:
        return self.t[self.i + k] if self.i + k < len(self.t) else None

    def take(self, want: str | None = None) -> str:
        tok = self.peek()
        require(tok is not None and (want is None or tok == want), 422, "invalid_schema",
                f"The schema can't be read: expected {want or 'more'} near {' '.join(self.t[max(0, self.i - 3):self.i + 3])!r}.")
        self.i += 1
        return tok

    def desc(self) -> str | None:
        tok = self.peek()
        if tok and tok.startswith('"'):
            self.i += 1
            return tok.strip('"').strip()
        return None

    def skip_value(self):
        tok = self.take()
        if tok in ("[", "{", "("):
            close, depth = {"[": "]", "{": "}", "(": ")"}[tok], 1
            while depth:
                nxt = self.take()
                depth += nxt == tok
                depth -= nxt == close

    def directives(self) -> list[str]:
        names = []
        while self.peek() == "@":
            self.take("@")
            names.append(self.take())
            if self.peek() == "(":
                self.skip_value()
        return names

    def typeref(self) -> dict:
        if self.peek() == "[":
            self.take("[")
            ref = {"kind": "LIST", "name": None, "ofType": self.typeref()}
            self.take("]")
        else:
            ref = {"kind": None, "name": self.take(), "ofType": None}
        if self.peek() == "!":
            self.take("!")
            ref = {"kind": "NON_NULL", "name": None, "ofType": ref}
        return ref

    def args(self) -> list[dict]:
        out = []
        if self.peek() != "(":
            return out
        self.take("(")
        while self.peek() != ")":
            d = self.desc()
            name = self.take()
            self.take(":")
            ref = self.typeref()
            default = None
            if self.peek() == "=":
                self.take("=")
                start = self.i
                self.skip_value()
                default = " ".join(self.t[start:self.i])
            self.directives()
            out.append({"name": name, "description": d, "type": ref, "defaultValue": default})
        self.take(")")
        return out

    def fields(self, inputs: bool = False) -> list[dict]:
        out = []
        if self.peek() != "{":
            return out
        self.take("{")
        while self.peek() != "}":
            d = self.desc()
            name = self.take()
            args = [] if inputs else self.args()
            self.take(":")
            ref = self.typeref()
            default = None
            if inputs and self.peek() == "=":
                self.take("=")
                start = self.i
                self.skip_value()
                default = " ".join(self.t[start:self.i])
            deprecated = "deprecated" in self.directives()
            out.append({"name": name, "description": d, "type": ref, "defaultValue": default} if inputs else
                       {"name": name, "description": d, "args": args, "type": ref, "isDeprecated": deprecated})
        self.take("}")
        return out

    def add(self, kind: str, name: str, **parts):
        t = self.types.setdefault(name, {"kind": kind, "name": name, "fields": None, "inputFields": None, "enumValues": None})
        for key, value in parts.items():
            if value is not None:
                t[key] = (t.get(key) or []) + value

    def parse(self) -> dict:
        while self.peek() is not None:
            self.desc()
            word = self.take()
            if word == "extend":
                word = self.take()
            if word == "schema":
                self.directives()
                self.take("{")
                while self.peek() != "}":
                    op = self.take()
                    self.take(":")
                    if op in self.roots:
                        self.roots[op] = self.take()
                    else:
                        self.take()
                self.take("}")
            elif word in ("type", "interface"):
                name = self.take()
                if self.peek() == "implements":
                    self.take()
                    while self.peek() not in ("{", "@", None, *SDL_WORDS):
                        self.take()  # the interfaces' names, joined by &
                self.directives()
                self.add("OBJECT" if word == "type" else "INTERFACE", name, fields=self.fields())
            elif word == "input":
                name = self.take()
                self.directives()
                self.add("INPUT_OBJECT", name, inputFields=self.fields(inputs=True))
            elif word == "enum":
                name = self.take()
                self.directives()
                values = []
                if self.peek() == "{":
                    self.take("{")
                    while self.peek() != "}":
                        self.desc()
                        values.append({"name": self.take()})
                        self.directives()
                    self.take("}")
                self.add("ENUM", name, enumValues=values)
            elif word == "scalar":
                name = self.take()
                self.directives()
                self.add("SCALAR", name)
            elif word == "union":
                name = self.take()
                self.directives()
                if self.peek() == "=":
                    self.take("=")
                    if self.peek() == "|":
                        self.take("|")
                    self.take()
                    while self.peek() == "|":
                        self.take("|")
                        self.take()
                self.add("UNION", name)
            elif word == "directive":
                self.take("@")
                self.take()
                self.args()
                if self.peek() == "repeatable":
                    self.take()
                self.take("on")
                if self.peek() == "|":
                    self.take("|")
                self.take()
                while self.peek() == "|":
                    self.take("|")
                    self.take()
            else:
                require(False, 422, "invalid_schema", f"The schema can't be read: unexpected {word!r}.")
        for s in BUILTIN_SCALARS:
            self.types.setdefault(s, {"kind": "SCALAR", "name": s})

        def kinds(ref):
            if ref.get("ofType"):
                kinds(ref["ofType"])
            elif ref.get("name"):
                ref["kind"] = (self.types.get(ref["name"]) or {}).get("kind") or "SCALAR"
        for t in self.types.values():
            for f in (t.get("fields") or []) + (t.get("inputFields") or []):
                kinds(f["type"])
                for a in f.get("args") or []:
                    kinds(a["type"])
        query = self.roots["query"] or ("Query" if "Query" in self.types else None)
        mutation = self.roots["mutation"] or ("Mutation" if "Mutation" in self.types else None)
        require(query in self.types, 422, "invalid_schema", "The schema has no Query type.")
        return {"queryType": {"name": query}, "mutationType": {"name": mutation} if mutation else None,
                "types": list(self.types.values())}


def graphql_schema_from_text(text: str) -> dict:
    """A schema a person pasted, for services that turn off introspection: an introspection result (JSON, with or
    without `data`) or SDL."""
    require(isinstance(text, str) and text.strip(), 422, "invalid_schema", "Paste the schema (SDL or introspection JSON).")
    require(len(text.encode()) <= MAX_SCHEMA_BYTES, 413, "too_large", f"Schemas up to {MAX_SCHEMA_BYTES // 1024} KB.")
    if text.lstrip()[:1] == "{" and '"' in text[:200]:
        try:
            doc = json.loads(text)
        except ValueError:
            doc = None
        if isinstance(doc, dict):
            schema = (doc.get("data") or doc).get("__schema") if isinstance(doc.get("data") or doc, dict) else None
            require(isinstance(schema, dict) and isinstance(schema.get("types"), list) and (schema.get("queryType") or {}).get("name"),
                    422, "invalid_schema", "That JSON isn't an introspection result: it needs __schema with queryType and types.")
            return schema
    return _SDL(text).parse()


def graphql_tools(schema: dict) -> list[dict]:
    """One tool per Query field (read-only) and per Mutation field (changes data)."""
    types = {t["name"]: t for t in schema.get("types") or [] if isinstance(t, dict) and t.get("name")}
    tools = []
    for op, root in (("query", (schema.get("queryType") or {}).get("name")), ("mutation", ((schema.get("mutationType") or {}).get("name")))):
        for f in (types.get(root) or {}).get("fields") or []:
            if not GQL_NAME.fullmatch(str(f.get("name") or "")) or f.get("isDeprecated") or len(tools) >= MAX_TOOLS:
                continue
            args = [a for a in f.get("args") or [] if GQL_NAME.fullmatch(str(a.get("name") or ""))]
            try:
                variables = {a["name"]: _gql_type_text(a["type"]) for a in args}
                selection = _gql_selection(f["type"], types)
            except Denied:
                continue
            props = {a["name"]: _gql_schema(a["type"], types) | ({"description": str(a["description"])[:200]} if a.get("description") else {})
                     for a in args}
            extras, more = _gql_extras(f["type"], types, set(variables)) if op == "query" else ([], {})
            props |= more
            required = [a["name"] for a in args if (a.get("type") or {}).get("kind") == "NON_NULL" and a.get("defaultValue") is None]
            name = f["name"] if op == "query" else f"mutation_{f['name']}"
            title = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", f["name"]).replace("_", " ").strip().capitalize()
            tools.append({"name": name, "fn": _fn_name(name), "title": title if op == "query" else f"{title} (change)",
                          "description": str(f.get("description") or f"GraphQL {op} {f['name']}")[:600],
                          "input_schema": {"type": "object", "properties": props, "required": required, "additionalProperties": False},
                          "read_only": op == "query",
                          "call": {"op": op, "field": f["name"], "variables": variables, "selection": selection, "extras": extras}})
    return tools


def _gql_used(c: dict, args: dict) -> list[tuple[dict, list[str]]]:
    """The extra fields this call fills: [(extra, its variables given)], only when every required one is given."""
    out = []
    for e in c.get("extras") or []:
        given = [v for v in e["variables"] if args.get(v) is not None]
        if given and all(v in given for v in e["needs"]):
            out.append((e, given))
    return out


def _gql_key(e: dict, given: list[str]) -> str:
    """The response key of an extra field: the field, or an alias naming its arguments when it is also selected plainly."""
    return "_".join([e["field"]] + [e["variables"][v][0] for v in given]) if e["aliased"] else e["field"]


def graphql_request(tool: dict, args: dict) -> dict:
    """The request body for one tool call: a query LinkIQ writes from the schema, the inputs as variables."""
    c = tool["call"]
    require(c.get("op") in ("query", "mutation") and GQL_NAME.fullmatch(c.get("field") or ""), 422, "invalid_spec", "That tool can't be called.")
    used = {k: v for k, v in c["variables"].items() if k in args and args[k] is not None}
    selection, extra = c["selection"], []
    for e, given in _gql_used(c, args):
        require(GQL_NAME.fullmatch(e["field"]) and all(GQL_NAME.fullmatch(v) for v in given), 422, "invalid_spec", "That tool can't be called.")
        used |= {v: e["variables"][v][1] for v in given}
        call = ", ".join(f"{e['variables'][v][0]}: ${v}" for v in given)
        alias = f"{_gql_key(e, given)}: " if e["aliased"] else ""
        extra.append(f"{alias}{e['field']}({call}){' ' + e['sub'] if e['sub'] else ''}")
    if extra:
        selection = selection[:-1].rstrip() + " " + " ".join(extra) + " }"
    sig = ", ".join(f"${k}: {v}" for k, v in used.items())
    call = ", ".join(f"{k}: ${k}" for k in c["variables"] if k in used)
    text = f"{c['op']} LinkIQ{'(' + sig + ')' if sig else ''} {{ {c['field']}{'(' + call + ')' if call else ''} {selection} }}"
    return {"query": text.replace("  ", " "), "variables": {k: args[k] for k in used}, "operationName": "LinkIQ"}


def graphql_rows(tool: dict, args: dict, data):
    """What the rows are. One object is one row; but when it holds the list the call is about (a field the call filled,
    or its only list of records), that list's items are the rows, each with the object's plain fields as
    `<field>.<name>` columns (continent(code: EU) -> one row per country, with continent.name)."""
    if not isinstance(data, dict):
        return data
    lists = {k: v for k, v in data.items() if isinstance(v, list) and v and all(isinstance(x, dict) for x in v)}
    focus = [_gql_key(e, given) for e, given in _gql_used(tool["call"], args) if e.get("list")]
    key = next((k for k in focus if k in lists), None) or (next(iter(lists)) if len(lists) == 1 else None)
    if not key:
        return [data]
    parent = {f"{tool['call']['field']}.{k}": v for k, v in data.items() if not isinstance(v, (dict, list))}
    return [x | {k: v for k, v in parent.items() if k not in x} for x in lists[key]]
def graphql_data(reply, field: str):
    """The field's data, or Denied with the service's own error message."""
    require(isinstance(reply, dict), 502, "bad_reply", "The GraphQL service didn't answer with JSON.")
    errors = reply.get("errors") or []
    errors = errors if isinstance(errors, list) else [errors]
    data = reply["data"].get(field) if isinstance(reply.get("data"), dict) else None
    if errors and data is None:
        msg = "; ".join(str(e.get("message") if isinstance(e, dict) else e) for e in errors[:3])
        raise Denied(502, "tool_error", f"The GraphQL service reported an error: {msg[:300]}")
    return data


# --- results -----------------------------------------------------------------------------------------------------------
def _flat(obj: dict, prefix: str = "", depth: int = 0) -> dict:
    out = {}
    for k, v in obj.items():
        key = f"{prefix}{k}"
        if isinstance(v, dict) and depth < 1:
            out.update(_flat(v, key + ".", depth + 1))
        elif isinstance(v, (dict, list)):
            out[key] = json.dumps(v, default=str)[:500]
        else:
            out[key] = v
    return out


def _keyed(obj, field: str = "", parent: dict | None = None) -> list[dict] | None:
    """A map of records keyed by date or id ({"2025-01-02": {"USD": 1.03}, ...}) as one row per key. The key becomes a
    column (`date` when every key is a date), and the parent's plain fields (base, amount) are repeated on each row."""
    if not isinstance(obj, dict) or len(obj) < 2 or not all(isinstance(v, dict) for v in obj.values()):
        return None
    dates = all(re.fullmatch(r"\d{4}-\d{2}-\d{2}([T ][\d:.]+Z?)?", str(k)) for k in obj)
    name = "date" if dates else (f"{field.rstrip('s')}_key" if field else "key")
    shared = {k: v for k, v in (parent or {}).items() if k != field and not isinstance(v, (dict, list))}
    return [{name: k, **_flat(v), **{k2: v2 for k2, v2 in shared.items() if k2 not in v}} for k, v in obj.items()]


CHANGE = re.compile(r"^\s*(?:please\s+)?(close|cancel|create|delete|remove|update|add|refund|book|send|assign|reopen|change|"
                    r"set|mark|submit|approve|reject|move|post|edit|rename|archive|open a|file a)\b", re.I)
COUNTING = re.compile(r"\b(?:how many|number of|count of|count the|count)\b", re.I)
GROUPED = re.compile(r"\b(?:per|by|for each|for every|in each)\s+([a-z][a-z_ ]{1,40}?)(?=\s+(?:in|for|with|from|of|that|which)\b|[?.!,]|$)", re.I)


def summarise(question: str, columns: list[str], rows: list[dict], capped: bool) -> dict | None:
    """A counting question over a listing tool's rows ("how many open tickets per team"), counted in Python by the
    result's own column. None when the question doesn't count or the tool already returned counts; {"clarify": ...}
    when the count can't be trusted (a cut-off result) or the grouping isn't a column of the result."""
    if not COUNTING.search(question) or not rows:
        return None
    numeric = [c for c in columns if all(isinstance(r.get(c), (int, float)) and not isinstance(r.get(c), bool) for r in rows)]
    m = GROUPED.search(question)
    stems = lambda text: {re.sub(r"(?:ies)$", "y", re.sub(r"(?<=[a-z]{3})(?:es|s)$", "", w)) for w in re.findall(r"[a-z0-9]+", text.lower())}
    col = None
    if m:
        want = stems(m.group(1).split()[-1])
        col = next((c for c in columns if stems(c.split(".")[-1].replace("_", " ")) & want), None)
        if col and numeric and len({r.get(col) for r in rows}) == len(rows):
            return None  # one row per group with numbers: the tool already counted ("ticket counts by status")
    elif numeric and len(rows) <= 1:
        return None
    if capped:
        return {"clarify": "The service cut its answer off, so counting its rows would undercount. Ask for a narrower list."}
    if m and not col:
        return {"clarify": f"The result has no column for “{m.group(1)}”, so LinkIQ can't count by it. Its columns are "
                           + ", ".join(columns[:12]) + "."}
    if not col:
        return {"columns": ["count"], "rows": [{"count": len(rows)}], "note": f"counted the {len(rows)} rows the tool returned"}
    counts: dict = {}
    for r in rows:
        counts[r.get(col)] = counts.get(r.get(col), 0) + 1
    name = col.split(".")[-1]
    return {"columns": [name, "count"], "rows": [{name: k, "count": n} for k, n in sorted(counts.items(), key=lambda kv: (-kv[1], str(kv[0])))],
            "note": f"counted the {len(rows)} rows the tool returned by {name}"}


def tabulate(data) -> tuple[list[str], list[dict], bool]:
    """(columns, rows, capped) from whatever JSON a tool returned."""
    if isinstance(data, dict) and not any(isinstance(v, list) and v for v in data.values()):
        keyed = _keyed(data) or next((_keyed(v, k, data) for k, v in data.items() if _keyed(v)), None)
        if keyed:
            data = keyed
    if isinstance(data, dict):
        lists = [v for v in data.values() if isinstance(v, list) and v and all(isinstance(x, dict) for x in v)]
        if len(data) == 1 and isinstance(next(iter(data.values())), list):
            data = next(iter(data.values()))
        elif lists:
            data = lists[0]
        else:
            data = [data]
    if isinstance(data, list):
        rows = [_flat(x) if isinstance(x, dict) else {"value": x} for x in data[:MAX_ROWS]]
        columns = list(dict.fromkeys(k for r in rows for k in r))[:MAX_COLUMNS]
        return columns, [{c: r.get(c) for c in columns} for r in rows], len(data) > MAX_ROWS
    return ["value"], [{"value": data}], False


def mcp_content(result: dict):
    """The data inside an MCP tools/call result: structured content, else JSON or text content."""
    texts = [c.get("text", "") for c in result.get("content") or [] if isinstance(c, dict) and c.get("type") == "text"]
    if result.get("isError"):
        raise Denied(502, "tool_error", "The tool reported an error: " + (" ".join(texts)[:300] or "no details"))
    sc = result.get("structuredContent")
    if sc is not None:
        return sc["result"] if isinstance(sc, dict) and list(sc) == ["result"] else sc
    if len(texts) == 1:
        try:
            return json.loads(texts[0])
        except (ValueError, RecursionError):
            return texts[0]
    parsed = []
    for t in texts:
        try:
            parsed.append(json.loads(t))
        except (ValueError, RecursionError):
            parsed.append(t)
    return parsed if parsed else None


def _snake(name: str) -> str:
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name).lower()


def protect(sie, columns: list[str], rows: list[dict]) -> tuple[list[str], list[dict], list[str], list[str]]:
    """Withhold personal columns by name; mask personal spans inside the remaining text. Returns (columns, rows,
    withheld, masked)."""
    from .profiling import mask_text, personal_spans
    from .workspaces import personal
    withheld = [c for c in columns if any(personal(_snake(part)) for part in c.split("."))]
    columns = [c for c in columns if c not in withheld]
    rows = [{c: r.get(c) for c in columns} for r in rows]
    cells = [(i, c) for i, r in enumerate(rows) for c in columns if isinstance(r[c], str) and r[c].strip()]
    texts = [rows[i][c] for i, c in cells]
    spans: list = []
    for k in range(0, len(texts), 128):  # SIE refuses very large batches
        spans += personal_spans(sie, texts[k:k + 128], names=False)
    masked = set()
    for (i, c), text, sp in zip(cells, texts, spans):
        if sp:
            rows[i][c] = mask_text(text, sp)
            masked.add(c)
    return columns, rows, withheld, sorted(masked)


# --- arguments ---------------------------------------------------------------------------------------------------------
def _words(text: str) -> set[str]:
    from .planner import stem
    return {stem(w) for w in re.findall(r"[a-z0-9]+", text.lower())}


def grounded(value, question: str, schema: dict | None = None) -> bool:
    """Does the question itself say this argument value (or is it the schema default)?"""
    schema = schema if isinstance(schema, dict) else {}
    if "default" in schema and value == schema["default"]:
        return True
    if isinstance(value, bool):
        return False
    if isinstance(value, (int, float)):
        return any(abs(float(x.replace(",", "")) - float(value)) < 1e-9 for x in NUMBER.findall(question))
    if isinstance(value, str):
        v = value.strip().lower()
        if not v:
            return False
        if re.search(rf"(?<![a-z0-9]){re.escape(v)}(?![a-z0-9])", question.lower()):
            return True
        words = _words(v)
        if words and words <= _words(question):  # "in-progress" for "in progress", "HIGH" for "high"
            return True
        from .places import codes_for, names_for
        q = question.lower()
        # a place written one way in the question and the other in the input: "Texas" -> area=TX (fixed tables)
        if len(v) <= 3 and any(re.search(rf"(?<![a-z]){re.escape(n.lower())}(?![a-z])", q) for n in names_for(v)):
            return True
        return any(re.search(rf"(?<![A-Za-z]){c}(?![A-Za-z])", question) for c in codes_for(v))
    if isinstance(value, list):
        return bool(value) and all(grounded(x, question, schema.get("items")) for x in value)
    if isinstance(value, dict):
        props = schema.get("properties") or {}
        return all(grounded(v, question, props.get(k)) for k, v in value.items())
    return value is None


def check_arguments(tool: dict, args) -> list[str]:
    """Problems with arguments against the tool's JSON schema (empty when they're valid)."""
    if not isinstance(args, dict):
        return ["the inputs must be an object"]
    try:
        validator = jsonschema.Draft202012Validator(tool.get("input_schema") or {"type": "object"})
        return [f"{'.'.join(map(str, e.path)) or 'input'}: {e.message}"[:200] for e in validator.iter_errors(args)][:5]
    except Exception:  # noqa: BLE001 - a broken schema (or a $ref LinkIQ won't fetch): the system will judge the call
        return []


def public(tool: dict) -> dict:
    return {k: tool.get(k) for k in ("name", "title", "description", "input_schema", "read_only", "enabled", "fix")}


def card(tool: dict) -> str:
    props = ", ".join((tool.get("input_schema") or {}).get("properties", {}))
    return f"{tool['title']}: {tool.get('description') or ''}" + (f" Inputs: {props}." if props else "")


class Systems:
    def __init__(self, store, workspaces, sie, http: Http | None = None):
        self.store, self.ws, self.sie = store, workspaces, sie
        self.http = http or Http()

    # --- connecting ----------------------------------------------------------------------------------------------
    def _discover(self, kind: str, url: str, auth: dict, base_url: str | None, schema: str | None = None) -> dict:
        try:
            return self._read_tools(kind, url, auth, base_url, schema)
        except (AttributeError, TypeError, KeyError, IndexError, ValueError, RecursionError) as exc:  # a malformed tool list or spec
            raise Denied(422, "invalid_spec", f"The {KINDS[kind]} described its tools in a shape LinkIQ can't read "
                                              f"({type(exc).__name__}).") from None

    def _read_tools(self, kind: str, url: str, auth: dict, base_url: str | None, schema: str | None = None) -> dict:
        headers = auth_headers(auth)
        if kind == "mcp":
            client = MCPClient(self.http, url, headers)
            info = client.open()
            raw = client.tools()
            client.close()
            tools = []
            for t in raw:
                notes = t.get("annotations") if isinstance(t.get("annotations"), dict) else {}
                tools.append({"name": str(t["name"])[:128], "fn": _fn_name(str(t["name"])),
                              "title": str(notes.get("title") or t.get("title") or t["name"])[:120],
                              "description": str(t.get("description") or "")[:600],
                              "input_schema": t.get("inputSchema") if isinstance(t.get("inputSchema"), dict) else {"type": "object"},
                              "read_only": notes.get("readOnlyHint") is True})
            server = info.get("serverInfo") if isinstance(info.get("serverInfo"), dict) else {}
            return {"tools": tools, "base": None, "server": f"{server.get('name', 'MCP server')} {server.get('version', '')}".strip(),
                    "protocol": info.get("protocolVersion")}
        if kind == "graphql":
            if schema:  # pasted, for services that turn off introspection (F28): calls still go to the checked URL
                return {"tools": graphql_tools(graphql_schema_from_text(schema)), "base": None,
                        "server": f"GraphQL at {urlsplit(url).hostname} (pasted schema)"}
            found = graphql_schema(lambda body: self.http.request("POST", url, json=body,
                                                                   headers={**headers, "Accept": "application/json"}).json())
            return {"tools": graphql_tools(found), "base": None, "server": f"GraphQL at {urlsplit(url).hostname}"}
        spec = parse_spec(self.http.request("GET", url, headers={**headers, "Accept": "application/json, application/yaml;q=0.9"}))
        base, tools = openapi_tools(spec, url, base_url)
        check_url(base)
        for t in tools:
            t["fn"] = t["name"]
            if t["call"].get("base"):
                check_url(t["call"]["base"])
        info = spec.get("info") or {}
        return {"tools": tools, "base": base, "server": f"{info.get('title', 'API')} {info.get('version', '')}".strip()}

    def connect(self, who: Who, label: str, kind: str, url: str, auth: dict | None = None, base_url: str | None = None,
                schema: str | None = None) -> dict:
        """`schema`: a GraphQL schema the owner pasted (SDL or introspection JSON), used instead of introspection."""
        require(who.via == "session", 403, "session_only", "Connect systems from the web app.")
        self.ws.check_label(label or "")
        require(kind in KINDS, 422, "invalid_kind", "Connect an MCP server, an OpenAPI service or a GraphQL service.")
        require(self.ws.count_owned(who, "system") < MAX_SYSTEMS, 409, "too_many", f"Up to {MAX_SYSTEMS} systems per person.")
        url = check_url(url)
        base_url = check_url(base_url) if base_url else None
        auth = clean_auth(auth)
        require(not schema or kind == "graphql", 422, "invalid_schema", "A pasted schema works for GraphQL services.")
        found = self._discover(kind, url, auth, base_url, schema or None)
        require(found["tools"], 422, "no_tools", "The system offers no tools LinkIQ can use.")
        for t in found["tools"]:
            t["enabled"] = t["read_only"]  # tools that may change data start switched off
        meta = {"system": {"kind": kind, "url": display_url(url), "server": found["server"], "protocol": found.get("protocol"),
                           "base": display_url(found["base"]) if found["base"] else None, "auth": auth["type"],
                           "schema": "pasted" if schema else None,
                           "refreshed": time.time()},
                "tools": found["tools"], "tables": {}, "shared": [], "pii": {}, "fks": [], "rows": {}, "values": {}}
        secret = json.dumps({"url": url, "auth": auth, "base": found["base"], **({"schema": schema} if schema else {})})
        ws = self.ws.create(who, label, "system", secret, meta)
        self.store.audit(ws, who.id, "system.connect", kind=kind, tools=len(found["tools"]),
                         read_only=sum(t["read_only"] for t in found["tools"]))
        return {"id": ws, "label": label.strip(), "kind": "system", "tools": len(found["tools"]),
                "enabled": sum(t["enabled"] for t in found["tools"]),
                "needs_review": sum(not t["read_only"] for t in found["tools"])}

    def _system(self, ws: str) -> tuple[dict, dict]:
        w = self.ws.get(ws)
        require(w["kind"] == "system", 404, "not_a_system", "That workspace isn't a connected system.")
        return w, json.loads(self.ws.url(ws))

    def refresh(self, who: Who, ws: str) -> dict:
        """Re-read the tool list. Choices made for tools that still exist are kept; new tools follow the connect rule."""
        require(who.owns(ws), 403, "owner_only", "Only the owner can refresh a system's tools.")
        w, secret = self._system(ws)
        found = self._discover(w["meta"]["system"]["kind"], secret["url"], secret["auth"], secret.get("base"), secret.get("schema"))
        before = {t["name"]: t for t in w["meta"]["tools"]}
        for t in found["tools"]:
            old = before.get(t["name"])
            t["enabled"] = bool(old["enabled"]) and (t["read_only"] or not old["read_only"]) if old else t["read_only"]
        meta = w["meta"]
        meta["tools"], meta["system"]["refreshed"], meta["system"]["server"] = found["tools"], time.time(), found["server"]
        self.ws.save_meta(ws, meta)
        self.store.audit(ws, who.id, "system.refresh", tools=len(found["tools"]))
        return {"tools": [public(t) for t in found["tools"]]}

    def set_tool(self, who: Who, ws: str, name: str, enabled: bool, acknowledge: bool = False) -> dict:
        require(who.owns(ws), 403, "owner_only", "Only the owner can switch tools on or off.")
        w, _ = self._system(ws)
        tool = next((t for t in w["meta"]["tools"] if t["name"] == name), None)
        require(tool, 404, "no_tool", "That system has no such tool.")
        if enabled and not tool["read_only"]:
            require(acknowledge, 422, "acknowledge",
                    f"{tool['title']} may change data in {w['label']}. Confirm that the team may use it; every call "
                    "will still need a person to confirm it.")
        tool["enabled"] = bool(enabled)
        self.ws.save_meta(ws, w["meta"])
        self.store.audit(ws, who.id, "system.tool", tool=name, enabled=bool(enabled), read_only=tool["read_only"])
        return public(tool)

    def _resolve(self, who: Who, ws: str, name: str, args: dict | None, overlay: dict | None = None):
        """The tool and the arguments that would be sent (its correction's defaults, an agreement's fixed inputs)."""
        require(who.can_read(ws), 403, "no_access", "You don't have access to that workspace.")
        w, secret = self._system(ws)
        tool = next((t for t in w["meta"]["tools"] if t["name"] == name), None)
        require(tool and tool.get("enabled"), 404, "no_tool", "That tool isn't enabled for this system.")
        args = args if args is not None else {}
        fix = overlay if overlay is not None else (tool.get("fix") or {})
        if fix.get("defaults") and isinstance(args, dict):
            args = {**{k: v for k, v in fix["defaults"].items() if k not in args}, **args}
        fixed: dict = {}
        from .query import Policy
        if isinstance(policy := who.scopes.get(ws), Policy):  # F25: another org's system, under its sharing agreement
            shared = next((t for t in policy.system_view(w["meta"])["tools"] if t["name"] == name), None)
            require(shared, 403, "not_shared", f"{tool['title']} isn't shared with your organization.")
            fixed = shared["fixed"]  # always sent as the agreement says, whatever was asked for
            if isinstance(args, dict):
                args = {**args, **fixed}
        return w, secret, tool, args, fixed, fix

    def freeze(self, who: Who, ws: str, name: str, args: dict | None) -> tuple[dict, dict, dict]:
        """F35: (workspace, tool, exact arguments) of a data-changing call to put in the approval inbox, checked now."""
        w, _, tool, args, _, _ = self._resolve(who, ws, name, args)
        require(not tool["read_only"], 422, "read_only", f"{tool['title']} only reads: run it directly.")
        problems = check_arguments(tool, args)
        require(not problems, 422, "invalid_input", "Those inputs don't fit the tool: " + "; ".join(problems))
        return w, tool, args

    # --- calling ----------------------------------------------------------------------------------------------------
    def call(self, who: Who, ws: str, name: str, args: dict | None, confirmed: bool = False, overlay: dict | None = None) -> dict:
        """Run one tool with checked arguments. Returns rows (personal data withheld or masked) and what ran.
        F29: the tool's applied correction (`tool["fix"]`: default inputs, fields to keep) is used on every call; a
        correction being tested passes its own as `overlay` instead."""
        w, secret, tool, args, fixed, fix = self._resolve(who, ws, name, args, overlay)
        if not tool["read_only"]:
            require(who.via == "session", 403, "read_only_token",
                    f"{tool['title']} may change data, so it can't run from Claude or Cursor. Use the web app.")
            require(confirmed, 409, "confirm", f"{tool['title']} may change data. Check the inputs and confirm the call.")
            require(who.owns(ws), 403, "approval_needed",  # F35: anyone else's request goes to the owner's approval inbox
                    f"{tool['title']} may change data, so an owner of {w['label']} has to approve the call.")
        problems = check_arguments(tool, args)
        require(not problems, 422, "invalid_input", "Those inputs don't fit the tool: " + "; ".join(problems))
        started = time.perf_counter()
        headers = auth_headers(secret["auth"])
        try:
            if w["meta"]["system"]["kind"] == "mcp":
                client = MCPClient(self.http, secret["url"], headers)
                client.open()
                try:
                    data = mcp_content(client.call(name, args))
                finally:
                    client.close()
                ran = f"MCP tools/call {name} at {w['meta']['system']['url']}"
            elif w["meta"]["system"]["kind"] == "graphql":
                body = graphql_request(tool, args)
                data = graphql_data(self.http.request("POST", secret["url"], json=body,
                                                      headers={**headers, "Accept": "application/json"}).json(), tool["call"]["field"])
                data = graphql_rows(tool, args, data)  # one object is one row, unless it holds the list asked for
                ran = f"GraphQL {body['query']} at {w['meta']['system']['url']}"
            else:
                method, url, query, body = openapi_request(secret["base"], tool, args)
                reply = self.http.request(method, url, params=query, json=body,
                                          headers={**headers, "Accept": "application/json"})
                data = reply.json() if "json" in reply.type else reply.text()[:20000]
                ran = f"{method} {display_url(url)}"
        except Denied as exc:
            self.store.audit(ws, who.id, "system.call", "failed", tool=name, code=exc.code, via=who.via)
            raise
        columns, rows, capped = tabulate(data)
        if fix.get("columns") and (keep := [c for c in columns if c in set(fix["columns"])]):
            columns, rows = keep, [{c: r.get(c) for c in keep} for r in rows]
        columns, rows, withheld, masked = protect(self.sie, columns, rows)
        from .guard import screen, strip_controls
        _, flagged = screen(self.sie, rows, [], use_model=False)  # F36: marked for the person; kept from models later
        rows = [{c: strip_controls(v) if isinstance(v, str) else v for c, v in r.items()} for r in rows]
        ms = round((time.perf_counter() - started) * 1000)
        self.store.audit(ws, who.id, "system.call", tool=name, read_only=tool["read_only"], inputs=sorted(args),
                         rows=len(rows), ms=ms, via=who.via, **({"fixed": sorted(fixed)} if fixed else {}))
        return {"columns": columns, "rows": rows, "capped": capped, "withheld_columns": withheld, "masked": masked,
                **({"flagged": flagged} if flagged else {}),
                "tool": {"name": name, "title": tool["title"], "arguments": args, "read_only": tool["read_only"],
                         **({"fixed": fixed} if fixed else {}),
                         **({"version": fix["version"], "correction": fix.get("note")} if fix.get("version") else {})},
                "call": ran, "call_ms": ms}

    # --- planning a question ------------------------------------------------------------------------------------------
    def route(self, question: str, tools: list[dict], trace: list) -> list[dict]:
        """Tools ranked for the question: SIE encode shortlist, cross-encoder rerank; keywords without SIE."""
        qwords = _words(question)
        lexical = {t["name"]: len(qwords & _words(card(t))) for t in tools}
        started = time.perf_counter()
        vecs = self.sie.safe(self.sie.encode, [card(t) for t in tools], is_query=False)
        q = self.sie.safe(self.sie.encode, [question], is_query=True) if vecs is not None else None
        if vecs is None or q is None:
            ranked = sorted(tools, key=lambda t: -lexical[t["name"]])
            trace.append({"step": "route", "how": "keywords (SIE unavailable)", "tables": [t["title"] for t in ranked[:3]]})
            return ranked[:4]
        short = [tools[i] for i in np.argsort(-(vecs @ q[0]))[:6]]
        scores = self.sie.safe(self.sie.rerank, question, [card(t) for t in short])
        if scores:
            short = [t for _, t in sorted(zip(scores, short), key=lambda x: -(x[0] + 0.5 * lexical[x[1]["name"]]))]
        trace.append({"step": "route", "how": "SIE encode + rerank over tool descriptions", "tables": [t["title"] for t in short[:3]],
                      "ms": round((time.perf_counter() - started) * 1000)})
        return short[:4]

    @staticmethod
    def _unasked(question: str, tool: dict, args: dict, loose: list[str], label: str = "") -> list[str]:
        """Ungrounded optional inputs the question doesn't mention at all. Only when every content word of the question
        is explained by the tool itself (its name, title, description) or the system's name: a leftover word ("Germany") may be the value
        the model mistranslated, so then LinkIQ asks back instead of widening the call."""
        from .router import STOP
        required = set((tool.get("input_schema") or {}).get("required") or [])
        props = (tool.get("input_schema") or {}).get("properties") or {}
        cands = [k for k in loose if k not in required]
        if not cands:
            return []
        text = f"{label} {tool.get('title', '')} {tool.get('description', '')} {tool['name'].replace('_', ' ')}"
        tool_words = _words(text)
        q = _words(" ".join(w for w in re.findall(r"[a-z0-9]+", question.lower()) if w not in STOP | {"show", "list", "give", "get", "me", "all", "please"}))
        if q - tool_words:
            return []
        del props
        return [k for k in cands if not (_words(k.replace("_", " ")) & q)]  # "symbols" isn't in the question

    def plan(self, w: dict, question: str, trace: list, places=None) -> dict:
        """{"kind": "call" | "confirm" | "clarify", ...} for a question about a system."""
        tools = [t for t in w["meta"]["tools"] if t.get("enabled")]
        if not tools:
            return {"kind": "clarify", "message": f"No tools of {w['label']} are switched on yet. An owner can enable them on the Data page."}
        if (verb := CHANGE.match(question)) and not any(not t["read_only"] for t in tools):
            # "close ticket 104" with no changing tool on: never answer it by reading the ticket instead
            off = [t["title"] for t in w["meta"]["tools"] if not t["read_only"] and not t.get("enabled")]
            trace.append({"step": "check", "how": "rule: a change asked for, no tool that changes data is on",
                          "result": verb.group(1).lower()})
            return {"kind": "clarify", "message": f"That asks to {verb.group(1).lower()} something, and every tool of {w['label']} "
                    "that's switched on only reads. " + (f"“{off[0]}” changes data and is switched off: an owner can switch it on "
                    "on the Data page, and then LinkIQ asks you to confirm every call." if off else "None of its tools changes data.")}
        ranked = self.route(question, tools, trace)
        alternatives = [{"name": t["name"], "title": t["title"]} for t in ranked]
        picked = None
        if self.sie.gen_ready():
            started = time.perf_counter()
            fns = {t.get("fn") or _fn_name(t["name"]): t for t in ranked}
            system = (f"You answer questions using the tools of {w['label']}. Call exactly one tool. Use only values the "
                      "question states; leave optional inputs out unless the question gives them.")
            out = self.sie.chat_tool(system, question,
                                [{"name": fn, "description": card(t)[:700], "parameters": t.get("input_schema") or {"type": "object"}}
                                 for fn, t in fns.items()])
            if out and out.get("name") in fns:
                picked = (fns[out["name"]], out.get("arguments") if isinstance(out.get("arguments"), dict) else {})
                trace.append({"step": "plan", "how": f"small LLM on SIE ({self.sie.models['llm']}) chose {picked[0]['title']}",
                              "ms": round((time.perf_counter() - started) * 1000)})
        if picked is None:
            top = ranked[0]
            return {"kind": "confirm", "tool": public(top), "arguments": {}, "alternatives": alternatives,
                    "message": f"The closest tool is “{top['title']}”. Check the inputs and run it."
                               + ("" if self.sie.gen_ready() else " (The small LLM is off, so LinkIQ doesn't fill inputs in.)")}
        tool, args = picked
        props = (tool.get("input_schema") or {}).get("properties") or {}
        args = {k: v for k, v in args.items() if v is not None and v != ""}
        problems = check_arguments(tool, args)
        loose = [k for k, v in args.items() if not grounded(v, question, props.get(k))]
        dropped = self._unasked(question, tool, args, loose, w["label"])
        if dropped:  # inputs nobody asked for: leaving them out answers exactly the question as written
            args = {k: v for k, v in args.items() if k not in dropped}
            loose = [k for k in loose if k not in dropped]
            problems = check_arguments(tool, args)
            trace.append({"step": "check", "how": "optional inputs the question never mentions are left out",
                          "result": ", ".join(dropped)})
        coords = [k for k in props if re.fullmatch(r"(?i)lat|latitude|lon|lng|long|longitude", k)]
        if places and coords and any(k in loose or k not in args for k in coords):
            # F30: "weather forecast for Lisbon": the place's coordinates from the person's own sources, never guessed
            fact = places(question)
            if fact:
                for k in coords:
                    v = fact["latitude"] if k.lower().startswith("lat") else fact["longitude"]
                    kind = (props.get(k) or {}).get("type")
                    args[k] = str(v) if kind == "string" or (isinstance(kind, list) and "number" not in kind and "string" in kind) else v
                loose = [k for k in loose if k not in coords]
                problems = check_arguments(tool, args)
                trace.append({"step": "knowledge", "how": "place facts from your sources (F30, no model call)",
                              "result": f"{fact['place']}: latitude {fact['latitude']}, longitude {fact['longitude']} "
                                        f"from {fact['source']}" + (f" ({fact['agree']} sources agree)" if fact.get("agree", 1) > 1 else "")})
        trace.append({"step": "check", "how": "JSON schema + every value must come from the question",
                      "result": "ok" if not problems and not loose else "; ".join(problems + [f"{k} isn't in the question" for k in loose])})
        reason = None
        if not tool["read_only"]:
            reason = (f"{w['label']} doesn't mark “{tool['title']}” as read-only, so it may change data. "
                      "Check the inputs and confirm.")
        elif problems:
            reason = "Some inputs are missing or don't fit: " + "; ".join(problems)
        elif loose:
            reason = (f"Check {', '.join(loose)}: the question doesn't say "
                      f"{'it' if len(loose) == 1 else 'them'} word for word, so LinkIQ won't guess.")
        if reason:
            return {"kind": "confirm", "tool": public(tool), "arguments": args, "alternatives": alternatives, "message": reason}
        return {"kind": "call", "tool": tool, "arguments": args}
