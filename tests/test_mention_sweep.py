"""Thread-mention sweep: no @ThreadHarbor mention dies in an unmapped thread reply.

Channel history returns only top-level messages and the watermark sweep
walks known conversations — so a mention inside a reply, under a root nobody
mapped, was invisible to every recovery path. Three misses in three days
shared that shape; the last (2026-08-05) arrived ten seconds into a deploy
restart. The sweep runs after every catch-up and post-sleep sweep.
"""

from __future__ import annotations

import asyncio
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from threadharbor import db
from threadharbor import events as ev
from threadharbor.bus import Bus
from threadharbor.config import Config, DEFAULT_CONFIG_PATH
from threadharbor.convo import Conversation, get_conversation, insert_conversation
from threadharbor.manager import IntakeService
from threadharbor.runtime import Runtime

from .test_manager import ENV, FakeSlack, RecordingManager

GENERIC = "C000GENERIC"   # profile = "generic" in threadharbor.toml
HELP = "C000HELP"      # integration help channel
BOT = "U0BOT"


class MentionSweepTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        cfg.state_db = Path(self.tmp.name) / "state.sqlite"
        cfg.sessions_db = Path(self.tmp.name) / "sessions.sqlite"
        self.cfg = cfg
        self.conn = db.connect(cfg.state_db)
        db.init_schema(self.conn)
        self.slack = FakeSlack()
        self.rt = Runtime(cfg=cfg, conn=self.conn, bus=Bus(), slack=self.slack)  # type: ignore[arg-type]
        self.rt.bot_user_id = BOT
        self.manager = RecordingManager(self.rt)
        self.intake = IntakeService(self.rt, self.manager)

    async def asyncTearDown(self) -> None:
        await self.manager.close()
        self.conn.close()
        self.tmp.cleanup()

    def _thread(self, channel: str, root: str, replies: list[dict]) -> None:
        self.slack.history[channel] = [
            {"ts": root, "user": "U0KENNEY", "text": "datadog links doc",
             "reply_count": len(replies),
             "latest_reply": str(replies[-1]["ts"]) if replies else ""}
        ]
        self.slack.threads[(channel, root)] = [
            {"ts": root, "user": "U0KENNEY", "text": "datadog links doc"},
            *replies,
        ]

    def _mark_seen(self, channel: str, ts: str) -> None:
        self.conn.execute(
            "INSERT OR IGNORE INTO messages_seen (channel_id, ts, created_at) "
            "VALUES (?, ?, '2026-08-05T00:00:00+00:00')",
            (channel, ts),
        )
        self.conn.commit()

    async def _sweep(self) -> int:
        with patch("asyncio.sleep", AsyncMock()):
            return await self.intake.sweep_thread_mentions()


class MentionSweepTests(MentionSweepTestCase):
    async def test_unanswered_reply_mention_is_engaged_as_assistant(self) -> None:
        import asyncio as _asyncio

        self._thread(GENERIC, "500.0", [
            {"ts": "501.0", "user": "U0OWNER", "text": f"<@{BOT}> review the links above?"},
        ])
        engaged = await self._sweep()
        self.assertEqual(engaged, 1)
        conv = get_conversation(self.conn, GENERIC, "500.0")
        self.assertIsNotNone(conv)
        self.assertEqual(conv.kind, "assistant")
        await _asyncio.sleep(0.05)  # the queued run executes on a worker task
        self.assertTrue(self.manager.executed)

    async def test_help_channel_mentions_engage_as_support(self) -> None:
        self._thread(HELP, "600.0", [
            {"ts": "601.0", "user": "U0USER", "text": f"<@{BOT}> any update here?"},
        ])
        engaged = await self._sweep()
        self.assertEqual(engaged, 1)
        self.assertEqual(get_conversation(self.conn, HELP, "600.0").kind, "support")

    async def test_bot_reply_after_the_mention_means_handled(self) -> None:
        self._thread(GENERIC, "500.0", [
            {"ts": "501.0", "user": "U0OWNER", "text": f"<@{BOT}> review please"},
            {"ts": "502.0", "user": BOT, "text": "On it — here's the readout."},
        ])
        self.assertEqual(await self._sweep(), 0)
        self.assertIsNone(get_conversation(self.conn, GENERIC, "500.0"))

    async def test_mention_after_a_bot_reply_still_engages(self) -> None:
        self._thread(GENERIC, "500.0", [
            {"ts": "501.0", "user": "U0OWNER", "text": f"<@{BOT}> first ask"},
            {"ts": "502.0", "user": BOT, "text": "answered"},
            {"ts": "503.0", "user": "U0OWNER", "text": f"<@{BOT}> and one more thing?"},
        ])
        self.assertEqual(await self._sweep(), 1)

    async def test_mapped_threads_are_left_to_the_watermark_sweep(self) -> None:
        insert_conversation(self.conn, Conversation(
            channel_id=GENERIC, root_ts="500.0", root_text="datadog links doc",
        ))
        self._thread(GENERIC, "500.0", [
            {"ts": "501.0", "user": "U0OWNER", "text": f"<@{BOT}> review?"},
        ])
        self.assertEqual(await self._sweep(), 0)

    async def test_live_covered_threads_skip_the_fetch(self) -> None:
        # The newest reply came through live intake (it is in messages_seen):
        # nothing slipped past us, so the sweep must not burn a thread fetch.
        self._thread(GENERIC, "500.0", [
            {"ts": "501.0", "user": "U0OWNER", "text": f"<@{BOT}> review?"},
        ])
        self._mark_seen(GENERIC, "501.0")
        fetches: list[str] = []
        original = self.slack.fetch_thread

        async def counting_fetch(channel, root_ts):
            fetches.append(root_ts)
            return await original(channel, root_ts)

        self.slack.fetch_thread = counting_fetch  # type: ignore[method-assign]
        self.assertEqual(await self._sweep(), 0)
        self.assertEqual(fetches, [])

    async def test_threads_without_mentions_are_ignored(self) -> None:
        self._thread(GENERIC, "500.0", [
            {"ts": "501.0", "user": "U0PEER", "text": "humans talking to humans"},
        ])
        self.assertEqual(await self._sweep(), 0)

    async def test_fetch_failures_are_tolerated(self) -> None:
        async def broken_history(channel, *, oldest=None, limit=200):
            raise RuntimeError("ratelimited")

        self.slack.fetch_history = broken_history  # type: ignore[method-assign]
        self.assertEqual(await self._sweep(), 0)

        # And a per-thread failure skips just that thread.
        self.slack.fetch_history = FakeSlack.fetch_history.__get__(self.slack)  # type: ignore[method-assign]
        self._thread(GENERIC, "500.0", [
            {"ts": "501.0", "user": "U0OWNER", "text": f"<@{BOT}> review?"},
        ])

        async def broken_thread(channel, root_ts):
            raise RuntimeError("ratelimited")

        self.slack.fetch_thread = broken_thread  # type: ignore[method-assign]
        self.assertEqual(await self._sweep(), 0)

    async def test_no_bot_user_id_is_a_noop(self) -> None:
        self.rt.bot_user_id = None
        self.assertEqual(await self._sweep(), 0)

    async def test_engineering_channel_mentions_engage_as_engineering(self) -> None:
        eng = self.cfg.engineering_channel_id
        self._thread(eng, "700.0", [
            {"ts": "701.0", "user": "U0ENG", "text": f"<@{BOT}> can you review this MR?"},
        ])
        self.assertEqual(await self._sweep(), 1)
        self.assertEqual(get_conversation(self.conn, eng, "700.0").kind, "engineering")


