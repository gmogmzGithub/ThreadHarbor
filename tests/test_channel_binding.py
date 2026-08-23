"""Pending channels bind by name; ThreadHarbor introduces itself once, ever.

The pilot channels (#support-pending, #general-pending — a channel owner/Alexis Guel,
2026-08-13) are private, so their ids are unknowable until ThreadHarbor is invited.
Config carries the NAME; the id binds at bot-join (live event) or at catch-up
(invited while the bot was down), the generic profile activates, and ThreadHarbor
posts a one-time tag-free self-introduction.
"""

from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from threadharbor import db
from threadharbor.bus import Bus
from threadharbor.config import Config, DEFAULT_CONFIG_PATH
from threadharbor.db import get_state, set_state
from threadharbor.manager import IntakeService
from threadharbor.runtime import Runtime

from .test_manager import BOT, ENV, FakeSlack, RecordingManager

PENDING = "support-pending"  # a real pending entry in threadharbor.toml
NEW_ID = "C0NEWIDASH1"


class BindingSlack(FakeSlack):
    def __init__(self) -> None:
        super().__init__()
        self.infos: dict[str, str] = {}
        self.member_channels: list[dict] = []
        self.info_error = False

    async def channel_info(self, channel: str) -> dict:
        if self.info_error:
            raise RuntimeError("info api down")
        return {"channel": {"id": channel, "name": self.infos.get(channel, "")}}

    async def list_member_channels(self) -> list[dict]:
        return list(self.member_channels)


class ChannelBindingTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        cfg.state_db = Path(self.tmp.name) / "state.sqlite"
        cfg.sessions_db = Path(self.tmp.name) / "sessions.sqlite"
        cfg.local_dir = Path(self.tmp.name)
        cfg.worktrees_dir = Path(self.tmp.name) / "worktrees"
        self.cfg = cfg
        self.conn = db.connect(cfg.state_db)
        db.init_schema(self.conn)
        self.slack = BindingSlack()
        self.rt = Runtime(cfg=cfg, conn=self.conn, bus=Bus(), slack=self.slack)  # type: ignore[arg-type]
        self.rt.bot_user_id = BOT
        self.manager = RecordingManager(self.rt)
        self.intake = IntakeService(self.rt, self.manager)

    async def asyncTearDown(self) -> None:
        await self.manager.close()
        self.conn.close()
        self.tmp.cleanup()

    def _pending_entry(self):
        return self.cfg.unbound_channels().get(PENDING)


class BotJoinBindingTests(ChannelBindingTestCase):
    async def test_bot_join_binds_by_name_and_introduces(self) -> None:
        self.assertIsNotNone(self._pending_entry())
        self.slack.infos[NEW_ID] = PENDING
        await self.intake.handle_member_joined({"channel": NEW_ID, "user": BOT})
        bound = self.cfg.channel(NEW_ID)
        self.assertIsNotNone(bound)
        self.assertEqual(bound.name, PENDING)
        self.assertEqual(bound.profile, "generic")
        self.assertEqual(len(self.slack.posted), 1)
        intro = self.slack.posted[0]["text"]
        self.assertIn("you can teach me things and I'll remember them", intro)
        self.assertIn("change how I behave here", intro)
        self.assertIn("I only ever read", intro)
        self.assertNotIn("<@", intro)  # tag-free by operator spec
        self.assertIsNotNone(get_state(self.conn, f"intro:{NEW_ID}"))

    async def test_intro_posts_once_ever(self) -> None:
        self.slack.infos[NEW_ID] = PENDING
        await self.intake.handle_member_joined({"channel": NEW_ID, "user": BOT})
        # Re-join (kicked and re-invited): bound already, no second intro.
        await self.intake.handle_member_joined({"channel": NEW_ID, "user": BOT})
        self.assertEqual(len(self.slack.posted), 1)

    async def test_unknown_channel_join_stays_silent(self) -> None:
        self.slack.infos["C0RANDOM"] = "some-unrelated-channel"
        await self.intake.handle_member_joined({"channel": "C0RANDOM", "user": BOT})
        self.assertIsNone(self.cfg.channel("C0RANDOM"))
        self.assertEqual(self.slack.posted, [])

    async def test_info_failure_is_survivable(self) -> None:
        self.slack.info_error = True
        await self.intake.handle_member_joined({"channel": NEW_ID, "user": BOT})
        self.assertIsNone(self.cfg.channel(NEW_ID))
        self.assertEqual(self.slack.posted, [])

    async def test_configured_channel_join_does_nothing(self) -> None:
        existing = next(c.id for c in self.cfg.channels if c.id)
        await self.intake.handle_member_joined({"channel": existing, "user": BOT})
        self.assertEqual(self.slack.posted, [])

    async def test_join_with_no_pending_entries_left_is_a_noop(self) -> None:
        import dataclasses

        for index, entry in enumerate(self.cfg.unbound_channels().values()):
            object.__setattr__(entry, "id", f"C0BOUND{index}")
        self.assertEqual(self.cfg.unbound_channels(), {})
        await self.intake.handle_member_joined({"channel": "C0MYSTERY", "user": BOT})
        self.assertEqual(self.slack.posted, [])

    async def test_intro_failure_does_not_mark_done(self) -> None:
        self.slack.infos[NEW_ID] = PENDING

        async def boom(channel, text, *, thread_ts=None):
            raise RuntimeError("slack down")

        self.slack.post_message = boom  # type: ignore[assignment]
        await self.intake.handle_member_joined({"channel": NEW_ID, "user": BOT})
        self.assertIsNone(get_state(self.conn, f"intro:{NEW_ID}"))


class CatchUpBindingTests(ChannelBindingTestCase):
    async def test_catch_up_binds_member_channels_and_introduces(self) -> None:
        self.slack.member_channels = [
            {"id": NEW_ID, "name": PENDING},
            {"id": "C0OTHER", "name": "unrelated"},
        ]
        counts = await self.intake.catch_up(window_seconds=60)
        self.assertIsNotNone(self.cfg.channel(NEW_ID))
        self.assertIn(NEW_ID, counts)
        self.assertEqual(len(self.slack.posted), 1)
        self.assertIsNone(self.cfg.channel("C0OTHER"))

    async def test_catch_up_does_not_reintroduce(self) -> None:
        set_state(self.conn, f"intro:{NEW_ID}", "2026-08-13T00:00:00+00:00")
        self.slack.member_channels = [{"id": NEW_ID, "name": PENDING}]
        await self.intake.catch_up(window_seconds=60)
        self.assertEqual(self.slack.posted, [])
        self.assertIsNotNone(self.cfg.channel(NEW_ID))



class CatchUpListingFailureTests(ChannelBindingTestCase):
    async def test_listing_failures_never_kill_the_sweep(self) -> None:
        async def boom_members():
            raise RuntimeError("members listing down")

        async def boom_mpims():
            raise RuntimeError("mpim listing down")

        self.slack.list_member_channels = boom_members  # type: ignore[assignment]
        self.slack.list_group_dm_channels = boom_mpims  # type: ignore[assignment]
        counts = await self.intake.catch_up(window_seconds=60)
        self.assertIsInstance(counts, dict)  # sweep completed despite both failures
        self.assertEqual(self.slack.posted, [])


if __name__ == "__main__":
    unittest.main()
