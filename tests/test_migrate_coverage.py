"""Additional tests for threadharbor/migrate.py — cover missing lines."""

from __future__ import annotations

import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from threadharbor import db
from threadharbor.config import Config, DEFAULT_CONFIG_PATH
from threadharbor.migrate import (
    _conversation_status,
    _investigation_status,
    migrate_legacy_state,
)

ENV = {
    "SLACK_BOT_TOKEN": "xoxb-test-not-real",
    "SUPPORT_ENGINEERING_CHANNEL_ID": "",
}


class InvestigationStatusTests(unittest.TestCase):
    def test_published(self) -> None:
        self.assertEqual(_investigation_status("published"), "published")

    def test_thread_created_legacy(self) -> None:
        self.assertEqual(_investigation_status("thread_created"), "legacy")

    def test_pending_worktree_legacy(self) -> None:
        self.assertEqual(_investigation_status("pending_worktree"), "legacy")

    def test_other_extracted(self) -> None:
        self.assertEqual(_investigation_status("something_else"), "extracted")

    def test_empty_extracted(self) -> None:
        self.assertEqual(_investigation_status(""), "extracted")


class MigrateEngineeringChannelFromLegacyTests(unittest.TestCase):
    def test_engineering_channel_discovered_from_legacy(self) -> None:
        with TemporaryDirectory() as tmp:
            cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
            cfg.state_db = Path(tmp) / "state.sqlite"
            cfg.engineering_channel_id = None
            conn = db.connect(cfg.state_db)
            db.init_schema(conn)

            legacy_path = Path(tmp) / "legacy.sqlite"
            legacy = sqlite3.connect(str(legacy_path))
            legacy.execute("CREATE TABLE router_state (key TEXT PRIMARY KEY, value TEXT)")
            legacy.execute("INSERT INTO router_state VALUES ('last_engineering_history_ts', '99.0')")
            legacy.execute("CREATE TABLE engineering_threads (engineering_channel_id TEXT, engineering_root_ts TEXT, root_user_id TEXT, root_user_name TEXT, root_user_ldap TEXT, root_text TEXT, root_permalink TEXT, primary_thread_title TEXT, status TEXT, last_dispatched_reply_ts TEXT, created_at TEXT)")
            legacy.execute(
                "INSERT INTO engineering_threads VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("C0DISCOVERED", "1.0", "U1", "User", "user", "text", "link", "title", "active", "2.0", "2024-01-01"),
            )
            legacy.commit()
            legacy.close()

            counts = migrate_legacy_state(conn, cfg, legacy_path, force=True)
            self.assertIsNotNone(counts)
            self.assertGreater(counts.get("conversations", 0), 0)
            conn.close()

    def test_engineering_channel_empty_table(self) -> None:
        with TemporaryDirectory() as tmp:
            cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
            cfg.state_db = Path(tmp) / "state.sqlite"
            cfg.engineering_channel_id = None
            conn = db.connect(cfg.state_db)
            db.init_schema(conn)

            legacy_path = Path(tmp) / "legacy.sqlite"
            legacy = sqlite3.connect(str(legacy_path))
            legacy.execute("CREATE TABLE router_state (key TEXT PRIMARY KEY, value TEXT)")
            legacy.execute("CREATE TABLE engineering_threads (engineering_channel_id TEXT, engineering_root_ts TEXT, root_user_id TEXT, root_user_name TEXT, root_user_ldap TEXT, root_text TEXT, root_permalink TEXT, primary_thread_title TEXT, status TEXT, last_dispatched_reply_ts TEXT, created_at TEXT)")
            legacy.commit()
            legacy.close()

            counts = migrate_legacy_state(conn, cfg, legacy_path, force=True)
            self.assertIsNotNone(counts)
            conn.close()


class MigrateJiraEvidenceAttachmentsTests(unittest.TestCase):
    def test_evidence_kind_column_used(self) -> None:
        with TemporaryDirectory() as tmp:
            cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
            cfg.state_db = Path(tmp) / "state.sqlite"
            conn = db.connect(cfg.state_db)
            db.init_schema(conn)

            legacy_path = Path(tmp) / "legacy.sqlite"
            legacy = sqlite3.connect(str(legacy_path))
            legacy.execute("CREATE TABLE router_state (key TEXT PRIMARY KEY, value TEXT)")
            legacy.execute(
                "CREATE TABLE jira_evidence_attachments ("
                "slack_channel_id TEXT, root_ts TEXT, file_id TEXT, "
                "jira_issue_key TEXT, jira_attachment_id TEXT, jira_filename TEXT, "
                "evidence_kind TEXT, upload_status TEXT, error TEXT, created_at TEXT)"
            )
            legacy.execute(
                "INSERT INTO jira_evidence_attachments VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("C1", "1.0", "F1", "ISSUE-1", "att1", "file.txt", "screenshot", "uploaded", None, "2024-01-01"),
            )
            legacy.execute(
                "INSERT INTO jira_evidence_attachments VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("C1", "2.0", "F2", "ISSUE-2", "att2", "file2.txt", None, "uploaded", None, "2024-01-01"),
            )
            legacy.commit()
            legacy.close()

            counts = migrate_legacy_state(conn, cfg, legacy_path, force=True)
            self.assertIsNotNone(counts)
            self.assertEqual(counts.get("jira_attachments", 0), 2)

            rows = conn.execute("SELECT kind FROM jira_attachments ORDER BY file_id").fetchall()
            self.assertEqual(rows[0]["kind"], "screenshot")
            self.assertEqual(rows[1]["kind"], "evidence")
            conn.close()


if __name__ == "__main__":
    unittest.main()
