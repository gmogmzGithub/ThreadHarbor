"""Long-running-run watchdog: one operator alert per run that overstays.

Run DURATION used to be unmonitored — the lifecycle stream only fires on
created/finished, so a fix build that burned ~2h looping on a rejected git push
produced no signal until a human happened to notice.
"""

from __future__ import annotations

import asyncio
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from threadharbor import db
from threadharbor.bus import Bus
from threadharbor.config import Config, DEFAULT_CONFIG_PATH
from threadharbor.db import get_state
from threadharbor.runs import RunRecorder
from threadharbor.runtime import Runtime

from .test_manager import ALWAYS, ENV, FakeSlack, RecordingManager

ENG = "C0ENG"


class RunWatchdogTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        cfg.state_db = Path(self.tmp.name) / "state.sqlite"
        cfg.sessions_db = Path(self.tmp.name) / "sessions.sqlite"
        cfg.engineering_channel_id = ENG
        cfg.run_watchdog_alert_after_seconds = 18000.0  # 5h
        self.cfg = cfg
        self.conn = db.connect(cfg.state_db)
        db.init_schema(self.conn)
        self.slack = FakeSlack()
        self.rt = Runtime(cfg=cfg, conn=self.conn, bus=Bus(), slack=self.slack)  # type: ignore[arg-type]
        self.manager = RecordingManager(self.rt)

    async def asyncTearDown(self) -> None:
        await self.manager.close()
        self.conn.close()
        self.tmp.cleanup()

    def _running_run(self, *, hours_ago: float, role: str = "debugging") -> int:
        recorder = RunRecorder.create(
            self.conn, self.rt.bus, channel_id=ALWAYS, root_ts="900.0",
            role=role, model="stub", job={"kind": "debugging"}, input_summary="t",
        )
        recorder.started()
        started = (
            datetime.now(timezone.utc) - timedelta(hours=hours_ago)
        ).isoformat(timespec="seconds")
        self.conn.execute(
            "UPDATE agent_runs SET started_at = ? WHERE id = ?", (started, recorder.run_id)
        )
        self.conn.commit()
        return recorder.run_id

    async def test_overdue_run_alerts_engineering_once(self) -> None:
        run_id = self._running_run(hours_ago=6.0)
        self.assertEqual(await self.manager.check_long_running_runs(), 1)
        self.assertEqual(len(self.slack.posted), 1)
        post = self.slack.posted[0]
        self.assertEqual(post["channel"], ENG)
        self.assertIsNone(post["thread_ts"])  # top-level operator signal
        self.assertIn(f"run #{run_id}", post["text"])
        self.assertIn("debugging", post["text"])
        self.assertIn("6.0h", post["text"])
        self.assertTrue(get_state(self.conn, f"watchdog:alerted:{run_id}"))
        # Deduped: a second pass on the same still-running run stays quiet.
        self.assertEqual(await self.manager.check_long_running_runs(), 0)
        self.assertEqual(len(self.slack.posted), 1)

    async def test_healthy_long_build_is_not_flagged(self) -> None:
        # A real consortium build measured 3.7h; the threshold sits above it so
        # merely-slow builds never page anyone.
        self._running_run(hours_ago=3.7)
        self.assertEqual(await self.manager.check_long_running_runs(), 0)
        self.assertEqual(self.slack.posted, [])

    async def test_finished_runs_are_ignored(self) -> None:
        run_id = self._running_run(hours_ago=9.0)
        self.conn.execute(
            "UPDATE agent_runs SET status = 'succeeded' WHERE id = ?", (run_id,)
        )
        self.conn.commit()
        self.assertEqual(await self.manager.check_long_running_runs(), 0)

    async def test_unparseable_started_at_never_alerts(self) -> None:
        run_id = self._running_run(hours_ago=9.0)
        self.conn.execute(
            "UPDATE agent_runs SET started_at = 'not-a-date' WHERE id = ?", (run_id,)
        )
        self.conn.commit()
        self.assertEqual(await self.manager.check_long_running_runs(), 0)
        self.assertEqual(self.slack.posted, [])

    async def test_alert_still_posts_when_permalink_fails(self) -> None:
        async def boom(channel, ts):
            raise RuntimeError("slack down")

        self.slack.get_permalink = boom  # type: ignore[method-assign]
        self._running_run(hours_ago=7.0)
        self.assertEqual(await self.manager.check_long_running_runs(), 1)
        self.assertEqual(len(self.slack.posted), 1)

    async def test_no_engineering_channel_disables_the_check(self) -> None:
        self.cfg.engineering_channel_id = None
        self._running_run(hours_ago=9.0)
        self.assertEqual(await self.manager.check_long_running_runs(), 0)
        self.assertEqual(self.slack.posted, [])

    async def test_start_is_disabled_by_config_and_idempotent(self) -> None:
        self.cfg.run_watchdog_enabled = False
        self.manager.start_run_watchdog()
        self.assertIsNone(self.manager._run_watchdog_task)
        self.cfg.run_watchdog_enabled = True
        self.cfg.run_watchdog_interval_seconds = 0.01
        self.manager.start_run_watchdog()
        first = self.manager._run_watchdog_task
        self.assertIsNotNone(first)
        self.manager.start_run_watchdog()  # already armed: same task, no second loop
        self.assertIs(self.manager._run_watchdog_task, first)

    async def test_loop_survives_a_failing_tick(self) -> None:
        calls: list[int] = []

        async def boom() -> int:
            calls.append(1)
            raise RuntimeError("db gone")

        self.manager.check_long_running_runs = boom  # type: ignore[method-assign]
        self.cfg.run_watchdog_interval_seconds = 0.01
        self.cfg.run_watchdog_enabled = True
        self.manager.start_run_watchdog()
        await asyncio.sleep(0.06)
        task = self.manager._run_watchdog_task
        self.assertIsNotNone(task)
        self.assertFalse(task.done())  # a bad tick must not kill the loop
        self.assertGreaterEqual(len(calls), 2)  # and it keeps ticking

    async def test_cancellation_during_a_tick_propagates(self) -> None:
        # Shutdown must stop the loop even mid-check: CancelledError is
        # re-raised rather than swallowed by the transient handler.
        entered = asyncio.Event()

        async def slow() -> int:
            entered.set()
            await asyncio.sleep(10)
            return 0

        self.manager.check_long_running_runs = slow  # type: ignore[method-assign]
        self.cfg.run_watchdog_enabled = True
        self.cfg.run_watchdog_interval_seconds = 0.01
        self.manager.start_run_watchdog()
        await asyncio.wait_for(entered.wait(), timeout=1)
        task = self.manager._run_watchdog_task
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

    async def test_close_cancels_the_watchdog(self) -> None:
        self.cfg.run_watchdog_enabled = True
        self.cfg.run_watchdog_interval_seconds = 5.0
        self.manager.start_run_watchdog()
        task = self.manager._run_watchdog_task
        await self.manager.close()
        await asyncio.sleep(0)
        self.assertTrue(task.cancelled() or task.done())


if __name__ == "__main__":
    unittest.main()
