"""Legacy-state migration tests against a synthetic legacy router database."""

from __future__ import annotations

import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from threadharbor import db
from threadharbor.config import Config, DEFAULT_CONFIG_PATH
from threadharbor.migrate import MIGRATION_MARKER, migrate_legacy_state

ENV = {
    "SLACK_BOT_TOKEN": "xoxb-test-not-real",
    "SUPPORT_ENGINEERING_CHANNEL_ID": "C0ENG",
}
HELP = "C000TMP"
INCIDENT = "C000BUG"

LEGACY_SCHEMA = """
CREATE TABLE router_state (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE support_threads (
    slack_channel_id TEXT, root_ts TEXT, root_user_id TEXT, root_user_name TEXT, root_user_ldap TEXT,
    root_text TEXT DEFAULT '', root_permalink TEXT, user_language TEXT DEFAULT 'en',
    request_kind TEXT DEFAULT 'support', source_channel_name TEXT, codex_thread_id TEXT,
    codex_thread_title TEXT, first_threadharbor_reply_ts TEXT, last_followup_ack_source_ts TEXT,
    last_followup_ack_slack_ts TEXT, last_dispatched_reply_ts TEXT, last_seen_reply_ts TEXT,
    status TEXT DEFAULT 'pending_thread', created_at TEXT, updated_at TEXT,
    PRIMARY KEY (slack_channel_id, root_ts)
);
CREATE TABLE engineering_threads (
    engineering_channel_id TEXT, engineering_root_ts TEXT, source_kind TEXT, source_root_ts TEXT,
    source_file_id TEXT, root_user_id TEXT, root_user_name TEXT, root_user_ldap TEXT,
    root_text TEXT DEFAULT '', root_permalink TEXT, codex_thread_id TEXT, codex_thread_title TEXT,
    last_dispatched_reply_ts TEXT, last_seen_reply_ts TEXT, status TEXT DEFAULT 'pending_thread',
    created_at TEXT, updated_at TEXT,
    PRIMARY KEY (engineering_channel_id, engineering_root_ts)
);
CREATE TABLE triage_decisions (
    slack_channel_id TEXT, root_ts TEXT, decision TEXT, confidence REAL DEFAULT 0,
    reason TEXT DEFAULT '', source_ts TEXT, source_text TEXT DEFAULT '',
    created_at TEXT, updated_at TEXT, PRIMARY KEY (slack_channel_id, root_ts)
);
CREATE TABLE support_files (
    file_id TEXT PRIMARY KEY, slack_channel_id TEXT, root_ts TEXT, message_ts TEXT, name TEXT,
    mimetype TEXT, filetype TEXT, size INTEGER, local_path TEXT, download_status TEXT,
    error TEXT, created_at TEXT, updated_at TEXT
);
CREATE TABLE debug_investigations (
    slack_channel_id TEXT, root_ts TEXT, file_id TEXT, source_path TEXT, extraction_dir TEXT,
    codex_thread_id TEXT, pending_worktree_id TEXT, debug_thread_title TEXT, ack_slack_ts TEXT,
    user_result_slack_ts TEXT, engineering_result_slack_ts TEXT, engineering_detail_slack_ts TEXT,
    jira_issue_key TEXT, jira_attachment_id TEXT, mr_url TEXT, status TEXT DEFAULT 'extracted',
    created_at TEXT, updated_at TEXT, PRIMARY KEY (slack_channel_id, root_ts, file_id)
);
CREATE TABLE bug_followups (
    slack_channel_id TEXT, root_ts TEXT, jira_issue_key TEXT, jira_issue_url TEXT,
    evidence_state TEXT, evidence_summary TEXT, debug_request_context TEXT,
    debug_request_slack_ts TEXT, codex_thread_id TEXT, pending_worktree_id TEXT,
    followup_thread_title TEXT, status TEXT, created_at TEXT, updated_at TEXT,
    PRIMARY KEY (slack_channel_id, root_ts)
);
CREATE TABLE jira_intake_records (
    slack_channel_id TEXT, root_ts TEXT, jira_issue_key TEXT, jira_issue_url TEXT, action TEXT,
    issue_type TEXT, comment_id TEXT, created_at TEXT, updated_at TEXT,
    PRIMARY KEY (slack_channel_id, root_ts)
);
CREATE TABLE jira_debug_attachments (
    slack_channel_id TEXT, root_ts TEXT, file_id TEXT, jira_issue_key TEXT, jira_attachment_id TEXT,
    jira_filename TEXT, source_path TEXT, upload_status TEXT, error TEXT, created_at TEXT, updated_at TEXT,
    PRIMARY KEY (slack_channel_id, root_ts, file_id, jira_issue_key)
);
CREATE TABLE jira_evidence_attachments (
    slack_channel_id TEXT, root_ts TEXT, file_id TEXT, jira_issue_key TEXT, jira_attachment_id TEXT,
    jira_filename TEXT, source_path TEXT, evidence_kind TEXT DEFAULT 'slack_evidence',
    upload_status TEXT, error TEXT, created_at TEXT, updated_at TEXT,
    PRIMARY KEY (slack_channel_id, root_ts, file_id, jira_issue_key)
);
CREATE TABLE feature_requests (
    slack_channel_id TEXT, root_ts TEXT, jira_issue_key TEXT, jira_issue_url TEXT, action TEXT,
    response_ts TEXT, created_at TEXT, updated_at TEXT, PRIMARY KEY (slack_channel_id, root_ts)
);
CREATE TABLE dm_responses (
    slack_channel_id TEXT, message_ts TEXT, user_id TEXT, message_text TEXT DEFAULT '',
    response_ts TEXT, created_at TEXT, updated_at TEXT, PRIMARY KEY (slack_channel_id, message_ts)
);
CREATE TABLE closeout_responses (
    slack_channel_id TEXT, root_ts TEXT, source_ts TEXT, reason TEXT, response_ts TEXT,
    reaction_name TEXT, created_at TEXT, updated_at TEXT,
    PRIMARY KEY (slack_channel_id, root_ts, source_ts)
);
CREATE TABLE self_improvement_requests (
    slack_channel_id TEXT, root_ts TEXT, source_ts TEXT, source_channel_name TEXT,
    requester_user_id TEXT, requester_user_name TEXT, requester_user_ldap TEXT,
    source_text TEXT DEFAULT '', permalink TEXT, codex_thread_id TEXT, codex_thread_title TEXT,
    approval_status TEXT DEFAULT 'pending', approval_request_ts TEXT, approval_source_ts TEXT,
    approval_summary TEXT, approval_plan TEXT, commit_sha TEXT, result_reply_ts TEXT,
    failure_reply_ts TEXT, failure_error TEXT, last_dispatched_reply_ts TEXT,
    last_seen_reply_ts TEXT, status TEXT DEFAULT 'pending_thread', created_at TEXT, updated_at TEXT,
    PRIMARY KEY (slack_channel_id, root_ts, source_ts)
);
"""


