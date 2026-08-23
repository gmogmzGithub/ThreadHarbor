"""Coverage tests for threadharbor.toolinvoker — exercises uncovered branches.

The existing test_toolbus.py covers basic invoke and unknown-tool. This file
targets: string arguments, truncation, _with_steering delivery, and the
steering error path.
"""

from __future__ import annotations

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
from threadharbor.toolinvoker import MAX_TOOL_RESULT_CHARS, ToolInvoker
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
    toolctx = ToolCtx(rt=rt, conv=conv, recorder=recorder, run_id=recorder.run_id)
    return toolctx, rt


class InvokerCoverageTests(unittest.IsolatedAsyncioTestCase):
    async def test_invoke_with_string_arguments(self) -> None:
        """invoke() accepts arguments as a JSON string."""
        with TemporaryDirectory() as tmp:
            toolctx, rt = _make(tmp)
            invoker = ToolInvoker(tools_for_role(ROLE_SUPPORT), toolctx)
            result = await invoker.invoke("read_support_reference", '{"name": "issue-catalogue.md"}')
            self.assertTrue(len(result) > 100)
            rt.conn.close()

    async def test_invoke_with_empty_string_arguments(self) -> None:
        """invoke() treats empty-string arguments as {}."""
        with TemporaryDirectory() as tmp:
            toolctx, rt = _make(tmp)
            invoker = ToolInvoker(tools_for_role(ROLE_SUPPORT), toolctx)
            result = await invoker.invoke("nope", "")
            self.assertIn("Unknown tool", result)
            rt.conn.close()

    async def test_invoke_with_none_arguments(self) -> None:
        with TemporaryDirectory() as tmp:
            toolctx, rt = _make(tmp)
            invoker = ToolInvoker(tools_for_role(ROLE_SUPPORT), toolctx)
            result = await invoker.invoke("nope", None)
            self.assertIn("Unknown tool", result)
            rt.conn.close()

    async def test_truncation_of_large_result(self) -> None:
        """Results exceeding MAX_TOOL_RESULT_CHARS are truncated."""
        from unittest.mock import AsyncMock, MagicMock

        with TemporaryDirectory() as tmp:
            toolctx, rt = _make(tmp)
            fake_tool = MagicMock()
            fake_tool.name = "big_tool"
            fake_tool.description = "returns big text"
            fake_tool.params_json_schema = {"type": "object", "properties": {}}
            huge = "x" * (MAX_TOOL_RESULT_CHARS + 1000)
            fake_tool.on_invoke_tool = AsyncMock(return_value=huge)
            invoker = ToolInvoker([fake_tool], toolctx)
            result = await invoker.invoke("big_tool", {})
            self.assertIn("[truncated]", result)
            self.assertTrue(len(result) < len(huge))
            rt.conn.close()

    async def test_invoke_tool_exception_returns_error_text(self) -> None:
        from unittest.mock import AsyncMock, MagicMock

        with TemporaryDirectory() as tmp:
            toolctx, rt = _make(tmp)
            fake_tool = MagicMock()
            fake_tool.name = "crasher"
            fake_tool.description = "always crashes"
            fake_tool.params_json_schema = {"type": "object", "properties": {}}
            fake_tool.on_invoke_tool = AsyncMock(side_effect=RuntimeError("kaboom"))
            invoker = ToolInvoker([fake_tool], toolctx)
            result = await invoker.invoke("crasher", {})
            self.assertIn("RuntimeError", result)
            self.assertIn("kaboom", result)
            rt.conn.close()

    async def test_invoke_non_string_result_json_serialized(self) -> None:
        """When a tool returns a dict/list, it should be JSON-serialized."""
        from unittest.mock import AsyncMock, MagicMock

        with TemporaryDirectory() as tmp:
            toolctx, rt = _make(tmp)
            fake_tool = MagicMock()
            fake_tool.name = "dict_tool"
            fake_tool.description = "returns dict"
            fake_tool.params_json_schema = {"type": "object", "properties": {}}
            fake_tool.on_invoke_tool = AsyncMock(return_value={"key": "value"})
            invoker = ToolInvoker([fake_tool], toolctx)
            result = await invoker.invoke("dict_tool", {})
            self.assertIn("key", result)
            self.assertIn("value", result)
            rt.conn.close()

    async def test_with_steering_delivers_pending_notes(self) -> None:
        """_with_steering appends pending steering notes to tool results."""
        with TemporaryDirectory() as tmp:
            toolctx, rt = _make(tmp)
            conn = rt.conn
            conn.execute(
                "INSERT INTO steering_notes (run_id, author, text, created_at) "
                "VALUES (?, ?, ?, datetime('now'))",
                (toolctx.run_id, "U000OWNER", "please check X"),
            )
            conn.commit()
            invoker = ToolInvoker(tools_for_role(ROLE_SUPPORT), toolctx)
            result = await invoker.invoke("read_support_reference", {"name": "issue-catalogue.md"})
            self.assertIn("STEERING", result)
            self.assertIn("please check X", result)
            row = conn.execute(
                "SELECT delivered_at FROM steering_notes WHERE run_id = ?",
                (toolctx.run_id,),
            ).fetchone()
            self.assertIsNotNone(row["delivered_at"])
            rt.conn.close()

    async def test_with_steering_no_pending_notes(self) -> None:
        """_with_steering returns text unchanged when no notes pending."""
        with TemporaryDirectory() as tmp:
            toolctx, rt = _make(tmp)
            invoker = ToolInvoker(tools_for_role(ROLE_SUPPORT), toolctx)
            result = await invoker.invoke("read_support_reference", {"name": "issue-catalogue.md"})
            self.assertNotIn("STEERING", result)
            rt.conn.close()

    async def test_with_steering_no_run_id(self) -> None:
        """_with_steering returns text unchanged when run_id is missing."""
        with TemporaryDirectory() as tmp:
            toolctx, rt = _make(tmp)
            toolctx.run_id = 0
            invoker = ToolInvoker(tools_for_role(ROLE_SUPPORT), toolctx)
            result = invoker._with_steering("hello")
            self.assertEqual(result, "hello")
            rt.conn.close()

    async def test_with_steering_no_conn(self) -> None:
        """_with_steering returns text unchanged when conn is None."""
        with TemporaryDirectory() as tmp:
            toolctx, rt = _make(tmp)
            toolctx.rt.conn = None
            invoker = ToolInvoker(tools_for_role(ROLE_SUPPORT), toolctx)
            result = invoker._with_steering("hello")
            self.assertEqual(result, "hello")

    async def test_with_steering_db_error_swallowed(self) -> None:
        """_with_steering swallows DB errors and returns text unchanged."""
        with TemporaryDirectory() as tmp:
            toolctx, rt = _make(tmp)
            rt.conn.close()
            invoker = ToolInvoker(tools_for_role(ROLE_SUPPORT), toolctx)
            result = invoker._with_steering("hello")
            self.assertEqual(result, "hello")


