"""Coverage tests for threadharbor.toolbus — exercises error paths not yet covered.

Targets: _handle with bad JSON, unknown op, _serve with oversized lines,
ConnectionResetError, start when already started, close when not started,
and the general exception handler in _serve.
"""

from __future__ import annotations

import asyncio
import json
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
from threadharbor.toolbus import MAX_REQUEST_BYTES, ToolBus
from threadharbor.toolinvoker import ToolInvoker
from threadharbor.tools import ToolCtx

ENV = {"SLACK_BOT_TOKEN": "xoxb-test-not-real"}


def _make(tmp: str):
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


class ServeInternalTests(unittest.IsolatedAsyncioTestCase):
    """Test _serve with mocked reader/writer to cover lines 67 and 71."""

    async def test_limit_overrun_error_breaks(self) -> None:
        """Line 67: readline raises LimitOverrunError, _serve breaks."""
        bus = ToolBus(Path("/tmp/unused-bus.sock"))

        reader = MagicMock()
        reader.readline = AsyncMock(side_effect=asyncio.LimitOverrunError("overrun", 0))
        writer = MagicMock()
        writer.close = MagicMock()

        await bus._serve(reader, writer)
        writer.close.assert_called_once()

    async def test_general_exception_handler_logs_and_closes(self) -> None:
        """Outer except: a non-break error mid-serve (e.g. drain fails) is
        caught, logged, and the writer still closed."""
        from unittest.mock import patch
        bus = ToolBus(Path("/tmp/unused-bus2.sock"))
        reader = MagicMock()
        reader.readline = AsyncMock(return_value=b'{"token":"x","op":"list"}\n')
        writer = MagicMock()
        writer.write = MagicMock()
        writer.drain = AsyncMock(side_effect=RuntimeError("drain boom"))
        writer.close = MagicMock()
        with patch.object(bus, "_handle", AsyncMock(return_value={"ok": True})):
            await bus._serve(reader, writer)  # must not raise
        writer.close.assert_called_once()

    async def test_broken_pipe_surfacing_from_readline_is_not_an_error(self) -> None:
        """The path that actually fires in production. asyncio reports a failed
        transport WRITE through whichever await is pending, so a client dying
        while the bus replies raises BrokenPipeError out of readline() — not out
        of drain(). Guarding drain() alone left the ERROR firing."""
        for boom in (BrokenPipeError("epipe"), ConnectionAbortedError("aborted")):
            bus = ToolBus(Path("/tmp/unused-bus-read.sock"))
            reader = MagicMock()
            reader.readline = AsyncMock(side_effect=boom)
            writer = MagicMock()
            writer.close = MagicMock()
            with self.assertNoLogs("threadharbor.toolbus", level="ERROR"):
                await bus._serve(reader, writer)
            writer.close.assert_called_once()

    async def test_client_vanishing_mid_reply_is_not_an_error(self) -> None:
        """A killed or finished agent subprocess drops the socket while the bus
        is writing its reply. That is ordinary — it must break quietly, not log
        ERROR with a traceback (which fired 14 times in three days and pulled a
        supervisor off a live build)."""
        from unittest.mock import patch
        for boom in (BrokenPipeError("epipe"), ConnectionResetError("reset")):
            bus = ToolBus(Path("/tmp/unused-bus-pipe.sock"))
            reader = MagicMock()
            reader.readline = AsyncMock(return_value=b'{"token":"x","op":"list"}\n')
            writer = MagicMock()
            writer.write = MagicMock()
            writer.drain = AsyncMock(side_effect=boom)
            writer.close = MagicMock()
            with patch.object(bus, "_handle", AsyncMock(return_value={"ok": True})):
                with self.assertNoLogs("threadharbor.toolbus", level="ERROR"):
                    await bus._serve(reader, writer)
            writer.close.assert_called_once()

    async def test_connection_reset_error_breaks(self) -> None:
        """Line 67: readline raises ConnectionResetError, _serve breaks."""
        bus = ToolBus(Path("/tmp/unused-bus.sock"))

        reader = MagicMock()
        reader.readline = AsyncMock(side_effect=ConnectionResetError("reset"))
        writer = MagicMock()
        writer.close = MagicMock()

        await bus._serve(reader, writer)
        writer.close.assert_called_once()

    async def test_oversized_line_breaks(self) -> None:
        """Line 71: line exceeds MAX_REQUEST_BYTES, _serve breaks."""
        bus = ToolBus(Path("/tmp/unused-bus.sock"))

        big_line = b"x" * (MAX_REQUEST_BYTES + 1)
        reader = MagicMock()
        reader.readline = AsyncMock(return_value=big_line)
        writer = MagicMock()
        writer.close = MagicMock()

        await bus._serve(reader, writer)
        writer.close.assert_called_once()


