"""A conversation run that acts but tells nobody gets a delivery recovery.

Run 2984 booked a calendar meeting on the maintainer's order, wrote the confirmation
as its FINAL OUTPUT, and never called slack_reply — the humans saw nothing
("ThreadHarbor never responded to me lol", 2026-08-13). A succeeded initial/followup
run in a conversation role that neither replied nor closed out, yet produced
a final answer, re-dispatches once to deliver the outcome.
"""

from __future__ import annotations

import asyncio
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from threadharbor import db
from threadharbor.bus import Bus
from threadharbor.config import Config, DEFAULT_CONFIG_PATH
from threadharbor.convo import Conversation, insert_conversation
from threadharbor.manager import AgentManager, Job
from threadharbor.runtime import Runtime

from .test_manager import BOT, ENV, FakeSlack

MPIM = "G0GROUPDM9"
ROOT = "500.0"


class SilentFinishManager(AgentManager):
    """First execution finishes with output but no reply; recovery records."""

    def __init__(self, rt: Runtime) -> None:
        super().__init__(rt)
        self.executed: list[Job] = []
        self.reply_on_recovery = True

    async def _execute_job(self, job: Job, recorder) -> None:
        recorder.started()
        self.executed.append(job)
        if job.payload.get("_delivery_recovery") and self.reply_on_recovery:
            job.payload["_replied_this_run"] = True
        recorder.finished("succeeded", final_output="Booked: Friday 9:30, invite sent.")


async def _eventually(predicate, timeout: float = 2.0) -> bool:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.01)
    return predicate()


class DeliveryRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        cfg.state_db = Path(self.tmp.name) / "state.sqlite"
        cfg.sessions_db = Path(self.tmp.name) / "sessions.sqlite"
        cfg.local_dir = Path(self.tmp.name)
        cfg.worktrees_dir = Path(self.tmp.name) / "worktrees"
        self.conn = db.connect(cfg.state_db)
        db.init_schema(self.conn)
        self.rt = Runtime(cfg=cfg, conn=self.conn, bus=Bus(), slack=FakeSlack())  # type: ignore[arg-type]
        self.rt.bot_user_id = BOT
        self.manager = SilentFinishManager(self.rt)
        insert_conversation(self.conn, Conversation(
            channel_id=MPIM, root_ts=ROOT, root_text="schedule it",
            user_id="U0OWNER", kind="assistant", status="active",
            current_agent="assistant",
        ))

    async def asyncTearDown(self) -> None:
        await self.manager.close()
        self.conn.close()
        self.tmp.cleanup()

    async def test_silent_finish_dispatches_one_delivery_recovery(self) -> None:
        await self.manager._enqueue(Job("initial", MPIM, ROOT, {}))
        self.assertTrue(await _eventually(lambda: len(self.manager.executed) == 2))
        recovery = self.manager.executed[1]
        self.assertTrue(recovery.payload.get("_delivery_recovery"))
        self.assertIn("NEVER DELIVERED", recovery.payload.get("briefing", ""))
        self.assertIn("Booked: Friday 9:30", recovery.payload.get("briefing", ""))
        # The recovery replied, so the chain stops at exactly two executions.
        await asyncio.sleep(0.1)
        self.assertEqual(len(self.manager.executed), 2)

    async def test_recovery_never_loops_even_if_still_silent(self) -> None:
        self.manager.reply_on_recovery = False
        await self.manager._enqueue(Job("initial", MPIM, ROOT, {}))
        self.assertTrue(await _eventually(lambda: len(self.manager.executed) == 2))
        await asyncio.sleep(0.1)
        self.assertEqual(len(self.manager.executed), 2)  # one recovery, ever

    async def test_replied_and_closed_runs_are_left_alone(self) -> None:
        class RepliedManager(SilentFinishManager):
            async def _execute_job(self, job: Job, recorder) -> None:
                recorder.started()
                self.executed.append(job)
                job.payload["_replied_this_run"] = True
                recorder.finished("succeeded", final_output="answered in thread")

        manager = RepliedManager(self.rt)
        try:
            await manager._enqueue(Job("followup", MPIM, ROOT, {}))
            self.assertTrue(await _eventually(lambda: len(manager.executed) == 1))
            await asyncio.sleep(0.1)
            self.assertEqual(len(manager.executed), 1)
        finally:
            await manager.close()

    async def test_silent_closeout_is_a_legitimate_ending(self) -> None:
        class ClosedManager(SilentFinishManager):
            async def _execute_job(self, job: Job, recorder) -> None:
                recorder.started()
                self.executed.append(job)
                job.payload["_closed_out"] = True
                recorder.finished("succeeded", final_output="nothing needed; closed silently")

        manager = ClosedManager(self.rt)
        try:
            await manager._enqueue(Job("followup", MPIM, ROOT, {}))
            self.assertTrue(await _eventually(lambda: len(manager.executed) == 1))
            await asyncio.sleep(0.1)
            self.assertEqual(len(manager.executed), 1)
        finally:
            await manager.close()


