"""Published fixes accept revision dispatches; legacy and live runs stay guarded."""

from __future__ import annotations

import asyncio
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from threadharbor import db
from threadharbor.convo import Conversation, insert_conversation
from threadharbor.bus import Bus
from threadharbor.config import Config, DEFAULT_CONFIG_PATH
from threadharbor.runs import RunRecorder
from threadharbor.runtime import Runtime

from .test_manager import ENV, FakeSlack, RecordingManager


class RevisionDispatchTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        cfg.state_db = Path(self.tmp.name) / "state.sqlite"
        cfg.sessions_db = Path(self.tmp.name) / "sessions.sqlite"
        self.conn = db.connect(cfg.state_db)
        db.init_schema(self.conn)
        self.rt = Runtime(cfg=cfg, conn=self.conn, bus=Bus(), slack=FakeSlack())  # type: ignore[arg-type]
        self.manager = RecordingManager(self.rt)
        self.conv = insert_conversation(
            self.conn,
            Conversation(channel_id="C0ENG", root_ts="400.000", root_text="bug"),
        )

    async def asyncTearDown(self) -> None:
        await self.manager.close()
        self.conn.close()
        self.tmp.cleanup()

    def _investigation(self, status: str, run_status: str | None = "succeeded") -> None:
        run_id = None
        if run_status is not None:
            recorder = RunRecorder.create(
                self.conn, self.rt.bus, channel_id="C0ENG", root_ts="400.000",
                role="debugging", model="test", job={}, input_summary="t",
            )
            self.conn.execute(
                "UPDATE agent_runs SET status = ? WHERE id = ?", (run_status, recorder.run_id)
            )
            run_id = recorder.run_id
        self.conn.execute(
            "INSERT INTO debug_investigations (channel_id, root_ts, file_id, source_path, "
            "jira_issue_key, status, run_id, created_at, updated_at) "
            "VALUES ('C0ENG', '400.000', 'F0ZIP', '', 'ISSUE-202', ?, ?, ?, ?)",
            (status, run_id, db.utcnow(), db.utcnow()),
        )
        self.conn.commit()

    async def _drain(self) -> None:
        for _ in range(50):
            await asyncio.sleep(0.01)
            if self.manager.executed:
                return

    async def test_published_fix_accepts_revision(self) -> None:
        self._investigation("published")
        result = await self.manager.request_debugging(
            self.conv, jira_key="ISSUE-202",
            evidence_summary="Retarget the fix to beta-latest per Oleksandr.",
            file_id="F0ZIP",
        )
        self.assertIn("Debugging run queued", result)
        await self._drain()
        self.assertEqual(self.manager.executed[0].kind, "debugging")
        # Revision dispatches are flagged so their status seed says follow-up
        # work, never "Debugging...".
        self.assertTrue(self.manager.executed[0].payload["revision"])
        row = self.conn.execute(
            "SELECT status FROM debug_investigations WHERE file_id = 'F0ZIP'"
        ).fetchone()
        self.assertNotEqual(row["status"], "published")  # reset for the new run

    async def test_revision_run_status_seed_is_follow_up(self) -> None:
        from pathlib import Path
        from unittest.mock import AsyncMock, patch

        from threadharbor.manager import AgentManager
        from tempfile import TemporaryDirectory as TD

        from .test_ci_watch import StatusFakeSlack
        from .test_manager_coverage import FakeResult, _make_rt

        with TD() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            status_slack = StatusFakeSlack()
            rt.slack = status_slack  # type: ignore[assignment]
            mgr = AgentManager(rt)
            insert_conversation(rt.conn, Conversation(
                channel_id="C0ENG", root_ts="7.0", root_text="merge them", status="active",
            ))
            rt.conn.execute(
                "INSERT INTO debug_investigations (channel_id, root_ts, file_id, source_path, "
                "jira_issue_key, status, created_at, updated_at) "
                "VALUES ('C0ENG', '7.0', 'F7', '', 'ISSUE-7', 'fix_requested', '2026-01-01', '2026-01-01')",
            )
            rt.conn.commit()
            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id="C0ENG", root_ts="7.0",
                role="debugging", model="stub", job={"kind": "debugging"}, input_summary="t",
            )
            from threadharbor.manager import Job as MJob

            with patch("threadharbor.manager.prepare_worktree", new_callable=AsyncMock,
                       return_value=Path(tmp) / "wt7"), \
                 patch.object(mgr, "_execute_backend", new_callable=AsyncMock,
                              return_value=FakeResult()):
                (Path(tmp) / "wt7").mkdir()
                await mgr._execute_job(
                    MJob("debugging", "C0ENG", "7.0",
                         {"file_id": "F7", "jira_key": "ISSUE-7",
                          "evidence_summary": "merge !1 and !2", "revision": True}),
                    recorder,
                )
            cards = [s["card_text"] for s in status_slack.statuses if s.get("card_text")]
            self.assertIn("Working the requested follow-up...", cards)
            self.assertNotIn("Debugging...", cards)
            await mgr.close()
            rt.conn.close()

    async def test_legacy_still_refused(self) -> None:
        self._investigation("legacy")
        result = await self.manager.request_debugging(
            self.conv, jira_key="ISSUE-202", evidence_summary="x", file_id="F0ZIP",
        )
        self.assertIn("status legacy", result)
        self.assertEqual(self.manager.executed, [])

    async def test_live_run_still_refused(self) -> None:
        self._investigation("fix_running", run_status="running")
        result = await self.manager.request_debugging(
            self.conv, jira_key="ISSUE-202", evidence_summary="x", file_id="F0ZIP",
        )
        self.assertIn("already exists", result)
        self.assertEqual(self.manager.executed, [])


if __name__ == "__main__":
    unittest.main()
