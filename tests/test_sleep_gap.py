"""Sleep-gap watchdog: a frozen process re-sweeps what Socket Mode missed.

Machine sleep/hibernate freezes the bot while Slack keeps moving, and a
Socket Mode reconnect replays nothing: the 2026-08-03 update reboots and the
2026-08-04 overnight power loss each left hours of messages in a void until
a manual restart. The watchdog turns that manual step into code.
"""

from __future__ import annotations

import asyncio
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from threadharbor import db
from threadharbor.bus import Bus
from threadharbor.config import Config, DEFAULT_CONFIG_PATH
from threadharbor.manager import IntakeService
from threadharbor.runtime import Runtime

from .test_manager import ENV, FakeSlack, RecordingManager


class SleepGapTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        cfg.state_db = Path(self.tmp.name) / "state.sqlite"
        cfg.sessions_db = Path(self.tmp.name) / "sessions.sqlite"
        cfg.sleep_gap_watchdog_enabled = True
        self.cfg = cfg
        self.conn = db.connect(cfg.state_db)
        db.init_schema(self.conn)
        self.rt = Runtime(cfg=cfg, conn=self.conn, bus=Bus(), slack=FakeSlack())  # type: ignore[arg-type]
        self.manager = RecordingManager(self.rt)
        self.intake = IntakeService(self.rt, self.manager)

    async def asyncTearDown(self) -> None:
        task = self.intake._sleep_gap_task
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        await self.manager.close()
        self.conn.close()
        self.tmp.cleanup()


class ArmingTests(SleepGapTestCase):
    async def test_arms_once_and_only_when_enabled(self) -> None:
        self.intake.start_sleep_gap_watchdog()
        first = self.intake._sleep_gap_task
        self.assertIsNotNone(first)
        self.intake.start_sleep_gap_watchdog()  # second arm is a no-op
        self.assertIs(self.intake._sleep_gap_task, first)

    async def test_disabled_config_never_arms(self) -> None:
        self.cfg.sleep_gap_watchdog_enabled = False
        self.intake.start_sleep_gap_watchdog()
        self.assertIsNone(self.intake._sleep_gap_task)


class LoopTests(SleepGapTestCase):
    @staticmethod
    def _clock(values: list[float]):
        """Injectable monotonic: scripted readings, then steady 60s ticks."""
        state = {"i": 0, "last": values[-1]}

        def monotonic() -> float:
            if state["i"] < len(values):
                value = values[state["i"]]
            else:
                state["last"] += 60.0
                value = state["last"]
            state["i"] += 1
            state["last"] = value
            return value

        return monotonic

    @staticmethod
    async def _yielding_tick() -> None:
        await asyncio.sleep(0)

    async def test_a_frozen_interval_triggers_the_sweep(self) -> None:
        swept = asyncio.Event()
        sweeps: list[int] = []

        async def fake_sweep(window_seconds):
            sweeps.append(window_seconds)
            swept.set()
            return {"C1": 2}

        queue = self.rt.bus.subscribe()

        # Readings: 0 (loop start), 60 (normal tick — no gap), then 30060
        # (tick after ~8.3h frozen), then steady ticks until cancelled.
        with patch.object(self.intake, "sweep_messages", side_effect=fake_sweep), \
             patch.object(self.intake, "_monotonic", new=self._clock([0.0, 60.0, 30060.0])), \
             patch.object(self.intake, "_tick_sleep", new=self._yielding_tick):
            task = asyncio.get_running_loop().create_task(self.intake._sleep_gap_loop())
            await asyncio.wait_for(swept.wait(), timeout=5)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        self.assertEqual(len(sweeps), 1)
        # The sweep window covers the freeze plus an hour of margin.
        self.assertGreaterEqual(sweeps[0], 29940 + 3600)
        gap_events = []
        while not queue.empty():
            event = queue.get_nowait()
            if event["topic"] == "sleepgap.swept":
                gap_events.append(event)
        self.assertEqual(len(gap_events), 1)
        self.assertEqual(gap_events[0]["counts"], {"C1": 2})

    async def test_cancellation_during_a_sweep_propagates(self) -> None:
        # Shutdown must be able to stop the loop even mid-sweep.
        sweeping = asyncio.Event()

        async def blocking_sweep(window_seconds):
            sweeping.set()
            await asyncio.Event().wait()  # parks until cancelled

        with patch.object(self.intake, "sweep_messages", side_effect=blocking_sweep), \
             patch.object(self.intake, "_monotonic", new=self._clock([0.0, 10000.0])), \
             patch.object(self.intake, "_tick_sleep", new=self._yielding_tick):
            task = asyncio.get_running_loop().create_task(self.intake._sleep_gap_loop())
            await asyncio.wait_for(sweeping.wait(), timeout=5)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

    async def test_a_failed_sweep_does_not_kill_the_loop(self) -> None:
        attempts: list[int] = []
        second = asyncio.Event()

        async def exploding_sweep(window_seconds):
            attempts.append(window_seconds)
            if len(attempts) == 2:
                second.set()
            raise RuntimeError("slack fetch blew up")

        with patch.object(self.intake, "sweep_messages", side_effect=exploding_sweep), \
             patch.object(self.intake, "_monotonic",
                          new=self._clock([0.0, 10000.0, 30000.0, 60000.0, 90000.0])), \
             patch.object(self.intake, "_tick_sleep", new=self._yielding_tick):
            task = asyncio.get_running_loop().create_task(self.intake._sleep_gap_loop())
            await asyncio.wait_for(second.wait(), timeout=5)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        self.assertGreaterEqual(len(attempts), 2)


if __name__ == "__main__":
    unittest.main()
