"""Coverage tests for threadharbor.toolbridge — the stdio MCP bridge to ToolBus.

Tests drive toolbridge functions against a real ToolBus socket in tmp,
exercising list_tools, call_tool, error paths, and the main() entrypoint.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock, patch

from threadharbor import db
from threadharbor.agents.registry import tools_for_role
from threadharbor.bus import Bus
from threadharbor.config import Config, DEFAULT_CONFIG_PATH, ROLE_SUPPORT
from threadharbor.convo import Conversation
from threadharbor.runs import RunRecorder
from threadharbor.runtime import Runtime
from threadharbor.toolbus import ToolBus
from threadharbor.toolinvoker import ToolInvoker
from threadharbor.tools import ToolCtx

ENV = {"SLACK_BOT_TOKEN": "xoxb-test-not-real"}


def _make_toolctx(tmp: str):
    cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
    cfg.state_db = Path(tmp) / "state.sqlite"
    conn = db.connect(cfg.state_db)
    db.init_schema(conn)
    rt = Runtime(cfg=cfg, conn=conn, bus=Bus(), slack=None)  # type: ignore[arg-type]
    conv = Conversation(channel_id="C1", root_ts="1.0", root_text="hi")
    recorder = RunRecorder.create(
        conn, rt.bus, channel_id="C1", root_ts="1.0", role="support",
        model="test", job={}, input_summary="t",
    )
    return ToolCtx(rt=rt, conv=conv, recorder=recorder, run_id=recorder.run_id), rt


class BusRequestTests(unittest.IsolatedAsyncioTestCase):
    """Test _bus_request against a live ToolBus unix socket."""

    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.toolctx, self.rt = _make_toolctx(self.tmp.name)
        self.bus = ToolBus(Path(self.tmp.name) / "bridge-test.sock")
        await self.bus.start()
        invoker = ToolInvoker(tools_for_role(ROLE_SUPPORT), self.toolctx)
        self.token = self.bus.register(invoker)

    async def asyncTearDown(self) -> None:
        await self.bus.close()
        self.rt.conn.close()
        self.tmp.cleanup()

    async def test_bus_request_list(self) -> None:
        from threadharbor.toolbridge import _bus_request

        with patch.dict(os.environ, {
            "THREADHARBOR_TOOLBUS_SOCKET": str(self.bus.socket_path),
            "THREADHARBOR_RUN_TOKEN": self.token,
        }):
            result = await _bus_request({"op": "list"})
        self.assertTrue(result["ok"])
        names = {t["name"] for t in result["tools"]}
        self.assertIn("slack_reply", names)

    async def test_bus_request_call(self) -> None:
        from threadharbor.toolbridge import _bus_request

        with patch.dict(os.environ, {
            "THREADHARBOR_TOOLBUS_SOCKET": str(self.bus.socket_path),
            "THREADHARBOR_RUN_TOKEN": self.token,
        }):
            result = await _bus_request({"op": "call", "name": "read_support_reference", "arguments": {"name": "issue-catalogue.md"}})
        self.assertTrue(result["ok"])
        self.assertTrue(len(result["result"]) > 50)

    async def test_bus_request_bad_token(self) -> None:
        from threadharbor.toolbridge import _bus_request

        with patch.dict(os.environ, {
            "THREADHARBOR_TOOLBUS_SOCKET": str(self.bus.socket_path),
            "THREADHARBOR_RUN_TOKEN": "bogus",
        }):
            result = await _bus_request({"op": "list"})
        self.assertFalse(result["ok"])
        self.assertIn("unknown", result["error"])

    async def test_connect_retries_transient_failure_then_succeeds(self) -> None:
        # Run 657 lost an operator-facing message to two consecutive
        # [Errno 2]s: a failed CONNECT is safe to retry (nothing sent yet).
        from threadharbor import toolbridge
        from threadharbor.toolbridge import _connect

        real = (MagicMock(), MagicMock())
        calls = {"n": 0}

        async def flaky(path):
            calls["n"] += 1
            if calls["n"] < 3:
                raise FileNotFoundError(2, "No such file or directory")
            return real

        with patch.object(toolbridge.asyncio, "open_unix_connection", side_effect=flaky), \
             patch.object(toolbridge.asyncio, "sleep", new=AsyncMock()) as slept:
            result = await _connect("/tmp/gone.sock")
        self.assertEqual(result, real)
        self.assertEqual(calls["n"], 3)
        self.assertEqual(slept.await_count, 2)

    async def test_connect_exhausts_retries_with_diagnosable_error(self) -> None:
        from threadharbor import toolbridge
        from threadharbor.toolbridge import _connect

        with patch.object(toolbridge.asyncio, "open_unix_connection",
                          side_effect=ConnectionRefusedError(61, "Connection refused")), \
             patch.object(toolbridge.asyncio, "sleep", new=AsyncMock()):
            with self.assertRaises(RuntimeError) as ctx:
                await _connect("/tmp/gone.sock")
        msg = str(ctx.exception)
        self.assertIn("cannot reach toolbus", msg)
        self.assertIn("/tmp/gone.sock", msg)
        self.assertIn("after 5 attempts", msg)

    async def test_bus_request_empty_response(self) -> None:
        """Simulate a server that accepts a request but sends nothing back."""
        from threadharbor.toolbridge import _bus_request

        sock_path = Path(self.tmp.name) / "empty.sock"

        async def handler(reader, writer):
            await reader.readline()
            writer.close()
            await writer.wait_closed()

        server = await asyncio.start_unix_server(handler, path=str(sock_path))
        try:
            with patch.dict(os.environ, {
                "THREADHARBOR_TOOLBUS_SOCKET": str(sock_path),
                "THREADHARBOR_RUN_TOKEN": "tok",
            }):
                result = await _bus_request({"op": "list"})
            self.assertFalse(result["ok"])
            self.assertIn("empty", result["error"])
        finally:
            server.close()
            await server.wait_closed()

    async def test_bus_request_invalid_json_response(self) -> None:
        """Simulate a server that returns non-JSON."""
        from threadharbor.toolbridge import _bus_request

        sock_path = Path(self.tmp.name) / "badjson.sock"

        async def handler(reader, writer):
            await reader.readline()
            writer.write(b"not json at all\n")
            await writer.drain()
            writer.close()

        server = await asyncio.start_unix_server(handler, path=str(sock_path))
        try:
            with patch.dict(os.environ, {
                "THREADHARBOR_TOOLBUS_SOCKET": str(sock_path),
                "THREADHARBOR_RUN_TOKEN": "tok",
            }):
                result = await _bus_request({"op": "list"})
            self.assertFalse(result["ok"])
            self.assertIn("invalid", result["error"])
        finally:
            server.close()
            await server.wait_closed()


class BuildServerTests(unittest.IsolatedAsyncioTestCase):
    """Test build_server list_tools and call_tool handlers."""

    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.toolctx, self.rt = _make_toolctx(self.tmp.name)
        self.bus = ToolBus(Path(self.tmp.name) / "server-test.sock")
        await self.bus.start()
        invoker = ToolInvoker(tools_for_role(ROLE_SUPPORT), self.toolctx)
        self.token = self.bus.register(invoker)

    async def asyncTearDown(self) -> None:
        await self.bus.close()
        self.rt.conn.close()
        self.tmp.cleanup()

    async def test_build_server_returns_server(self) -> None:
        from threadharbor.toolbridge import build_server

        with patch.dict(os.environ, {
            "THREADHARBOR_TOOLBUS_SOCKET": str(self.bus.socket_path),
            "THREADHARBOR_RUN_TOKEN": self.token,
        }):
            server = build_server()
            self.assertIsNotNone(server)
            self.assertEqual(server.name, "threadharbor")

    async def test_call_tool_error_returns_text(self) -> None:
        """call_tool returns error text when the bus returns ok=False."""
        from threadharbor.toolbridge import _bus_request

        with patch.dict(os.environ, {
            "THREADHARBOR_TOOLBUS_SOCKET": str(self.bus.socket_path),
            "THREADHARBOR_RUN_TOKEN": "bad-token",
        }):
            result = await _bus_request({"op": "call", "name": "slack_reply", "arguments": {}})
        self.assertFalse(result["ok"])


class ServerHandlerTests(unittest.IsolatedAsyncioTestCase):
    """Exercise the list_tools/call_tool handlers registered on the MCP server."""

    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.toolctx, self.rt = _make_toolctx(self.tmp.name)
        self.bus = ToolBus(Path(self.tmp.name) / "handler-test.sock")
        await self.bus.start()
        invoker = ToolInvoker(tools_for_role(ROLE_SUPPORT), self.toolctx)
        self.token = self.bus.register(invoker)

    async def asyncTearDown(self) -> None:
        await self.bus.close()
        self.rt.conn.close()
        self.tmp.cleanup()

    async def test_list_tools_handler(self) -> None:
        """Directly invoke the list_tools handler on the built server."""
        from threadharbor.toolbridge import build_server
        import mcp.types as mcp_types

        with patch.dict(os.environ, {
            "THREADHARBOR_TOOLBUS_SOCKET": str(self.bus.socket_path),
            "THREADHARBOR_RUN_TOKEN": self.token,
        }):
            server = build_server()
            request = mcp_types.ListToolsRequest(method="tools/list")
            result = await server.request_handlers[mcp_types.ListToolsRequest](request)
            tools = result.root.tools
            names = {t.name for t in tools}
            self.assertIn("slack_reply", names)

    async def test_list_tools_handler_error(self) -> None:
        """list_tools raises when the bus returns ok=False."""
        from threadharbor.toolbridge import build_server
        import mcp.types as mcp_types

        with patch.dict(os.environ, {
            "THREADHARBOR_TOOLBUS_SOCKET": str(self.bus.socket_path),
            "THREADHARBOR_RUN_TOKEN": "bad-token",
        }):
            server = build_server()
            request = mcp_types.ListToolsRequest(method="tools/list")
            with self.assertRaises(RuntimeError) as cm:
                await server.request_handlers[mcp_types.ListToolsRequest](request)
            self.assertIn("toolbus list failed", str(cm.exception))

    async def test_call_tool_handler_success(self) -> None:
        """Invoke call_tool handler successfully."""
        from threadharbor.toolbridge import build_server
        import mcp.types as mcp_types

        with patch.dict(os.environ, {
            "THREADHARBOR_TOOLBUS_SOCKET": str(self.bus.socket_path),
            "THREADHARBOR_RUN_TOKEN": self.token,
        }):
            server = build_server()
            request = mcp_types.CallToolRequest(
                method="tools/call",
                params=mcp_types.CallToolRequestParams(
                    name="read_support_reference",
                    arguments={"name": "issue-catalogue.md"},
                ),
            )
            result = await server.request_handlers[mcp_types.CallToolRequest](request)
            self.assertEqual(len(result.root.content), 1)
            self.assertTrue(len(result.root.content[0].text) > 50)

    async def test_call_tool_handler_error(self) -> None:
        """call_tool returns error text when the bus returns ok=False."""
        from threadharbor.toolbridge import build_server
        import mcp.types as mcp_types

        with patch.dict(os.environ, {
            "THREADHARBOR_TOOLBUS_SOCKET": str(self.bus.socket_path),
            "THREADHARBOR_RUN_TOKEN": self.token,
        }):
            server = build_server()

        call_count = 0
        original_bus_request = None

        async def failing_on_call(payload):
            nonlocal call_count
            call_count += 1
            if payload.get("op") == "call":
                return {"ok": False, "error": "simulated call failure"}
            return await original_bus_request(payload)

        from threadharbor import toolbridge
        original_bus_request = toolbridge._bus_request

        with patch.dict(os.environ, {
            "THREADHARBOR_TOOLBUS_SOCKET": str(self.bus.socket_path),
            "THREADHARBOR_RUN_TOKEN": self.token,
        }), patch.object(toolbridge, "_bus_request", side_effect=failing_on_call):
            request = mcp_types.CallToolRequest(
                method="tools/call",
                params=mcp_types.CallToolRequestParams(
                    name="read_support_reference",
                    arguments={"name": "issue-catalogue.md"},
                ),
            )
            result = await server.request_handlers[mcp_types.CallToolRequest](request)
            self.assertIn("toolbus error", result.root.content[0].text)


class RunFunctionTests(unittest.IsolatedAsyncioTestCase):
    async def test_run_calls_server_run(self) -> None:
        """Cover _run() which calls build_server + stdio_server."""
        from threadharbor.toolbridge import _run

        fake_server = MagicMock()
        fake_server.run = AsyncMock()
        fake_server.create_initialization_options = MagicMock(return_value={})

        class FakeStdioCtx:
            async def __aenter__(self):
                return (MagicMock(), MagicMock())
            async def __aexit__(self, *a):
                pass

        with patch("threadharbor.toolbridge.build_server", return_value=fake_server), \
             patch("threadharbor.toolbridge.stdio_server", return_value=FakeStdioCtx()):
            await _run()

        fake_server.run.assert_called_once()


class MainEntrypointTests(unittest.TestCase):
    def test_main_missing_env_returns_2(self) -> None:
        from threadharbor.toolbridge import main

        with patch.dict(os.environ, {}, clear=True):
            os.environ.pop("THREADHARBOR_TOOLBUS_SOCKET", None)
            os.environ.pop("THREADHARBOR_RUN_TOKEN", None)
            self.assertEqual(main(), 2)

    def test_main_missing_token_returns_2(self) -> None:
        from threadharbor.toolbridge import main

        with patch.dict(os.environ, {"THREADHARBOR_TOOLBUS_SOCKET": "/tmp/x"}, clear=True):
            self.assertEqual(main(), 2)

    def test_main_runs_with_valid_env(self) -> None:
        """main() should call anyio.run(_run) when env is set."""
        from threadharbor.toolbridge import main

        with patch.dict(os.environ, {
            "THREADHARBOR_TOOLBUS_SOCKET": "/tmp/fake.sock",
            "THREADHARBOR_RUN_TOKEN": "tok",
        }):
            with patch("threadharbor.toolbridge.anyio.run") as mock_run:
                result = main()
                self.assertEqual(result, 0)
                mock_run.assert_called_once()


if __name__ == "__main__":
    unittest.main()
