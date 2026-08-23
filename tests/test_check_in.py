"""check_in classification: ask the reporter instead of guessing resolution."""

from __future__ import annotations

import asyncio
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from threadharbor import db
from threadharbor.agents.registry import TriageDecision, parse_triage_decision
from threadharbor.bus import Bus
from threadharbor.config import Config, DEFAULT_CONFIG_PATH
from threadharbor.convo import Conversation, get_conversation, insert_conversation
from threadharbor.runs import RunRecorder
from threadharbor.runtime import Runtime

from .test_manager import ENV, FakeSlack, RecordingManager


class CheckInMessageTests(unittest.TestCase):
    def test_decision_parses(self) -> None:
        decision = parse_triage_decision(
            '{"decision": "check_in", "confidence": 0.55, "reason": "suggestions, no confirmation"}'
        )
        self.assertIsNotNone(decision)
        self.assertEqual(decision.decision, "check_in")


class CheckInApplyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        cfg.state_db = Path(self.tmp.name) / "state.sqlite"
        cfg.sessions_db = Path(self.tmp.name) / "sessions.sqlite"
        self.conn = db.connect(cfg.state_db)
        db.init_schema(self.conn)
        self.slack = FakeSlack()
        self.rt = Runtime(cfg=cfg, conn=self.conn, bus=Bus(), slack=self.slack)  # type: ignore[arg-type]
        self.manager = RecordingManager(self.rt)
        self.conv = insert_conversation(
            self.conn,
            Conversation(
                channel_id="C000HELP", root_ts="500.000",
                root_text="MCP auth keeps failing", user_id="U0REP",
            ),
        )
        self.recorder = RunRecorder.create(
            self.conn, self.rt.bus, channel_id="C000HELP", root_ts="500.000",
            role="classifier", model="test", job={}, input_summary="t",
        )

    async def asyncTearDown(self) -> None:
        await self.manager.close()
        self.conn.close()
        self.tmp.cleanup()

    async def test_check_in_posts_the_classifier_message_and_arms_receptionist(self) -> None:
        # The classifier writes the nudge for this thread; the harness posts it
        # verbatim and prefixes the reporter's mention.
        decision = TriageDecision(
            decision="check_in", confidence=0.6, reason="unsure",
            check_in_message="is MCP auth still failing for you after the restart?",
        )
        await self.manager._apply_classifier_decision(self.conv, decision, self.recorder)
        self.assertEqual(len(self.slack.posted), 1)
        post = self.slack.posted[0]
        self.assertEqual(post["thread_ts"], "500.000")
        self.assertEqual(
            post["text"], "<@U0REP> is MCP auth still failing for you after the restart?"
        )
        conv = get_conversation(self.conn, "C000HELP", "500.000")
        self.assertEqual(conv.status, "active")
        self.assertEqual(conv.current_agent, "receptionist")
        await asyncio.sleep(0.05)
        self.assertEqual(self.manager.executed, [])  # no agent run spawned

    async def test_mention_not_duplicated_when_already_written(self) -> None:
        decision = TriageDecision(
            decision="check_in", confidence=0.6, reason="unsure",
            check_in_message="<@U0REP> did the auth fix stick?",
        )
        await self.manager._apply_classifier_decision(self.conv, decision, self.recorder)
        self.assertEqual(self.slack.posted[0]["text"], "<@U0REP> did the auth fix stick?")

    async def test_no_composed_message_posts_nothing(self) -> None:
        # No canned fallback: without a composed question the thread is left
        # alone rather than nudged with a stock line.
        decision = TriageDecision(decision="check_in", confidence=0.6, reason="unsure")
        await self.manager._apply_classifier_decision(self.conv, decision, self.recorder)
        self.assertEqual(self.slack.posted, [])
        conv = get_conversation(self.conn, "C000HELP", "500.000")
        self.assertEqual(conv.status, "ignored")

    async def test_check_in_post_failure_falls_back_to_ignored(self) -> None:
        async def broken_post(channel, text, *, thread_ts=None):
            raise RuntimeError("slack down")

        self.slack.post_message = broken_post  # type: ignore[method-assign]
        decision = TriageDecision(
            decision="check_in", confidence=0.6, reason="unsure",
            check_in_message="still broken?",
        )
        await self.manager._apply_classifier_decision(self.conv, decision, self.recorder)
        conv = get_conversation(self.conn, "C000HELP", "500.000")
        self.assertEqual(conv.status, "ignored")


if __name__ == "__main__":
    unittest.main()
