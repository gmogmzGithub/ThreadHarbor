"""stdio MCP bridge: spawned by the Codex CLI, forwards tools to the ToolBus.

Codex launches this as a stdio MCP server (config injected per run via
`-c mcp_servers.threadharbor.*`). It speaks MCP on stdio and forwards every
list_tools/call_tool to the bot's unix-socket ToolBus, where the real guarded
tools execute. Configuration via environment:

  THREADHARBOR_TOOLBUS_SOCKET  path to the bot's unix socket
  THREADHARBOR_RUN_TOKEN       per-run token issued by ToolBus.register
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from typing import Any

import anyio
import mcp.types as mcp_types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server


async def _connect(socket_path: str) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """Connect to the bus, retrying transient failures.

    A failed CONNECT is safe to retry — nothing has been sent, so the tool
    cannot double-execute. Without this, one transient [Errno 2]/[Errno 61]
    costs the entire tool call (run 657 lost an operator-facing message to
    two of these in a row).
    """
    delay = 0.2
    attempts = 5
    for attempt in range(1, attempts + 1):
        try:
            return await asyncio.open_unix_connection(socket_path)
        except OSError as exc:
            if attempt == attempts:
                raise RuntimeError(
                    f"toolbridge: cannot reach toolbus at {socket_path!r} "
                    f"after {attempts} attempts: {exc}"
                ) from exc
            await asyncio.sleep(delay)
            delay = min(delay * 2, 2.0)
    raise AssertionError("unreachable")  # pragma: no cover


async def _bus_request(payload: dict[str, Any]) -> dict[str, Any]:
    socket_path = os.environ.get("THREADHARBOR_TOOLBUS_SOCKET", "")
    token = os.environ.get("THREADHARBOR_RUN_TOKEN", "")
    reader, writer = await _connect(socket_path)
    try:
        writer.write(json.dumps({"token": token, **payload}).encode() + b"\n")
        await writer.drain()
        line = await reader.readline()
    finally:
        writer.close()
    if not line:
        return {"ok": False, "error": "empty response from toolbus"}
    try:
        return json.loads(line)
    except ValueError:
        return {"ok": False, "error": "invalid response from toolbus"}


def build_server() -> Server:
    server: Server = Server("threadharbor")

    @server.list_tools()
    async def list_tools() -> list[mcp_types.Tool]:
        response = await _bus_request({"op": "list"})
        if not response.get("ok"):
            raise RuntimeError(f"toolbus list failed: {response.get('error')}")
        return [
            mcp_types.Tool(
                name=tool["name"],
                description=tool.get("description") or "",
                inputSchema=tool.get("input_schema") or {"type": "object", "properties": {}},
            )
            for tool in response.get("tools", [])
        ]

    @server.call_tool()
    async def call_tool(name: str, arguments: dict[str, Any] | None) -> list[mcp_types.TextContent]:
        response = await _bus_request({"op": "call", "name": name, "arguments": arguments or {}})
        if not response.get("ok"):
            return [mcp_types.TextContent(type="text", text=f"toolbus error: {response.get('error')}")]
        return [mcp_types.TextContent(type="text", text=str(response.get("result", "")))]

    return server


async def _run() -> None:
    server = build_server()
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


def main() -> int:
    if not os.environ.get("THREADHARBOR_TOOLBUS_SOCKET") or not os.environ.get("THREADHARBOR_RUN_TOKEN"):
        print("THREADHARBOR_TOOLBUS_SOCKET and THREADHARBOR_RUN_TOKEN are required", file=sys.stderr)
        return 2
    anyio.run(_run)
    return 0


if __name__ == "__main__":
    sys.exit(main())
