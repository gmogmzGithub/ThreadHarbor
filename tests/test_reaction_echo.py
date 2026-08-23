"""threadharbor_ack auto-+1: ThreadHarbor echoes a configured reaction when someone
adds it to one of ThreadHarbor's own messages (deterministic, no agent run)."""

from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from threadharbor import db
from threadharbor.bus import Bus
from threadharbor.config import Config, DEFAULT_CONFIG_PATH
from threadharbor.manager import IntakeService
from threadharbor.runtime import Runtime

from .test_manager import ENV, FakeSlack, RecordingManager

BOT = "U0BOT"


class ReactionEchoTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        cfg.state_db = Path(self.tmp.name) / "state.sqlite"
        cfg.sessions_db = Path(self.tmp.name) / "sessions.sqlite"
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

    def _event(self, *, reaction="threadharbor_ack", reactor="U0HUMAN",
               item_user=BOT, ts="100.5", channel="C0HELP") -> dict:
        return {
            "type": "reaction_added", "reaction": reaction, "user": reactor,
            "item_user": item_user,
            "item": {"type": "message", "channel": channel, "ts": ts},
        }

    async def test_echoes_highfive_on_threadharbor_message(self) -> None:
        await self.intake.handle_reaction_added(self._event())
        self.assertEqual(len(self.slack.reactions), 1)
        r = self.slack.reactions[0]
        self.assertEqual((r["channel"], r["ts"], r["name"]), ("C0HELP", "100.5", "threadharbor_ack"))

    async def test_ignores_other_reactions(self) -> None:
        await self.intake.handle_reaction_added(self._event(reaction="thumbsup"))
        self.assertEqual(self.slack.reactions, [])

    async def test_ignores_reactions_on_non_threadharbor_messages(self) -> None:
        await self.intake.handle_reaction_added(self._event(item_user="U0SOMEONE"))
        self.assertEqual(self.slack.reactions, [])

    async def test_ignores_bots_own_reaction_no_loop(self) -> None:
        # The bot's own +1 re-fires reaction_added with user==bot; must not loop.
        await self.intake.handle_reaction_added(self._event(reactor=BOT))
        self.assertEqual(self.slack.reactions, [])

    async def test_ignores_non_message_items(self) -> None:
        ev = self._event()
        ev["item"] = {"type": "file", "file": "F1"}
        await self.intake.handle_reaction_added(ev)
        self.assertEqual(self.slack.reactions, [])

    async def test_missing_channel_or_ts_is_noop(self) -> None:
        ev = self._event()
        ev["item"] = {"type": "message", "channel": "", "ts": ""}
        await self.intake.handle_reaction_added(ev)
        self.assertEqual(self.slack.reactions, [])

    async def test_slack_failure_is_swallowed(self) -> None:
        from unittest.mock import AsyncMock

        self.slack.add_reaction = AsyncMock(side_effect=RuntimeError("already reacted"))
        await self.intake.handle_reaction_added(self._event())  # must not raise

    async def test_config_default_is_threadharbor_ack(self) -> None:
        self.assertIn("threadharbor_ack", self.rt.cfg.auto_echo_reactions)


