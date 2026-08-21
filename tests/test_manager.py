"""Manager/intake behavior with a fake Slack layer (no network, no LLM)."""

from __future__ import annotations

import asyncio
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from threadharbor import db
from threadharbor.agents.registry import TriageDecision
from threadharbor.bus import Bus
from threadharbor.config import Config, DEFAULT_CONFIG_PATH
from threadharbor.convo import get_conversation
from threadharbor.events import Inbound
from threadharbor.manager import AgentManager, IntakeService, Job
from threadharbor.runs import RunRecorder
from threadharbor.runtime import Runtime

ENV = {
    "SLACK_BOT_TOKEN": "xoxb-test-not-real",
    "SUPPORT_ENGINEERING_CHANNEL_ID": "C0ENG",
    # Real scheduled tasks would make catch_up tests fire wall-clock sweeps
    # inside the grace window; scheduler tests arm tasks explicitly.
    "THREADHARBOR_DISABLE_SCHEDULED_TASKS": "1",
}
ALWAYS = "C000TMP"
AGENTIC = "C000BUG"
BOT = "U0BOT"


class FakeSlack:
    def __init__(self) -> None:
        self.posted: list[dict] = []
        self.reactions: list[dict] = []
        self.threads: dict[tuple[str, str], list[dict]] = {}
        self.ims: list[dict] = []
        self.history: dict[str, list[dict]] = {}

    async def bot_user_id(self) -> str:
        return BOT

    async def auth_test(self) -> dict:
        return {"user_id": BOT, "team": "test"}

    async def post_message(self, channel, text, *, thread_ts=None) -> str:
        self.posted.append({"channel": channel, "text": text, "thread_ts": thread_ts})
        return f"{len(self.posted)}.000000"

    async def add_reaction(self, channel, ts, name) -> None:
        self.reactions.append({"channel": channel, "ts": ts, "name": name})

    async def get_permalink(self, channel, ts) -> str:
        return f"https://example.slack.com/archives/{channel}/p{ts.replace('.', '')}"

    async def fetch_thread(self, channel, root_ts) -> list[dict]:
        return self.threads.get((channel, root_ts), [{"ts": root_ts, "user": "U0USER", "text": "root"}])

    async def fetch_history(self, channel, *, oldest=None, limit=200) -> list[dict]:
        return self.history.get(channel, [])

    async def list_member_channels(self) -> list[dict]:
        return []

    async def list_group_dm_channels(self) -> list[dict]:
        return []

    async def list_im_channels(self) -> list[dict]:
        return list(self.ims)

    async def user_identity(self, user_id) -> dict:
        return {"user_id": user_id, "name": "Test User", "ldap": "tuser"}

    async def download_file(self, file_obj, channel_id, root_ts) -> Path:
        raise RuntimeError("no files in tests")

    async def close(self) -> None:
        pass


class RecordingManager(AgentManager):
    """AgentManager with agent execution stubbed out."""

    def __init__(self, rt: Runtime) -> None:
        super().__init__(rt)
        self.executed: list[Job] = []

    async def _execute_job(self, job: Job, recorder: RunRecorder) -> None:
        recorder.started()
        self.executed.append(job)
        # The stub "replied": without this every succeeded conversation run
        # would trip the delivery-recovery guard and skew count assertions.
        job.payload["_replied_this_run"] = True
        recorder.finished("succeeded", final_output="stub")


class ManagerTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        cfg.state_db = Path(self.tmp.name) / "state.sqlite"
        cfg.sessions_db = Path(self.tmp.name) / "sessions.sqlite"
        # NEVER leave these at the repo defaults: a catch_up-driven test once
        # pruned the LIVE .local/worktrees against the empty test DB.
        cfg.local_dir = Path(self.tmp.name)
        cfg.worktrees_dir = Path(self.tmp.name) / "worktrees"
        conn = db.connect(cfg.state_db)
        db.init_schema(conn)
        self.slack = FakeSlack()
        self.rt = Runtime(cfg=cfg, conn=conn, bus=Bus(), slack=self.slack)  # type: ignore[arg-type]
        self.rt.bot_user_id = BOT
        self.manager = RecordingManager(self.rt)
        self.intake = IntakeService(self.rt, self.manager)

    async def asyncTearDown(self) -> None:
        await self.manager.close()
        self.rt.conn.close()
        self.tmp.cleanup()

    async def drain(self) -> None:
        for _ in range(50):
            await asyncio.sleep(0.01)
            if not self.manager.running and all(q.empty() for q in self.manager._queues.values()):
                return

    def inbound(self, channel: str, ts: str, *, text="help me", user="U0USER", thread_ts=None) -> Inbound:
        event = {"type": "message", "channel": channel, "ts": ts, "text": text, "user": user}
        if thread_ts:
            event["thread_ts"] = thread_ts
        return Inbound.from_slack_event(event)

    async def test_top_level_always_channel_creates_conversation_and_run(self) -> None:
        await self.intake.handle(self.inbound(ALWAYS, "100.0"))
        await self.drain()
        conv = get_conversation(self.rt.conn, ALWAYS, "100.0")
        self.assertIsNotNone(conv)
        self.assertEqual(conv.status, "active")
        self.assertEqual(conv.user_ldap, "tuser")
        self.assertTrue(conv.title.endswith("tuser - Help Me") or "tuser" in conv.title)
        self.assertEqual([job.kind for job in self.manager.executed], ["initial"])
        run = self.rt.conn.execute("SELECT * FROM agent_runs").fetchone()
        self.assertEqual(run["status"], "succeeded")
        self.assertEqual(run["role"], "receptionist")  # first agent in the pipeline
        self.assertEqual(conv.current_agent, "receptionist")

    async def test_duplicate_events_deduped(self) -> None:
        await self.intake.handle(self.inbound(ALWAYS, "101.0"))
        await self.intake.handle(self.inbound(ALWAYS, "101.0"))
        await self.drain()
        self.assertEqual(len(self.manager.executed), 1)

    async def test_agentic_channel_goes_to_classifier(self) -> None:
        await self.intake.handle(self.inbound(AGENTIC, "102.0"))
        await self.drain()
        self.assertEqual([job.kind for job in self.manager.executed], ["classify"])
        conv = get_conversation(self.rt.conn, AGENTIC, "102.0")
        self.assertEqual(conv.status, "triaging")

    async def test_followups_coalesce(self) -> None:
        await self.intake.handle(self.inbound(ALWAYS, "103.0"))
        await self.drain()
        self.manager.pause()
        await self.intake.handle(self.inbound(ALWAYS, "103.1", thread_ts="103.0", text="reply 1"))
        await self.intake.handle(self.inbound(ALWAYS, "103.2", thread_ts="103.0", text="reply 2"))
        self.manager.resume()
        await self.drain()
        kinds = [job.kind for job in self.manager.executed]
        self.assertEqual(kinds.count("followup"), 1, kinds)
        conv = get_conversation(self.rt.conn, ALWAYS, "103.0")
        self.assertEqual(conv.last_user_reply_ts, "103.2")

    async def test_db_cancelled_queued_run_never_executes(self) -> None:
        # Operator cancels are authoritative: a queued run once executed
        # anyway and posted into a thread the humans had closed.
        self.manager.pause()
        await self.intake.handle(self.inbound(ALWAYS, "800.0"))
        run = self.rt.conn.execute(
            "SELECT id FROM agent_runs ORDER BY id DESC LIMIT 1"
        ).fetchone()
        self.rt.conn.execute(
            "UPDATE agent_runs SET status='cancelled', error='cancelled by operator' "
            "WHERE id = ?", (run["id"],),
        )
        self.rt.conn.commit()
        self.manager.resume()
        await self.drain()
        self.assertEqual(self.manager.executed, [])  # never ran
        row = self.rt.conn.execute(
            "SELECT status FROM agent_runs WHERE id = ?", (run["id"],)
        ).fetchone()
        self.assertEqual(row["status"], "cancelled")

    async def test_language_never_flips_automatically(self) -> None:
        # Language is an agentic decision (set_thread_language) — no
        # heuristic may flip a thread (a quoted Japanese filename once turned
        # an English thread Japanese).
        await self.intake.handle(self.inbound(ALWAYS, "104.0", text="日本語のルートメッセージです。よろしくお願いします。"))
        await self.drain()
        self.assertEqual(get_conversation(self.rt.conn, ALWAYS, "104.0").language, "en")
        await self.intake.handle(
            self.inbound(ALWAYS, "104.1", thread_ts="104.0", text="ありがとうございます")
        )
        await self.drain()
        self.assertEqual(get_conversation(self.rt.conn, ALWAYS, "104.0").language, "en")

    async def test_classifier_decision_support_starts_agent(self) -> None:
        await self.intake.handle(self.inbound(AGENTIC, "105.0"))
        await self.drain()
        conv = get_conversation(self.rt.conn, AGENTIC, "105.0")
        recorder = RunRecorder.create(
            self.rt.conn, self.rt.bus, channel_id=AGENTIC, root_ts="105.0",
            role="classifier", model="stub", job={}, input_summary="test",
        )
        decision = TriageDecision(decision="support", confidence=0.9, reason="user needs help")
        await self.manager._apply_classifier_decision(conv, decision, recorder)
        await self.drain()
        conv = get_conversation(self.rt.conn, AGENTIC, "105.0")
        self.assertEqual((conv.kind, conv.status), ("support", "active"))
        kinds = [job.kind for job in self.manager.executed]
        self.assertIn("initial", kinds)

    async def test_classifier_decision_ignore(self) -> None:
        await self.intake.handle(self.inbound(AGENTIC, "106.0"))
        await self.drain()
        conv = get_conversation(self.rt.conn, AGENTIC, "106.0")
        recorder = RunRecorder.create(
            self.rt.conn, self.rt.bus, channel_id=AGENTIC, root_ts="106.0",
            role="classifier", model="stub", job={}, input_summary="test",
        )
        decision = TriageDecision(decision="ignore", confidence=0.99, reason="chatter")
        await self.manager._apply_classifier_decision(conv, decision, recorder)
        conv = get_conversation(self.rt.conn, AGENTIC, "106.0")
        self.assertEqual(conv.status, "ignored")
        row = self.rt.conn.execute(
            "SELECT decision FROM triage_decisions WHERE channel_id = ? AND root_ts = ?",
            (AGENTIC, "106.0"),
        ).fetchone()
        self.assertEqual(row["decision"], "ignore")

    async def test_classifier_self_improvement_requires_approval(self) -> None:
        await self.intake.handle(self.inbound(AGENTIC, "107.0", text="threadharbor should be nicer"))
        await self.drain()
        conv = get_conversation(self.rt.conn, AGENTIC, "107.0")
        recorder = RunRecorder.create(
            self.rt.conn, self.rt.bus, channel_id=AGENTIC, root_ts="107.0",
            role="classifier", model="stub", job={}, input_summary="test",
        )
        decision = TriageDecision(
            decision="self_improvement", confidence=0.9, reason="feedback about threadharbor",
            approval_summary="Make ThreadHarbor nicer", approval_plan="Adjust tone guidance",
        )
        await self.manager._apply_classifier_decision(conv, decision, recorder)
        await self.drain()
        row = self.rt.conn.execute("SELECT * FROM self_improvement_requests").fetchone()
        self.assertEqual(row["approval_status"], "pending")
        self.assertEqual(len(self.slack.posted), 1)
        self.assertIn("self-improvement request", self.slack.posted[0]["text"])
        self.assertNotIn("self_improvement", [job.kind for job in self.manager.executed])

    async def test_retry_failed_run(self) -> None:
        await self.intake.handle(self.inbound(ALWAYS, "108.0"))
        await self.drain()
        run = self.rt.conn.execute("SELECT id FROM agent_runs ORDER BY id DESC LIMIT 1").fetchone()
        self.rt.conn.execute("UPDATE agent_runs SET status = 'failed' WHERE id = ?", (run["id"],))
        self.rt.conn.commit()
        message = await self.manager.retry_run(run["id"])
        self.assertIn("Requeued", message)
        await self.drain()
        self.assertEqual(len(self.manager.executed), 2)


