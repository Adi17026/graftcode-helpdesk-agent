#!/usr/bin/env python3
# =============================================================================
#  DEVELOPMENT TEST DOUBLE — NOT PART OF THE APPLICATION
# =============================================================================
#  This file is NOT the project's MCP server and is NOT used at runtime by
#  /agent or /backend. In production the MCP endpoint is generated entirely by
#  Graftcode Gateway (`gg`) from the public static methods in
#  backend/helpdesk_service.py — this repository contains no hand-written MCP
#  tool wrappers on the application path.
#
#  This stub exists so the agent can be tested on a machine where the `gg`
#  binary is not installed (CI, a reviewer's laptop). It emulates the surface
#  Gateway documents — POST /mcp Streamable HTTP with initialize / tools/list /
#  tools/call, 405 on GET /mcp — by reflecting over HelpdeskService the same way
#  Gateway does. If it drifts from the real Gateway, the real Gateway is right.
#
#  Run the real thing instead whenever you can:
#      gg ./backend --runtime python --types HelpdeskService
# =============================================================================
"""Minimal Graftcode Gateway emulator for local testing.

    python tests/fake_gateway.py [--port 8931]

Then point the agent at it:

    GRAFTCODE_MCP_URL=http://127.0.0.1:8931/mcp python agent/demo.py
"""

from __future__ import annotations

import argparse
import inspect
import json
import sys
import threading
import typing
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "backend"))

from helpdesk_service import HelpdeskService  # noqa: E402

PROTOCOL_VERSION = "2025-06-18"

_JSON_TYPES: dict[type, str] = {
    str: "string",
    int: "integer",
    float: "number",
    bool: "boolean",
}


def _schema_for(method) -> dict:
    """Generate a JSON Schema from a method signature, as Gateway does."""
    signature = inspect.signature(method)
    try:
        hints = typing.get_type_hints(method)
    except Exception:
        hints = {}

    properties: dict[str, dict] = {}
    required: list[str] = []

    for name, param in signature.parameters.items():
        if name in ("self", "cls"):
            continue
        annotation = hints.get(name, param.annotation)
        json_type = _JSON_TYPES.get(annotation, "string")
        prop: dict = {"type": json_type}
        if param.default is not inspect.Parameter.empty:
            prop["default"] = param.default
        else:
            required.append(name)
        properties[name] = prop

    schema: dict = {"type": "object", "properties": properties}
    if required:
        schema["required"] = required
    return schema


def discover_tools() -> dict[str, dict]:
    """Reflect over the public static methods, exactly as Gateway would."""
    tools: dict[str, dict] = {}
    for name, member in vars(HelpdeskService).items():
        if name.startswith("_") or not isinstance(member, staticmethod):
            continue
        func = member.__func__
        tools[name] = {
            "name": name,
            "description": inspect.getdoc(func) or f"Backend method {name}.",
            "inputSchema": _schema_for(func),
            "_callable": func,
        }
    return tools


TOOLS = discover_tools()


def _result(request_id, payload) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "result": payload}


def _error(request_id, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def handle_rpc(message: dict) -> dict | None:
    """Handle one JSON-RPC message. Returns None for notifications."""
    method = message.get("method")
    request_id = message.get("id")

    if method == "initialize":
        return _result(
            request_id,
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "graftcode-gateway (fake)", "version": "0.0.0-test"},
            },
        )

    if method in ("notifications/initialized", "initialized"):
        return None

    if method == "ping":
        return _result(request_id, {})

    if method == "tools/list":
        return _result(
            request_id,
            {
                "tools": [
                    {k: v for k, v in tool.items() if k != "_callable"}
                    for tool in TOOLS.values()
                ]
            },
        )

    if method == "tools/call":
        params = message.get("params") or {}
        name = params.get("name", "")
        arguments = params.get("arguments") or {}
        # Gateway accepts bare method names as well as dotted, fully-qualified
        # ones; --mcpBaseClass is how it resolves the latter.
        bare = name.rsplit(".", 1)[-1].rsplit("_", 1)[-1] if name not in TOOLS else name
        tool = TOOLS.get(name) or TOOLS.get(name.rsplit(".", 1)[-1]) or TOOLS.get(bare)
        if tool is None:
            return _result(
                request_id,
                {
                    "content": [{"type": "text", "text": f"Unknown tool {name!r}"}],
                    "isError": True,
                },
            )
        try:
            output = tool["_callable"](**arguments)
        except TypeError as exc:
            return _result(
                request_id,
                {
                    "content": [{"type": "text", "text": f"Bad arguments for {name}: {exc}"}],
                    "isError": True,
                },
            )
        except Exception as exc:  # noqa: BLE001
            return _result(
                request_id,
                {
                    "content": [{"type": "text", "text": f"{type(exc).__name__}: {exc}"}],
                    "isError": True,
                },
            )
        return _result(request_id, {"content": [{"type": "text", "text": str(output)}]})

    if method and method.startswith("notifications/"):
        return None

    return _error(request_id, -32601, f"Method not found: {method}")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "FakeGraftcodeGateway/0.1"
    session_id = uuid.uuid4().hex

    def log_message(self, fmt: str, *args) -> None:
        if self.server.verbose:  # type: ignore[attr-defined]
            sys.stderr.write("  [gateway] " + (fmt % args) + "\n")

    def _send(self, status: int, body: bytes = b"", content_type: str = "application/json") -> None:
        self.send_response(status)
        if body:
            self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Mcp-Session-Id", self.session_id)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        if body:
            self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        if self.path.rstrip("/").endswith("/mcp"):
            # Real Gateway answers GET /mcp with 405.
            self._send(405, json.dumps({"error": "Method Not Allowed"}).encode())
        else:
            self._send(404, b'{"error":"not found"}')

    def do_DELETE(self) -> None:  # noqa: N802
        self._send(204)

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "POST, GET, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self) -> None:  # noqa: N802
        if not self.path.rstrip("/").endswith("/mcp"):
            self._send(404, b'{"error":"not found"}')
            return

        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            message = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            self._send(400, json.dumps(_error(None, -32700, "Parse error")).encode())
            return

        batch = message if isinstance(message, list) else [message]
        responses = [r for r in (handle_rpc(m) for m in batch) if r is not None]

        if not responses:
            self._send(202)
            return

        payload = responses if isinstance(message, list) else responses[0]
        accept = self.headers.get("Accept", "")
        body_json = json.dumps(payload)

        if "text/event-stream" in accept:
            # Streamable HTTP: reply as a single SSE event, which is what real
            # Gateway does for clients advertising event-stream support.
            body = f"event: message\ndata: {body_json}\n\n".encode()
            self._send(200, body, content_type="text/event-stream")
        else:
            self._send(200, body_json.encode())


def serve(port: int, verbose: bool = False) -> ThreadingHTTPServer:
    httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    httpd.verbose = verbose  # type: ignore[attr-defined]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    return httpd


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8931)
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()

    httpd = serve(args.port, args.verbose)
    url = f"http://127.0.0.1:{args.port}/mcp"
    print("  ** DEVELOPMENT TEST DOUBLE — the real MCP endpoint comes from `gg` **")
    print(f"  Fake Gateway listening on {url}")
    print(f"  Reflected {len(TOOLS)} tool(s): {', '.join(sorted(TOOLS))}")
    print(f"\n  GRAFTCODE_MCP_URL={url} python agent/demo.py\n  Ctrl-C to stop.")
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        httpd.shutdown()
        print("\n  stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
