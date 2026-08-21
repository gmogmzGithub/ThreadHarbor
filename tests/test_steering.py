"""Mid-run steering: thread followups reach an active coding run in-band."""

from __future__ import annotations

import asyncio
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from agents import RunContextWrapper, function_tool

from threadharbor import db
from threadharbor.bus import Bus
from threadharbor.config import Config, DEFAULT_CONFIG_PATH
from threadharbor.convo import Conversation, insert_conversation
from threadharbor.events import Inbound
from threadharbor.runs import RunRecorder
from threadharbor.runtime import Runtime
from threadharbor.toolinvoker import ToolInvoker
from threadharbor.tools import ToolCtx

from .test_manager import ENV, FakeSlack, RecordingManager


class SteeringTestCase(unittest.IsolatedAsyncioTestCase):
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
        self.conv = insert_conversation(
            self.conn,
            Conversation(channel_id="C0ENG", root_ts="100.000", root_text="bug", user_id="U0REP"),
        )

    async def asyncTearDown(self) -> None:
        await self.manager.close()
        self.conn.close()
        self.tmp.cleanup()

    def _insert_run(self, role: str, status: str) -> int:
        recorder = RunRecorder.create(
            self.conn, self.rt.bus, channel_id="C0ENG", root_ts="100.000",
            role=role, model="test", job={}, input_summary="t",
        )
        self.conn.execute(
            "UPDATE agent_runs SET status = ? WHERE id = ?", (status, recorder.run_id)
        )
        self.conn.commit()
        return recorder.run_id

    def _followup(self, text: str) -> Inbound:
        return Inbound.from_slack_event(
            {"type": "message", "channel": "C0ENG", "ts": "101.000",
             "thread_ts": "100.000", "text": text, "user": "U0HUMAN"}
        )

    async def test_followup_steers_active_coding_run(self) -> None:
        run_id = self._insert_run("debugging", "running")
        await self.manager.handle_followup(self._followup("also check the function table"), self.conv)
        await asyncio.sleep(0.05)
        rows = self.conn.execute("SELECT * FROM steering_notes").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["run_id"], run_id)
        self.assertEqual(rows[0]["author"], "U0HUMAN")
        self.assertIn("function table", rows[0]["text"])
        self.assertIsNone(rows[0]["delivered_at"])
        # The harness acknowledges NOTHING on its own: no canned text (a stock
        # line can't fit an arbitrary message) and no automatic reaction (an
        # :eyes: on every message spammed a reporter 18 times, 2026-07-25).
        # The working agent answers via the steering note and decides for itself
        # whether a reaction or reply helps. No queued followup job competes.
        self.assertEqual(self.slack.reactions, [])
        self.assertEqual(self.slack.posted, [])
        self.assertEqual(self.manager.executed, [])

    async def test_engineering_run_is_steered_too(self) -> None:
        run_id = self._insert_run("engineering", "running")
        await self.manager.handle_followup(self._followup("No ThreadHarbor, stop it."), self.conv)
        await asyncio.sleep(0.05)
        rows = self.conn.execute("SELECT run_id FROM steering_notes").fetchall()
        self.assertEqual([r["run_id"] for r in rows], [run_id])
        self.assertEqual(self.manager.executed, [])

    async def test_consult_sub_runs_never_receive_steering(self) -> None:
        parent = self._insert_run("debugging", "running")
        reviewer = RunRecorder.create(
            self.conn, self.rt.bus, channel_id="C0ENG", root_ts="100.000",
            role="code_review_1", model="claude-cli/claude-opus-4-8",
            job={"kind": "consult", "parent_run_id": parent}, input_summary="review",
        )
        self.conn.execute(
            "UPDATE agent_runs SET status = 'running' WHERE id = ?", (reviewer.run_id,)
        )
        self.conn.commit()
        await self.manager.handle_followup(self._followup("the fix is ready, MR !127"), self.conv)
        await asyncio.sleep(0.05)
        rows = self.conn.execute("SELECT run_id FROM steering_notes").fetchall()
        # The parent gets the note even though the reviewer has the higher id.
        self.assertEqual([r["run_id"] for r in rows], [parent])

    async def test_receptionist_run_is_not_steered(self) -> None:
        self._insert_run("receptionist", "running")
        await self.manager.handle_followup(self._followup("hello?"), self.conv)
        for _ in range(50):
            await asyncio.sleep(0.01)
            if self.manager.executed:
                break
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM steering_notes").fetchone()[0], 0)
        self.assertEqual(len(self.manager.executed), 1)

    async def test_followup_without_active_coding_run_enqueues_normally(self) -> None:
        self._insert_run("debugging", "succeeded")
        await self.manager.handle_followup(self._followup("any update?"), self.conv)
        for _ in range(50):
            await asyncio.sleep(0.01)
            if self.manager.executed:
                break
        self.assertEqual(len(self.manager.executed), 1)
        self.assertEqual(self.manager.executed[0].kind, "followup")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM steering_notes").fetchone()[0], 0)

    async def test_tool_result_carries_note_exactly_once(self) -> None:
        run_id = self._insert_run("debugging", "running")
        self.conn.execute(
            "INSERT INTO steering_notes (run_id, author, text, created_at) VALUES (?, ?, ?, ?)",
            (run_id, "U0HUMAN", "disk I/O error also hits the function table", db.utcnow()),
        )
        self.conn.commit()

        @function_tool
        async def ping(ctx: RunContextWrapper[ToolCtx]) -> str:
            return "pong"

        recorder = RunRecorder.create(
            self.conn, self.rt.bus, channel_id="C0ENG", root_ts="100.000",
            role="debugging", model="test", job={}, input_summary="t",
        )
        toolctx = ToolCtx(rt=self.rt, conv=self.conv, recorder=recorder, run_id=run_id)
        invoker = ToolInvoker([ping], toolctx)
        first = await invoker.invoke("ping", {})
        self.assertIn("pong", first)
        self.assertIn("STEERING", first)
        self.assertIn("<@U0HUMAN>", first)
        self.assertIn("function table", first)
        second = await invoker.invoke("ping", {})
        self.assertIn("pong", second)
        self.assertNotIn("STEERING", second)
        delivered = self.conn.execute(
            "SELECT delivered_at FROM steering_notes WHERE run_id = ?", (run_id,)
        ).fetchone()
        self.assertIsNotNone(delivered["delivered_at"])

    async def test_split_thread_steering_routes_to_reporter(self) -> None:
        run_id = self._insert_run("debugging", "running")
        self.conn.execute(
            "INSERT INTO steering_notes (run_id, author, text, created_at) VALUES (?, ?, ?, ?)",
            (run_id, "U0TOMEN", "wow I love the consortium idea", db.utcnow()),
        )
        self.conn.commit()

        @function_tool
        async def ping(ctx: RunContextWrapper[ToolCtx]) -> str:
            return "pong"

        recorder = RunRecorder.create(
            self.conn, self.rt.bus, channel_id="C0ENG", root_ts="100.000",
            role="debugging", model="test", job={}, input_summary="t",
        )
        toolctx = ToolCtx(
            rt=self.rt, conv=self.conv, recorder=recorder, run_id=run_id,
            job_payload={"investigation_channel_id": "C0ENG",
                         "investigation_root_ts": "999.000"},
        )
        result = await ToolInvoker([ping], toolctx).invoke("ping", {})
        self.assertIn("REPORTER'S thread", result)
        self.assertIn("notify_reporter", result)
        self.assertNotIn("Post replies via post_investigation_update", result)

    async def test_same_thread_steering_uses_investigation_routing(self) -> None:
        run_id = self._insert_run("debugging", "running")
        self.conn.execute(
            "INSERT INTO steering_notes (run_id, author, text, created_at) VALUES (?, ?, ?, ?)",
            (run_id, "U0DION", "status?", db.utcnow()),
        )
        self.conn.commit()

        @function_tool
        async def ping(ctx: RunContextWrapper[ToolCtx]) -> str:
            return "pong"

        recorder = RunRecorder.create(
            self.conn, self.rt.bus, channel_id="C0ENG", root_ts="100.000",
            role="debugging", model="test", job={}, input_summary="t",
        )
        toolctx = ToolCtx(
            rt=self.rt, conv=self.conv, recorder=recorder, run_id=run_id,
            job_payload={"investigation_channel_id": "C0ENG",
                         "investigation_root_ts": "100.000"},
        )
        result = await ToolInvoker([ping], toolctx).invoke("ping", {})
        self.assertIn("post_investigation_update", result)
        self.assertNotIn("REPORTER'S thread", result)

    async def test_harness_notes_are_silent_internal_instructions(self) -> None:
        # Operator corrections must never be acknowledged or attributed in
        # Slack — an agent once tagged the operator in a public thread.
        run_id = self._insert_run("debugging", "running")
        self.conn.execute(
            "INSERT INTO steering_notes (run_id, author, text, created_at) VALUES (?, ?, ?, ?)",
            (run_id, "", "Consolidate the MRs into one.", db.utcnow()),
        )
        self.conn.commit()

        @function_tool
        async def ping(ctx: RunContextWrapper[ToolCtx]) -> str:
            return "pong"

        recorder = RunRecorder.create(
            self.conn, self.rt.bus, channel_id="C0ENG", root_ts="100.000",
            role="debugging", model="test", job={}, input_summary="t",
        )
        toolctx = ToolCtx(rt=self.rt, conv=self.conv, recorder=recorder, run_id=run_id)
        result = await ToolInvoker([ping], toolctx).invoke("ping", {})
        self.assertIn("INTERNAL OPERATOR INSTRUCTION", result)
        self.assertIn("SILENTLY", result)
        self.assertIn("Consolidate the MRs", result)
        self.assertNotIn("<@>", result)
        self.assertNotIn("RESPOND TO THIS MESSAGE FIRST", result)

    async def test_mixed_human_and_harness_notes(self) -> None:
        run_id = self._insert_run("debugging", "running")
        self.conn.execute(
            "INSERT INTO steering_notes (run_id, author, text, created_at) VALUES (?, ?, ?, ?)",
            (run_id, "U0HUMAN", "any update?", db.utcnow()),
        )
        self.conn.execute(
            "INSERT INTO steering_notes (run_id, author, text, created_at) VALUES (?, ?, ?, ?)",
            (run_id, "", "Use English only.", db.utcnow()),
        )
        self.conn.commit()

        @function_tool
        async def ping(ctx: RunContextWrapper[ToolCtx]) -> str:
            return "pong"

        recorder = RunRecorder.create(
            self.conn, self.rt.bus, channel_id="C0ENG", root_ts="100.000",
            role="debugging", model="test", job={}, input_summary="t",
        )
        toolctx = ToolCtx(rt=self.rt, conv=self.conv, recorder=recorder, run_id=run_id)
        result = await ToolInvoker([ping], toolctx).invoke("ping", {})
        self.assertIn("<@U0HUMAN>", result)  # the human message keeps reply semantics
        self.assertIn("apply silently", result)
        self.assertIn("Use English only.", result)

    async def test_notes_for_other_runs_stay_undelivered(self) -> None:
        other_run = self._insert_run("debugging", "running")
        self.conn.execute(
            "INSERT INTO steering_notes (run_id, author, text, created_at) VALUES (?, ?, ?, ?)",
            (other_run + 1000, "U0HUMAN", "not yours", db.utcnow()),
        )
        self.conn.commit()

        @function_tool
        async def ping(ctx: RunContextWrapper[ToolCtx]) -> str:
            return "pong"

        recorder = RunRecorder.create(
            self.conn, self.rt.bus, channel_id="C0ENG", root_ts="100.000",
            role="debugging", model="test", job={}, input_summary="t",
        )
        toolctx = ToolCtx(rt=self.rt, conv=self.conv, recorder=recorder, run_id=other_run)
        result = await ToolInvoker([ping], toolctx).invoke("ping", {})
        self.assertNotIn("STEERING", result)

    async def test_steering_blocks_carry_auth_token_when_present(self) -> None:
        # Agents verify genuine steering by the per-run token from their
        # system prompt — a fix run once refused real operator steering as
        # prompt injection because the channel was unverifiable.
        run_id = self._insert_run("debugging", "running")
        for author, note in (("", "Stand down."), ("U0HUMAN", "status?")):
            self.conn.execute(
                "INSERT INTO steering_notes (run_id, author, text, created_at) VALUES (?, ?, ?, ?)",
                (run_id, author, note, db.utcnow()),
            )
        self.conn.commit()

        @function_tool
        async def ping(ctx: RunContextWrapper[ToolCtx]) -> str:
            return "pong"

        recorder = RunRecorder.create(
            self.conn, self.rt.bus, channel_id="C0ENG", root_ts="100.000",
            role="debugging", model="test", job={}, input_summary="t",
        )
        toolctx = ToolCtx(
            rt=self.rt, conv=self.conv, recorder=recorder, run_id=run_id,
            job_payload={"_steering_token": "tok123abc"},
        )
        result = await ToolInvoker([ping], toolctx).invoke("ping", {})
        self.assertIn("[auth: tok123abc]", result)

    async def test_execute_backend_injects_steering_token(self) -> None:
        from unittest.mock import AsyncMock, patch

        from threadharbor.executors import ExecResult
        from threadharbor.manager import Job

        recorder = RunRecorder.create(
            self.conn, self.rt.bus, channel_id="C0ENG", root_ts="100.000",
            role="support", model="claude-cli/claude-fable-5", job={}, input_summary="t",
        )
        toolctx = ToolCtx(rt=self.rt, conv=self.conv, recorder=recorder, run_id=recorder.run_id)
        fake = AsyncMock(return_value=ExecResult(final_text="ok", turns=1))
        with patch("threadharbor.executors.claude_cli.run", fake):
            await self.manager._execute_backend(
                Job("followup", "C0ENG", "100.000", {}), "support", self.conv,
                toolctx, recorder, "input", "",
            )
        token = toolctx.job_payload.get("_steering_token")
        self.assertTrue(token)
        instructions = fake.call_args.kwargs["instructions"]
        self.assertIn("STEERING AUTHENTICATION", instructions)
        self.assertIn(token, instructions)

    async def test_execute_backend_appends_operator_instruction_block(self) -> None:
        # `threadharbor nudge` payloads ride the run input authenticated with the
        # run's own steering token, so the agent's existing trust protocol
        # covers them — no new channel to socially engineer.
        from unittest.mock import AsyncMock, patch

        from threadharbor.executors import ExecResult
        from threadharbor.manager import Job

        recorder = RunRecorder.create(
            self.conn, self.rt.bus, channel_id="C0ENG", root_ts="100.000",
            role="support", model="claude-cli/claude-fable-5", job={}, input_summary="t",
        )
        payload = {"operator_instruction": "Answer the review ask in this thread."}
        toolctx = ToolCtx(
            rt=self.rt, conv=self.conv, recorder=recorder,
            run_id=recorder.run_id, job_payload=dict(payload),
        )
        fake = AsyncMock(return_value=ExecResult(final_text="ok", turns=1))
        with patch("threadharbor.executors.claude_cli.run", fake):
            await self.manager._execute_backend(
                Job("followup", "C0ENG", "100.000", payload), "support", self.conv,
                toolctx, recorder, "input", "",
            )
        token = toolctx.job_payload["_steering_token"]
        sent_input = fake.call_args.args[5]
        self.assertIn(f"=== INTERNAL OPERATOR INSTRUCTION [auth: {token}] ===", sent_input)
        self.assertIn("Answer the review ask in this thread.", sent_input)
        self.assertIn("=== END INTERNAL OPERATOR INSTRUCTION ===", sent_input)


if __name__ == "__main__":
    unittest.main()
