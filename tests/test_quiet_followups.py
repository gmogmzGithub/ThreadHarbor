"""Followup runs stay status-silent while humans talk among themselves.

2026-08-05: a 40-minute human-to-human conversation in a bot-owned thread
woke eleven followup runs, each flashing a "Triaging..." card ("the humans
are talking. Let the humans talk."). A followup seeds its status card only
when the new burst @mentions ThreadHarbor; otherwise the run starts quiet and its
first real post lifts the silence (covered in test_statuses).
"""

from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from threadharbor import db
from threadharbor.bus import Bus
from threadharbor.config import Config, DEFAULT_CONFIG_PATH
from threadharbor.convo import (
    Conversation,
    get_conversation,
    insert_conversation,
    update_conversation,
)
from threadharbor.executors import ExecResult
from threadharbor.manager import AgentManager, Job
from threadharbor.runs import RunRecorder
from threadharbor.runtime import Runtime

from .test_manager import ENV, FakeSlack


class StatusFakeSlack(FakeSlack):
    def __init__(self) -> None:
        super().__init__()
        self.statuses: list[tuple[str, str, str]] = []

    async def set_thread_status(self, channel, thread_ts, status, *, card_text=None):
        self.statuses.append((channel, thread_ts, card_text or status))


class QuietFollowupTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        cfg.state_db = Path(self.tmp.name) / "state.sqlite"
        cfg.sessions_db = Path(self.tmp.name) / "sessions.sqlite"
        self.conn = db.connect(cfg.state_db)
        db.init_schema(self.conn)
        self.slack = StatusFakeSlack()
        self.rt = Runtime(cfg=cfg, conn=self.conn, bus=Bus(), slack=self.slack)  # type: ignore[arg-type]
        self.rt.bot_user_id = "U0BOT"
        self.manager = AgentManager(self.rt)
        self.conv = insert_conversation(
            self.conn,
            Conversation(
                channel_id="C0HELP", root_ts="100.000", root_text="incident bug",
                user_id="U0JOE", current_agent="incident",
            ),
        )

    async def asyncTearDown(self) -> None:
        await self.manager.close()
        self.conn.close()
        self.tmp.cleanup()

    async def _run_followup(self, thread: list[dict]):
        self.slack.threads[("C0HELP", "100.000")] = thread
        recorder = RunRecorder.create(
            self.conn, self.rt.bus, channel_id="C0HELP", root_ts="100.000",
            role="incident", model="secondary-cli/x", job={}, input_summary="t",
        )
        backend = AsyncMock(return_value=ExecResult(final_text="ok", turns=1))
        with patch.object(self.manager, "_execute_backend", backend):
            await self.manager._execute_job(
                Job("followup", "C0HELP", "100.000", {}), recorder
            )
        toolctx = backend.call_args.args[3]
        return toolctx

    async def test_humans_talking_burst_stays_quiet(self) -> None:
        toolctx = await self._run_followup([
            {"ts": "100.000", "user": "U0JOE", "text": "incident bug"},
            {"ts": "101.000", "user": "U0OWNER", "text": "joe I think it's the cache"},
            {"ts": "102.000", "user": "U0JOE", "text": "agreed, checking now"},
        ])
        self.assertTrue(toolctx.job_payload.get("_status_quiet"))
        self.assertEqual(self.slack.statuses, [])

    async def test_a_mention_in_the_burst_seeds_the_card(self) -> None:
        toolctx = await self._run_followup([
            {"ts": "100.000", "user": "U0JOE", "text": "incident bug"},
            {"ts": "101.000", "user": "U0OWNER", "text": "<@U0BOT> what did the logs say?"},
        ])
        self.assertNotIn("_status_quiet", toolctx.job_payload)
        self.assertEqual(len(self.slack.statuses), 1)
        self.assertIn("Triaging", self.slack.statuses[0][2])

    async def test_a_reply_to_threadharbors_own_message_shows_the_indicator(self) -> None:
        # 2026-08-07: khager answered ThreadHarbor's reply twice without re-@mentioning
        # it; the run investigating his questions ran an hour with no visible
        # indicator. A burst landing on ThreadHarbor's own last message is a reply TO
        # ThreadHarbor — quiet is only for humans talking to each other.
        update_conversation(self.conn, self.conv, last_threadharbor_reply_ts="102.000")
        self.conv = get_conversation(self.conn, "C0HELP", "100.000")
        toolctx = await self._run_followup([
            {"ts": "100.000", "user": "U0JOE", "text": "incident bug"},
            {"ts": "102.000", "user": "U0BOT", "text": "here is what I found"},
            {"ts": "103.000", "user": "U0JOE", "text": "what steps should I take now?"},
        ])
        self.assertNotIn("_status_quiet", toolctx.job_payload)
        self.assertEqual(len(self.slack.statuses), 1)

    async def test_one_human_tagging_another_stays_quiet(self) -> None:
        # A single author is not enough on its own: tagging a teammate is
        # human-to-human even in a bot-owned thread.
        update_conversation(self.conn, self.conv, last_threadharbor_reply_ts="101.000")
        self.conv = get_conversation(self.conn, "C0HELP", "100.000")
        toolctx = await self._run_followup([
            {"ts": "100.000", "user": "U0JOE", "text": "incident bug"},
            {"ts": "101.000", "user": "U0BOT", "text": "my earlier answer"},
            {"ts": "102.000", "user": "U0OWNER", "text": "<@U0JOE> I think it's the cache"},
        ])
        self.assertTrue(toolctx.job_payload.get("_status_quiet"))
        self.assertEqual(self.slack.statuses, [])

    async def test_initial_runs_still_seed_their_card(self) -> None:
        recorder = RunRecorder.create(
            self.conn, self.rt.bus, channel_id="C0HELP", root_ts="100.000",
            role="incident", model="secondary-cli/x", job={}, input_summary="t",
        )
        backend = AsyncMock(return_value=ExecResult(final_text="ok", turns=1))
        with patch.object(self.manager, "_execute_backend", backend):
            await self.manager._execute_job(
                Job("initial", "C0HELP", "100.000", {}), recorder
            )
        self.assertEqual(len(self.slack.statuses), 1)


if __name__ == "__main__":
    unittest.main()