class ToolBusCoverageTests(unittest.IsolatedAsyncioTestCase):
    async def _request(self, bus: ToolBus, payload: bytes) -> bytes:
        reader, writer = await asyncio.open_unix_connection(str(bus.socket_path))
        writer.write(payload)
        await writer.drain()
        line = await reader.readline()
        writer.close()
        return line

    async def test_bad_json_returns_error(self) -> None:
        with TemporaryDirectory() as tmp:
            toolctx, rt = _make(tmp)
            bus = ToolBus(Path(tmp) / "bus.sock")
            await bus.start()
            invoker = ToolInvoker(tools_for_role(ROLE_SUPPORT), toolctx)
            bus.register(invoker)

            response = await self._request(bus, b"not json at all\n")
            data = json.loads(response)
            self.assertFalse(data["ok"])
            self.assertIn("invalid JSON", data["error"])

            await bus.close()
            rt.conn.close()

    async def test_unknown_op_returns_error(self) -> None:
        with TemporaryDirectory() as tmp:
            toolctx, rt = _make(tmp)
            bus = ToolBus(Path(tmp) / "bus.sock")
            await bus.start()
            invoker = ToolInvoker(tools_for_role(ROLE_SUPPORT), toolctx)
            token = bus.register(invoker)

            payload = json.dumps({"token": token, "op": "nope"}).encode() + b"\n"
            response = await self._request(bus, payload)
            data = json.loads(response)
            self.assertFalse(data["ok"])
            self.assertIn("unknown op", data["error"])

            await bus.close()
            rt.conn.close()

    async def test_start_when_already_started(self) -> None:
        with TemporaryDirectory() as tmp:
            bus = ToolBus(Path(tmp) / "bus.sock")
            await bus.start()
            await bus.start()
            await bus.close()

    async def test_close_when_not_started(self) -> None:
        with TemporaryDirectory() as tmp:
            bus = ToolBus(Path(tmp) / "bus.sock")
            await bus.close()

    async def test_start_refuses_live_listener(self) -> None:
        # A second instance must not steal the socket: doing so orphans the
        # first's listener (every new bridge connect gets [Errno 2] — the
        # 2026-07-10 tool outage).
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "bus.sock"
            first = ToolBus(path)
            await first.start()
            second = ToolBus(path)
            with self.assertRaises(RuntimeError) as ctx:
                await second.start()
            self.assertIn("live listener", str(ctx.exception))
            await first.close()
            # First instance is unharmed: file still present until ITS close.
            self.assertFalse(path.exists())

    async def test_start_clears_stale_socket_file(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "bus.sock"
            path.touch()  # stale leftover from an unclean shutdown
            bus = ToolBus(path)
            await bus.start()
            self.assertTrue(path.is_socket())
            await bus.close()

    async def test_close_without_start_leaves_existing_file(self) -> None:
        # Losing a startup race must not delete the winner's live socket.
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "bus.sock"
            path.touch()
            bus = ToolBus(path)
            await bus.close()
            self.assertTrue(path.exists())

    async def test_watchdog_rebinds_when_socket_file_vanishes(self) -> None:
        import asyncio as aio

        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "bus.sock"
            bus = ToolBus(path)
            with patch("threadharbor.toolbus.WATCHDOG_INTERVAL_SECONDS", 0.05):
                await bus.start()
                path.unlink()  # simulate stray cleanup / shutdown race
                with self.assertLogs("threadharbor.toolbus", level="CRITICAL") as logs:
                    for _ in range(100):
                        await aio.sleep(0.05)
                        if path.exists():
                            break
                self.assertTrue(path.is_socket())
                self.assertTrue(any("vanished" in line for line in logs.output))
                # The rebound listener actually serves requests.
                reader, writer = await aio.open_unix_connection(str(path))
                writer.write(b'{"token": "bogus", "op": "list"}\n')
                await writer.drain()
                line = await aio.wait_for(reader.readline(), timeout=5)
                writer.close()
                self.assertIn(b"unknown or expired", line)
                await bus.close()

    async def test_watchdog_exits_when_server_gone_without_cancel(self) -> None:
        import asyncio as aio

        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "bus.sock"
            bus = ToolBus(path)
            with patch("threadharbor.toolbus.WATCHDOG_INTERVAL_SECONDS", 0.05):
                await bus.start()
                watchdog = bus._watchdog
                # Let the watchdog reach its sleep before nulling the server,
                # so it exits via the post-sleep check, not the loop top.
                await aio.sleep(0.02)
                server, bus._server = bus._server, None
                server.close()
                await server.wait_closed()
                for _ in range(100):
                    await aio.sleep(0.05)
                    if watchdog.done():
                        break
                self.assertTrue(watchdog.done())
                await bus.close()

    async def test_oversized_request_disconnects(self) -> None:
        with TemporaryDirectory() as tmp:
            bus = ToolBus(Path(tmp) / "bus.sock")
            await bus.start()

            reader, writer = await asyncio.open_unix_connection(str(bus.socket_path))
            big = b"x" * (MAX_REQUEST_BYTES + 100) + b"\n"
            try:
                writer.write(big)
                await writer.drain()
                line = await reader.readline()
                self.assertEqual(line, b"")
            except (BrokenPipeError, ConnectionResetError, ValueError):
                pass
            writer.close()

            await bus.close()

    async def test_connection_reset_handled(self) -> None:
        with TemporaryDirectory() as tmp:
            bus = ToolBus(Path(tmp) / "bus.sock")
            await bus.start()

            reader, writer = await asyncio.open_unix_connection(str(bus.socket_path))
            writer.close()
            await asyncio.sleep(0.05)

            await bus.close()

    async def test_empty_line_disconnects(self) -> None:
        with TemporaryDirectory() as tmp:
            bus = ToolBus(Path(tmp) / "bus.sock")
            await bus.start()

            reader, writer = await asyncio.open_unix_connection(str(bus.socket_path))
            writer.write_eof()
            line = await reader.readline()
            self.assertEqual(line, b"")
            writer.close()

            await bus.close()

    async def test_multiple_requests_same_connection(self) -> None:
        with TemporaryDirectory() as tmp:
            toolctx, rt = _make(tmp)
            bus = ToolBus(Path(tmp) / "bus.sock")
            await bus.start()
            invoker = ToolInvoker(tools_for_role(ROLE_SUPPORT), toolctx)
            token = bus.register(invoker)

            reader, writer = await asyncio.open_unix_connection(str(bus.socket_path))

            writer.write(json.dumps({"token": token, "op": "list"}).encode() + b"\n")
            await writer.drain()
            line1 = await reader.readline()
            self.assertTrue(json.loads(line1)["ok"])

            writer.write(json.dumps({"token": "bad", "op": "list"}).encode() + b"\n")
            await writer.drain()
            line2 = await reader.readline()
            self.assertFalse(json.loads(line2)["ok"])

            writer.close()
            await bus.close()
            rt.conn.close()


if __name__ == "__main__":
    unittest.main()
