"""Failed substantive runs retry once immediately; a second death speaks up."""

from __future__ import annotations

import asyncio
import unittest
from tempfile import TemporaryDirectory
from unittest.mock import patch

from threadharbor import db
from threadharbor.convo import Conversation, insert_conversation
from threadharbor.manager import AgentManager, Job
from threadharbor.runs import RunRecorder

from .test_manager import ALWAYS
from .test_manager_coverage import _make_rt


class AutoRetryTests(unittest.IsolatedAsyncioTestCase):
    async def test_worker_retries_once_then_posts_honest_note(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            mgr.auto_retry_enabled = True
            insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="1.0", root_text="broken", status="active",
                current_agent="support",
            ))

            async def exploding_backend(job, role, conv, toolctx, recorder, input_text, session_suffix):
                raise RuntimeError("Reached maximum number of turns (300)")

            with patch.object(mgr, "_execute_backend", side_effect=exploding_backend):
                await mgr._enqueue(Job(
                    "followup", ALWAYS, "1.0",
                    {"reply_ts": "2.0", "reply_user": "U1", "reply_text": "go"},
                ))
                for _ in range(100):
                    await asyncio.sleep(0.02)
                    runs = rt.conn.execute(
                        "SELECT COUNT(*) FROM agent_runs WHERE status = 'failed'"
                    ).fetchone()[0]
                    if runs >= 2 and slack.posted:
                        break
            failed = rt.conn.execute(
                "SELECT COUNT(*) FROM agent_runs WHERE status = 'failed'"
            ).fetchone()[0]
            self.assertEqual(failed, 2)  # original + exactly one retry, no loop
            # Nothing lands in the thread the run was working — the operator is
            # told instead. The canned apology that used to go here was broadcast
            # into #integration-users on 2026-07-30 when its parent was deleted.
            self.assertEqual([p for p in slack.posted if p["channel"] == ALWAYS], [])
            notes = [p for p in slack.posted if "needs a human look" in p["text"]]
            self.assertEqual(len(notes), 1)
            self.assertIsNone(notes[0].get("thread_ts"))
            await mgr.close()
            rt.conn.close()

    async def test_retry_payload_marks_recovery(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            mgr.auto_retry_enabled = True
            enqueued: list[Job] = []

            async def capture(job):
                enqueued.append(job)

            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="1.0",
                role="support", model="stub", job={"kind": "followup"}, input_summary="t",
            )
            with patch.object(mgr, "_enqueue", side_effect=capture):
                await mgr._handle_run_failure(
                    Job("followup", ALWAYS, "1.0", {"reply_ts": "2.0"}), recorder
                )
            self.assertEqual(len(enqueued), 1)
            self.assertTrue(enqueued[0].payload["_auto_retry"])
            self.assertTrue(enqueued[0].payload["recovery"])
            self.assertEqual(enqueued[0].payload["reply_ts"], "2.0")
            await mgr.close()
            rt.conn.close()

    async def test_deleted_thread_closes_instead_of_retrying(self) -> None:
        # A deleted "Agent Builder" post in power-users burned four runs across
        # two restarts on 2026-07-30: the retry fails identically and catch-up
        # re-dispatches it forever.
        from threadharbor.convo import STATUS_CLOSED, get_conversation, insert_conversation
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            mgr.auto_retry_enabled = True
            insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="7.0", root_text="Agent Builder",
                status="triaging",
            ))
            enqueued: list[Job] = []

            async def capture(job):
                enqueued.append(job)

            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="7.0",
                role="support", model="stub", job={"kind": "initial"}, input_summary="t",
            )
            rt.conn.execute(
                "UPDATE agent_runs SET status='failed', error=? WHERE id=?",
                ("SlackIOError: Slack API error for conversations.replies: "
                 "thread_not_found", recorder.run_id),
            )
            rt.conn.commit()
            with patch.object(mgr, "_enqueue", side_effect=capture):
                await mgr._handle_run_failure(Job("initial", ALWAYS, "7.0", {}), recorder)
            self.assertEqual(enqueued, [])
            conv = get_conversation(rt.conn, ALWAYS, "7.0")
            self.assertEqual(conv.status, STATUS_CLOSED)
            await mgr.close()
            rt.conn.close()

    async def test_capacity_failure_backs_off_before_retrying(self) -> None:
        # Runs 2173/2174 died 529 one SECOND apart on 2026-07-30: the instant
        # retry landed in the same dip, burned the single attempt, and left a
        # blocked reporter with nothing. Capacity errors must wait.
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            mgr.auto_retry_enabled = True
            mgr._CAPACITY_RETRY_DELAY_SECONDS = 0.01
            enqueued: list[Job] = []

            async def capture(job):
                enqueued.append(job)

            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="1.0",
                role="triage", model="stub", job={"kind": "followup"}, input_summary="t",
            )
            rt.conn.execute(
                "UPDATE agent_runs SET status='failed', error=? WHERE id=?",
                ("RuntimeError: API Error: Repeated 529 Overloaded errors. The API is "
                 "at capacity", recorder.run_id),
            )
            rt.conn.commit()
            with patch.object(mgr, "_enqueue", side_effect=capture):
                await mgr._handle_run_failure(
                    Job("followup", ALWAYS, "1.0", {}), recorder
                )
                # nothing yet — the point is that it does NOT retry immediately
                self.assertEqual(enqueued, [])
                self.assertEqual(len(mgr._capacity_retries), 1)
                await asyncio.sleep(0.05)
            self.assertEqual(len(enqueued), 1)
            self.assertTrue(enqueued[0].payload["_auto_retry"])
            # the task cleans itself out of the set when done
            self.assertEqual(len(mgr._capacity_retries), 0)
            await mgr.close()
            rt.conn.close()

    async def test_close_cancels_a_pending_capacity_retry(self) -> None:
        # A shutdown mid-backoff must not leave the task dangling; catch-up
        # recovers the thread instead.
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            task = asyncio.create_task(
                mgr._retry_after_delay(Job("followup", ALWAYS, "1.0", {}), 30)
            )
            mgr._capacity_retries.add(task)
            await asyncio.sleep(0)
            await mgr.close()
            # cancel() only takes effect once the loop runs again
            await asyncio.sleep(0)
            self.assertTrue(task.cancelled() or task.done())
            rt.conn.close()

    async def test_capacity_backoff_survives_a_failing_enqueue_and_shutdown(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            # a lost retry must never take the bus down with it
            with patch.object(mgr, "_enqueue", side_effect=RuntimeError("queue gone")):
                await mgr._retry_after_delay(Job("followup", ALWAYS, "1.0", {}), 0.0)
            # cancelling mid-sleep propagates so shutdown stays prompt
            task = asyncio.create_task(
                mgr._retry_after_delay(Job("followup", ALWAYS, "1.0", {}), 5)
            )
            await asyncio.sleep(0)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            await mgr.close()
            rt.conn.close()

    async def test_connectivity_failure_parks_instead_of_retrying(self) -> None:
        # A git-dependent run that died against an unreachable host must not
        # burn its one retry (it fails again in a second) — park it for the
        # recovery hook and tell the thread once, calmly.
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            mgr.auto_retry_enabled = True
            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="1.0",
                role="debugging", model="stub", job={"kind": "debugging"}, input_summary="t",
            )
            rt.conn.execute(
                "UPDATE agent_runs SET status='failed', error=? WHERE id=?",
                ("RuntimeError: git fetch origin failed: kex_exchange_identification: "
                 "read: Connection reset by peer", recorder.run_id),
            )
            rt.conn.commit()
            enqueued: list[Job] = []

            async def capture(job):
                enqueued.append(job)

            with patch.object(mgr, "_enqueue", side_effect=capture):
                await mgr._handle_run_failure(
                    Job("debugging", ALWAYS, "1.0", {"jira_key": "ISSUE-9"}), recorder
                )
            self.assertEqual(enqueued, [])  # no doomed instant retry
            # Told once — to the operator, not into the reporter's thread.
            self.assertEqual(len(slack.posted), 1)
            self.assertNotEqual(slack.posted[0]["channel"], ALWAYS)
            self.assertNotIn("temporary problem", slack.posted[0]["text"])
            await mgr.close()
            rt.conn.close()

    async def test_connectivity_failure_on_the_retry_stays_quiet(self) -> None:
        # The first failure already posted the note; the parked retry's own
        # death must not double-post.
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            mgr.auto_retry_enabled = True
            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="1.0",
                role="debugging", model="stub", job={"kind": "debugging"}, input_summary="t",
            )
            rt.conn.execute(
                "UPDATE agent_runs SET status='failed', error='403 Forbidden edge block' "
                "WHERE id=?", (recorder.run_id,),
            )
            rt.conn.commit()
            await mgr._handle_run_failure(
                Job("debugging", ALWAYS, "1.0", {"_auto_retry": True}), recorder
            )
            self.assertEqual(slack.posted, [])
            await mgr.close()
            rt.conn.close()

    async def test_non_connectivity_debugging_failure_still_retries(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            mgr.auto_retry_enabled = True
            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="1.0",
                role="debugging", model="stub", job={"kind": "debugging"}, input_summary="t",
            )
            rt.conn.execute(
                "UPDATE agent_runs SET status='failed', error='Reached maximum number of turns' "
                "WHERE id=?", (recorder.run_id,),
            )
            rt.conn.commit()
            enqueued: list[Job] = []

            async def capture(job):
                enqueued.append(job)

            with patch.object(mgr, "_enqueue", side_effect=capture):
                await mgr._handle_run_failure(
                    Job("debugging", ALWAYS, "1.0", {}), recorder
                )
            self.assertEqual(len(enqueued), 1)
            self.assertTrue(enqueued[0].payload["_auto_retry"])
            await mgr.close()
            rt.conn.close()

    async def test_non_retryable_kind_does_nothing(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            mgr.auto_retry_enabled = True
            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="1.0",
                role="classifier", model="stub", job={"kind": "classify"}, input_summary="t",
            )
            enqueued: list[Job] = []

            async def capture(job):
                enqueued.append(job)

            with patch.object(mgr, "_enqueue", side_effect=capture):
                await mgr._handle_run_failure(Job("classify", ALWAYS, "1.0", {}), recorder)
            self.assertEqual(enqueued, [])
            self.assertEqual(slack.posted, [])
            await mgr.close()
            rt.conn.close()

    async def test_retry_enqueue_failure_is_swallowed(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            mgr.auto_retry_enabled = True
            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="1.0",
                role="support", model="stub", job={"kind": "followup"}, input_summary="t",
            )
            with patch.object(mgr, "_enqueue", side_effect=RuntimeError("db locked")):
                await mgr._handle_run_failure(Job("followup", ALWAYS, "1.0", {}), recorder)
            # No raise, no note (first failure path).
            self.assertEqual(slack.posted, [])
            await mgr.close()
            rt.conn.close()

    async def test_note_post_failure_is_swallowed(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            mgr.auto_retry_enabled = True
            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="1.0",
                role="support", model="stub", job={"kind": "followup"}, input_summary="t",
            )

            async def broken_post(channel, text, *, thread_ts=None):
                raise RuntimeError("slack down")

            slack.post_message = broken_post  # type: ignore[method-assign]
            await mgr._handle_run_failure(
                Job("followup", ALWAYS, "1.0", {"_auto_retry": True}), recorder
            )  # must not raise
            await mgr.close()
            rt.conn.close()


class ShutdownInterruptRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def _catchup_with_latest(self, status: str, error: str) -> list:
        from threadharbor.convo import Conversation, insert_conversation
        from threadharbor.manager import IntakeService
        from threadharbor.runs import RunRecorder

        from .test_manager import RecordingManager

        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            rt.cfg.bootstrap_window_seconds = 0
            manager = RecordingManager(rt)
            intake = IntakeService(rt, manager)
            insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="1.0", root_text="bug", status="active",
                current_agent="support",
            ))
            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="1.0",
                role="support", model="stub", job={"kind": "initial"}, input_summary="t",
            )
            rt.conn.execute(
                "UPDATE agent_runs SET status = ?, error = ? WHERE id = ?",
                (status, error, recorder.run_id),
            )
            rt.conn.commit()
            await intake.catch_up()
            for _ in range(50):
                await asyncio.sleep(0.01)
                if manager.executed:
                    break
            executed = list(manager.executed)
            await manager.close()
            rt.conn.close()
            return executed

    async def test_shutdown_interrupted_run_is_retried(self) -> None:
        executed = await self._catchup_with_latest("cancelled", "interrupted by shutdown")
        self.assertEqual(len(executed), 1)
        self.assertTrue(executed[0].payload.get("recovery"))

    async def test_deliberate_cancel_stays_cancelled(self) -> None:
        executed = await self._catchup_with_latest("cancelled", "cancelled by operator")
        self.assertEqual(executed, [])


class DeadFixRunRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def _catchup_with_investigation(
        self, run_status: str, error: str, inv_thread: bool = False,
        created_at_override: str | None = None,
    ) -> list:
        import json as _json

        from threadharbor.convo import Conversation, insert_conversation
        from threadharbor.manager import IntakeService
        from threadharbor.runs import RunRecorder

        from .test_manager import RecordingManager

        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            rt.cfg.bootstrap_window_seconds = 0
            manager = RecordingManager(rt)
            intake = IntakeService(rt, manager)
            insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="1.0", root_text="bug", status="active",
                current_agent="incident",
            ))
            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="1.0", role="debugging",
                model="stub",
                job={"kind": "debugging", "channel_id": ALWAYS, "root_ts": "1.0",
                     "payload": {"jira_key": "ISSUE-9", "file_id": "F9",
                                 "evidence_summary": "e", "problem_summary": "p"}},
                input_summary="t",
            )
            rt.conn.execute(
                "UPDATE agent_runs SET status = ?, error = ? WHERE id = ?",
                (run_status, error, recorder.run_id),
            )
            # A later successful conversational run masks the conversation-level retry.
            later = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="1.0", role="incident",
                model="stub", job={"kind": "followup"}, input_summary="t",
            )
            rt.conn.execute("UPDATE agent_runs SET status = 'succeeded' WHERE id = ?", (later.run_id,))
            inv_cols = ("C0ENG", "900.0") if inv_thread else (None, None)
            rt.conn.execute(
                "INSERT INTO debug_investigations (channel_id, root_ts, file_id, source_path, "
                "jira_issue_key, status, run_id, investigation_channel_id, "
                "investigation_root_ts, created_at, updated_at) "
                "VALUES (?, '1.0', 'F9', '', 'ISSUE-9', 'fix_running', ?, ?, ?, ?, ?)",
                (ALWAYS, recorder.run_id, *inv_cols,
                 created_at_override or db.utcnow(), db.utcnow()),
            )
            rt.conn.commit()
            await intake.catch_up()
            for _ in range(50):
                await asyncio.sleep(0.01)
                if manager.executed:
                    break
            executed = list(manager.executed)
            row = rt.conn.execute(
                "SELECT status FROM debug_investigations WHERE file_id = 'F9'"
            ).fetchone()
            executed.append(row["status"])
            await manager.close()
            rt.conn.close()
            return executed

    async def test_dead_fix_run_redispatches_from_its_own_job(self) -> None:
        result = await self._catchup_with_investigation("failed", "boom")
        jobs = [j for j in result[:-1]]
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].kind, "debugging")
        self.assertEqual(jobs[0].payload["jira_key"], "ISSUE-9")
        self.assertTrue(jobs[0].payload["recovery"])
        self.assertNotEqual(result[-1], "fix_running")  # row reset for the new run

    async def test_no_ticket_build_is_resurrectable(self) -> None:
        # No-ticket operator DM builds have an empty jira_key but a real
        # evidence bundle (file_id); they must still be recoverable.
        from threadharbor.convo import Conversation, insert_conversation
        from threadharbor.manager import IntakeService
        from threadharbor.runs import RunRecorder

        from .test_manager import RecordingManager

        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            rt.cfg.bootstrap_window_seconds = 0
            manager = RecordingManager(rt)
            intake = IntakeService(rt, manager)
            insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="1.0", root_text="build gpt-5.6", status="active",
                current_agent="engineering",
            ))
            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="1.0", role="debugging",
                model="stub",
                job={"kind": "debugging", "channel_id": ALWAYS, "root_ts": "1.0",
                     "payload": {"jira_key": "", "file_id": "evidence-1.0",
                                 "evidence_summary": "add GPT-5.6 models", "problem_summary": ""}},
                input_summary="t",
            )
            rt.conn.execute(
                "UPDATE agent_runs SET status = 'failed', error = 'branch name' WHERE id = ?",
                (recorder.run_id,),
            )
            # A later successful run masks the conversation-level retry, so only
            # resurrect_dead_fixes fires (mirrors _catchup_with_investigation).
            later = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="1.0", role="engineering",
                model="stub", job={"kind": "followup"}, input_summary="t",
            )
            rt.conn.execute("UPDATE agent_runs SET status = 'succeeded' WHERE id = ?", (later.run_id,))
            rt.conn.execute(
                "INSERT INTO debug_investigations (channel_id, root_ts, file_id, source_path, "
                "jira_issue_key, status, run_id, created_at, updated_at) "
                "VALUES (?, '1.0', 'evidence-1.0', '', '', 'fix_running', ?, ?, ?)",
                (ALWAYS, recorder.run_id, db.utcnow(), db.utcnow()),
            )
            rt.conn.commit()
            await intake.catch_up()
            for _ in range(50):
                await asyncio.sleep(0.01)
                if manager.executed:
                    break
            jobs = list(manager.executed)
            self.assertEqual(len(jobs), 1)
            self.assertEqual(jobs[0].kind, "debugging")
            self.assertTrue(jobs[0].payload["recovery"])
            self.assertEqual(jobs[0].payload["file_id"], "evidence-1.0")
            await manager.close()
            rt.conn.close()

    async def test_resurrection_carries_investigation_thread_coords(self) -> None:
        # The dead run's payload was snapshotted before its investigation
        # thread existed; the revived run must still know both threads or its
        # statuses/updates only reach the reporter.
        result = await self._catchup_with_investigation("failed", "boom", inv_thread=True)
        job = result[0]
        self.assertEqual(job.payload["investigation_channel_id"], "C0ENG")
        self.assertEqual(job.payload["investigation_root_ts"], "900.0")
        # The reporter's whole-run clock survives the restart.
        self.assertGreater(float(job.payload["investigation_started_at"]), 0)

    async def test_resurrection_with_bogus_row_timestamp_gets_fresh_clock(self) -> None:
        result = await self._catchup_with_investigation(
            "failed", "boom", created_at_override="garbage")
        job = result[0]
        self.assertNotIn("investigation_started_at", job.payload)

    async def test_deliberately_cancelled_fix_stays_parked(self) -> None:
        result = await self._catchup_with_investigation("cancelled", "cancelled by operator")
        self.assertEqual(result[:-1], [])
        self.assertEqual(result[-1], "fix_running")

    async def test_corrupt_or_payloadless_job_is_skipped(self) -> None:
        from threadharbor.convo import Conversation, insert_conversation
        from threadharbor.manager import IntakeService
        from threadharbor.runs import RunRecorder

        from .test_manager import RecordingManager

        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            rt.cfg.bootstrap_window_seconds = 0
            manager = RecordingManager(rt)
            intake = IntakeService(rt, manager)
            insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="1.0", root_text="bug", status="active",
                current_agent="incident",
            ))
            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="1.0", role="debugging",
                model="stub", job={"kind": "debugging"}, input_summary="t",
            )
            rt.conn.execute(
                "UPDATE agent_runs SET status = 'failed', error = 'x', job_json = '{broken' "
                "WHERE id = ?",
                (recorder.run_id,),
            )
            later = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="1.0", role="incident",
                model="stub", job={"kind": "followup"}, input_summary="t",
            )
            rt.conn.execute("UPDATE agent_runs SET status = 'succeeded' WHERE id = ?", (later.run_id,))
            rt.conn.execute(
                "INSERT INTO debug_investigations (channel_id, root_ts, file_id, source_path, "
                "jira_issue_key, status, run_id, created_at, updated_at) "
                "VALUES (?, '1.0', 'F9', '', 'ISSUE-9', 'fix_running', ?, ?, ?)",
                (ALWAYS, recorder.run_id, db.utcnow(), db.utcnow()),
            )
            rt.conn.commit()
            await intake.catch_up()
            await asyncio.sleep(0.05)
            self.assertEqual(manager.executed, [])  # unrecoverable: skipped, not crashed
            await manager.close()
            rt.conn.close()


if __name__ == "__main__":
    unittest.main()