if __name__ == "__main__":
    unittest.main()


class SteeringAuthorTests(unittest.IsolatedAsyncioTestCase):
    """An author that is not a Slack id is harness steering, delivered silently.

    An operator queued a note by hand with author='supervisor' on 2026-07-30.
    The human branch renders `<@author> wrote:` and tells the run to answer the
    person in their thread, so run 2199 posted "<@supervisor> I'll broaden the
    plan…" into a reporter's public help thread — a broken mention and a
    disclosure that it was being steered.
    """

    async def _deliver(self, author: str) -> str:
        with TemporaryDirectory() as tmp:
            toolctx, rt = _make(tmp)
            rt.conn.execute(
                "INSERT INTO steering_notes (run_id, author, text, created_at) "
                "VALUES (?, ?, ?, datetime('now'))",
                (toolctx.run_id, author, "widen the fix to the whole route family"),
            )
            rt.conn.commit()
            invoker = ToolInvoker(tools_for_role(ROLE_SUPPORT), toolctx)
            result = await invoker.invoke(
                "read_support_reference", {"name": "issue-catalogue.md"}
            )
            rt.conn.close()
            return result

    async def test_a_label_author_never_becomes_a_mention(self) -> None:
        for author in ("supervisor", "operator", "maintainer", "", "  "):
            result = await self._deliver(author)
            self.assertNotIn(f"<@{author.strip()}>", result, msg=author)
            self.assertIn("INTERNAL OPERATOR INSTRUCTION", result, msg=author)
            self.assertIn("widen the fix", result, msg=author)

    async def test_a_real_slack_id_is_still_treated_as_a_person(self) -> None:
        result = await self._deliver("U000OWNER")
        self.assertIn("<@U000OWNER> wrote:", result)
