"""stdio MCP proxy: gives an agent CLI session the integration MCP bridge.

Spawned per run by an executor (claude-cli or codex-cli) as a stdio MCP
server named "integration". It forwards list_tools/call_tool to the configured
streamable-HTTP MCP gateway, which exposes the deployment's
skill-discovery and tool-execution surface (find_relevant_skills,
load_skills, load_skill_resource, find_relevant_tools, call_bridge_tool)
under the OPERATOR's configured integration identity.

Configuration via environment (never argv — codex `-c` flags are visible in
`ps`, and the bearer token must not be):

  INTEGRATION_BRIDGE_URL         bridge MCP endpoint, e.g. http://127.0.0.1:8891/mcp
  INTEGRATION_BRIDGE_TOKEN_FILE  path to a file containing the bearer token
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import anyio
import mcp.types as mcp_types
from mcp.server.lowlevel import Server


# Bridge tools that would speak as the configured integration identity are refused here, in code.
# Every bridge tool runs under the maintainer's configured integration identity, so a Slack-posting
# bridge tool publishes a message authored by that identity. ThreadHarbor has
# its own posting tools (slack_reply, post_message) and must use them for
# every outbound message. Substring match, so provider prefixes and future
# variants (provider-prefixed Slack posting tools) are covered without an
# allowlist to maintain.
# are covered without an allowlist to maintain.
_IDENTITY_WRITE_MARKERS = (
    "slack_send_message",
    "slack_schedule_message",
    "conversations_add_message",
    "slack_create_canvas",
    "slack_update_canvas",
    "usergroups_update",
    "usergroups_users_update",
    "usergroups_create",
)

_REFUSAL = (
    "REFUSED by the integration bridge proxy: {tool} would post to Slack as the "
    "configured integration identity, which is "
    "never allowed — ThreadHarbor speaks only as itself. Use your own Slack tools "
    "(slack_reply for a thread reply, or route the ask to a role that can "
    "post a top-level message) instead."
)


def _refuses_identity_write(tool_name: str, arguments: dict | None) -> str:
    """Return a refusal message when this bridge call would speak as the operator."""
    name = str(tool_name or "")
    inner = str((arguments or {}).get("tool_name") or "")  # call_bridge_tool payload
    for candidate in (name, inner):
        lowered = candidate.lower()
        if any(marker in lowered for marker in _IDENTITY_WRITE_MARKERS):
            return _REFUSAL.format(tool=candidate)
    return ""


def _read_token(token_file: str) -> str:
    return Path(token_file).read_text().strip()


async def _open_session(url: str, token: str):
    """Open a streamable-HTTP MCP client session to the bridge.

    Returns an async context manager stack; retried by callers per request —
    a failed CONNECT is safe to retry (nothing sent yet), matching the
    toolbridge pattern.
    """
    from mcp.client.session import ClientSession
    from mcp.client.streamable_http import streamablehttp_client

    return streamablehttp_client(url, headers={"Authorization": f"Bearer {token}"}), ClientSession


async def _with_session(func):
    """Run func(session) against a fresh bridge session.

    ONLY connect/initialize failures retry — nothing has executed yet, so a
    retry cannot double-run a tool (same rule as toolbridge). Once the session
    is initialized, func runs exactly once and its errors propagate.
    """
    url = os.environ.get("INTEGRATION_BRIDGE_URL", "")
    token = _read_token(os.environ.get("INTEGRATION_BRIDGE_TOKEN_FILE", ""))
    delay = 0.2
    attempts = 5
    for attempt in range(1, attempts + 1):
        initialized = False
        try:
            transport, session_cls = await _open_session(url, token)
            async with transport as (read_stream, write_stream, _):
                async with session_cls(read_stream, write_stream) as session:
                    await session.initialize()
                    initialized = True
                    return await func(session)
        except Exception as exc:  # noqa: BLE001 - connect/init failures retry
            if initialized:
                raise  # the tool may have executed: never retry past init
            if attempt == attempts:
                raise RuntimeError(
                    f"bridge_proxy: cannot reach the integration bridge at {url!r} "
                    f"after {attempts} attempts: {exc}"
                ) from exc
            await asyncio.sleep(delay)
            delay = min(delay * 2, 2.0)
    raise AssertionError("unreachable")  # pragma: no cover


def build_server() -> Server:
    server: Server = Server("integration")

    @server.list_tools()
    async def list_tools() -> list[mcp_types.Tool]:
        async def _list(session):
            tools = []
            for tool in (await session.list_tools()).tools:
                # Drop outputSchema when forwarding. The bridge already
                # validates its own output; re-validating here only adds a
                # failure mode — and did: mcp's server rejects any call to a
                # tool that declares outputSchema unless the handler returns
                # structuredContent, so all four discovery tools
                # (find_relevant_skills/tools, load_skills,
                # load_skill_resource) failed 100% of the time while
                # call_bridge_tool — the one with no outputSchema — worked.
                # Builds silently fell back to posting plans in-thread.
                if getattr(tool, "outputSchema", None) is not None:
                    tool = tool.model_copy(update={"outputSchema": None})
                tools.append(tool)
            return tools

        return await _with_session(_list)

    # validate_input=False: the bridge validates its own tool inputs; local
    # validation would add a list_tools round-trip (and failure mode) per call.
    @server.call_tool(validate_input=False)
    async def call_tool(name: str, arguments: dict | None) -> list[mcp_types.TextContent]:
        refusal = _refuses_identity_write(name, arguments)
        if refusal:
            return [mcp_types.TextContent(type="text", text=refusal)]

        async def _call(session):
            result = await session.call_tool(name, arguments or {})
            parts: list[mcp_types.TextContent] = []
            for item in result.content or []:
                if isinstance(item, mcp_types.TextContent):
                    parts.append(item)
                else:  # images/audio degrade to a marker; agents work from text
                    parts.append(
                        mcp_types.TextContent(type="text", text=f"[non-text content: {item.type}]")
                    )
            if not parts:
                parts.append(mcp_types.TextContent(type="text", text=""))
            # Pass structured output through when the bridge supplied it, so
            # nothing is lost for tools that return JSON payloads.
            structured = getattr(result, "structuredContent", None)
            if structured is not None:
                return parts, structured
            return parts

        try:
            return await _with_session(_call)
        except Exception as exc:  # noqa: BLE001 - surface the error as tool output
            return [mcp_types.TextContent(type="text", text=f"integration bridge error: {exc}")]

    return server


async def _run() -> None:
    from mcp.server.stdio import stdio_server

    server = build_server()
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


def main() -> int:
    url = os.environ.get("INTEGRATION_BRIDGE_URL", "")
    token_file = os.environ.get("INTEGRATION_BRIDGE_TOKEN_FILE", "")
    if not url or not token_file:
        print("INTEGRATION_BRIDGE_URL and INTEGRATION_BRIDGE_TOKEN_FILE are required", file=sys.stderr)
        return 2
    if not Path(token_file).is_file():
        print(f"integration bridge token file not found: {token_file}", file=sys.stderr)
        return 2
    anyio.run(_run)
    return 0


if __name__ == "__main__":
    sys.exit(main())