class ReactionReconcileTests(unittest.IsolatedAsyncioTestCase):
    """Polling fallback: echo configured reactions on ThreadHarbor's own messages even
    when the reaction_added event isn't subscribed (uses reactions:read)."""

    async def asyncSetUp(self) -> None:
        from threadharbor.convo import Conversation, insert_conversation

        self.tmp = TemporaryDirectory()
        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        cfg.state_db = Path(self.tmp.name) / "state.sqlite"
        cfg.sessions_db = Path(self.tmp.name) / "sessions.sqlite"
        self.conn = db.connect(cfg.state_db)
        db.init_schema(self.conn)
        self.slack = FakeSlack()
        self.rt = Runtime(cfg=cfg, conn=self.conn, bus=Bus(), slack=self.slack)  # type: ignore[arg-type]
        self.rt.bot_user_id = BOT
        cfg.reaction_reconcile_pace_seconds = 0  # keep multi-thread tests instant
        self.manager = RecordingManager(self.rt)
        self._insert = insert_conversation
        self._Conversation = Conversation

    async def asyncTearDown(self) -> None:
        await self.manager.close()
        self.conn.close()
        self.tmp.cleanup()

    def _add_conv(self, channel: str, root_ts: str, *, status: str = "active") -> None:
        self._insert(self.conn, self._Conversation(
            channel_id=channel, root_ts=root_ts, status=status))

    def _set_thread(self, channel: str, root_ts: str, messages: list[dict]) -> None:
        self.slack.threads[(channel, root_ts)] = messages

    def _bot_msg(self, ts: str, *, reactions=None, user=BOT) -> dict:
        m: dict = {"ts": ts, "user": user, "text": "hi"}
        if reactions is not None:
            m["reactions"] = reactions
        return m

    async def test_echoes_missing_highfive_on_threadharbor_message(self) -> None:
        self._add_conv("C0HELP", "root.1")
        self._set_thread("C0HELP", "root.1", [
            self._bot_msg("root.1", user="U0USER"),  # root by a human
            self._bot_msg("reply.1", reactions=[
                {"name": "threadharbor_ack", "count": 1, "users": ["U0HUMAN"]}]),
        ])
        n = await self.manager.reconcile_reactions()
        self.assertEqual(n, 1)
        self.assertEqual(len(self.slack.reactions), 1)
        r = self.slack.reactions[0]
        self.assertEqual((r["channel"], r["ts"], r["name"]),
                         ("C0HELP", "reply.1", "threadharbor_ack"))

    async def test_skips_when_threadharbor_already_reacted(self) -> None:
        self._add_conv("C0HELP", "root.2")
        self._set_thread("C0HELP", "root.2", [
            self._bot_msg("reply.2", reactions=[
                {"name": "threadharbor_ack", "count": 2, "users": ["U0HUMAN", BOT]}]),
        ])
        n = await self.manager.reconcile_reactions()
        self.assertEqual(n, 0)
        self.assertEqual(self.slack.reactions, [])

    async def test_skips_non_bot_messages(self) -> None:
        self._add_conv("C0HELP", "root.3")
        self._set_thread("C0HELP", "root.3", [
            self._bot_msg("reply.3", user="U0SOMEONE", reactions=[
                {"name": "threadharbor_ack", "count": 1, "users": ["U0HUMAN"]}]),
        ])
        n = await self.manager.reconcile_reactions()
        self.assertEqual(n, 0)

    async def test_skips_unconfigured_reactions(self) -> None:
        self._add_conv("C0HELP", "root.4")
        self._set_thread("C0HELP", "root.4", [
            self._bot_msg("reply.4", reactions=[
                {"name": "thumbsup", "count": 1, "users": ["U0HUMAN"]}]),
        ])
        n = await self.manager.reconcile_reactions()
        self.assertEqual(n, 0)

    async def test_bot_message_without_ts_or_reactions_is_noop(self) -> None:
        self._add_conv("C0HELP", "root.5")
        self._set_thread("C0HELP", "root.5", [
            {"user": BOT, "text": "no ts"},              # missing ts
            self._bot_msg("reply.5"),                    # no reactions key
        ])
        n = await self.manager.reconcile_reactions()
        self.assertEqual(n, 0)

    async def test_no_wanted_reactions_returns_zero(self) -> None:
        self.rt.cfg.auto_echo_reactions = ()
        self._add_conv("C0HELP", "root.6")
        self._set_thread("C0HELP", "root.6", [
            self._bot_msg("reply.6", reactions=[
                {"name": "threadharbor_ack", "count": 1, "users": ["U0HUMAN"]}]),
        ])
        self.assertEqual(await self.manager.reconcile_reactions(), 0)

    async def test_no_bot_user_id_returns_zero(self) -> None:
        self.rt.bot_user_id = ""
        self._add_conv("C0HELP", "root.7")
        self.assertEqual(await self.manager.reconcile_reactions(), 0)

    async def test_thread_fetch_error_is_skipped(self) -> None:
        from unittest.mock import AsyncMock
        self._add_conv("C0HELP", "root.8")
        self.slack.fetch_thread = AsyncMock(side_effect=RuntimeError("boom"))
        self.assertEqual(await self.manager.reconcile_reactions(), 0)

    async def test_add_reaction_error_is_swallowed(self) -> None:
        from unittest.mock import AsyncMock
        self._add_conv("C0HELP", "root.9")
        self._set_thread("C0HELP", "root.9", [
            self._bot_msg("reply.9", reactions=[
                {"name": "threadharbor_ack", "count": 1, "users": ["U0HUMAN"]}]),
        ])
        self.slack.add_reaction = AsyncMock(side_effect=RuntimeError("nope"))
        # Swallowed → counted as not-added, no raise.
        self.assertEqual(await self.manager.reconcile_reactions(), 0)

    async def test_paces_between_threads_to_spread_api_load(self) -> None:
        from unittest.mock import AsyncMock, patch
        import asyncio

        self.rt.cfg.reaction_reconcile_pace_seconds = 2.0
        for i in range(2):
            root = f"pace.{i}"
            self._add_conv("C0HELP", root)
            self._set_thread("C0HELP", root, [
                self._bot_msg(f"m.{i}", reactions=[
                    {"name": "threadharbor_ack", "count": 1, "users": ["U0HUMAN"]}]),
            ])
        with patch("asyncio.sleep", new=AsyncMock()) as slept:
            n = await self.manager.reconcile_reactions()
        self.assertEqual(n, 2)  # both threads echoed
        # Paced exactly once (between the two threads), never before the first.
        slept.assert_awaited_once_with(2.0)

    async def test_max_threads_cap_logs_and_bounds_scan(self) -> None:
        self.rt.cfg.reaction_reconcile_max_threads = 1
        for i in range(3):
            root = f"cap.{i}"
            self._add_conv("C0HELP", root)
            self._set_thread("C0HELP", root, [
                self._bot_msg(f"m.{i}", reactions=[
                    {"name": "threadharbor_ack", "count": 1, "users": ["U0HUMAN"]}]),
            ])
        with self.assertLogs("threadharbor", level="WARNING") as cm:
            n = await self.manager.reconcile_reactions()
        self.assertEqual(n, 1)  # only the 1 allowed thread scanned
        self.assertTrue(any("reaction reconcile scanning" in m for m in cm.output))

    async def test_start_arms_when_enabled(self) -> None:
        # The shared test ENV sets THREADHARBOR_DISABLE_SCHEDULED_TASKS=1, which
        # disables the reconciler; opt back in to exercise arming.
        self.rt.cfg.reaction_reconcile_enabled = True
        self.manager.start_reaction_reconcile()
        self.assertIsNotNone(self.manager._reaction_reconcile_task)
        # idempotent: a second call does not replace a live task
        first = self.manager._reaction_reconcile_task
        self.manager.start_reaction_reconcile()
        self.assertIs(self.manager._reaction_reconcile_task, first)

    async def test_start_noop_when_disabled(self) -> None:
        self.rt.cfg.reaction_reconcile_enabled = False
        self.manager.start_reaction_reconcile()
        self.assertIsNone(self.manager._reaction_reconcile_task)

    async def test_start_noop_when_no_reactions(self) -> None:
        self.rt.cfg.reaction_reconcile_enabled = True
        self.rt.cfg.auto_echo_reactions = ()
        self.manager.start_reaction_reconcile()
        self.assertIsNone(self.manager._reaction_reconcile_task)

    async def test_loop_ticks_then_survives_error(self) -> None:
        import asyncio
        from unittest.mock import AsyncMock, patch

        calls = {"n": 0}

        async def flaky() -> int:
            calls["n"] += 1
            raise RuntimeError("tick blew up")

        self.manager.reconcile_reactions = flaky  # type: ignore[assignment]
        # First sleep raises CancelledError to break the otherwise-infinite loop;
        # reaching sleep proves the tick's exception was caught, not propagated.
        with patch("asyncio.sleep", new=AsyncMock(side_effect=asyncio.CancelledError)):
            with self.assertRaises(asyncio.CancelledError):
                await self.manager._reaction_reconcile_loop()
        self.assertEqual(calls["n"], 1)

    async def test_loop_propagates_cancel(self) -> None:
        import asyncio

        async def cancel() -> int:
            raise asyncio.CancelledError

        self.manager.reconcile_reactions = cancel  # type: ignore[assignment]
        with self.assertRaises(asyncio.CancelledError):
            await self.manager._reaction_reconcile_loop()

    async def test_close_cancels_reconcile_task(self) -> None:
        import asyncio

        self.rt.cfg.reaction_reconcile_enabled = True
        self.manager.start_reaction_reconcile()
        task = self.manager._reaction_reconcile_task
        assert task is not None
        await self.manager.close()
        # cancel() only requests cancellation; let the loop deliver it.
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(task.cancelled())
