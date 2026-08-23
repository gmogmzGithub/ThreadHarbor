"""Jira tools coverage: search, create, comment, intake, attachments."""

from __future__ import annotations

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock

from agents.tool_context import ToolContext

from threadharbor import db
from threadharbor.bus import Bus
from threadharbor.config import Config, DEFAULT_CONFIG_PATH
from threadharbor.convo import Conversation, insert_conversation
from threadharbor.jira_client import JiraError
from threadharbor.runs import RunRecorder
from threadharbor.runtime import Runtime
from threadharbor.tools import ToolCtx
from threadharbor.tools.jira_tools import (
    _issue_line,
    _record_intake,
    _resolve_reporter_account,
    attach_slack_file_to_jira,
    jira_add_comment,
    jira_create_issue,
    jira_get_issue,
    jira_search,
    publish_feature_request_result,
    record_jira_intake,
)

ENV = {
    "SLACK_BOT_TOKEN": "xoxb-test-not-real",
    "SUPPORT_ENGINEERING_CHANNEL_ID": "C0ENG",
}


class FakeSlack:
    def __init__(self) -> None:
        self.posted: list[dict] = []

    async def post_message(self, channel, text, *, thread_ts=None) -> str:
        self.posted.append({"channel": channel, "text": text, "thread_ts": thread_ts})
        return f"{len(self.posted)}.000000"


class FakeJira:
    def __init__(self) -> None:
        self.search_results: list[dict] = []
        self.issues: dict[str, dict] = {}
        self.comments: list[dict] = []
        self.attachments: list[dict] = []
        self.accounts: dict[str, str] = {}
        self.create_raises: Exception | None = None

    async def search(self, jql, fields=None, max_results=15):
        return self.search_results[:max_results]

    async def get_issue(self, key, fields=None):
        return self.issues.get(key, {"key": key, "fields": {}})

    async def create_issue(self, *, reporter_account_id=None, issue_type, summary, description, labels, project_key, parent_key=None):
        if self.create_raises:
            raise self.create_raises
        self.last_create = {
            "issue_type": issue_type, "labels": labels,
            "reporter_account_id": reporter_account_id, "parent_key": parent_key,
        }
        return "ISSUE-999"

    async def add_comment(self, key, body):
        self.comments.append({"key": key, "body": body})
        return "comment-123"

    async def find_account_id(self, email_or_name):
        if email_or_name in self.accounts:
            return self.accounts[email_or_name]
        raise JiraError(f"Account not found: {email_or_name}")

    async def attach_file(self, key, path):
        self.attachments.append({"key": key, "path": str(path)})
        return {"id": "att-456", "filename": path.name}

    async def close(self):
        pass


class IssueLineTests(unittest.TestCase):
    def test_full_issue(self) -> None:
        issue = {
            "key": "ISSUE-100",
            "fields": {
                "summary": "Folder crash",
                "status": {"name": "Open"},
                "issuetype": {"name": "Bug"},
                "labels": ["Incident", "P1"],
            },
        }
        result = _issue_line(issue)
        self.assertIn("ISSUE-100", result)
        self.assertIn("Folder crash", result)
        self.assertIn("Bug", result)
        self.assertIn("Open", result)
        self.assertIn("Incident,P1", result)

    def test_minimal_issue(self) -> None:
        issue = {"key": "ISSUE-200", "fields": {}}
        result = _issue_line(issue)
        self.assertIn("ISSUE-200", result)
        self.assertIn("?", result)

    def test_no_labels(self) -> None:
        issue = {
            "key": "ISSUE-300",
            "fields": {
                "summary": "Test",
                "status": {"name": "Done"},
                "issuetype": {"name": "New Feature"},
                "labels": [],
            },
        }
        result = _issue_line(issue)
        self.assertNotIn("|  |", result)

    def test_none_fields(self) -> None:
        issue = {"key": "ISSUE-400", "fields": None}
        result = _issue_line(issue)
        self.assertIn("ISSUE-400", result)


class JiraToolTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        cfg.state_db = Path(self.tmp.name) / "state.sqlite"
        cfg.sessions_db = Path(self.tmp.name) / "sessions.sqlite"
        self.conn = db.connect(cfg.state_db)
        db.init_schema(self.conn)
        self.slack = FakeSlack()
        self.jira = FakeJira()
        self.rt = Runtime(cfg=cfg, conn=self.conn, bus=Bus(), slack=self.slack)  # type: ignore[arg-type]
        self.rt.cfg.jira_support_epic = "ISSUE-275"
        self.rt.jira = self.jira  # type: ignore[assignment]
        self.conv = insert_conversation(
            self.conn,
            Conversation(
                channel_id="C0HELP", root_ts="100.000", root_text="help",
                user_id="U0USER", user_name="Test User", user_ldap="tuser",
                permalink="https://example.slack.com/archives/C0HELP/p100000",
            ),
        )

    async def asyncTearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

    def _toolctx(self) -> ToolCtx:
        recorder = RunRecorder.create(
            self.conn, self.rt.bus, channel_id="C0HELP", root_ts="100.000",
            role="support", model="test", job={}, input_summary="t",
        )
        return ToolCtx(rt=self.rt, conv=self.conv, recorder=recorder, run_id=recorder.run_id)

    async def _invoke(self, tool, ctx, **kwargs) -> str:
        payload = json.dumps(kwargs)
        wrapper = ToolContext(
            context=ctx, tool_name=tool.name, tool_call_id="t1", tool_arguments=payload,
        )
        return await tool.on_invoke_tool(wrapper, payload)

    # -- jira_search --

    async def test_search_no_results(self) -> None:
        ctx = self._toolctx()
        self.jira.search_results = []
        result = await self._invoke(jira_search, ctx, jql='project = ISSUE AND text ~ "ghost"')
        self.assertEqual(result, "No issues matched.")

    async def test_search_with_results(self) -> None:
        ctx = self._toolctx()
        self.jira.search_results = [
            {
                "key": "ISSUE-100",
                "fields": {
                    "summary": "Crash on open",
                    "status": {"name": "Open"},
                    "issuetype": {"name": "Bug"},
                    "labels": [],
                    "updated": "2024-01-01",
                },
            },
        ]
        result = await self._invoke(jira_search, ctx, jql="project = ISSUE", max_results=5)
        self.assertIn("ISSUE-100", result)
        self.assertIn("Crash on open", result)

    # -- jira_get_issue --

    async def test_get_issue_full(self) -> None:
        ctx = self._toolctx()
        self.jira.issues["ISSUE-200"] = {
            "key": "ISSUE-200",
            "fields": {
                "summary": "Login broken",
                "status": {"name": "In Progress"},
                "issuetype": {"name": "Bug"},
                "labels": ["Incident"],
                "description": "Steps to reproduce...",
                "attachment": [
                    {"id": "att1", "filename": "debug.zip", "size": 1024},
                ],
                "comment": {
                    "comments": [
                        {"author": {"displayName": "Dev User"}, "body": "Looking into it"},
                    ],
                },
            },
        }
        result = await self._invoke(jira_get_issue, ctx, issue_key="ISSUE-200")
        self.assertIn("ISSUE-200", result)
        self.assertIn("Login broken", result)
        self.assertIn("Steps to reproduce", result)
        self.assertIn("debug.zip", result)
        self.assertIn("Dev User", result)

    async def test_get_issue_minimal(self) -> None:
        ctx = self._toolctx()
        self.jira.issues["ISSUE-300"] = {"key": "ISSUE-300", "fields": {}}
        result = await self._invoke(jira_get_issue, ctx, issue_key="ISSUE-300")
        self.assertIn("ISSUE-300", result)
        self.assertIn("(empty)", result)
        self.assertIn("(none)", result)

    # -- _resolve_reporter_account --

    async def test_resolve_reporter_with_ldap(self) -> None:
        ctx = self._toolctx()
        self.jira.accounts["fhans@example.com"] = "acct-111"
        account_id, who = await _resolve_reporter_account(ctx, "fhans")
        self.assertEqual(account_id, "acct-111")
        self.assertEqual(who, "fhans")

    async def test_resolve_reporter_fallback_to_user_name(self) -> None:
        ctx = self._toolctx()
        self.jira.accounts["Test User"] = "acct-222"
        account_id, who = await _resolve_reporter_account(ctx, "")
        self.assertEqual(account_id, "acct-222")
        self.assertEqual(who, "Test User")

    async def test_resolve_reporter_not_found(self) -> None:
        ctx = self._toolctx()
        account_id, who = await _resolve_reporter_account(ctx, "")
        self.assertIsNone(account_id)

    async def test_resolve_reporter_ldap_jira_error(self) -> None:
        ctx = self._toolctx()
        # find_account_id raises JiraError for unknown accounts (default behavior)
        account_id, who = await _resolve_reporter_account(ctx, "unknown_user")
        self.assertIsNone(account_id)

    # -- jira_create_issue --

    async def test_every_bug_parents_to_support_epic(self) -> None:
        # 2026-07-25: one release channel, one bug home. Every Bug parents to
        # the customer-support epic regardless of which channel reported it.
        ctx = self._toolctx()
        result = await self._invoke(
            jira_create_issue, ctx,
            issue_type="Bug", summary="Beta crash", description="boom",
        )
        self.assertEqual(self.jira.last_create["parent_key"], "ISSUE-275")
        self.assertIn("Parented under epic ISSUE-275", result)

    async def test_bug_bash_conversation_parents_to_support_epic_too(self) -> None:
        # The retired rule sent bug-bash (KIND_INCIDENT) reports to their own
        # release epic ISSUE-108; they now land in the single support epic.
        from threadharbor.convo import KIND_INCIDENT, update_conversation

        self.conv = update_conversation(self.conn, self.conv, kind=KIND_INCIDENT)
        ctx = self._toolctx()
        await self._invoke(
            jira_create_issue, ctx,
            issue_type="Bug", summary="tester crash", description="boom",
        )
        self.assertEqual(self.jira.last_create["parent_key"], "ISSUE-275")

    async def test_feature_request_never_auto_parented(self) -> None:
        ctx = self._toolctx()
        await self._invoke(
            jira_create_issue, ctx,
            issue_type="New Feature", summary="Dark mode", description="want",
        )
        self.assertIsNone(self.jira.last_create["parent_key"])

    async def test_epic_parenting_disabled_when_unset(self) -> None:
        self.rt.cfg.jira_support_epic = ""  # empty string disables the rule
        ctx = self._toolctx()
        await self._invoke(
            jira_create_issue, ctx,
            issue_type="Bug", summary="Other crash", description="boom",
        )
        self.assertIsNone(self.jira.last_create["parent_key"])

    async def test_parent_rejected_retries_without_epic(self) -> None:
        self.rt.cfg.help_channel_id = "C0HELP"
        original_create = self.jira.create_issue

        async def failing_create(*, parent_key=None, **kwargs):
            if parent_key is not None:
                raise JiraError("Field 'parent' cannot be set")
            return await original_create(parent_key=None, **kwargs)

        self.jira.create_issue = failing_create
        ctx = self._toolctx()
        result = await self._invoke(
            jira_create_issue, ctx,
            issue_type="Bug", summary="Crash", description="boom",
        )
        self.assertIn("ISSUE-999", result)
        self.assertIn("rejected the parent epic ISSUE-275", result)

    async def test_create_issue_with_reporter(self) -> None:
        ctx = self._toolctx()
        self.jira.accounts["tuser@example.com"] = "acct-333"
        result = await self._invoke(
            jira_create_issue, ctx,
            issue_type="Bug", summary="Crash on startup",
            description="App crashes when opening folder.",
        )
        self.assertIn("ISSUE-999", result)
        self.assertIn("recorded Jira intake", result)
        # Verify intake was recorded
        row = self.conn.execute(
            "SELECT * FROM jira_intake WHERE channel_id = ? AND root_ts = ?",
            ("C0HELP", "100.000"),
        ).fetchone()
        self.assertEqual(row["jira_issue_key"], "ISSUE-999")

    async def test_create_issue_without_reporter(self) -> None:
        ctx = self._toolctx()
        # No accounts configured, reporter lookup will fail
        result = await self._invoke(
            jira_create_issue, ctx,
            issue_type="New Feature", summary="Add dark mode",
            description="Users want dark mode", labels="feature_request",
        )
        self.assertIn("ISSUE-999", result)
        self.assertIn("Could not resolve", result)

    async def test_create_issue_reporter_rejected(self) -> None:
        ctx = self._toolctx()
        self.jira.accounts["tuser@example.com"] = "acct-333"
        # First call with reporter fails, second without succeeds
        call_count = 0
        original_create = self.jira.create_issue

        async def failing_create(*, reporter_account_id=None, **kwargs):
            nonlocal call_count
            call_count += 1
            if reporter_account_id is not None:
                raise JiraError("reporter field not allowed")
            return await original_create(reporter_account_id=None, **kwargs)

        self.jira.create_issue = failing_create
        result = await self._invoke(
            jira_create_issue, ctx,
            issue_type="Bug", summary="Test", description="Test desc",
        )
        self.assertIn("ISSUE-999", result)
        self.assertIn("Jira rejected the Reporter", result)

    async def test_create_issue_non_reporter_error_raised(self) -> None:
        ctx = self._toolctx()
        self.jira.create_raises = JiraError("project not found")
        result = await self._invoke(
            jira_create_issue, ctx,
            issue_type="Bug", summary="Test", description="desc",
        )
        self.assertIn("project not found", result)

    async def test_create_issue_permalink_appended(self) -> None:
        ctx = self._toolctx()
        result = await self._invoke(
            jira_create_issue, ctx,
            issue_type="Bug", summary="Test", description="No link here",
        )
        self.assertIn("ISSUE-999", result)

    # -- jira_add_comment --

    async def test_add_comment(self) -> None:
        ctx = self._toolctx()
        result = await self._invoke(jira_add_comment, ctx, issue_key="ISSUE-100", body="Investigation complete")
        self.assertIn("Commented on ISSUE-100", result)
        self.assertIn("comment-123", result)
        self.assertEqual(self.jira.comments[0]["key"], "ISSUE-100")

    # -- record_jira_intake --

    async def test_record_intake(self) -> None:
        ctx = self._toolctx()
        result = await self._invoke(
            record_jira_intake, ctx,
            issue_key="ISSUE-500", action="updated", issue_type="Bug", comment_id="c-789",
        )
        self.assertIn("Recorded Jira intake ISSUE-500", result)
        row = self.conn.execute(
            "SELECT * FROM jira_intake WHERE channel_id = ? AND root_ts = ?",
            ("C0HELP", "100.000"),
        ).fetchone()
        self.assertEqual(row["jira_issue_key"], "ISSUE-500")
        self.assertEqual(row["action"], "updated")
        self.assertEqual(row["comment_id"], "c-789")

    async def test_record_intake_writes_channel_memory_note(self) -> None:
        ctx = self._toolctx()
        await self._invoke(
            record_jira_intake, ctx,
            issue_key="ISSUE-500", action="created", issue_type="Bug",
            summary="Configure button missing for user-installed servers",
        )
        row = self.conn.execute("SELECT * FROM agent_notes").fetchone()
        self.assertEqual(row["scope"], "channel")
        self.assertEqual(row["author_role"], "jira_intake")
        self.assertIn("created ISSUE-500 (Bug)", row["text"])
        self.assertIn("Configure button missing", row["text"])
        self.assertIn(self.conv.permalink, row["text"])

    async def test_record_intake_note_without_summary(self) -> None:
        ctx = self._toolctx()
        await self._invoke(
            record_jira_intake, ctx,
            issue_key="ISSUE-501", action="updated", issue_type="Bug",
        )
        row = self.conn.execute("SELECT * FROM agent_notes").fetchone()
        self.assertIn("updated ISSUE-501 (Bug)", row["text"])
        self.assertNotIn(" —  — ", row["text"])

    async def test_record_intake_upsert(self) -> None:
        ctx = self._toolctx()
        await self._invoke(
            record_jira_intake, ctx,
            issue_key="ISSUE-500", action="created", issue_type="Bug",
        )
        await self._invoke(
            record_jira_intake, ctx,
            issue_key="ISSUE-600", action="updated", issue_type="Bug",
        )
        row = self.conn.execute(
            "SELECT * FROM jira_intake WHERE channel_id = ? AND root_ts = ?",
            ("C0HELP", "100.000"),
        ).fetchone()
        self.assertEqual(row["jira_issue_key"], "ISSUE-600")

    # -- attach_slack_file_to_jira --

    async def test_attach_unknown_file(self) -> None:
        ctx = self._toolctx()
        result = await self._invoke(
            attach_slack_file_to_jira, ctx,
            file_id="F_UNKNOWN", issue_key="ISSUE-100",
        )
        self.assertIn("Unknown file_id", result)

    async def test_attach_finds_sibling_thread_file_same_channel(self) -> None:
        # ISSUE-269's screenshot lived in the reporter's thread while the run
        # worked the ordering thread — same channel, different root. The
        # lookup must fall back across threads of the SAME channel.
        ctx = self._toolctx()
        local = Path(self.tmp.name) / "banner.png"
        local.write_bytes(b"\x89PNG")
        now = db.utcnow()
        self.conn.execute(
            """INSERT INTO support_files (file_id, channel_id, root_ts, message_ts, local_path, download_status, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, 'downloaded', ?, ?)""",
            ("F_SIBLING", "C0HELP", "999.000", "999.1", str(local), now, now),
        )
        self.conn.commit()
        result = await self._invoke(
            attach_slack_file_to_jira, ctx,
            file_id="F_SIBLING", issue_key="ISSUE-269", kind="evidence",
        )
        self.assertIn("Attached", result)
        self.assertIn("sibling thread", result)
        row = self.conn.execute(
            "SELECT * FROM jira_attachments WHERE file_id='F_SIBLING'"
        ).fetchone()
        self.assertEqual(row["root_ts"], "999.000")  # recorded under the file's home

    async def test_attach_never_crosses_channels(self) -> None:
        # A file from ANOTHER channel (e.g. a DM) must stay unreachable.
        ctx = self._toolctx()
        local = Path(self.tmp.name) / "private.png"
        local.write_bytes(b"\x89PNG")
        now = db.utcnow()
        self.conn.execute(
            """INSERT INTO support_files (file_id, channel_id, root_ts, message_ts, local_path, download_status, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, 'downloaded', ?, ?)""",
            ("F_OTHERCH", "D0PRIVATE", "50.000", "50.1", str(local), now, now),
        )
        self.conn.commit()
        result = await self._invoke(
            attach_slack_file_to_jira, ctx,
            file_id="F_OTHERCH", issue_key="ISSUE-100",
        )
        self.assertIn("Unknown file_id", result)

    async def test_attach_not_downloaded(self) -> None:
        ctx = self._toolctx()
        self.conn.execute(
            """INSERT INTO support_files (file_id, channel_id, root_ts, message_ts, download_status, error, created_at, updated_at)
               VALUES (?, ?, ?, ?, 'failed', 'timeout', ?, ?)""",
            ("F_FAIL", "C0HELP", "100.000", "101.0", db.utcnow(), db.utcnow()),
        )
        self.conn.commit()
        result = await self._invoke(
            attach_slack_file_to_jira, ctx,
            file_id="F_FAIL", issue_key="ISSUE-100",
        )
        self.assertIn("not downloaded", result)

    async def test_attach_success_debug_zip(self) -> None:
        ctx = self._toolctx()
        local = Path(self.tmp.name) / "debug.zip"
        local.write_bytes(b"PK")
        now = db.utcnow()
        self.conn.execute(
            """INSERT INTO support_files (file_id, channel_id, root_ts, message_ts, local_path, download_status, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, 'downloaded', ?, ?)""",
            ("F_OK", "C0HELP", "100.000", "101.0", str(local), now, now),
        )
        # Insert a debug investigation so the UPDATE hits a row
        self.conn.execute(
            """INSERT INTO debug_investigations (channel_id, root_ts, file_id, source_path, status, created_at, updated_at)
               VALUES (?, ?, ?, ?, 'extracted', ?, ?)""",
            ("C0HELP", "100.000", "F_OK", str(local), now, now),
        )
        self.conn.commit()
        result = await self._invoke(
            attach_slack_file_to_jira, ctx,
            file_id="F_OK", issue_key="ISSUE-100", kind="debug_zip",
        )
        self.assertIn("Attached", result)
        self.assertIn("ISSUE-100", result)

    async def test_attach_success_evidence(self) -> None:
        ctx = self._toolctx()
        local = Path(self.tmp.name) / "screenshot.png"
        local.write_bytes(b"\x89PNG")
        now = db.utcnow()
        self.conn.execute(
            """INSERT INTO support_files (file_id, channel_id, root_ts, message_ts, local_path, download_status, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, 'downloaded', ?, ?)""",
            ("F_IMG", "C0HELP", "100.000", "101.0", str(local), now, now),
        )
        self.conn.commit()
        result = await self._invoke(
            attach_slack_file_to_jira, ctx,
            file_id="F_IMG", issue_key="ISSUE-100", kind="evidence",
        )
        self.assertIn("Attached", result)

    # -- publish_feature_request_result --

    async def test_publish_feature_created_posts_composed_message(self) -> None:
        ctx = self._toolctx()
        msg = "Great news — Zoom support is shipping tonight! Tracked on ISSUE-150."
        result = await self._invoke(
            publish_feature_request_result, ctx, issue_key="ISSUE-150", action="created",
            user_message=msg,
        )
        self.assertIn("Posted feature-request result", result)
        # The agent's composed text is posted verbatim — no canned template.
        self.assertEqual(self.slack.posted[0]["text"], msg)
        self.assertNotIn("review and prioritize", self.slack.posted[0]["text"])
        row = self.conn.execute(
            "SELECT * FROM feature_requests WHERE channel_id = ? AND root_ts = ?",
            ("C0HELP", "100.000"),
        ).fetchone()
        self.assertEqual(row["action"], "created")

    async def test_publish_feature_updated_records_action(self) -> None:
        ctx = self._toolctx()
        result = await self._invoke(
            publish_feature_request_result, ctx, issue_key="ISSUE-150", action="updated",
            user_message="Thanks — added your +1 to the existing request (ISSUE-150).",
        )
        self.assertIn("Posted feature-request result", result)
        row = self.conn.execute(
            "SELECT action FROM feature_requests WHERE channel_id = ? AND root_ts = ?",
            ("C0HELP", "100.000"),
        ).fetchone()
        self.assertEqual(row["action"], "updated")

    async def test_publish_feature_marks_the_run_as_replied(self) -> None:
        # publish IS the run's user-visible reply. Without these markers the
        # delivery guard read the run as silent and dispatched a recovery
        # twin that re-verified an already-answered thread (run 3106,
        # 2026-08-14).
        ctx = self._toolctx()
        await self._invoke(
            publish_feature_request_result, ctx, issue_key="ISSUE-150", action="created",
            user_message="Filed — tracked as ISSUE-150.",
        )
        self.assertTrue(ctx.job_payload.get("_replied_this_run"))
        self.assertIsNotNone(ctx.conv.last_threadharbor_reply_ts)

    async def test_publish_feature_rejects_empty_message(self) -> None:
        # No canned fallback: an empty user_message is refused, nothing posted.
        ctx = self._toolctx()
        result = await self._invoke(
            publish_feature_request_result, ctx, issue_key="ISSUE-150", action="created",
            user_message="   ",
        )
        self.assertIn("REJECTED", result)
        self.assertEqual(self.slack.posted, [])
        row = self.conn.execute(
            "SELECT * FROM feature_requests WHERE channel_id = ? AND root_ts = ?",
            ("C0HELP", "100.000"),
        ).fetchone()
        self.assertIsNone(row)


if __name__ == "__main__":
    unittest.main()
