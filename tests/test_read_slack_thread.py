"""read_slack_thread: linked-thread ingestion with privacy guardrails."""

from __future__ import annotations

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from agents.tool_context import ToolContext

from threadharbor import db
from threadharbor.bus import Bus
from threadharbor.config import Config, DEFAULT_CONFIG_PATH
from threadharbor.convo import Conversation, insert_conversation
from threadharbor.runs import RunRecorder
from threadharbor.runtime import Runtime
from threadharbor.tools import ToolCtx
from threadharbor.tools.slack_tools import _parse_slack_link, read_slack_thread

ENV = {
    "SLACK_BOT_TOKEN": "[REDACTED:slack-access-token]",
    "SUPPORT_ENGINEERING_CHANNEL_ID": "C0ENG",
}


class ParseSlackLinkTests(unittest.TestCase):
    def test_permalink(self) -> None:
        self.assertEqual(
            _parse_slack_link("https://example.slack.com/archives/C000HELP/p1782921896797019"),
            ("C000HELP", "1782921896.797019"),
        )

    def test_permalink_with_thread_param_uses_root(self) -> None:
        self.assertEqual(
            _parse_slack_link(
                "https://x.slack.com/archives/C0AAA11BBB/p1783000000123456"
                "?thread_ts=1782900000.111222&cid=C0AAA11BBB"
            ),
            ("C0AAA11BBB", "1782900000.111222"),
        )

    def test_client_link_is_channel_only(self) -> None:
        self.assertEqual(
            _parse_slack_link("https://app.slack.com/client/EJYQ8J5SL/C000HELP?skip_today=1"),
            ("C000HELP", ""),
        )

    def test_channel_mention_and_bare_id(self) -> None:
        self.assertEqual(_parse_slack_link("<#C000BUG|bug-bash>"), ("C000BUG", ""))
        self.assertEqual(_parse_slack_link("look in C000HELP please"), ("C000HELP", ""))

    def test_garbage(self) -> None:
        self.assertEqual(_parse_slack_link("no links here"), ("", ""))
        self.assertEqual(_parse_slack_link(""), ("", ""))


class FakeSlack:
    def __init__(self) -> None:
        self.info: dict = {"id": "C000HELP", "name": "beta-feedback", "is_private": False, "is_member": True}
        self.info_error: Exception | None = None
        self.join_error: Exception | None = None
        self.joined: list[str] = []
        self.thread_messages = [
            {"ts": "1.0", "user": "U0PHIL", "text": "OAuth loop, callback never fires",
             "files": [{"id": "F0ZIP", "name": "debug.zip"}]},
            {"ts": "2.0", "user": "U0PHIL", "text": "bump"},
        ]
        self.recent_messages = [{"ts": "3.0", "user": "U0AAA", "text": "recent report"}]

    async def channel_info(self, channel) -> dict:
        if self.info_error:
            raise self.info_error
        return dict(self.info)

    async def join_channel(self, channel) -> None:
        if self.join_error:
            raise self.join_error
        self.joined.append(channel)

    async def fetch_thread(self, channel, root_ts) -> list[dict]:
        return list(self.thread_messages)

    async def fetch_recent(self, channel, *, limit=30) -> list[dict]:
        return list(self.recent_messages)[:limit]


class FakeManager:
    def __init__(self, note="\nAttached files (downloaded locally, usable by file_id):\n- debug.zip (file_id=F0ZIP)\n",
                 error: Exception | None = None) -> None:
        self.note = note
        self.error = error
        self.calls = 0

    async def _record_thread_files(self, conv, messages) -> str:
        self.calls += 1
        if self.error:
            raise self.error
        return self.note


class ReadSlackThreadTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        cfg.state_db = Path(self.tmp.name) / "state.sqlite"
        cfg.sessions_db = Path(self.tmp.name) / "sessions.sqlite"
        self.conn = db.connect(cfg.state_db)
        db.init_schema(self.conn)
        self.slack = FakeSlack()
        self.rt = Runtime(cfg=cfg, conn=self.conn, bus=Bus(), slack=self.slack)  # type: ignore[arg-type]
        self.rt.bot_user_id = "U0BOT"
        self.rt.manager = FakeManager()
        self.conv = insert_conversation(
            self.conn,
            Conversation(channel_id="C0ENG", root_ts="100.000", root_text="investigate"),
        )

    async def asyncTearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

    async def _invoke(self, **kwargs) -> str:
        recorder = RunRecorder.create(
            self.conn, self.rt.bus, channel_id="C0ENG", root_ts="100.000",
            role="triage", model="test", job={}, input_summary="t",
        )
        ctx = ToolCtx(rt=self.rt, conv=self.conv, recorder=recorder, run_id=recorder.run_id)
        payload = json.dumps(kwargs)
        wrapper = ToolContext(
            context=ctx, tool_name=read_slack_thread.name, tool_call_id="t1",
            tool_arguments=payload,
        )
        return await read_slack_thread.on_invoke_tool(wrapper, payload)

    async def test_permalink_reads_thread_and_records_files(self) -> None:
        result = await self._invoke(
            link="https://example.slack.com/archives/C000HELP/p1000000000000001"
        )
        self.assertIn("#beta-feedback (C000HELP) — thread 1000000000.000001", result)
        self.assertIn("OAuth loop", result)
        self.assertIn("file_id=F0ZIP", result)
        self.assertEqual(self.rt.manager.calls, 1)

    async def test_channel_link_reads_recent(self) -> None:
        result = await self._invoke(
            link="https://app.slack.com/client/EJYQ8J5SL/C000HELP?skip_today=1", limit=5
        )
        self.assertIn("most recent messages", result)
        self.assertIn("recent report", result)

    async def test_unparseable_link(self) -> None:
        self.assertIn("Could not parse", await self._invoke(link="hello world"))

    async def test_private_not_member_refused(self) -> None:
        self.slack.info = {"name": "secret", "is_private": True, "is_member": False}
        result = await self._invoke(link="C000HELP")
        self.assertIn("private channel", result)
        self.assertIn("never joins private channels", result)
        self.assertEqual(self.slack.joined, [])

    async def test_private_member_is_readable(self) -> None:
        self.slack.info = {"name": "helpchan", "is_private": True, "is_member": True}
        result = await self._invoke(link="C000HELP")
        self.assertIn("recent report", result)
        self.assertEqual(self.slack.joined, [])

    async def test_public_not_member_joins_first(self) -> None:
        self.slack.info = {"name": "beta-feedback", "is_private": False, "is_member": False}
        result = await self._invoke(link="C000HELP")
        self.assertEqual(self.slack.joined, ["C000HELP"])
        self.assertIn("recent report", result)

    async def test_join_failure_reported(self) -> None:
        self.slack.info = {"name": "beta-feedback", "is_private": False, "is_member": False}
        self.slack.join_error = RuntimeError("is_archived")
        result = await self._invoke(link="C000HELP")
        self.assertIn("Could not join public channel #beta-feedback", result)

    async def test_missing_scope_gives_admin_guidance(self) -> None:
        self.slack.info_error = RuntimeError("Slack API error for conversations.info: missing_scope")
        result = await self._invoke(link="C000HELP")
        self.assertIn("channels:read / channels:history / channels:join", result)
        self.assertIn("re-apply it in Slack app settings", result)

    async def test_other_info_error_reported(self) -> None:
        self.slack.info_error = RuntimeError("channel_not_found")
        result = await self._invoke(link="C000HELP")
        self.assertIn("Could not look up channel", result)

    async def test_file_recording_failure_keeps_transcript(self) -> None:
        self.rt.manager = FakeManager(error=RuntimeError("download broke"))
        result = await self._invoke(
            link="https://example.slack.com/archives/C000HELP/p1000000000000001"
        )
        self.assertIn("OAuth loop", result)
        self.assertIn("could not be downloaded", result)

    async def test_no_manager_still_reads(self) -> None:
        self.rt.manager = None
        result = await self._invoke(link="C000HELP")
        self.assertIn("recent report", result)

    async def test_truncation(self) -> None:
        self.slack.recent_messages = [
            {"ts": f"{i}.0", "user": "U0AAA", "text": "x" * 500} for i in range(100)
        ]
        result = await self._invoke(link="C000HELP", limit=100)
        self.assertLessEqual(len(result), 20_100)
        self.assertIn("[truncated]", result)


class SlackIOChannelMethodTests(unittest.IsolatedAsyncioTestCase):
    async def test_fetch_recent_info_and_join(self) -> None:
        from unittest.mock import AsyncMock

        from threadharbor.slackio import SlackIO

        with TemporaryDirectory() as tmp:
            io = SlackIO("[REDACTED:slack-access-token]", files_dir=Path(tmp))
            io.client.conversations_history = AsyncMock(
                return_value={"messages": [{"ts": "2.0", "text": "b"}, {"ts": "1.0", "text": "a"}]}
            )
            recent = await io.fetch_recent("C1", limit=5)
            self.assertEqual([m["ts"] for m in recent], ["1.0", "2.0"])  # oldest first
            io.client.conversations_info = AsyncMock(
                return_value={"ok": True, "channel": {"id": "C1", "name": "beta", "is_member": True}}
            )
            info = await io.channel_info("C1")
            self.assertEqual(info["name"], "beta")
            io.client.conversations_info = AsyncMock(return_value={"ok": True, "channel": None})
            self.assertEqual(await io.channel_info("C1"), {})
            io.client.conversations_join = AsyncMock(return_value={"ok": True})
            await io.join_channel("C1")
            io.client.conversations_join.assert_awaited_once()
            await io.close()


if __name__ == "__main__":
    unittest.main()
