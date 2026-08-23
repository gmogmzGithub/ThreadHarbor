"""Tests for threadharbor/workflows/dm.py — bring to 100% line coverage."""

from __future__ import annotations

import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from threadharbor import db
from threadharbor.bus import Bus
from threadharbor.config import Config, DEFAULT_CONFIG_PATH
from threadharbor.events import Inbound
from threadharbor.runtime import Runtime
from threadharbor.workflows.dm import handle_dm

ENV = {
    "SLACK_BOT_TOKEN": "xoxb-test-not-real",
    "SUPPORT_ENGINEERING_CHANNEL_ID": "C0ENG",
}


class FakeSlack:
    def __init__(self) -> None:
        self.posted: list[dict] = []

    async def post_message(self, channel, text, *, thread_ts=None) -> str:
        self.posted.append({"channel": channel, "text": text, "thread_ts": thread_ts})
        return f"{len(self.posted)}.000000"

    async def close(self) -> None:
        pass


class HandleDMTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        cfg.state_db = Path(self.tmp.name) / "state.sqlite"
        conn = db.connect(cfg.state_db)
        db.init_schema(conn)
        self.slack = FakeSlack()
        self.bus = Bus()
        self.rt = Runtime(cfg=cfg, conn=conn, bus=self.bus, slack=self.slack)  # type: ignore[arg-type]

    async def asyncTearDown(self) -> None:
        self.rt.conn.close()
        self.tmp.cleanup()

    async def test_first_dm_posts_redirect(self) -> None:
        inbound = Inbound(
            channel_id="D0USER", ts="1.0", thread_ts=None, user_id="U1",
            text="hello", subtype=None, bot_id=None, app_id=None,
            channel_type="im", event_id=None, raw={},
        )
        await handle_dm(self.rt, inbound)
        self.assertEqual(len(self.slack.posted), 1)
        row = self.rt.conn.execute(
            "SELECT * FROM dm_responses WHERE channel_id = ? AND message_ts = ?",
            ("D0USER", "1.0"),
        ).fetchone()
        self.assertIsNotNone(row)

    async def test_duplicate_dm_suppressed(self) -> None:
        inbound = Inbound(
            channel_id="D0USER", ts="2.0", thread_ts=None, user_id="U1",
            text="hello again", subtype=None, bot_id=None, app_id=None,
            channel_type="im", event_id=None, raw={},
        )
        await handle_dm(self.rt, inbound)
        await handle_dm(self.rt, inbound)
        self.assertEqual(len(self.slack.posted), 1)

    async def test_japanese_dm_redirect(self) -> None:
        inbound = Inbound(
            channel_id="D0USER", ts="3.0", thread_ts=None, user_id="U1",
            text="こんにちは", subtype=None, bot_id=None, app_id=None,
            channel_type="im", event_id=None, raw={},
        )
        await handle_dm(self.rt, inbound)
        self.assertEqual(len(self.slack.posted), 1)

    async def test_redirect_points_at_real_help_channel(self) -> None:
        # DMs were redirecting users to the legacy tmp- channel.
        inbound = Inbound(
            channel_id="D0USER", ts="3.5", thread_ts=None, user_id="U1",
            text="help?", subtype=None, bot_id=None, app_id=None,
            channel_type="im", event_id=None, raw={},
        )
        await handle_dm(self.rt, inbound)
        self.assertIn("#support", self.slack.posted[0]["text"])
        self.assertNotIn("tmp-help", self.slack.posted[0]["text"])

if __name__ == "__main__":
    unittest.main()
