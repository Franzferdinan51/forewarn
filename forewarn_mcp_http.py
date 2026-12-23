#!/usr/bin/env python3
"""
Forewarn MCP server — HTTP transport (for hosting on a server box so any
agent on the network can reach it).

Implements the MCP Streamable HTTP transport in its stateless JSON form:
POST /mcp with a JSON-RPC message, get a JSON response. GET /health for a
plain liveness check. Zero dependencies (Python stdlib only); the tools
themselves live in forewarn_mcp.py and forewarn.py.

Environment:
  FOREWARN_MCP_BIND  bind address (default 127.0.0.1 — set to a tailnet or
                     LAN address to serve other machines; never 0.0.0.0 on
                     an untrusted network: there is no auth)
  FOREWARN_MCP_PORT  port (default 8790)
"""

import json
import os
import sys
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import forewarn_mcp as mcp  # noqa: E402  (TOOLS + HANDLERS + SERVER)

BIND = os.environ.get("FOREWARN_MCP_BIND", "127.0.0.1")
PORT = int(os.environ.get("FOREWARN_MCP_PORT", "8790"))


def dispatch(msg):
    """Return a JSON-RPC response dict, or None for notifications."""
    method = msg.get("method", "")
    mid = msg.get("id")
    if method.startswith("notifications/"):
        return None
    if method == "initialize":
        proto = (msg.get("params") or {}).get("protocolVersion", "2024-11-05")
        return {"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": proto,
            "capabilities": {"tools": {}},
            "serverInfo": mcp.SERVER}}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": mid, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": mid, "result": {"tools": mcp.TOOLS}}
    if method == "tools/call":
        params = msg.get("params") or {}
        name = params.get("name", "")
        args = params.get("arguments") or {}
        fn = mcp.HANDLERS.get(name)
        if fn is None:
            return {"jsonrpc": "2.0", "id": mid, "result": {
                "content": [{"type": "text", "text": f"unknown tool: {name}"}],
                "isError": True}}
        try:
            text = fn(args)
            return {"jsonrpc": "2.0", "id": mid, "result": {
                "content": [{"type": "text", "text": text}]}}
        except Exception as e:
            return {"jsonrpc": "2.0", "id": mid, "result": {
                "content": [{"type": "text", "text": f"forewarn error: {e}"}],
                "isError": True}}
    return {"jsonrpc": "2.0", "id": mid, "error": {
        "code": -32601, "message": f"method not found: {method}"}}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # keep logs terse
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _send_json(self, code, obj, extra_headers=None):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/health":
            self._send_json(200, {"ok": True, "server": mcp.SERVER,
                                  "tools": [t["name"] for t in mcp.TOOLS]})
        else:
            self._send_json(405, {"error": "POST JSON-RPC to /mcp"})

    def do_POST(self):
        if self.path != "/mcp":
            self._send_json(404, {"error": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            msg = json.loads(raw.decode("utf-8"))
        except Exception:
            self._send_json(400, {"jsonrpc": "2.0", "id": None, "error": {
                "code": -32700, "message": "parse error"}})
            return
        resp = dispatch(msg)
        if resp is None:  # notification
            self.send_response(202)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        headers = {}
        if msg.get("method") == "initialize":
            headers["Mcp-Session-Id"] = uuid.uuid4().hex
        self._send_json(200, resp, headers)


def main():
    server = ThreadingHTTPServer((BIND, PORT), Handler)
    print(f"forewarn MCP (http) on http://{BIND}:{PORT}/mcp", file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
