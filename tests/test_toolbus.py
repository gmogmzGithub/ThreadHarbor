"""ToolInvoker and ToolBus tests (no network, no model calls)."""

from __future__ import annotations

import asyncio
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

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


def make_toolctx(tmp: str) -> tuple[ToolCtx, Runtime]:
    cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
    cfg.state_db = Path(tmp) / "state.sqlite"
    conn = db.connect(cfg.state_db)
    db.init_schema(conn)
    rt = Runtime(cfg=cfg, conn=conn, bus=Bus(), slack=None)  # type: ignore[arg-type]
    conv = Conversation(channel_id="C1", root_ts="1.0", root_text="hi")
    recorder = RunRecorder.create(
        conn, rt.bus, channel_id="C1", root_ts="1.0", role="support",
        model="gpt-5.2", job={}, input_summary="t",
    )
    return ToolCtx(rt=rt, conv=conv, recorder=recorder, run_id=recorder.run_id), rt


class ToolInvokerTests(unittest.IsolatedAsyncioTestCase):
    async def test_invoker_executes_real_guarded_tool(self) -> None:
        with TemporaryDirectory() as tmp:
            toolctx, rt = make_toolctx(tmp)
            invoker = ToolInvoker(tools_for_role(ROLE_SUPPORT), toolctx)
            self.assertIn("slack_reply", invoker.tool_names)
            schemas = {schema["name"]: schema for schema in invoker.schemas()}
            self.assertIn("text", schemas["slack_reply"]["input_schema"].get("properties", {}))
            # read_support_reference is pure (no Slack/Jira) and exercises the whole path.
            result = await invoker.invoke("read_support_reference", {"name": "issue-catalogue.md"})
            self.assertTrue(len(result) > 100)
            result = await invoker.invoke("nope", {})
            self.assertIn("Unknown tool", result)
            rt.conn.close()

    async def test_invoker_surfaces_tool_errors_as_text(self) -> None:
        with TemporaryDirectory() as tmp:
            toolctx, rt = make_toolctx(tmp)
            invoker = ToolInvoker(tools_for_role(ROLE_SUPPORT), toolctx)
            # jira tools require configuration; error must come back as text, not raise.
            result = await invoker.invoke("jira_search", {"jql": "project = ISSUE"})
            self.assertTrue("Jira" in result or "error" in result.lower())
            rt.conn.close()


class ToolBusTests(unittest.IsolatedAsyncioTestCase):
    async def test_list_and_call_over_socket(self) -> None:
        with TemporaryDirectory() as tmp:
            toolctx, rt = make_toolctx(tmp)
            bus = ToolBus(Path(tmp) / "bus.sock")
            await bus.start()
            token = bus.register(ToolInvoker(tools_for_role(ROLE_SUPPORT), toolctx))

            async def request(payload: dict) -> dict:
                reader, writer = await asyncio.open_unix_connection(str(bus.socket_path))
                writer.write(json.dumps(payload).encode() + b"\n")
                await writer.drain()
                line = await reader.readline()
                writer.close()
                return json.loads(line)

            listing = await request({"token": token, "op": "list"})
            self.assertTrue(listing["ok"])
            names = {tool["name"] for tool in listing["tools"]}
            self.assertIn("closeout", names)

            call = await request(
                {"token": token, "op": "call", "name": "read_support_reference",
                 "arguments": {"name": "common-questions.md"}}
            )
            self.assertTrue(call["ok"])
            self.assertTrue(len(call["result"]) > 50)

            denied = await request({"token": "bogus", "op": "list"})
            self.assertFalse(denied["ok"])

            bus.unregister(token)
            expired = await request({"token": token, "op": "list"})
            self.assertFalse(expired["ok"])
            await bus.close()
            rt.conn.close()


class ToolBusLargePayloadTests(unittest.IsolatedAsyncioTestCase):
    async def test_large_line_survives_readline_limit(self) -> None:
        # A tool payload larger than asyncio's default 64 KiB readline buffer
        # (a code review's full diff) must round-trip, not break the bus
        # connection (2026-07-23 regression).
        from threadharbor.toolbus import ToolBus, TOOLBUS_STREAM_LIMIT
        from tempfile import TemporaryDirectory
        self.assertGreater(TOOLBUS_STREAM_LIMIT, 64 * 1024)
        with TemporaryDirectory() as tmp:
            bus = ToolBus(Path(tmp) / "bus.sock")
            await bus.start()
            try:
                # ~256 KiB argument, well over the 64 KiB default
                big = "x" * (256 * 1024)
                reader, writer = await asyncio.open_unix_connection(str(bus.socket_path))
                payload = {"token": "bogus", "op": "call", "name": "n",
                           "arguments": {"blob": big}}
                writer.write(json.dumps(payload).encode() + b"\n")
                await writer.drain()
                line = await reader.readline()  # server read the big line, replied
                writer.close()
                resp = json.loads(line)
                # unknown token -> clean rejection, NOT a dropped connection
                self.assertFalse(resp["ok"])
                self.assertIn("token", resp["error"])
            finally:
                await bus.close()



if __name__ == "__main__":
    unittest.main()
