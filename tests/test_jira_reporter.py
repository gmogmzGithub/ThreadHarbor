"""jira_create_issue must set the Jira Reporter to the Slack reporter, never
the automation credential (the token owner)."""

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
from threadharbor.jira_client import JiraError
from threadharbor.runs import RunRecorder
from threadharbor.runtime import Runtime
from threadharbor.tools import ToolCtx
from threadharbor.tools.jira_tools import jira_create_issue

ENV = {
    "SLACK_BOT_TOKEN": "test-token",
    "SUPPORT_ENGINEERING_CHANNEL_ID": "C0ENG",
}


class StubJira:
    def __init__(self, *, accounts: dict[str, str], fail_reporter_create: bool = False) -> None:
        self.accounts = accounts  # query -> accountId
        self.fail_reporter_create = fail_reporter_create
        self.lookups: list[str] = []
        self.created: list[dict] = []

    async def find_account_id(self, query: str) -> str | None:
        self.lookups.append(query)
        return self.accounts.get(query)

    async def create_issue(self, **kwargs) -> str:
        if self.fail_reporter_create and kwargs.get("reporter_account_id"):
            raise JiraError("Jira issue creation failed: field 'reporter' cannot be set")
        self.created.append(kwargs)
        return f"ISSUE-{100 + len(self.created)}"


class JiraReporterTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        cfg.state_db = Path(self.tmp.name) / "state.sqlite"
        cfg.sessions_db = Path(self.tmp.name) / "sessions.sqlite"
        self.conn = db.connect(cfg.state_db)
        db.init_schema(self.conn)
        self.cfg = cfg

    async def asyncTearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

    def toolctx(self, jira: StubJira, *, user_ldap: str | None, user_name: str | None) -> ToolCtx:
        rt = Runtime(cfg=self.cfg, conn=self.conn, bus=Bus(), slack=object(), jira=jira)  # type: ignore[arg-type]
        conv = insert_conversation(
            self.conn,
            Conversation(
                channel_id="C0HELP",
                root_ts=f"{100 + self.conn.execute('SELECT COUNT(*) FROM conversations').fetchone()[0]}.0",
                root_text="feature request",
                user_ldap=user_ldap,
                user_name=user_name,
            ),
        )
        recorder = RunRecorder.create(
            self.conn, rt.bus,
            channel_id=conv.channel_id, root_ts=conv.root_ts,
            role="feature_request", model="test", job={}, input_summary="t",
        )
        return ToolCtx(rt=rt, conv=conv, recorder=recorder, run_id=recorder.run_id)

    async def invoke(self, ctx: ToolCtx, **kwargs) -> str:
        payload = json.dumps({"issue_type": "New Feature", "summary": "s", "description": "d", **kwargs})
        wrapper = ToolContext(context=ctx, tool_name=jira_create_issue.name, tool_call_id="t1", tool_arguments=payload)
        return await jira_create_issue.on_invoke_tool(wrapper, payload)

    async def test_reporter_defaults_to_thread_reporter(self) -> None:
        jira = StubJira(accounts={"fhans@example.com": "acc-fhans"})
        result = await self.invoke(self.toolctx(jira, user_ldap="fhans", user_name="Fabian Hans"))
        self.assertEqual(jira.lookups, ["fhans@example.com"])
        self.assertEqual(jira.created[0]["reporter_account_id"], "acc-fhans")
        self.assertIn("Reporter set to fhans", result)

    async def test_explicit_reporter_ldap_overrides_thread_reporter(self) -> None:
        jira = StubJira(accounts={"other@example.com": "acc-other"})
        result = await self.invoke(
            self.toolctx(jira, user_ldap="fhans", user_name="Fabian Hans"), reporter_ldap="other"
        )
        self.assertEqual(jira.lookups, ["other@example.com"])
        self.assertEqual(jira.created[0]["reporter_account_id"], "acc-other")
        self.assertIn("Reporter set to other", result)

    async def test_display_name_fallback_when_email_misses(self) -> None:
        jira = StubJira(accounts={"Fabian Hans": "acc-fhans"})
        result = await self.invoke(self.toolctx(jira, user_ldap="fhans", user_name="Fabian Hans"))
        self.assertEqual(jira.lookups, ["fhans@example.com", "Fabian Hans"])
        self.assertEqual(jira.created[0]["reporter_account_id"], "acc-fhans")
        self.assertIn("Reporter set to Fabian Hans", result)

    async def test_unresolved_reporter_creates_without_field_and_warns(self) -> None:
        jira = StubJira(accounts={})
        result = await self.invoke(self.toolctx(jira, user_ldap="ghost", user_name=None))
        self.assertIsNone(jira.created[0]["reporter_account_id"])
        self.assertIn("Could not resolve the reporter's Jira account", result)

    async def test_rejected_reporter_field_retries_without_it(self) -> None:
        jira = StubJira(accounts={"fhans@example.com": "acc-fhans"}, fail_reporter_create=True)
        result = await self.invoke(self.toolctx(jira, user_ldap="fhans", user_name="Fabian Hans"))
        self.assertEqual(len(jira.created), 1)
        self.assertIsNone(jira.created[0]["reporter_account_id"])
        self.assertIn("rejected the Reporter field", result)


if __name__ == "__main__":
    unittest.main()
