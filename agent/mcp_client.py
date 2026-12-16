"""MCP connection to the Graftcode Gateway.

Uses the official MCP Python SDK over Streamable HTTP. Graftcode Gateway serves
MCP at `POST /mcp`, so this is a plain MCP client pointed at the Gateway URL --
there is nothing Graftcode-specific in here beyond the URL itself.

Tool discovery is fully dynamic: `discover()` calls `tools/list` and whatever
the Gateway returns becomes the agent's toolset. No tool name, parameter or
schema from `/backend` is duplicated anywhere in `/agent`.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

from mcp import ClientSession

try:  # name settled in newer SDK releases; older 1.x only has the old spelling
    from mcp.client.streamable_http import streamable_http_client as _http_client
except ImportError:  # pragma: no cover - older mcp
    from mcp.client.streamable_http import streamablehttp_client as _http_client

# LLM providers only accept tool names matching ^[a-zA-Z0-9_-]{1,64}$, but
# Gateway may expose a method under a dotted or namespaced, fully-qualified
# name (e.g. "SomeClass.some_method", "My\\Ns\\Class::method"). We present a
# sanitised alias to the model and translate back to the Gateway's own name
# before calling tools/call.
_UNSAFE = re.compile(r"[^a-zA-Z0-9_-]")


def _sanitise(name: str) -> str:
    return _UNSAFE.sub("_", name)[:64]


@dataclass
class DiscoveredTool:
    """One MCP tool as advertised by the Gateway."""

    mcp_name: str          # exactly what Gateway called it; used for tools/call
    alias: str             # LLM-safe name exposed to the model
    description: str
    input_schema: dict[str, Any]

    @property
    def was_renamed(self) -> bool:
        return self.alias != self.mcp_name


@dataclass
class GatewayTools:
    tools: list[DiscoveredTool] = field(default_factory=list)
    _by_alias: dict[str, DiscoveredTool] = field(default_factory=dict, repr=False)

    def resolve(self, alias: str) -> DiscoveredTool | None:
        return self._by_alias.get(alias)

    def reindex(self) -> None:
        self._by_alias = {t.alias: t for t in self.tools}


def _normalise_schema(raw: Any) -> dict[str, Any]:
    """Coerce a Gateway tool schema into something every provider accepts.

    Providers require a JSON Schema object at the top level. Gateway always
    sends one, but a method with no parameters can arrive with `properties`
    absent, which some providers reject.
    """
    schema = dict(raw) if isinstance(raw, dict) else {}
    schema.setdefault("type", "object")
    schema.setdefault("properties", {})
    if not isinstance(schema.get("properties"), dict):
        schema["properties"] = {}
    return schema


class GraftcodeMCP:
    """A live MCP session against the Gateway.

    Build one with `connect()` rather than directly -- the Streamable HTTP
    transport owns a task group, and nesting the context managers inside a
    single coroutine (which `connect` does) is what lets a failed connection
    surface its real cause instead of a bare cancellation.
    """

    def __init__(self, session: ClientSession, url: str, init: Any) -> None:
        self._session = session
        self.url = url
        info = getattr(init, "serverInfo", None) or getattr(init, "server_info", None)
        self.server_name = (getattr(info, "name", "") or "graftcode-gateway") if info else "graftcode-gateway"
        self.server_version = (getattr(info, "version", "") or "") if info else ""
        self.protocol_version = str(
            getattr(init, "protocolVersion", "") or getattr(init, "protocol_version", "") or ""
        )

    @property
    def session(self) -> ClientSession:
        return self._session

    async def discover(self) -> GatewayTools:
        """Ask the Gateway what it exposes. This is the only source of tools."""
        listing = await self.session.list_tools()
        discovered = GatewayTools()
        for tool in listing.tools:
            raw_schema = getattr(tool, "inputSchema", None)
            if raw_schema is None:
                raw_schema = getattr(tool, "input_schema", None)
            discovered.tools.append(
                DiscoveredTool(
                    mcp_name=tool.name,
                    alias=_sanitise(tool.name),
                    description=(tool.description or f"Backend method {tool.name}.").strip(),
                    input_schema=_normalise_schema(raw_schema),
                )
            )
        discovered.reindex()
        return discovered

    async def call(self, mcp_name: str, arguments: dict[str, Any]) -> str:
        """Invoke one Gateway-hosted method and return its result as text.

        The backend returns JSON strings, so the text handed back here is
        already the payload the agent should reason over.
        """
        result = await self.session.call_tool(mcp_name, arguments or {})

        parts: list[str] = []
        for block in result.content or []:
            text = getattr(block, "text", None)
            if text is not None:
                parts.append(text)
                continue
            data = getattr(block, "data", None)
            if data is not None:
                parts.append(f"[{getattr(block, 'type', 'binary')} content omitted]")
        payload = "\n".join(p for p in parts if p).strip()

        if not payload:
            structured = getattr(result, "structuredContent", None) or getattr(
                result, "structured_content", None
            )
            if structured is not None:
                payload = json.dumps(structured, default=str)

        if getattr(result, "isError", False) or getattr(result, "is_error", False):
            return json.dumps(
                {"ok": False, "error": payload or f"Gateway reported an error calling {mcp_name}."}
            )
        return payload or json.dumps({"ok": True, "note": f"{mcp_name} returned no content."})


@asynccontextmanager
async def connect(url: str) -> AsyncIterator[GraftcodeMCP]:
    """Open an MCP session against the Gateway's /mcp endpoint.

        async with connect(settings.mcp_url) as gateway:
            tools = await gateway.discover()
    """
    async with _http_client(url) as (read, write, _):
        async with ClientSession(read, write) as session:
            init = await session.initialize()
            yield GraftcodeMCP(session, url, init)


# --------------------------------------------------------------- diagnostics

try:  # anyio's cancellation type is not always a CancelledError subclass
    from anyio import get_cancelled_exc_class

    _CANCELLED: tuple[type[BaseException], ...] = (
        get_cancelled_exc_class(),
        asyncio.CancelledError,
    )
except Exception:  # pragma: no cover
    _CANCELLED = (asyncio.CancelledError,)


def root_cause(exc: BaseException) -> BaseException:
    """Dig the real failure out of an anyio task-group error.

    A failed Streamable HTTP connection surfaces as an ExceptionGroup whose
    first member is often a cancellation from a sibling task rather than the
    connection error itself, so prefer a non-cancellation leaf.
    """
    if not isinstance(exc, BaseExceptionGroup):
        return exc

    leaves: list[BaseException] = []

    def collect(node: BaseException) -> None:
        if isinstance(node, BaseExceptionGroup):
            for member in node.exceptions:
                collect(member)
        else:
            leaves.append(node)

    collect(exc)
    interesting = [e for e in leaves if not isinstance(e, _CANCELLED)]
    return (interesting or leaves or [exc])[0]
