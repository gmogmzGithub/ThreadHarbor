"""A run may not claim it recorded guidance unless it actually did."""

from __future__ import annotations

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from agents.tool_context import ToolContext

from threadharbor import db
from threadharbor.bus import Bus
from threadharbor.config import Config, DEFAULT_CONFIG_PATH
from threadharbor.convo import Conversation, insert_conversation
from threadharbor.privacy import PrivacyError
from threadharbor.runs import RunRecorder
from threadharbor.runtime import Runtime
from threadharbor.tools import ToolCtx
from threadharbor.tools.slack_tools import _prepare_outbound

ENV = {"SLACK_BOT_TOKEN": "xoxb-not-real", "SUPPORT_ENGINEERING_CHANNEL_ID": "C0ENG"}


class MemoryClaimGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = TemporaryDirectory()
        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        cfg.state_db = Path(self.tmp.name) / "s.sqlite"
        self.conn = db.connect(cfg.state_db)
        db.init_schema(self.conn)
        self.rt = Runtime(cfg=cfg, conn=self.conn, bus=Bus(), slack=None)  # type: ignore[arg-type]
        conv = insert_conversation(self.conn, Conversation(
            channel_id="C0HELP", root_ts="1.0", root_text="hi",
            user_id="U1", user_name="T", user_ldap="t",
        ))
        rec = RunRecorder.create(self.conn, self.rt.bus, channel_id="C0HELP", root_ts="1.0",
                                 role="support", model="m", job={}, input_summary="s")
        self.c = ToolCtx(rt=self.rt, conv=conv, recorder=rec, run_id=rec.run_id)

    def tearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

    def _record(self) -> None:
        self.conn.execute(
            "INSERT INTO agent_events (run_id, seq, ts, kind, payload) VALUES (?,?,?,?,?)",
            (self.c.run_id, 1, db.utcnow(), "tool_call",
             'mcp__threadharbor__record_standing_guidance({"text": "..."})'),
        )
        self.conn.commit()

    def test_claim_without_a_write_is_refused(self) -> None:
        with self.assertRaises(PrivacyError) as ctx:
            _prepare_outbound("Recorded — now my standard guidance", "slack_reply", self.c)
        self.assertEqual(ctx.exception.code, "unbacked_memory_claim")
        self.assertIn("jot_note does NOT count", str(ctx.exception))

    def test_a_jot_note_does_not_satisfy_the_claim(self) -> None:
        self.conn.execute(
            "INSERT INTO agent_events (run_id, seq, ts, kind, payload) VALUES (?,?,?,?,?)",
            (self.c.run_id, 2, db.utcnow(), "tool_call", 'mcp__threadharbor__jot_note({"scope":"global"})'),
        )
        self.conn.commit()
        with self.assertRaises(PrivacyError):
            _prepare_outbound("knowledge base updated", "slack_reply", self.c)

    def test_claim_after_a_real_write_goes_through(self) -> None:
        self._record()
        body = _prepare_outbound(
            "Done — knowledge base updated, and you're right.", "slack_reply", self.c
        )
        self.assertIn("knowledge base updated", body)

    def test_messages_without_a_claim_are_untouched(self) -> None:
        body = _prepare_outbound("Here's the fix: restart the app.", "slack_reply", self.c)
        self.assertIn("restart the app", body)

    def test_guard_is_skipped_when_no_context_is_available(self) -> None:
        # Some surfaces prepare text outside a run; the guard must not crash.
        self.assertIn("Recorded", _prepare_outbound("Recorded — done", "other", None))


if __name__ == "__main__":
    unittest.main()
