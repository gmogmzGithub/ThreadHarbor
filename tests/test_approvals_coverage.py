"""Additional tests for threadharbor/workflows/approvals.py — cover missing lines."""

from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock

from threadharbor import db
from threadharbor.bus import Bus
from threadharbor.config import Config, DEFAULT_CONFIG_PATH
from threadharbor.convo import Conversation, insert_conversation
from threadharbor.events import Inbound
from threadharbor.runtime import Runtime
from threadharbor.workflows.approvals import (
    create_request,
    handle_reply,
    has_pending_approval,
    message_forces_approval,
    requester_is_approver,
)

ENV = {
    "SLACK_BOT_TOKEN": "xoxb-test-not-real",
    "SUPPORT_ENGINEERING_CHANNEL_ID": "C0ENG",
}


class MessageForcesApprovalTests(unittest.TestCase):
    def test_positive(self) -> None:
        self.assertTrue(message_forces_approval("please require approval before starting"))

    def test_negative(self) -> None:
        self.assertFalse(message_forces_approval("just do it"))

    def test_none(self) -> None:
        self.assertFalse(message_forces_approval(None))


class RequesterIsApproverTests(unittest.TestCase):
    def _rt(self) -> Runtime:
        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        return Runtime(cfg=cfg, conn=MagicMock(), bus=Bus(), slack=MagicMock())

    def test_user_id_match(self) -> None:
        rt = self._rt()
        self.assertTrue(requester_is_approver(rt, rt.cfg.approver_user_id, None))

    def test_ldap_match(self) -> None:
        rt = self._rt()
        if rt.cfg.approver_ldaps:
            ldap = list(rt.cfg.approver_ldaps)[0]
            self.assertTrue(requester_is_approver(rt, None, ldap.upper()))

    def test_no_match(self) -> None:
        rt = self._rt()
        self.assertFalse(requester_is_approver(rt, "UNOBODY", "nobody"))


class ApprovalWorkflowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        cfg.state_db = Path(self.tmp.name) / "state.sqlite"
        conn = db.connect(cfg.state_db)
        db.init_schema(conn)
        slack = AsyncMock()
        slack.post_message = AsyncMock(return_value="msg.ts")
        self.rt = Runtime(cfg=cfg, conn=conn, bus=Bus(), slack=slack)
        self.rt.manager = MagicMock()
        self.rt.manager.enqueue_self_improvement = AsyncMock()

    async def asyncTearDown(self) -> None:
        self.rt.conn.close()
        self.tmp.cleanup()

    async def test_existing_request_returns_status(self) -> None:
        conv = Conversation(channel_id="C1", root_ts="1.0", root_text="hi")
        insert_conversation(self.rt.conn, conv)
        result1 = await create_request(
            self.rt, conv, source_ts="1.0", source_text="improve",
            requester_user_id="U1", requester_user_name="User",
            requester_user_ldap="user", approval_summary="s", approval_plan="p",
        )
        result2 = await create_request(
            self.rt, conv, source_ts="1.0", source_text="improve",
            requester_user_id="U1", requester_user_name="User",
            requester_user_ldap="user", approval_summary="s", approval_plan="p",
        )
        self.assertIn("already_recorded", result2)

    async def test_approver_auto_queued(self) -> None:
        conv = Conversation(channel_id="C1", root_ts="2.0", root_text="improve")
        insert_conversation(self.rt.conn, conv)
        result = await create_request(
            self.rt, conv, source_ts="2.0", source_text="improve",
            requester_user_id=self.rt.cfg.approver_user_id,
            requester_user_name="Approver",
            requester_user_ldap=None,
            approval_summary="s", approval_plan="p",
        )
        self.assertEqual(result, "queued")
        self.rt.manager.enqueue_self_improvement.assert_awaited_once()

    async def test_handle_reply_rejection(self) -> None:
        conv = Conversation(channel_id="C1", root_ts="3.0", root_text="improve")
        insert_conversation(self.rt.conn, conv)
        await create_request(
            self.rt, conv, source_ts="3.0", source_text="improve",
            requester_user_id="U1", requester_user_name="User",
            requester_user_ldap="user", approval_summary="s", approval_plan="p",
        )
        inbound = Inbound(
            channel_id="C1", ts="4.0", thread_ts="3.0",
            user_id=self.rt.cfg.approver_user_id,
            text="reject", subtype=None, bot_id=None, app_id=None,
            channel_type=None, event_id=None, raw={},
        )
        await handle_reply(self.rt, inbound)
        row = self.rt.conn.execute(
            "SELECT * FROM self_improvement_requests WHERE channel_id = ? AND root_ts = ?",
            ("C1", "3.0"),
        ).fetchone()
        self.assertEqual(row["approval_status"], "rejected")
        self.assertEqual(row["status"], "rejected")

    async def test_handle_reply_non_approver_ignored(self) -> None:
        conv = Conversation(channel_id="C1", root_ts="5.0", root_text="improve")
        insert_conversation(self.rt.conn, conv)
        await create_request(
            self.rt, conv, source_ts="5.0", source_text="improve",
            requester_user_id="U1", requester_user_name="User",
            requester_user_ldap="user", approval_summary="s", approval_plan="p",
        )
        inbound = Inbound(
            channel_id="C1", ts="6.0", thread_ts="5.0",
            user_id="U_RANDOM",
            text="approve", subtype=None, bot_id=None, app_id=None,
            channel_type=None, event_id=None, raw={},
        )
        await handle_reply(self.rt, inbound)
        row = self.rt.conn.execute(
            "SELECT * FROM self_improvement_requests WHERE channel_id = ? AND root_ts = ?",
            ("C1", "5.0"),
        ).fetchone()
        self.assertEqual(row["approval_status"], "pending")

    async def test_handle_reply_no_pending(self) -> None:
        inbound = Inbound(
            channel_id="C1", ts="7.0", thread_ts="999.0",
            user_id=self.rt.cfg.approver_user_id,
            text="approve", subtype=None, bot_id=None, app_id=None,
            channel_type=None, event_id=None, raw={},
        )
        await handle_reply(self.rt, inbound)

    async def test_handle_reply_neutral_text_ignored(self) -> None:
        conv = Conversation(channel_id="C1", root_ts="8.0", root_text="improve")
        insert_conversation(self.rt.conn, conv)
        await create_request(
            self.rt, conv, source_ts="8.0", source_text="improve",
            requester_user_id="U1", requester_user_name="User",
            requester_user_ldap="user", approval_summary="s", approval_plan="p",
        )
        inbound = Inbound(
            channel_id="C1", ts="9.0", thread_ts="8.0",
            user_id=self.rt.cfg.approver_user_id,
            text="hmm let me think about it",
            subtype=None, bot_id=None, app_id=None,
            channel_type=None, event_id=None, raw={},
        )
        await handle_reply(self.rt, inbound)
        row = self.rt.conn.execute(
            "SELECT * FROM self_improvement_requests WHERE channel_id = ? AND root_ts = ?",
            ("C1", "8.0"),
        ).fetchone()
        self.assertEqual(row["approval_status"], "pending")


if __name__ == "__main__":
    unittest.main()