class CatchupTests(ManagerTestCase):
    async def test_reply_sweep_respects_watermark(self) -> None:
        from threadharbor.convo import Conversation, insert_conversation

        conv = Conversation(
            channel_id=ALWAYS,
            root_ts="300.0",
            status="active",
            root_text="legacy thread",
            last_user_reply_ts="305.0",  # migrated watermark: replies <= 305.0 are handled
            last_threadharbor_reply_ts="304.0",
        )
        insert_conversation(self.rt.conn, conv)
        self.slack.threads[(ALWAYS, "300.0")] = [
            {"type": "message", "ts": "300.0", "user": "U0USER", "text": "root"},
            {"type": "message", "ts": "302.0", "thread_ts": "300.0", "user": "U0USER", "text": "old reply"},
            {"type": "message", "ts": "305.0", "thread_ts": "300.0", "user": "U0USER", "text": "handled reply"},
            {"type": "message", "ts": "310.0", "thread_ts": "300.0", "user": "U0USER", "text": "NEW reply"},
        ]
        await self.intake.catch_up()
        await self.drain()
        followups = [job for job in self.manager.executed if job.kind == "followup"]
        self.assertEqual(len(followups), 1)
        self.assertEqual(followups[0].payload["reply_ts"], "310.0")

    async def test_first_boot_with_no_cursor_starts_from_now(self) -> None:
        self.rt.cfg.bootstrap_window_seconds = 0
        counts = await self.intake.catch_up()
        self.assertEqual(sum(counts.values()), 0)
        from threadharbor.db import get_state

        self.assertIsNotNone(get_state(self.rt.conn, f"cursor:{ALWAYS}"))

    async def test_bootstrap_window_scan_of_empty_channel_completes(self) -> None:
        # A windowed first scan that finds nothing must still stamp the
        # cursor, or an empty channel re-scans its window on every startup.
        self.rt.cfg.bootstrap_window_seconds = 259200
        counts = await self.intake.catch_up()
        self.assertEqual(sum(counts.values()), 0)
        from threadharbor.db import get_state

        self.assertIsNotNone(get_state(self.rt.conn, f"cursor:{ALWAYS}"))

    def _run_row(self, root_ts: str, *, created: str, ended: str | None,
                 status: str = "succeeded", error: str | None = None,
                 role: str = "support") -> int:
        from threadharbor.runs import RunRecorder

        recorder = RunRecorder.create(
            self.rt.conn, self.rt.bus, channel_id=ALWAYS, root_ts=root_ts,
            role=role, model="stub", job={}, input_summary="t",
        )
        self.rt.conn.execute(
            "UPDATE agent_runs SET status = ?, created_at = ?, ended_at = ?, error = ? WHERE id = ?",
            (status, created, ended, error, recorder.run_id),
        )
        self.rt.conn.commit()
        return recorder.run_id

    async def test_unanswered_reply_is_recovered_at_catchup(self) -> None:
        # Intake stamps the watermark before a worker picks the followup up;
        # a shutdown in that window loses the message (dedupe blocks replay).
        # The prior run here started AND ended before the reply arrived.
        from threadharbor.convo import Conversation, insert_conversation

        insert_conversation(self.rt.conn, Conversation(
            channel_id=ALWAYS, root_ts="400.0", status="active", root_text="q",
            last_user_reply_ts="405.0", last_threadharbor_reply_ts="402.0",
        ))
        self._run_row("400.0", created="1970-01-01T00:05:00+00:00",
                      ended="1970-01-01T00:06:00+00:00")
        await self.intake.catch_up()
        await self.drain()
        followups = [j for j in self.manager.executed if j.kind == "followup"]
        self.assertEqual(len(followups), 1)
        self.assertEqual(followups[0].payload["reply_ts"], "405.0")
        self.assertTrue(followups[0].payload["recovery"])

    async def test_no_recovery_without_any_run_history(self) -> None:
        # Legacy-migrated conversations have watermarks but no runs; a
        # recovery pass once re-engaged ~40 dormant threads in one startup.
        from threadharbor.convo import Conversation, insert_conversation

        insert_conversation(self.rt.conn, Conversation(
            channel_id=ALWAYS, root_ts="399.0", status="active", root_text="q",
            last_user_reply_ts="405.0", last_threadharbor_reply_ts="402.0",
        ))
        await self.intake.catch_up()
        await self.drain()
        self.assertEqual(self.manager.executed, [])

    async def test_no_recovery_when_threadharbor_spoke_last(self) -> None:
        from threadharbor.convo import Conversation, insert_conversation

        insert_conversation(self.rt.conn, Conversation(
            channel_id=ALWAYS, root_ts="401.0", status="active", root_text="q",
            last_user_reply_ts="405.0", last_threadharbor_reply_ts="410.0",
        ))
        await self.intake.catch_up()
        await self.drain()
        self.assertEqual(self.manager.executed, [])

    async def test_no_recovery_when_a_run_saw_the_reply(self) -> None:
        # A run created after the user's message owns the outcome — silence
        # may be a deliberate decision (peer chatter), not a lost message.
        from threadharbor.convo import Conversation, insert_conversation

        insert_conversation(self.rt.conn, Conversation(
            channel_id=ALWAYS, root_ts="402.0", status="active", root_text="q",
            last_user_reply_ts="405.0", last_threadharbor_reply_ts="402.0",
        ))
        self._run_row("402.0", created="1970-01-01T00:07:00+00:00", ended=None)
        await self.intake.catch_up()
        await self.drain()
        self.assertEqual(self.manager.executed, [])

    async def test_no_recovery_when_a_run_ended_after_the_reply(self) -> None:
        # Steering hands replies to in-flight runs: a run created BEFORE the
        # message but finished after it answered it mid-run. Recovering these
        # re-pinged every steered conversation.
        from threadharbor.convo import Conversation, insert_conversation

        insert_conversation(self.rt.conn, Conversation(
            channel_id=ALWAYS, root_ts="406.0", status="active", root_text="q",
            last_user_reply_ts="405.0", last_threadharbor_reply_ts="402.0",
        ))
        self._run_row("406.0", created="1970-01-01T00:05:00+00:00",
                      ended="1970-01-01T00:08:00+00:00")
        await self.intake.catch_up()
        await self.drain()
        self.assertEqual(self.manager.executed, [])

    async def test_dead_gatekeeper_retries_initial_handling(self) -> None:
        # An operator's question dispatched a receptionist that a deploy
        # bounce cancelled one second later; recovery only looked past the
        # gatekeepers and the thread sat unanswered 13 hours (2026-07-22).
        from threadharbor.convo import Conversation, insert_conversation

        insert_conversation(self.rt.conn, Conversation(
            channel_id=ALWAYS, root_ts="420.0", status="active", root_text="q",
        ))
        self._run_row("420.0", created="1970-01-01T00:07:00+00:00",
                      ended="1970-01-01T00:08:00+00:00", status="cancelled",
                      error="interrupted by shutdown", role="receptionist")
        await self.intake.catch_up()
        await self.drain()
        self.assertEqual([j.kind for j in self.manager.executed], ["initial"])
        self.assertTrue(self.manager.executed[0].payload.get("recovery"))

    async def test_succeeded_gatekeeper_not_retried(self) -> None:
        from threadharbor.convo import Conversation, insert_conversation

        insert_conversation(self.rt.conn, Conversation(
            channel_id=ALWAYS, root_ts="421.0", status="active", root_text="q",
        ))
        self._run_row("421.0", created="1970-01-01T00:07:00+00:00",
                      ended="1970-01-01T00:08:00+00:00", role="receptionist")
        await self.intake.catch_up()
        await self.drain()
        self.assertEqual(self.manager.executed, [])

    async def test_deliberately_cancelled_gatekeeper_not_retried(self) -> None:
        from threadharbor.convo import Conversation, insert_conversation

        insert_conversation(self.rt.conn, Conversation(
            channel_id=ALWAYS, root_ts="422.0", status="active", root_text="q",
        ))
        self._run_row("422.0", created="1970-01-01T00:07:00+00:00",
                      ended="1970-01-01T00:08:00+00:00", status="cancelled",
                      error="cancelled by operator", role="receptionist")
        await self.intake.catch_up()
        await self.drain()
        self.assertEqual(self.manager.executed, [])

    async def test_shutdown_cancelled_run_does_not_count_as_answerer(self) -> None:
        # A receptionist dispatched for an operator's question was shutdown-
        # cancelled one second later; its postdating timestamp made recovery
        # skip the reply, which sat unanswered 13 hours (ISSUE-270 inv thread,
        # 2026-07-22). Dead runs answer nothing.
        from threadharbor.convo import Conversation, insert_conversation

        insert_conversation(self.rt.conn, Conversation(
            channel_id=ALWAYS, root_ts="410.0", status="active", root_text="q",
            last_user_reply_ts="415.0", last_threadharbor_reply_ts="402.0",
        ))
        self._run_row("410.0", created="1970-01-01T00:07:00+00:00",
                      ended="1970-01-01T00:08:00+00:00", status="cancelled",
                      error="interrupted by shutdown")
        await self.intake.catch_up()
        await self.drain()
        self.assertEqual([j.kind for j in self.manager.executed], ["followup"])

    async def test_failed_run_does_not_count_as_answerer(self) -> None:
        from threadharbor.convo import Conversation, insert_conversation

        insert_conversation(self.rt.conn, Conversation(
            channel_id=ALWAYS, root_ts="411.0", status="active", root_text="q",
            last_user_reply_ts="415.0", last_threadharbor_reply_ts="402.0",
        ))
        self._run_row("411.0", created="1970-01-01T00:07:00+00:00",
                      ended="1970-01-01T00:08:00+00:00", status="failed",
                      error="boom")
        await self.intake.catch_up()
        await self.drain()
        self.assertEqual([j.kind for j in self.manager.executed], ["followup"])

    async def test_deliberate_cancel_still_counts_as_answerer(self) -> None:
        # An operator stop is authoritative; recovery must not re-ping.
        from threadharbor.convo import Conversation, insert_conversation

        insert_conversation(self.rt.conn, Conversation(
            channel_id=ALWAYS, root_ts="412.0", status="active", root_text="q",
            last_user_reply_ts="415.0", last_threadharbor_reply_ts="402.0",
        ))
        self._run_row("412.0", created="1970-01-01T00:07:00+00:00",
                      ended="1970-01-01T00:08:00+00:00", status="cancelled",
                      error="cancelled by operator")
        await self.intake.catch_up()
        await self.drain()
        self.assertEqual(self.manager.executed, [])

    async def test_unparseable_run_timestamps_are_recovery_biased(self) -> None:
        from threadharbor.convo import Conversation, insert_conversation

        insert_conversation(self.rt.conn, Conversation(
            channel_id=ALWAYS, root_ts="403.0", status="active", root_text="q",
            last_user_reply_ts="405.0", last_threadharbor_reply_ts="",
        ))
        self._run_row("403.0", created="garbage", ended=None)
        await self.intake.catch_up()
        await self.drain()
        self.assertEqual([j.kind for j in self.manager.executed], ["followup"])

    async def test_stale_marker_spares_runs_started_by_this_process(self) -> None:
        # The help-channel bootstrap once stale-marked a support run its own
        # sweep had just dispatched, then enqueued a duplicate answerer.
        from datetime import datetime, timedelta, timezone

        from threadharbor.convo import Conversation, insert_conversation
        from threadharbor.runs import RunRecorder

        insert_conversation(self.rt.conn, Conversation(
            channel_id=ALWAYS, root_ts="404.0", status="active", root_text="q",
        ))
        live = RunRecorder.create(
            self.rt.conn, self.rt.bus, channel_id=ALWAYS, root_ts="404.0",
            role="support", model="stub", job={}, input_summary="t",
        )
        live.started()
        future = (datetime.now(timezone.utc) + timedelta(seconds=60)).isoformat()
        self.rt.conn.execute(
            "UPDATE agent_runs SET created_at = ? WHERE id = ?", (future, live.run_id)
        )
        stale = RunRecorder.create(
            self.rt.conn, self.rt.bus, channel_id=ALWAYS, root_ts="404.0",
            role="support", model="stub", job={}, input_summary="t",
        )
        stale.started()
        self.rt.conn.execute(
            "UPDATE agent_runs SET created_at = '2020-01-01T00:00:00+00:00' WHERE id = ?",
            (stale.run_id,),
        )
        self.rt.conn.commit()
        await self.intake.catch_up()
        await self.drain()
        rows = {
            row["id"]: (row["status"], row["error"] or "")
            for row in self.rt.conn.execute(
                "SELECT id, status, error FROM agent_runs WHERE root_ts = '404.0'"
            )
        }
        self.assertEqual(rows[live.run_id], ("running", ""))  # this process's run
        self.assertEqual(rows[stale.run_id][0], "failed")  # prior process's orphan
        self.assertIn("stale", rows[stale.run_id][1])

    def _cool_conv(self, root: str, user: str = "U0REP"):
        from threadharbor.convo import Conversation, insert_conversation

        return insert_conversation(self.rt.conn, Conversation(
            channel_id=ALWAYS, root_ts=root, status="active", root_text="bug",
            current_agent="triage", user_id=user,
        ))

    async def test_bystander_deferred_after_two_silent_runs(self) -> None:
        from threadharbor.db import set_state

        conv = self._cool_conv("700.0")
        set_state(self.rt.conn, f"silent:{ALWAYS}:700.0", "2")
        before = len(self.manager.executed)
        await self.manager.handle_followup(
            self.inbound(ALWAYS, "701.0", text="thanks Zac, testing now",
                         user="U0OTHER", thread_ts="700.0"),
            conv,
        )
        await self.drain()
        self.assertEqual(len(self.manager.executed), before)  # deferred
        # last_user_reply_ts still tracked so digests stay accurate
        conv = get_conversation(self.rt.conn, ALWAYS, "700.0")
        self.assertEqual(conv.last_user_reply_ts, "701.0")

    async def test_cooldown_bypasses(self) -> None:
        from threadharbor.db import set_state

        self.rt.cfg.approver_user_id = "U0OPER"
        cases = [
            ("710.0", dict(text=f"<@{BOT}> help", user="U0OTHER")),      # mention
            ("711.0", dict(text="threadharbor can you check", user="U0OTHER")),  # named
            ("712.0", dict(text="still broken", user="U0REP")),           # reporter
            ("713.0", dict(text="do it", user="U0OPER")),                 # operator
        ]
        for root, kw in cases:
            conv = self._cool_conv(root)
            set_state(self.rt.conn, f"silent:{ALWAYS}:{root}", "5")
            before = len(self.manager.executed)
            await self.manager.handle_followup(
                self.inbound(ALWAYS, f"{root[:-2]}9.0", thread_ts=root, **kw), conv,
            )
            await self.drain()
            self.assertGreater(len(self.manager.executed), before, root)

    async def test_cooldown_not_triggered_below_threshold(self) -> None:
        from threadharbor.db import set_state

        conv = self._cool_conv("720.0")
        set_state(self.rt.conn, f"silent:{ALWAYS}:720.0", "1")
        before = len(self.manager.executed)
        await self.manager.handle_followup(
            self.inbound(ALWAYS, "721.0", text="chatter", user="U0OTHER",
                         thread_ts="720.0"),
            conv,
        )
        await self.drain()
        self.assertGreater(len(self.manager.executed), before)

    async def test_bystander_not_steered_into_triage_run(self) -> None:
        # Four human-to-human messages once collected :eyes: from a watching
        # triage run; bystanders neither steer nor dispatch against triage.
        conv = self._cool_conv("730.0")
        recorder = RunRecorder.create(
            self.rt.conn, self.rt.bus, channel_id=ALWAYS, root_ts="730.0",
            role="triage", model="stub", job={"kind": "followup"}, input_summary="t",
        )
        recorder.started()
        before = len(self.manager.executed)
        await self.manager.handle_followup(
            self.inbound(ALWAYS, "731.0", text="sit tight sir", user="U0OTHER",
                         thread_ts="730.0"),
            conv,
        )
        await self.drain()
        notes = self.rt.conn.execute(
            "SELECT COUNT(*) n FROM steering_notes WHERE run_id = ?", (recorder.run_id,)
        ).fetchone()
        self.assertEqual(notes["n"], 0)
        self.assertEqual(len(self.manager.executed), before)
        self.assertEqual(self.slack.reactions, [])  # no :eyes: receipt

    async def test_operator_bypasses_triage_steer_but_still_dispatches(self) -> None:
        self.rt.cfg.approver_user_id = "U0OPER"
        conv = self._cool_conv("740.0")
        recorder = RunRecorder.create(
            self.rt.conn, self.rt.bus, channel_id=ALWAYS, root_ts="740.0",
            role="triage", model="stub", job={"kind": "followup"}, input_summary="t",
        )
        recorder.started()
        before = len(self.manager.executed)
        await self.manager.handle_followup(
            self.inbound(ALWAYS, "741.0", text="ship it", user="U0OPER",
                         thread_ts="740.0"),
            conv,
        )
        await self.drain()
        notes = self.rt.conn.execute(
            "SELECT COUNT(*) n FROM steering_notes WHERE run_id = ?", (recorder.run_id,)
        ).fetchone()
        self.assertEqual(notes["n"], 0)  # no steering :eyes: path
        self.assertGreater(len(self.manager.executed), before)  # but dispatched

    async def test_mention_with_live_run_spawns_parallel_responder(self) -> None:
        # the maintainer (2026-07-22): an explicit tag while a build works the thread
        # must multitask — a parallel responder answers the mention; the
        # worker gets the message as an FYI (stop orders still bind it).
        conv = self._cool_conv("790.0")
        recorder = RunRecorder.create(
            self.rt.conn, self.rt.bus, channel_id=ALWAYS, root_ts="790.0",
            role="debugging", model="stub", job={"kind": "debugging"}, input_summary="t",
        )
        recorder.started()
        before = len(self.manager.executed)
        await self.manager.handle_followup(
            self.inbound(ALWAYS, "791.0", text=f"<@{BOT}> what is the ETA here?",
                         user="U0OTHER", thread_ts="790.0"),
            conv,
        )
        await self.drain()
        note = self.rt.conn.execute(
            "SELECT text FROM steering_notes WHERE run_id = ?", (recorder.run_id,)
        ).fetchone()
        self.assertIsNotNone(note)
        self.assertIn("parallel responder run is handling", note["text"])
        self.assertIn("what is the ETA here?", note["text"])
        jobs = self.manager.executed[before:]
        self.assertEqual([j.kind for j in jobs], ["followup"])
        self.assertEqual(jobs[0].payload.get("parallel_to_run"), recorder.run_id)
        self.assertEqual(jobs[0].payload.get("parallel_to_role"), "debugging")
        self.assertEqual(self.slack.reactions, [])  # no auto receipt reaction

    async def test_parallel_responder_burst_coalesces(self) -> None:
        conv = self._cool_conv("798.0")
        recorder = RunRecorder.create(
            self.rt.conn, self.rt.bus, channel_id=ALWAYS, root_ts="798.0",
            role="debugging", model="stub", job={"kind": "debugging"}, input_summary="t",
        )
        recorder.started()
        self.manager.pause()
        await self.manager.handle_followup(
            self.inbound(ALWAYS, "798.1", text=f"<@{BOT}> ping", user="U0OTHER",
                         thread_ts="798.0"), conv)
        await self.manager.handle_followup(
            self.inbound(ALWAYS, "798.2", text=f"<@{BOT}> ping again", user="U0OTHER",
                         thread_ts="798.0"), conv)
        self.manager.resume()
        await self.drain()
        followups = [j for j in self.manager.executed if j.kind == "followup"]
        self.assertEqual(len(followups), 1)  # burst coalesced to one responder

    async def test_a_question_arriving_after_dispatch_reaches_the_queued_responder(self) -> None:
        """The second message must not be silently dropped.

        A queued responder answers the ONE message it was dispatched for; its
        input is built at dispatch, so anything later is invisible to it. On
        2026-07-30 the busy run had already been told "no reply needed, a
        parallel responder is handling it" while the responder it meant had been
        dispatched a minute before the maintainer asked "can you DM users directly?".
        Nobody answered, and the run ended.
        """
        conv = self._cool_conv("799.0")
        recorder = RunRecorder.create(
            self.rt.conn, self.rt.bus, channel_id=ALWAYS, root_ts="799.0",
            role="debugging", model="stub", job={"kind": "debugging"}, input_summary="t",
        )
        recorder.started()
        self.manager.pause()
        await self.manager.handle_followup(
            self.inbound(ALWAYS, "799.1", text=f"<@{BOT}> add the date to the draft",
                         user="U0OTHER", thread_ts="799.0"), conv)
        queued = self.manager._queued_run_id(f"{conv.key}:responder", "followup")
        self.assertTrue(queued, "expected a queued responder to hand the next message to")
        await self.manager.handle_followup(
            self.inbound(ALWAYS, "799.2", text=f"<@{BOT}> can you DM people as YOU?",
                         user="U0OTHER", thread_ts="799.0"), conv)
        # Still exactly one responder — no double-reply — but the later question
        # is now steered to it rather than dropped.
        notes = self.rt.conn.execute(
            "SELECT text FROM steering_notes WHERE run_id = ?", (queued,)
        ).fetchall()
        self.assertTrue(
            any("DM people as YOU" in str(row["text"]) for row in notes),
            f"the later question never reached responder {queued}: {[r['text'] for r in notes]}",
        )
        self.manager.resume()
        await self.drain()
        followups = [j for j in self.manager.executed if j.kind == "followup"]
        self.assertEqual(len(followups), 1)

    async def test_queued_run_id_is_zero_without_a_matching_job(self) -> None:
        conv = self._cool_conv("797.0")
        # No queue for this conversation at all.
        self.assertEqual(self.manager._queued_run_id(conv.key, "followup"), 0)
        recorder = RunRecorder.create(
            self.rt.conn, self.rt.bus, channel_id=ALWAYS, root_ts="797.0",
            role="debugging", model="stub", job={"kind": "debugging"}, input_summary="t",
        )
        recorder.started()
        self.manager.pause()
        await self.manager.handle_followup(
            self.inbound(ALWAYS, "797.1", text=f"<@{BOT}> ping", user="U0OTHER",
                         thread_ts="797.0"), conv)
        # The responder rides its own lane (concurrent with builds since
        # 2026-08-13); the main lane holds neither.
        self.assertTrue(self.manager._queued_run_id(f"{conv.key}:responder", "followup"))
        self.assertEqual(self.manager._queued_run_id(conv.key, "followup"), 0)
        self.assertEqual(self.manager._queued_run_id(conv.key, "debugging"), 0)
        self.manager.resume()
        await self.drain()

    async def test_parallel_responder_input_carries_the_note(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch

        conv = self._cool_conv("795.0")
        self.slack.threads[(ALWAYS, "795.0")] = [
            {"ts": "795.0", "user": "U0REP", "text": "bug"},
            {"ts": "796.0", "user": "U0OTHER", "text": f"<@{BOT}> status?"},
        ]
        mgr = AgentManager(self.rt)
        recorder = RunRecorder.create(
            self.rt.conn, self.rt.bus, channel_id=ALWAYS, root_ts="795.0",
            role="triage", model="stub", job={}, input_summary="t",
        )
        job = Job("followup", ALWAYS, "795.0",
                  {"reply_ts": "796.0", "mentions_bot": True,
                   "parallel_to_run": 42, "parallel_to_role": "debugging"})
        fake_result = SimpleNamespace(final_text="ok", final_output="ok",
                                      turns=1, input_tokens=1, output_tokens=1)
        with patch.object(mgr, "_execute_backend",
                          new=AsyncMock(return_value=fake_result)) as backend:
            await mgr._execute_job(job, recorder)
        input_text = backend.await_args[0][5]
        self.assertIn("PARALLEL-RESPONDER NOTE: run #42 (debugging)", input_text)
        self.assertIn("do NOT duplicate, restart, or", input_text)
        await mgr.close()

    async def test_substantive_run_still_steered_by_bystander(self) -> None:
        # An engineer's un-mentioned correction mid-build must keep steering.
        conv = self._cool_conv("750.0")
        recorder = RunRecorder.create(
            self.rt.conn, self.rt.bus, channel_id=ALWAYS, root_ts="750.0",
            role="debugging", model="stub", job={"kind": "debugging"}, input_summary="t",
        )
        recorder.started()
        await self.manager.handle_followup(
            self.inbound(ALWAYS, "751.0", text="wrong branch, use beta-latest",
                         user="U0OTHER", thread_ts="750.0"),
            conv,
        )
        notes = self.rt.conn.execute(
            "SELECT COUNT(*) n FROM steering_notes WHERE run_id = ?", (recorder.run_id,)
        ).fetchone()
        self.assertEqual(notes["n"], 1)

    async def test_operator_reply_with_live_run_spawns_responder(self) -> None:
        # Regression (2026-07-24): an operator's un-mentioned directive ("Yes,
        # file it") landed only as steering on a busy support run that then
        # finished without acting — silently dropped, thread went dark. Operator
        # follow-ups must still get their own run — but a live CONVERSATIONAL
        # run gets it SERIALIZED on the main lane with actionable steering,
        # never a parallel voice (the 2026-08-17 double-post lesson).
        self.rt.cfg.approver_user_id = "U0OPER"
        conv = self._cool_conv("760.0")
        recorder = RunRecorder.create(
            self.rt.conn, self.rt.bus, channel_id=ALWAYS, root_ts="760.0",
            role="support", model="stub", job={"kind": "followup"}, input_summary="t",
        )
        recorder.started()
        before = len(self.manager.executed)
        await self.manager.handle_followup(
            self.inbound(ALWAYS, "761.0", text="Yes", user="U0OPER", thread_ts="760.0"),
            conv,
        )
        await self.drain()
        note = self.rt.conn.execute(
            "SELECT text FROM steering_notes WHERE run_id = ?", (recorder.run_id,)
        ).fetchone()
        self.assertIsNotNone(note)
        # Actionable steering, not the FYI hand-off — nothing runs beside it.
        self.assertNotIn("parallel responder", note["text"])
        jobs = [j for j in self.manager.executed[before:] if j.kind == "followup"]
        self.assertEqual(len(jobs), 1)
        self.assertNotIn("parallel_to_run", jobs[0].payload)

    async def test_file_upload_with_live_run_spawns_responder(self) -> None:
        # Regression (2026-07-24): a debug-bundle upload during a busy run landed
        # only as steering and was dropped when the run finished without
        # processing it. A file upload must get its own responder.
        conv = self._cool_conv("770.0")
        recorder = RunRecorder.create(
            self.rt.conn, self.rt.bus, channel_id=ALWAYS, root_ts="770.0",
            role="support", model="stub", job={"kind": "followup"}, input_summary="t",
        )
        recorder.started()
        inb = self.inbound(ALWAYS, "771.0", text="here are the logs",
                           user="U0OTHER", thread_ts="770.0")
        inb.files = [{"id": "F1", "name": "debug.zip"}]
        before = len(self.manager.executed)
        await self.manager.handle_followup(inb, conv)
        await self.drain()
        jobs = [j for j in self.manager.executed[before:] if j.kind == "followup"]
        self.assertEqual(len(jobs), 1)  # bundle gets its own run, not just steering
        # ...but a live conversational run means SERIALIZED, never parallel
        # (the 2026-08-17 double-post lesson).
        self.assertNotIn("parallel_to_run", jobs[0].payload)

    async def test_bystander_chatter_steers_without_responder(self) -> None:
        # The boundary: pure bystander chatter (not addressed, not operator, no
        # files) still ONLY steers the busy run — no responder run spawned.
        conv = self._cool_conv("780.0")
        recorder = RunRecorder.create(
            self.rt.conn, self.rt.bus, channel_id=ALWAYS, root_ts="780.0",
            role="debugging", model="stub", job={"kind": "debugging"}, input_summary="t",
        )
        recorder.started()
        before = len(self.manager.executed)
        await self.manager.handle_followup(
            self.inbound(ALWAYS, "781.0", text="lol nice", user="U0OTHER", thread_ts="780.0"),
            conv,
        )
        await self.drain()
        jobs = [j for j in self.manager.executed[before:] if j.kind == "followup"]
        self.assertEqual(jobs, [])  # steering only, no responder for bystander chatter

    async def test_file_only_followup_is_not_fyi_framed(self) -> None:
        # A file-only follow-up (no @-mention, not operator) must reach the
        # working build as ACTIONABLE steering, not "a responder has it" FYI —
        # the responder can sit queued for hours behind a long build (ISSUE-325).
        # The safety-net responder is still dispatched in case the build ends
        # without acting.
        conv = self._cool_conv("772.0")
        recorder = RunRecorder.create(
            self.rt.conn, self.rt.bus, channel_id=ALWAYS, root_ts="772.0",
            role="debugging", model="stub", job={"kind": "debugging"}, input_summary="t",
        )
        recorder.started()
        inb = self.inbound(ALWAYS, "773.0", text="here are the logs",
                           user="U0OTHER", thread_ts="772.0")
        inb.files = [{"id": "F9", "name": "debug.zip"}]
        before = len(self.manager.executed)
        await self.manager.handle_followup(inb, conv)
        await self.drain()
        note = self.rt.conn.execute(
            "SELECT text FROM steering_notes WHERE run_id = ?", (recorder.run_id,)
        ).fetchone()
        self.assertIsNotNone(note)
        self.assertNotIn("parallel responder run is handling", note["text"])
        self.assertIn("here are the logs", note["text"])  # raw, actionable text
        self.assertIn("F9", note["text"])  # file reference reaches the agent
        jobs = [j for j in self.manager.executed[before:] if j.kind == "followup"]
        self.assertEqual(len(jobs), 1)  # safety-net responder still dispatched

    async def test_mention_with_files_keeps_fyi_and_appends_file_note(self) -> None:
        # A mention that also carries files gets BOTH: the FYI framing (a
        # responder answers the tag) and the file reference (so the build can
        # use the attachment if it changes its work).
        conv = self._cool_conv("774.0")
        recorder = RunRecorder.create(
            self.rt.conn, self.rt.bus, channel_id=ALWAYS, root_ts="774.0",
            role="debugging", model="stub", job={"kind": "debugging"}, input_summary="t",
        )
        recorder.started()
        inb = self.inbound(ALWAYS, "775.0", text=f"<@{BOT}> see this",
                           user="U0OTHER", thread_ts="774.0")
        inb.files = [{"id": "F7", "name": "shot.png"}]
        await self.manager.handle_followup(inb, conv)
        await self.drain()
        note = self.rt.conn.execute(
            "SELECT text FROM steering_notes WHERE run_id = ?", (recorder.run_id,)
        ).fetchone()
        self.assertIn("parallel responder run is handling", note["text"])
        self.assertIn("F7", note["text"])

    async def _fake_download(self, contents: bytes = b"x"):
        src = Path(self.tmp.name) / "dl-src.png"
        src.write_bytes(contents)

        async def _dl(file_obj, channel_id, root_ts):
            return src
        self.slack.download_file = _dl  # type: ignore[assignment]
        return src

    async def test_download_steered_files_copies_into_worktree(self) -> None:
        await self._fake_download()
        conv = self._cool_conv("900.0")
        wt = self.rt.cfg.worktrees_dir / "debug-4242"
        wt.mkdir(parents=True)
        inb = self.inbound(ALWAYS, "901.0", user="U0OTHER", thread_ts="900.0")
        inb.files = [{"id": "F1", "name": "shot.png", "mimetype": "image/png",
                      "filetype": "png", "size": 3}]
        note = await self.manager._download_steered_files(inb, conv, 4242)
        self.assertIn("copied into your worktree at steered-attachments/", note)
        self.assertTrue((wt / "steered-attachments").is_dir())
        row = self.rt.conn.execute(
            "SELECT download_status, local_path FROM support_files WHERE file_id = 'F1'"
        ).fetchone()
        self.assertEqual(row["download_status"], "downloaded")
        self.assertTrue(row["local_path"])

    async def test_download_steered_files_no_worktree(self) -> None:
        await self._fake_download()
        conv = self._cool_conv("902.0")
        inb = self.inbound(ALWAYS, "903.0", user="U0OTHER", thread_ts="902.0")
        inb.files = [{"id": "F2", "name": "shot.png"}]
        note = await self.manager._download_steered_files(inb, conv, 9999)
        self.assertIn("downloaded locally", note)
        self.assertNotIn("worktree", note)

    async def test_download_steered_files_download_failure(self) -> None:
        # FakeSlack.download_file raises by default — best-effort must not crash.
        conv = self._cool_conv("904.0")
        inb = self.inbound(ALWAYS, "905.0", user="U0OTHER", thread_ts="904.0")
        inb.files = [{"id": "F3", "name": "shot.png"}]
        note = await self.manager._download_steered_files(inb, conv, 4243)
        self.assertIn("download FAILED", note)

    async def test_download_steered_files_skips_files_without_id(self) -> None:
        conv = self._cool_conv("906.0")
        inb = self.inbound(ALWAYS, "907.0", user="U0OTHER", thread_ts="906.0")
        inb.files = [{"name": "noid.png"}]
        self.assertEqual(await self.manager._download_steered_files(inb, conv, 1), "")

    async def test_silent_run_counter_tracks_and_resets(self) -> None:
        from threadharbor.db import get_state

        conv = self._cool_conv("760.0")
        recorder = RunRecorder.create(
            self.rt.conn, self.rt.bus, channel_id=ALWAYS, root_ts="760.0",
            role="triage", model="stub", job={"kind": "followup"}, input_summary="t",
        )
        recorder.event("tool_call", "mcp__threadharbor__jot_note({...} [completed]")
        self.manager._update_silent_run_counter(recorder.run_id, conv)
        self.assertEqual(get_state(self.rt.conn, f"silent:{ALWAYS}:760.0"), "1")
        self.manager._update_silent_run_counter(recorder.run_id, conv)
        self.assertEqual(get_state(self.rt.conn, f"silent:{ALWAYS}:760.0"), "2")
        acted = RunRecorder.create(
            self.rt.conn, self.rt.bus, channel_id=ALWAYS, root_ts="760.0",
            role="triage", model="stub", job={"kind": "followup"}, input_summary="t",
        )
        acted.event("tool_call", "threadharbor.slack_reply [completed]")
        self.manager._update_silent_run_counter(acted.run_id, conv)
        self.assertEqual(get_state(self.rt.conn, f"silent:{ALWAYS}:760.0"), "0")

    async def test_toolsearch_quoting_a_tool_name_stays_silent(self) -> None:
        # A ToolSearch payload QUOTING a mutating tool's name reset the
        # counter (run 1409 searched "select:mcp__threadharbor__closeout" without
        # calling it); only payloads STARTING with a tool name count.
        from threadharbor.db import get_state, set_state

        conv = self._cool_conv("780.0")
        set_state(self.rt.conn, f"silent:{ALWAYS}:780.0", "2")
        rec = RunRecorder.create(
            self.rt.conn, self.rt.bus, channel_id=ALWAYS, root_ts="780.0",
            role="triage", model="stub", job={"kind": "followup"}, input_summary="t",
        )
        rec.event("tool_call", 'ToolSearch({"query": "select:mcp__threadharbor__closeout", "max_results": 1})')
        self.manager._update_silent_run_counter(rec.run_id, conv)
        self.assertEqual(get_state(self.rt.conn, f"silent:{ALWAYS}:780.0"), "3")

    async def test_silent_run_counter_swallows_db_errors(self) -> None:
        from unittest.mock import MagicMock, patch

        conv = self._cool_conv("770.0")
        broken = MagicMock()
        broken.execute.side_effect = RuntimeError("db locked")
        with patch.object(self.rt, "conn", broken):
            self.manager._update_silent_run_counter(1, conv)  # must not raise

    async def test_mention_followup_escalates_off_the_receptionist(self) -> None:
        # "@ThreadHarbor what can you do?" was dismissed as peer chatter by the
        # receptionist model even against an explicit instruction — direct
        # mentions are substantive work and go to the support role.
        from threadharbor.convo import Conversation, insert_conversation

        conv = insert_conversation(self.rt.conn, Conversation(
            channel_id=ALWAYS, root_ts="500.0", status="active", root_text="hi",
            current_agent="receptionist",
        ))
        await self.manager.handle_followup(
            self.inbound(ALWAYS, "501.0", text=f"<@{BOT}> what can you do?",
                         thread_ts="500.0"),
            conv,
        )
        await self.drain()
        row = self.rt.conn.execute(
            "SELECT role FROM agent_runs WHERE root_ts = '500.0' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        self.assertEqual(row["role"], "support")

    async def test_plain_followup_stays_with_the_receptionist(self) -> None:
        from threadharbor.convo import Conversation, insert_conversation

        conv = insert_conversation(self.rt.conn, Conversation(
            channel_id=ALWAYS, root_ts="502.0", status="active", root_text="hi",
            current_agent="receptionist",
        ))
        await self.manager.handle_followup(
            self.inbound(ALWAYS, "503.0", text="thanks all", thread_ts="502.0"),
            conv,
        )
        await self.drain()
        row = self.rt.conn.execute(
            "SELECT role FROM agent_runs WHERE root_ts = '502.0' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        self.assertEqual(row["role"], "receptionist")

    async def test_live_message_does_not_initialize_cursor(self) -> None:
        # A live message on a just-joined channel must not stamp the cursor:
        # that silently cancels the pending bootstrap backlog sweep (the
        # production help channel lost its 3-day sweep to a welcome message
        # arriving seconds after the invite).
        from threadharbor.db import get_state

        inbound = Inbound.from_slack_event(
            {"type": "message", "channel": ALWAYS, "ts": "500.0",
             "user": "U0USER", "text": "hi"}
        )
        await self.intake.handle(inbound)
        self.assertIsNone(get_state(self.rt.conn, f"cursor:{ALWAYS}"))

    async def test_live_message_advances_existing_cursor(self) -> None:
        from threadharbor.db import get_state, set_state

        set_state(self.rt.conn, f"cursor:{ALWAYS}", "100.0")
        inbound = Inbound.from_slack_event(
            {"type": "message", "channel": ALWAYS, "ts": "500.0",
             "user": "U0USER", "text": "hi"}
        )
        await self.intake.handle(inbound)
        self.assertEqual(get_state(self.rt.conn, f"cursor:{ALWAYS}"), "500.0")


class ApprovalReplyTests(ManagerTestCase):
    async def test_approver_reply_starts_run(self) -> None:
        from threadharbor.workflows import approvals

        await self.intake.handle(self.inbound(AGENTIC, "200.0", text="improve threadharbor please"))
        await self.drain()
        conv = get_conversation(self.rt.conn, AGENTIC, "200.0")
        await approvals.create_request(
            self.rt, conv, source_ts="200.0", source_text="improve threadharbor please",
            requester_user_id="U0USER", requester_user_name="Test User",
            requester_user_ldap="tuser", approval_summary="s", approval_plan="p",
        )
        approver = self.rt.cfg.approver_user_id
        inbound = self.inbound(AGENTIC, "200.5", thread_ts="200.0", text="approve", user=approver)
        await self.intake.handle(inbound)
        await self.drain()
        row = self.rt.conn.execute("SELECT * FROM self_improvement_requests").fetchone()
        self.assertEqual(row["approval_status"], "approved")
        self.assertIn("self_improvement", [job.kind for job in self.manager.executed])

    async def test_non_approver_reply_ignored(self) -> None:
        from threadharbor.workflows import approvals

        await self.intake.handle(self.inbound(AGENTIC, "201.0", text="improve threadharbor please"))
        await self.drain()
        conv = get_conversation(self.rt.conn, AGENTIC, "201.0")
        await approvals.create_request(
            self.rt, conv, source_ts="201.0", source_text="improve threadharbor please",
            requester_user_id="U0USER", requester_user_name="Test User",
            requester_user_ldap="tuser", approval_summary="s", approval_plan="p",
        )
        inbound = self.inbound(AGENTIC, "201.5", thread_ts="201.0", text="approve", user="U0RANDOM")
        await self.intake.handle(inbound)
        await self.drain()
        row = self.rt.conn.execute("SELECT * FROM self_improvement_requests").fetchone()
        self.assertEqual(row["approval_status"], "pending")


if __name__ == "__main__":
    unittest.main()