def build_legacy_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(LEGACY_SCHEMA)
    now = "2026-07-01T00:00:00+00:00"
    conn.executemany(
        "INSERT INTO router_state VALUES (?, ?, ?)",
        [
            ("last_history_ts", "1000.0", now),
            (f"last_history_ts:{HELP}", "2000.5", now),
            (f"last_history_ts:{INCIDENT}", "1500.5", now),
            ("last_engineering_history_ts", "1800.5", now),
            ("last_dm_history_ts", "999.0", now),
            ("slack_bot_user_id", "U0BOT", now),
        ],
    )
    conn.execute(
        """INSERT INTO support_threads (slack_channel_id, root_ts, root_user_id, root_user_name,
           root_user_ldap, root_text, root_permalink, user_language, request_kind, source_channel_name,
           codex_thread_title, first_threadharbor_reply_ts, last_dispatched_reply_ts, status, created_at, updated_at)
           VALUES (?, '100.0', 'U1', 'Alice', 'alice', 'folder selector broken', 'https://x/p100', 'en',
                   'support', 'support-staging', '07/01/2026 - alice - Folder Selector',
                   '100.5', '101.0', 'active', ?, ?)""",
        (HELP, now, now),
    )
    conn.execute(
        """INSERT INTO support_threads (slack_channel_id, root_ts, root_user_id, root_text,
           user_language, request_kind, last_dispatched_reply_ts, status, created_at, updated_at)
           VALUES (?, '110.0', 'U2', 'すごい', 'ja', 'incident', '110.0', 'closed', ?, ?)""",
        (INCIDENT, now, now),
    )
    conn.execute(
        """INSERT INTO engineering_threads (engineering_channel_id, engineering_root_ts, source_kind,
           root_user_id, root_text, codex_thread_title, last_dispatched_reply_ts, status, created_at, updated_at)
           VALUES ('C0ENG', '120.0', 'mention', 'U3', 'router bug', 'Eng Thread', '121.0', 'pending_thread', ?, ?)""",
        (now, now),
    )
    conn.execute(
        "INSERT INTO triage_decisions VALUES (?, '110.0', 'incident', 0.95, 'clear bug', '110.0', 'text', ?, ?)",
        (INCIDENT, now, now),
    )
    conn.execute(
        "INSERT INTO support_files VALUES ('F1', ?, '100.0', '100.2', 'debug.zip', 'application/zip', 'zip', 123, '/tmp/f1', 'downloaded', NULL, ?, ?)",
        (HELP, now, now),
    )
    conn.execute(
        """INSERT INTO debug_investigations (slack_channel_id, root_ts, file_id, source_path,
           extraction_dir, codex_thread_id, jira_issue_key, jira_attachment_id, mr_url, status, created_at, updated_at)
           VALUES (?, '100.0', 'F1', '/tmp/f1', '/tmp/x1', 'T-123', 'ISSUE-1', '900', 'https://mr/1',
                   'result_published', ?, ?)""",
        (HELP, now, now),
    )
    conn.executemany(
        """INSERT INTO bug_followups (slack_channel_id, root_ts, jira_issue_key, jira_issue_url,
           evidence_state, status, codex_thread_id, created_at, updated_at)
           VALUES (?, ?, ?, 'https://j', 'sufficient', ?, ?, ?, ?)""",
        [
            (HELP, "130.0", "ISSUE-2", "thread_created", "T-9", now, now),
            (HELP, "131.0", "ISSUE-3", "pending_worktree", None, now, now),
            (HELP, "132.0", "ISSUE-4", "debug_logs_requested", None, now, now),
        ],
    )
    conn.execute(
        "INSERT INTO jira_intake_records VALUES (?, '100.0', 'ISSUE-1', 'https://j/1', 'created', 'Bug', NULL, ?, ?)",
        (HELP, now, now),
    )
    conn.execute(
        "INSERT INTO jira_debug_attachments VALUES (?, '100.0', 'F1', 'ISSUE-1', '900', 'debug.zip', '/tmp/f1', 'uploaded', NULL, ?, ?)",
        (HELP, now, now),
    )
    conn.execute(
        "INSERT INTO jira_evidence_attachments VALUES (?, '100.0', 'F2', 'ISSUE-1', '901', 'shot.png', '/tmp/f2', 'screenshot', 'uploaded', NULL, ?, ?)",
        (HELP, now, now),
    )
    conn.execute(
        "INSERT INTO feature_requests VALUES (?, '140.0', 'ISSUE-5', 'https://j/5', 'created', '141.0', ?, ?)",
        (HELP, now, now),
    )
    conn.execute(
        "INSERT INTO dm_responses VALUES ('D1', '150.0', 'U4', 'help', '150.5', ?, ?)", (now, now)
    )
    conn.execute(
        "INSERT INTO closeout_responses VALUES (?, '100.0', '101.0', 'resolved', '102.0', 'white_check_mark', ?, ?)",
        (HELP, now, now),
    )
    conn.executemany(
        """INSERT INTO self_improvement_requests (slack_channel_id, root_ts, source_ts,
           requester_user_id, requester_user_ldap, source_text, approval_status, approval_summary,
           approval_plan, commit_sha, last_dispatched_reply_ts, status, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '0', ?, ?, ?)""",
        [
            (INCIDENT, "160.0", "160.0", "U5", "bob", "make threadharbor nicer", "pending", "s", "p", None,
             "pending_approval", now, now),
            (INCIDENT, "170.0", "170.0", "U6", "maintainer", "fix titles", "not_required", "s2", "p2",
             "abc123", "complete", now, now),
        ],
    )
    conn.commit()
    conn.close()


class MigrateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        self.cfg.state_db = Path(self.tmp.name) / "state.sqlite"
        self.legacy_path = Path(self.tmp.name) / "legacy.sqlite"
        build_legacy_db(self.legacy_path)
        self.conn = db.connect(self.cfg.state_db)
        db.init_schema(self.conn)

    def tearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

    def migrate(self, **kwargs):
        return migrate_legacy_state(self.conn, self.cfg, self.legacy_path, **kwargs)

    def test_full_migration_and_idempotency(self) -> None:
        counts = self.migrate()
        self.assertIsNotNone(counts)
        self.assertEqual(counts["conversations"], 3)
        self.assertEqual(counts["cursors"], 3)  # two support channels + engineering
        self.assertEqual(counts["support_files"], 1)
        self.assertEqual(counts["debug_investigations"], 1)
        self.assertEqual(counts["bug_followups"], 2)  # debug_logs_requested skipped
        self.assertEqual(counts["jira_intake"], 1)
        self.assertEqual(counts["jira_attachments"], 2)
        self.assertEqual(counts["feature_requests"], 1)
        self.assertEqual(counts["dm_responses"], 1)
        self.assertEqual(counts["closeout_responses"], 1)
        self.assertEqual(counts["self_improvement_requests"], 2)
        self.assertTrue(db.get_state(self.conn, MIGRATION_MARKER))
        # Second run is a no-op without force.
        self.assertIsNone(self.migrate())
        # Forced re-run inserts nothing new (INSERT OR IGNORE).
        counts2 = self.migrate(force=True)
        self.assertEqual(counts2.get("conversations", 0), 0)

    def test_cursor_mapping_prefers_per_channel_keys(self) -> None:
        self.migrate()
        self.assertEqual(db.get_state(self.conn, f"cursor:{HELP}"), "2000.5")
        self.assertEqual(db.get_state(self.conn, f"cursor:{INCIDENT}"), "1500.5")
        self.assertEqual(db.get_state(self.conn, "cursor:C0ENG"), "1800.5")
        self.assertIsNone(db.get_state(self.conn, "cursor:D1"))  # DM cursor not migrated

    def test_conversation_mapping(self) -> None:
        self.migrate()
        from threadharbor.convo import get_conversation

        support = get_conversation(self.conn, HELP, "100.0")
        self.assertEqual((support.kind, support.status), ("support", "active"))
        self.assertEqual(support.user_ldap, "alice")
        self.assertEqual(support.title, "07/01/2026 - alice - Folder Selector")
        self.assertEqual(support.last_user_reply_ts, "101.0")
        self.assertEqual(support.last_threadharbor_reply_ts, "100.5")

        incident = get_conversation(self.conn, INCIDENT, "110.0")
        self.assertEqual((incident.kind, incident.status, incident.language), ("incident", "closed", "ja"))

        engineering = get_conversation(self.conn, "C0ENG", "120.0")
        self.assertEqual((engineering.kind, engineering.status), ("engineering", "active"))

        # Roots are marked seen so catch-up cannot re-process them.
        self.assertFalse(db.mark_message_seen(self.conn, HELP, "100.0", None))

    def test_debug_and_self_improvement_statuses(self) -> None:
        self.migrate()
        rows = {
            (row["root_ts"], row["file_id"]): row["status"]
            for row in self.conn.execute("SELECT * FROM debug_investigations")
        }
        self.assertEqual(rows[("100.0", "F1")], "published")
        self.assertEqual(rows[("130.0", "evidence-130.0")], "legacy")
        self.assertEqual(rows[("131.0", "evidence-131.0")], "fix_requested")
        self.assertNotIn(("132.0", "evidence-132.0"), rows)

        si = {
            row["source_ts"]: (row["approval_status"], row["status"])
            for row in self.conn.execute("SELECT * FROM self_improvement_requests")
        }
        self.assertEqual(si["160.0"], ("pending", "awaiting_approval"))
        self.assertEqual(si["170.0"], ("not_required", "complete"))

    def test_pending_approval_resumes_via_has_pending_approval(self) -> None:
        self.migrate()
        from threadharbor.bus import Bus
        from threadharbor.runtime import Runtime
        from threadharbor.workflows.approvals import has_pending_approval

        rt = Runtime(cfg=self.cfg, conn=self.conn, bus=Bus(), slack=None)  # type: ignore[arg-type]
        self.assertTrue(has_pending_approval(rt, INCIDENT, "160.0"))
        self.assertFalse(has_pending_approval(rt, INCIDENT, "170.0"))

    def test_missing_legacy_db_is_noop(self) -> None:
        missing = Path(self.tmp.name) / "nope.sqlite"
        self.assertIsNone(migrate_legacy_state(self.conn, self.cfg, missing))
        self.assertIsNone(db.get_state(self.conn, MIGRATION_MARKER))


if __name__ == "__main__":
    unittest.main()
