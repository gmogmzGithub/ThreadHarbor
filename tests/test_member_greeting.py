"""New-member greetings: one-time, config-driven, deterministic (no agent)."""

from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock

from threadharbor import db
from threadharbor.bus import Bus
from threadharbor.config import Config, DEFAULT_CONFIG_PATH
from threadharbor.manager import IntakeService
from threadharbor.runtime import Runtime

from .test_manager import ENV, FakeSlack, RecordingManager

# The bug-bash channel carries greet_new_members in the checked-in config.
GREET_CHANNEL = "C000BUG"


class MemberGreetingTests(unittest.IsolatedAsyncioTestCase):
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
        self.manager = RecordingManager(self.rt)
        self.intake = IntakeService(self.rt, self.manager)

    async def asyncTearDown(self) -> None:
        await self.manager.close()
        self.conn.close()
        self.tmp.cleanup()

    async def test_new_member_is_greeted_with_install_guide(self) -> None:
        await self.intake.handle_member_joined(
            {"channel": GREET_CHANNEL, "user": "U0NEW"}
        )
        self.assertEqual(len(self.slack.posted), 1)
        post = self.slack.posted[0]
        self.assertIsNone(post.get("thread_ts"))  # top-level, not a thread
        self.assertIn("<@U0NEW>", post["text"])
        self.assertIn("example integration workshop", post["text"])
        row = self.conn.execute(
            "SELECT user_id FROM member_greetings WHERE channel_id = ?", (GREET_CHANNEL,)
        ).fetchone()
        self.assertEqual(row["user_id"], "U0NEW")

    async def test_greeted_once_ever_per_user(self) -> None:
        for _ in range(3):  # redelivered event / re-join
            await self.intake.handle_member_joined(
                {"channel": GREET_CHANNEL, "user": "U0NEW"}
            )
        self.assertEqual(len(self.slack.posted), 1)

    async def test_channels_without_greeting_config_stay_silent(self) -> None:
        await self.intake.handle_member_joined(
            {"channel": "C000TMP", "user": "U0NEW"}  # tracked, no greeting
        )
        await self.intake.handle_member_joined(
            {"channel": "C0UNTRACKED", "user": "U0NEW"}
        )
        self.assertEqual(self.slack.posted, [])

    async def test_bot_and_malformed_events_ignored(self) -> None:
        await self.intake.handle_member_joined(
            {"channel": GREET_CHANNEL, "user": "U0BOT"}  # ThreadHarbor's own join
        )
        await self.intake.handle_member_joined({"channel": GREET_CHANNEL})
        await self.intake.handle_member_joined({"user": "U0NEW"})
        self.assertEqual(self.slack.posted, [])
        count = self.conn.execute("SELECT COUNT(*) FROM member_greetings").fetchone()[0]
        self.assertEqual(count, 0)

    async def test_post_failure_allows_retry_on_next_join(self) -> None:
        self.slack.post_message = AsyncMock(side_effect=RuntimeError("slack down"))
        await self.intake.handle_member_joined(
            {"channel": GREET_CHANNEL, "user": "U0NEW"}
        )
        count = self.conn.execute("SELECT COUNT(*) FROM member_greetings").fetchone()[0]
        self.assertEqual(count, 0)  # un-marked: the next join event greets


if __name__ == "__main__":
    unittest.main()
