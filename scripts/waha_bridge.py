"""F47: lets WAHA's container reach LinkIQ's webhook while LinkIQ itself stays on 127.0.0.1.

Listens on the container bridge (Apple `container`: 192.168.64.1; set LINKIQ_WAHA_BRIDGE=host:port to change) and
forwards only POST /api/waha/webhook, body and X-Webhook-Hmac unchanged, to LINKIQ_URL. LinkIQ checks the signature;
every other path gets 404. Run: make waha-bridge
"""
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx

TARGET = os.environ.get("LINKIQ_URL", "http://127.0.0.1:8300")
HOST, PORT = os.environ.get("LINKIQ_WAHA_BRIDGE", "192.168.64.1:8301").rsplit(":", 1)
PATH, LIMIT = "/api/waha/webhook", 2 * 1024 * 1024


class Relay(BaseHTTPRequestHandler):
    def do_POST(self):
        size = int(self.headers.get("content-length") or 0)
        if self.path != PATH or not 0 < size <= LIMIT:
            return self._reply(404, b"")
        body = self.rfile.read(size)
        try:
            r = httpx.post(TARGET + PATH, content=body, timeout=30, headers={
                "content-type": "application/json", "x-webhook-hmac": self.headers.get("x-webhook-hmac", "")})
            self._reply(r.status_code, r.content)
        except httpx.HTTPError:
            self._reply(502, b"")

    def do_GET(self):
        self._reply(404, b"")

    def _reply(self, code, body):
        self.send_response(code)
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):  # one short line per request, no bodies
        print(f"waha-bridge {self.command} {self.path} -> {args[1] if len(args) > 1 else ''}", flush=True)


if __name__ == "__main__":
    print(f"waha-bridge on http://{HOST}:{PORT}{PATH} -> {TARGET}{PATH}", flush=True)
    ThreadingHTTPServer((HOST, int(PORT)), Relay).serve_forever()
