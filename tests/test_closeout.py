"""Closeout tool behavior: agent-authored closing lines, no repeated canned text."""

from __future__ import annotations

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from agents.tool_context import ToolContext

from threadharbor import db
from threadharbor.bus import Bus
from threadharbor.config import Config, DEFAULT_CONFIG_PATH
from threadharbor.convo import STATUS_CLOSED, Conversation, insert_conversation
from threadharbor.runs import RunRecorder
from threadharbor.runtime import Runtime
from threadharbor.tools import ToolCtx
from threadharbor.tools.slack_tools import closeout, slack_reply

ENV = {
    "SLACK_BOT_TOKEN": "[REDACTED:slack-access-token]",
    "SUPPORT_ENGINEERING_CHANNEL_ID": "C0ENG",
}


class FakeSlack:
    def __init__(self) -> None:
        self.posted: list[dict] = []
        self.reactions: list[dict] = []

    async def post_message(self, channel, text, *, thread_ts=None) -> str:
        self.posted.append({"channel": channel, "text": text, "thread_ts": thread_ts})
        return f"{len(self.posted)}.000000"

    async def add_reaction(self, channel, ts, name) -> None:
        self.reactions.append({"channel": channel, "ts": ts, "name": name})


class CloseoutTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        cfg.state_db = Path(self.tmp.name) / "state.sqlite"
        cfg.sessions_db = Path(self.tmp.name) / "sessions.sqlite"
        self.conn = db.connect(cfg.state_db)
        db.init_schema(self.conn)
        self.slack = FakeSlack()
        self.rt = Runtime(cfg=cfg, conn=self.conn, bus=Bus(), slack=self.slack)  # type: ignore[arg-type]
        self.conv = insert_conversation(
            self.conn,
            Conversation(channel_id="C0HELP", root_ts="100.000", root_text="it broke"),
        )

    async def asyncTearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

    def toolctx(self) -> ToolCtx:
        recorder = RunRecorder.create(
            self.conn,
            self.rt.bus,
            channel_id="C0HELP",
            root_ts="100.000",
            role="support",
            model="test",
            job={},
            input_summary="test",
        )
        return ToolCtx(rt=self.rt, conv=self.conv, recorder=recorder, run_id=recorder.run_id)

    async def invoke(self, tool, ctx: ToolCtx, **kwargs) -> str:
        payload = json.dumps(kwargs)
        wrapper = ToolContext(
            context=ctx, tool_name=tool.name, tool_call_id="t1", tool_arguments=payload
        )
        return await tool.on_invoke_tool(wrapper, payload)

    async def test_agent_authored_message_posts_and_closes(self) -> None:
        ctx = self.toolctx()
        result = await self.invoke(
            closeout, ctx, reason="resolved", message="Great — enjoy the bug bash!", source_ts="101.0"
        )
        self.assertIn("posted closing line", result)
        self.assertEqual(len(self.slack.posted), 1)
        self.assertEqual(self.slack.posted[0]["text"], "Great — enjoy the bug bash!")
        self.assertEqual(self.slack.reactions[0]["name"], "white_check_mark")
        self.assertEqual(ctx.conv.status, STATUS_CLOSED)

    async def test_same_source_never_double_posts(self) -> None:
        ctx = self.toolctx()
        await self.invoke(closeout, ctx, reason="resolved", message="All set!", source_ts="101.0")
        result = await self.invoke(closeout, ctx, reason="resolved", message="All set!", source_ts="101.0")
        self.assertIn("already posted", result)
        self.assertEqual(len(self.slack.posted), 1)

    async def test_silent_after_reply_in_same_run(self) -> None:
        ctx = self.toolctx()
        await self.invoke(slack_reply, ctx, text="Here is the substantive answer.")
        result = await self.invoke(closeout, ctx, reason="resolved", source_ts="102.0")
        self.assertIn("closed silently", result)
        # Only the substantive reply was posted; no canned line followed it.
        self.assertEqual(len(self.slack.posted), 1)
        self.assertEqual(ctx.conv.status, STATUS_CLOSED)

    async def test_no_canned_repeat_on_second_closeout(self) -> None:
        ctx = self.toolctx()
        await self.invoke(closeout, ctx, reason="resolved", message="Glad that sorted it.", source_ts="101.0")
        ctx2 = self.toolctx()  # later run, new user message
        result = await self.invoke(closeout, ctx2, reason="thanks", source_ts="105.0")
        self.assertIn("closed silently", result)
        self.assertEqual(len(self.slack.posted), 1)

    async def test_messageless_closeout_closes_silently(self) -> None:
        # No canned backstop anymore (2026-07-23): a closeout with no composed
        # message closes silently — marks the thread resolved (✅) but posts no
        # template line. All user-facing text is agent-composed.
        ctx = self.toolctx()
        result = await self.invoke(closeout, ctx, reason="thanks", source_ts="101.0")
        self.assertIn("closed silently", result)
        self.assertEqual(len(self.slack.posted), 0)  # no canned line

    async def test_overlong_message_rejected_once(self) -> None:
        ctx = self.toolctx()
        result = await self.invoke(closeout, ctx, reason="resolved", message="x" * 400, source_ts="101.0")
        self.assertIn("REJECTED", result)
        self.assertEqual(len(self.slack.posted), 0)


if __name__ == "__main__":
    unittest.main()