class CatchUpIntegrationTests(MentionSweepTestCase):
    async def test_catch_up_runs_the_mention_sweep(self) -> None:
        self._thread(GENERIC, "500.0", [
            {"ts": "501.0", "user": "U0OWNER", "text": f"<@{BOT}> review the links?"},
        ])
        with patch("asyncio.sleep", AsyncMock()):
            await self.intake.catch_up()
        self.assertIsNotNone(get_conversation(self.conn, GENERIC, "500.0"))

    async def test_a_broken_mention_sweep_does_not_break_startup(self) -> None:
        with patch.object(
            self.intake, "sweep_thread_mentions",
            AsyncMock(side_effect=RuntimeError("slack down")),
        ):
            counts = await self.intake.catch_up()
        self.assertIsInstance(counts, dict)


class AdoptBotThreadTests(MentionSweepTestCase):
    """Bare replies in ThreadHarbor-authored generic-channel threads get adopted.

    Engineers answer the skills-ask announcements without re-mentioning
    ThreadHarbor; a user's example-runbooks suggestion was dropped as "reply in
    unmapped thread" until the operator noticed (the maintainer, 2026-08-06).
    """

    def _reply(self, root: str, ts: str, text: str) -> "ev.Inbound":
        return ev.Inbound.from_slack_event({
            "type": "message", "channel": GENERIC, "ts": ts,
            "thread_ts": root, "text": text, "user": "U0LEO",
        })

    async def test_reply_in_bot_authored_thread_is_adopted(self) -> None:
        root = "500.0"
        self.slack.threads[(GENERIC, root)] = [
            {"ts": root, "user": BOT, "text": "which skills would help example integrations?"},
            {"ts": "501.0", "user": "U0LEO", "text": "example-runbooks repo has it"},
        ]
        await self.intake.handle(self._reply(root, "501.0", "example-runbooks repo has it"))
        await asyncio.sleep(0.05)  # the run worker executes async
        conv = get_conversation(self.conn, GENERIC, root)
        self.assertIsNotNone(conv)
        self.assertEqual(conv.kind, "assistant")
        self.assertTrue(any(job.kind == "initial" for job in self.manager.executed))

    async def test_reply_in_human_authored_thread_stays_ignored(self) -> None:
        root = "600.0"
        self.slack.threads[(GENERIC, root)] = [
            {"ts": root, "user": "U0HUMAN", "text": "team topic"},
            {"ts": "601.0", "user": "U0LEO", "text": "yeah agreed"},
        ]
        await self.intake.handle(self._reply(root, "601.0", "yeah agreed"))
        await asyncio.sleep(0.05)
        self.assertIsNone(get_conversation(self.conn, GENERIC, root))
        self.assertEqual(self.manager.executed, [])

    async def test_unreadable_thread_stays_ignored(self) -> None:
        root = "700.0"
        with patch.object(
            self.slack, "fetch_thread",
            AsyncMock(side_effect=RuntimeError("slack down")),
        ):
            await self.intake.handle(self._reply(root, "701.0", "hello there"))
        await asyncio.sleep(0.05)
        self.assertIsNone(get_conversation(self.conn, GENERIC, root))
        self.assertEqual(self.manager.executed, [])


if __name__ == "__main__":
    unittest.main()