class PayloadVisibilityTests(DeliveryRecoveryTests):
    """The tools mutate toolctx.job_payload; the guard reads job.payload.

    Those MUST be the same dict. A dict() copy at ToolCtx construction made
    every replying run look silent — a recovery twin re-posted after each
    real reply for a whole evening (the duplicate "Will do", 2026-08-13).
    """

    async def test_tool_payload_mutations_reach_the_guard(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import patch

        from threadharbor.runs import RunRecorder

        manager = AgentManager(self.rt)
        try:
            recorder = RunRecorder.create(
                self.rt.conn, self.rt.bus, channel_id=MPIM, root_ts=ROOT,
                role="assistant", model="stub", job={}, input_summary="t",
            )
            job = Job("followup", MPIM, ROOT, {"reply_ts": "502.0"})
            fake = SimpleNamespace(final_text="answered", final_output="answered",
                                   turns=1, input_tokens=1, output_tokens=1)

            async def backend(job_arg, role, conv, toolctx, rec, text, suffix):
                # What slack_reply does in production: mark the TOOLCTX payload.
                toolctx.job_payload["_replied_this_run"] = True
                return fake

            with patch.object(manager, "_execute_backend", new=backend):
                await manager._execute_job(job, recorder)
            self.assertTrue(job.payload.get("_replied_this_run"))
            runs_before = self.conn.execute(
                "SELECT COUNT(*) FROM agent_runs").fetchone()[0]
            await manager._redispatch_unreplied_conversation(job, recorder)
            runs_after = self.conn.execute(
                "SELECT COUNT(*) FROM agent_runs").fetchone()[0]
            self.assertEqual(runs_before, runs_after)  # no recovery twin
        finally:
            await manager.close()

    async def test_reply_timestamp_during_run_blocks_recovery(self) -> None:
        # Even with the payload flags lost, the conversation's own record of
        # an ThreadHarbor reply during the run's lifetime vetoes the recovery.
        import time

        from threadharbor.convo import get_conversation, update_conversation

        conv = get_conversation(self.conn, MPIM, ROOT)
        update_conversation(
            self.conn, conv, last_threadharbor_reply_ts=str(time.time() + 60.0)
        )
        await self.manager._enqueue(Job("initial", MPIM, ROOT, {}))
        self.assertTrue(await _eventually(lambda: len(self.manager.executed) == 1))
        await asyncio.sleep(0.1)
        self.assertEqual(len(self.manager.executed), 1)  # no recovery

    async def test_stale_reply_timestamp_still_recovers(self) -> None:
        # An old ThreadHarbor reply (before this run) proves nothing — recover.
        from threadharbor.convo import get_conversation, update_conversation

        conv = get_conversation(self.conn, MPIM, ROOT)
        update_conversation(self.conn, conv, last_threadharbor_reply_ts="1.0")
        await self.manager._enqueue(Job("initial", MPIM, ROOT, {}))
        self.assertTrue(await _eventually(lambda: len(self.manager.executed) == 2))
        self.assertTrue(self.manager.executed[1].payload.get("_delivery_recovery"))


class DeliveryRecoveryEdgeTests(DeliveryRecoveryTests):
    async def test_non_conversation_roles_are_exempt(self) -> None:
        from threadharbor.convo import get_conversation, update_conversation

        conv = get_conversation(self.conn, MPIM, ROOT)
        update_conversation(self.conn, conv, current_agent="classifier")
        await self.manager._enqueue(Job("followup", MPIM, ROOT, {}))
        self.assertTrue(await _eventually(lambda: len(self.manager.executed) == 1))
        await asyncio.sleep(0.1)
        self.assertEqual(len(self.manager.executed), 1)  # no recovery for classifier

    async def test_recovery_briefing_reaches_the_followup_input(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch

        from threadharbor.runs import RunRecorder

        manager = AgentManager(self.rt)
        try:
            recorder = RunRecorder.create(
                self.rt.conn, self.rt.bus, channel_id=MPIM, root_ts=ROOT,
                role="assistant", model="stub", job={}, input_summary="t",
            )
            job = Job("followup", MPIM, ROOT, {
                "reply_ts": "501.0", "briefing": "NEVER DELIVERED — post the outcome now.",
                "_delivery_recovery": True,
            })
            fake = SimpleNamespace(final_text="ok", final_output="ok", turns=1,
                                   input_tokens=1, output_tokens=1)
            with patch.object(manager, "_execute_backend", new=AsyncMock(return_value=fake)):
                await manager._execute_job(job, recorder)
            recorded = self.conn.execute(
                "SELECT payload FROM agent_events WHERE run_id = ? AND kind = 'user_input'",
                (recorder.run_id,),
            ).fetchone()["payload"]
            self.assertIn("Recovery briefing:", recorded)
            self.assertIn("NEVER DELIVERED", recorded)
        finally:
            await manager.close()


if __name__ == "__main__":
    unittest.main()
