"""Severed consult tool calls: retries attach to the prior run, never duplicate."""

from __future__ import annotations

import asyncio
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from threadharbor import db
from threadharbor.bus import Bus
from threadharbor.config import Config, DEFAULT_CONFIG_PATH
from threadharbor.convo import Conversation, insert_conversation
from threadharbor.runs import RunRecorder
from threadharbor.runtime import Runtime
from threadharbor.tools import ToolCtx
from threadharbor.tools import consult_tools
from threadharbor.tools.consult_tools import (
    _attach_to_existing_consult,
    _consult_task_hash,
    _run_sub_agent,
)

ENV = {
    "SLACK_BOT_TOKEN": "[REDACTED:slack-access-token]",
    "SUPPORT_ENGINEERING_CHANNEL_ID": "C0ENG",
}


class _RoleModel:
    def __init__(self, model: str) -> None:
        self.model = model


class ConsultSalvageTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        cfg.state_db = Path(self.tmp.name) / "state.sqlite"
        cfg.sessions_db = Path(self.tmp.name) / "sessions.sqlite"
        self.conn = db.connect(cfg.state_db)
        db.init_schema(self.conn)
        self.rt = Runtime(cfg=cfg, conn=self.conn, bus=Bus(), slack=None)  # type: ignore[arg-type]
        self.conv = insert_conversation(
            self.conn,
            Conversation(channel_id="C0ENG", root_ts="300.000", root_text="fix it"),
        )

    async def asyncTearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

    def _toolctx(self) -> ToolCtx:
        recorder = RunRecorder.create(
            self.conn, self.rt.bus, channel_id="C0ENG", root_ts="300.000",
            role="debugging", model="test", job={}, input_summary="t",
        )
        return ToolCtx(rt=self.rt, conv=self.conv, recorder=recorder, run_id=recorder.run_id)

    def _prior_consult(self, task_hash: str, status: str, final_output: str | None) -> int:
        recorder = RunRecorder.create(
            self.conn, self.rt.bus, channel_id="C0ENG", root_ts="300.000",
            role="plan_review_1", model="secondary-cli/secondary-opus-4-8",
            job={"kind": "consult", "parent_run_id": 1, "task_hash": task_hash},
            input_summary="review",
        )
        self.conn.execute(
            "UPDATE agent_runs SET status = ?, final_output = ? WHERE id = ?",
            (status, final_output, recorder.run_id),
        )
        self.conn.commit()
        return recorder.run_id

    async def test_completed_orphan_is_delivered_not_duplicated(self) -> None:
        task_hash = _consult_task_hash("plan_review_1", "PLAN v1", "evidence")
        run_id = self._prior_consult(task_hash, "succeeded", "REVIEW: ISSUES — 2 findings")
        before = self.conn.execute("SELECT COUNT(*) FROM agent_runs").fetchone()[0]
        result = await _run_sub_agent(
            self._toolctx(), "plan_review_1", _RoleModel("secondary-cli/secondary-opus-4-8"),
            "PLAN v1", "evidence",
        )
        self.assertIn(f"delivered from completed run {run_id}", result)
        self.assertIn("REVIEW: ISSUES", result)
        # The toolctx recorder is the only new run; no duplicate reviewer spawned.
        after = self.conn.execute("SELECT COUNT(*) FROM agent_runs").fetchone()[0]
        self.assertEqual(after, before + 1)

    async def test_in_flight_consult_is_awaited(self) -> None:
        task_hash = _consult_task_hash("plan_review_1", "PLAN v2", "ctx")
        run_id = self._prior_consult(task_hash, "running", None)
        original_poll = consult_tools.ATTACH_POLL_SECONDS
        consult_tools.ATTACH_POLL_SECONDS = 0.01
        self.addCleanup(setattr, consult_tools, "ATTACH_POLL_SECONDS", original_poll)

        async def finish_soon() -> None:
            await asyncio.sleep(0.05)
            self.conn.execute(
                "UPDATE agent_runs SET status = 'succeeded', final_output = 'APPROVED' WHERE id = ?",
                (run_id,),
            )
            self.conn.commit()

        task = asyncio.create_task(finish_soon())
        result = await _attach_to_existing_consult(
            self._toolctx(), "plan_review_1", task_hash, _RoleModel("m")
        )
        await task
        self.assertIsNotNone(result)
        self.assertIn("APPROVED", result)
        self.assertIn(f"run {run_id}", result)

    async def test_still_running_past_patience_tells_agent_to_recall(self) -> None:
        task_hash = _consult_task_hash("plan_review_1", "PLAN v3", "ctx")
        run_id = self._prior_consult(task_hash, "running", None)
        self.rt.cfg.tool_call_timeout_seconds = 0  # immediate deadline
        result = await _attach_to_existing_consult(
            self._toolctx(), "plan_review_1", task_hash, _RoleModel("m")
        )
        self.assertIn(f"still running as run {run_id}", result)
        self.assertIn("Call this tool again", result)

    async def test_failed_or_missing_prior_does_not_block_fresh_spawn(self) -> None:
        task_hash = _consult_task_hash("plan_review_1", "PLAN v4", "ctx")
        self._prior_consult(task_hash, "failed", None)
        self.assertIsNone(await _attach_to_existing_consult(
            self._toolctx(), "plan_review_1", task_hash, _RoleModel("m")
        ))
        self.assertIsNone(await _attach_to_existing_consult(
            self._toolctx(), "plan_review_1", "0000000000000000", _RoleModel("m")
        ))

    async def test_succeeded_with_empty_output_is_ignored(self) -> None:
        task_hash = _consult_task_hash("plan_review_1", "PLAN v5", "ctx")
        self._prior_consult(task_hash, "succeeded", "   ")
        self.assertIsNone(await _attach_to_existing_consult(
            self._toolctx(), "plan_review_1", task_hash, _RoleModel("m")
        ))


if __name__ == "__main__":
    unittest.main()
