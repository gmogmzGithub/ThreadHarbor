"""request_debug_logs must post the visual walkthrough, screenshots included."""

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
from threadharbor.tools.slack_tools import request_debug_logs

ENV = {
    "SLACK_BOT_TOKEN": "[REDACTED:slack-access-token]",
    "SUPPORT_ENGINEERING_CHANNEL_ID": "C0ENG",
}


class FakeSlack:
    def __init__(self) -> None:
        self.posted: list[dict] = []
        self.uploaded: list[dict] = []

    async def post_message(self, channel, text, *, thread_ts=None) -> str:
        self.posted.append({"channel": channel, "text": text, "thread_ts": thread_ts})
        return f"{len(self.posted)}.000000"

    async def upload_file_reply(
        self, channel, thread_ts, path, text, *, alt_text=None, visibility_timeout_seconds=0
    ) -> str:
        self.uploaded.append(
            {"channel": channel, "thread_ts": thread_ts, "path": Path(path), "text": text, "alt_text": alt_text}
        )
        return f"u{len(self.uploaded)}.000000"


class RequestDebugLogsTests(unittest.IsolatedAsyncioTestCase):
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
            Conversation(
                channel_id="C0HELP", root_ts="100.000", root_text="it broke", user_id="U0REPORTER"
            ),
        )

    async def asyncTearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

    async def _invoke(self, **kwargs) -> str:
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
        ctx = ToolCtx(rt=self.rt, conv=self.conv, recorder=recorder, run_id=recorder.run_id)
        payload = json.dumps(kwargs)
        wrapper = ToolContext(
            context=ctx, tool_name=request_debug_logs.name, tool_call_id="t1", tool_arguments=payload
        )
        return await request_debug_logs.on_invoke_tool(wrapper, payload)

    async def test_posts_screenshots_with_steps(self) -> None:
        result = await self._invoke(context_message="Let's grab a debug bundle.")
        # The text-only closing step folds into the last screenshot's caption
        # (a bare one-liner 0.3s after an image reads as fragmented chatter).
        self.assertIn("2 messages", result)
        self.assertEqual([u["path"].name for u in self.slack.uploaded],
                         ["bug-icon.png", "collect-debug-info.png"])
        for upload in self.slack.uploaded:
            self.assertTrue(upload["path"].is_file(), f"missing asset {upload['path']}")
            self.assertTrue(upload["alt_text"])
        self.assertEqual(self.slack.posted, [])
        self.assertIn("zip", self.slack.uploaded[1]["text"])
        # The reporter is tagged on the first message only.
        self.assertIn("<@U0REPORTER>", self.slack.uploaded[0]["text"])
        self.assertIn("Let's grab a debug bundle.", self.slack.uploaded[0]["text"])
        self.assertNotIn("<@U0REPORTER>", self.slack.uploaded[1]["text"])

    async def test_leading_text_only_step_posts_as_message(self) -> None:
        # A sequence that STARTS with an image-less step still posts it as its
        # own message (there is no prior caption to fold into).
        from unittest.mock import patch

        steps = [{"text": "Open the app first."}, ]
        with patch("threadharbor.tools.slack_tools.debug_log_request_sequence", return_value=steps):
            result = await self._invoke(context_message="")
        self.assertIn("1 messages", result)
        self.assertEqual(len(self.slack.posted), 1)
        self.assertIn("Open the app first.", self.slack.posted[0]["text"])
        self.assertEqual(self.slack.uploaded, [])

    async def test_refuses_when_debug_bundle_already_attached(self) -> None:
        # ThreadHarbor once asked for logs the reporter had already shared —
        # "we look stupid as fuck." A downloaded debug zip in the thread
        # blocks the request and points the agent at extraction instead.
        self.conn.execute(
            "INSERT INTO support_files (file_id, channel_id, root_ts, message_ts, name, "
            "mimetype, filetype, size, local_path, download_status, created_at, updated_at) "
            "VALUES ('F0ZIP', 'C0HELP', '100.000', '101.0', 'debug_logs_123.zip', "
            "'application/zip', 'zip', 100, '/x/debug_logs_123.zip', 'downloaded', 'now', 'now')",
        )
        self.conn.commit()
        result = await self._invoke(context_message="grab logs")
        self.assertIn("ALREADY attached", result)
        self.assertIn("debug_logs_123.zip", result)
        self.assertIn("extract_debug_zip", result)
        self.assertEqual(self.slack.posted, [])
        self.assertEqual(self.slack.uploaded, [])

    async def test_pending_download_does_not_block_request(self) -> None:
        # A not-yet-downloaded upload isn't usable evidence; still request.
        self.conn.execute(
            "INSERT INTO support_files (file_id, channel_id, root_ts, message_ts, name, "
            "mimetype, filetype, size, local_path, download_status, created_at, updated_at) "
            "VALUES ('F0PENDING', 'C0HELP', '100.000', '101.0', 'debug_logs_9.zip', "
            "'application/zip', 'zip', 100, '', 'pending', 'now', 'now')",
        )
        self.conn.commit()
        result = await self._invoke(context_message="grab logs")
        self.assertIn("2 messages", result)


if __name__ == "__main__":
    unittest.main()
