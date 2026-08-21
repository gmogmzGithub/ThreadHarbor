"""dm_user: the only tool that reaches somebody who never asked ThreadHarbor anything."""

from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock

from agents.tool_context import ToolContext

from threadharbor import db
from threadharbor.agents.registry import tools_for_role
from threadharbor.bus import Bus
from threadharbor.config import (
    Config,
    DEFAULT_CONFIG_PATH,
    ROLE_ENGINEERING,
    ROLE_FEATURE,
    ROLE_INCIDENT,
    ROLE_RECEPTIONIST,
    ROLE_SUPPORT,
    ROLE_TRIAGE,
)
from threadharbor.convo import Conversation, insert_conversation
from threadharbor.runs import RunRecorder
from threadharbor.runtime import Runtime
from threadharbor.tools import ToolCtx
from threadharbor.tools.dm_tools import MAX_DM_CHARS, MAX_DMS_PER_RUN, dm_user

ENV = {"SLACK_BOT_TOKEN": "xoxb-test-not-real", "SUPPORT_ENGINEERING_CHANNEL_ID": "C0ENG"}
RECIPIENT = "U0RECIPIENT"
APPROVER = "U000OWNER"


class FakeSlack:
    def __init__(self) -> None:
        self.posted: list[dict] = []
        self.opened: list[str] = []
        self.open_error: Exception | None = None
        self.post_error: Exception | None = None

    async def open_dm(self, user_id: str) -> str:
        if self.open_error is not None:
            raise self.open_error
        self.opened.append(user_id)
        return f"D{user_id}"

    async def post_message(self, channel: str, text: str, *, thread_ts=None) -> str:
        if self.post_error is not None:
            raise self.post_error
        self.posted.append({"channel": channel, "text": text})
        return f"{len(self.posted)}.0"


class DmToolTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = TemporaryDirectory()
        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        cfg.state_db = Path(self.tmp.name) / "state.sqlite"
        conn = db.connect(cfg.state_db)
        db.init_schema(conn)
        self.slack = FakeSlack()
        self.rt = Runtime(cfg=cfg, conn=conn, bus=Bus(), slack=self.slack)
        self.rt.bot_user_id = "U000REPORTER"
        self.conv = Conversation(channel_id="C0ENG", root_ts="1.0", root_text="deprecation")
        insert_conversation(conn, self.conv)
        self.recorder = RunRecorder.create(
            conn, self.rt.bus, channel_id="C0ENG", root_ts="1.0",
            role=ROLE_ENGINEERING, model="stub", job={}, input_summary="t",
        )
        self.ctx = ToolCtx(
            rt=self.rt, conv=self.conv, recorder=self.recorder, run_id=self.recorder.run_id
        )

    def tearDown(self) -> None:
        self.rt.conn.close()
        self.tmp.cleanup()

    async def _send(self, **kwargs) -> str:
        payload = {"user_id": RECIPIENT, "text": "Your build stops working Aug 30.",
                   "authorized_by": APPROVER}
        payload.update(kwargs)
        wrapper = ToolContext(
            context=self.ctx, tool_name="dm_user", tool_call_id="t1", tool_arguments="{}"
        )
        import json

        return await dm_user.on_invoke_tool(wrapper, json.dumps(payload))

    # --- the capability itself -------------------------------------------------

    async def test_a_send_opens_the_dm_and_records_the_authorization(self) -> None:
        result = await self._send()
        self.assertIn("Sent to", result)
        self.assertEqual(self.slack.opened, [RECIPIENT])
        self.assertEqual(self.slack.posted[0]["channel"], f"D{RECIPIENT}")
        row = self.rt.conn.execute("SELECT * FROM dm_sends").fetchone()
        self.assertEqual(row["user_id"], RECIPIENT)
        self.assertEqual(row["authorized_by"], APPROVER)
        self.assertEqual(row["author_role"], ROLE_ENGINEERING)
        self.assertEqual(row["run_id"], self.recorder.run_id)

    # --- only engineering has it ----------------------------------------------

    def test_no_public_facing_role_can_dm(self) -> None:
        for role in (ROLE_SUPPORT, ROLE_TRIAGE, ROLE_INCIDENT, ROLE_FEATURE, ROLE_RECEPTIONIST):
            names = {getattr(tool, "name", str(tool)) for tool in tools_for_role(role)}
            self.assertNotIn("dm_user", names, role)
        engineering = {getattr(t, "name", str(t)) for t in tools_for_role(ROLE_ENGINEERING)}
        self.assertIn("dm_user", engineering)

    # --- authorization is not optional ----------------------------------------

    async def test_an_unauthorized_send_is_refused(self) -> None:
        for bad in ("", "   ", "maintainer", "co-maintainer@example.com"):
            result = await self._send(authorized_by=bad)
            self.assertIn("REJECTED", result, bad)
            self.assertIn("do not send it", result)
        self.assertEqual(self.slack.posted, [])

    async def test_a_recipient_must_be_a_slack_id(self) -> None:
        for bad in ("elattanzio", "", "not an id"):
            result = await self._send(user_id=bad)
            self.assertIn("REJECTED", result, bad)
        self.assertEqual(self.slack.posted, [])

    async def test_threadharbor_cannot_dm_itself(self) -> None:
        result = await self._send(user_id="U000REPORTER")
        self.assertIn("ThreadHarbor's own user id", result)
        self.assertEqual(self.slack.posted, [])

    # --- content rules --------------------------------------------------------

    async def test_empty_and_oversize_are_refused(self) -> None:
        self.assertIn("empty message", await self._send(text="   "))
        self.assertIn("REJECTED", await self._send(text="z" * (MAX_DM_CHARS + 1)))
        self.assertEqual(self.slack.posted, [])

    async def test_the_managed_folder_guard_applies_to_dms_too(self) -> None:
        # on_invoke_tool turns a PrivacyError into the model-facing string, so
        # assert on what the agent is told AND on nothing having been sent.
        result = await self._send(
            text="To fix this, move ~/threadharbor-workspace/threadharbor-managed to the Trash first."
        )
        self.assertIn("Refusing to post", result)
        self.assertIn("chat history", result)
        self.assertEqual(self.slack.posted, [])

    async def test_the_retired_apology_template_cannot_be_dmed(self) -> None:
        result = await self._send(
            text="I've hit a temporary problem and paused work on this for now."
        )
        self.assertIn("Refusing to post", result)
        self.assertIn("never to be used again", result)
        self.assertEqual(self.slack.posted, [])

    # --- nobody gets the same notice twice ------------------------------------

    async def test_an_identical_message_is_never_sent_twice(self) -> None:
        await self._send()
        again = await self._send()
        self.assertIn("ALREADY SENT", again)
        self.assertEqual(len(self.slack.posted), 1)

    async def test_a_different_message_to_the_same_person_still_sends(self) -> None:
        await self._send()
        await self._send(text="Following up: the cutoff moved to Sept 15.")
        self.assertEqual(len(self.slack.posted), 2)

    # --- blast radius ---------------------------------------------------------

    async def test_the_per_run_cap_stops_a_runaway_campaign(self) -> None:
        from threadharbor.db import utcnow

        for index in range(MAX_DMS_PER_RUN):
            self.rt.conn.execute(
                "INSERT INTO dm_sends (user_id, run_id, author_role, authorized_by, "
                "text_hash, created_at) VALUES (?,?,?,?,?,?)",
                (f"U{index:07d}", self.recorder.run_id, ROLE_ENGINEERING, APPROVER,
                 f"h{index}", utcnow()),
            )
        self.rt.conn.commit()
        result = await self._send()
        self.assertIn("REJECTED", result)
        self.assertIn(str(MAX_DMS_PER_RUN), result)
        self.assertIn("who is left", result)
        self.assertEqual(self.slack.posted, [])

    # --- failure reporting ----------------------------------------------------

    async def test_a_missing_scope_is_explained_not_worked_around(self) -> None:
        self.slack.open_error = RuntimeError("Slack API error: missing_scope")
        result = await self._send()
        self.assertIn("im:write", result)
        self.assertIn("reinstall", result)
        self.assertIn("do", result.lower())
        self.assertEqual(self.rt.conn.execute("SELECT COUNT(*) FROM dm_sends").fetchone()[0], 0)

    async def test_other_open_failures_are_reported(self) -> None:
        self.slack.open_error = RuntimeError("channel_not_found")
        self.assertIn("Could not open a DM", await self._send())

    async def test_a_delivery_failure_records_nothing(self) -> None:
        self.slack.post_error = RuntimeError("ratelimited")
        result = await self._send()
        self.assertIn("Could not deliver", result)
        self.assertEqual(self.rt.conn.execute("SELECT COUNT(*) FROM dm_sends").fetchone()[0], 0)

    async def test_an_unknown_run_still_records_a_role(self) -> None:
        self.ctx.run_id = 999999
        await self._send()
        row = self.rt.conn.execute("SELECT author_role FROM dm_sends").fetchone()
        self.assertEqual(row["author_role"], "unknown")

    async def test_a_human_may_ask_for_their_own_copy(self) -> None:
        result = await self._send(user_id=APPROVER)
        self.assertIn("Sent to", result)


class ManifestScopeTests(unittest.TestCase):
    def test_im_write_is_declared(self) -> None:
        """The tool is useless without it, so the manifest must ask for it."""
        import yaml

        manifest = yaml.safe_load(
            (Path(__file__).resolve().parent.parent / "slack" / "manifest.yaml").read_text()
        )
        scopes = manifest["oauth_config"]["scopes"]["bot"]
        self.assertIn("im:write", scopes)
        self.assertIn("chat:write", scopes)


if __name__ == "__main__":
    unittest.main()
