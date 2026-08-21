"""One-time migration of legacy router state into the new schema.

The legacy Codex-router kept its state in .local/threadharbor-support-router.sqlite.
On first boot the new bot imports that state so nothing starts from scratch:
channel cursors, conversations (support + engineering), files, triage
decisions, Jira intake/attachments, feature requests, DM/closeout dedupe,
debug investigations, bug followups, and self-improvement requests (including
pending approvals, which resume waiting for the approver's reply).

Idempotent: guarded by a router_state marker and INSERT OR IGNORE everywhere.
The legacy database is opened read-only and never modified.
"""

from __future__ import annotations

import logging
import sqlite3
from pathlib import Path

from .config import Config
from .db import get_state, set_state, utcnow

logger = logging.getLogger("threadharbor.migrate")

MIGRATION_MARKER = "legacy_migrated_at"
LEGACY_DB_NAME = "threadharbor-support-router.sqlite"
# The legacy bot's unqualified history cursor belonged to the original help
# channel; pinned so later help-channel config changes don't rewrite history.
LEGACY_HELP_CHANNEL_ID = "C000TMP"

# Legacy support_threads.status -> conversations.status
def _conversation_status(legacy_status: str) -> str:
    return "closed" if "closed" in (legacy_status or "") else "active"


# Legacy debug_investigations.status -> new status
def _investigation_status(legacy_status: str) -> str:
    status = legacy_status or ""
    if "published" in status:
        return "published"
    if status in {"thread_created", "pending_worktree"}:
        return "legacy"  # a Codex fix thread existed; do not start another
    return "extracted"


# Legacy self_improvement_requests.status -> new status
_SI_STATUS = {
    "complete": "complete",
    "pending_approval": "awaiting_approval",
    "pending_worktree": "queued",
    "pending_thread": "queued",
    "blocked": "blocked",
}


def _has_table(legacy: sqlite3.Connection, name: str) -> bool:
    row = legacy.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone()
    return row is not None


def legacy_db_path(cfg: Config) -> Path:
    return cfg.local_dir / LEGACY_DB_NAME


def migrate_legacy_state(
    conn: sqlite3.Connection,
    cfg: Config,
    legacy_path: Path | None = None,
    *,
    force: bool = False,
) -> dict[str, int] | None:
    """Import legacy router state. Returns per-table counts, or None if skipped."""
    path = Path(legacy_path) if legacy_path else legacy_db_path(cfg)
    if get_state(conn, MIGRATION_MARKER) and not force:
        return None
    if not path.is_file():
        logger.info("no legacy state database at %s; nothing to migrate", path)
        return None

    legacy = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    legacy.row_factory = sqlite3.Row
    counts: dict[str, int] = {}
    now = utcnow()

    def bump(table: str, cursor: sqlite3.Cursor) -> None:
        counts[table] = counts.get(table, 0) + (cursor.rowcount if cursor.rowcount > 0 else 0)

    try:
        # -- channel cursors --------------------------------------------------
        engineering_channel = cfg.engineering_channel_id
        if not engineering_channel and _has_table(legacy, "engineering_threads"):
            row = legacy.execute(
                "SELECT DISTINCT engineering_channel_id FROM engineering_threads LIMIT 1"
            ).fetchone()
            engineering_channel = row[0] if row else None

        cursor_targets: dict[str, str] = {}
        for row in legacy.execute("SELECT key, value FROM router_state"):
            key, value = row["key"], row["value"]
            if key == "last_history_ts":
                # Pinned to the original help channel (see LEGACY_HELP_CHANNEL_ID).
                cursor_targets.setdefault(LEGACY_HELP_CHANNEL_ID, value)
            elif key.startswith("last_history_ts:"):
                cursor_targets[key.split(":", 1)[1]] = value
            elif key == "last_engineering_history_ts" and engineering_channel:
                cursor_targets[engineering_channel] = value
        for channel_id, value in cursor_targets.items():
            existing = get_state(conn, f"cursor:{channel_id}")
            if existing is None or float(value) > float(existing):
                set_state(conn, f"cursor:{channel_id}", value)
                counts["cursors"] = counts.get("cursors", 0) + 1

        # -- conversations from support_threads -------------------------------
        if _has_table(legacy, "support_threads"):
            for row in legacy.execute("SELECT * FROM support_threads"):
                cursor = conn.execute(
                    """
                    INSERT OR IGNORE INTO conversations (
                        channel_id, root_ts, kind, status, channel_name, user_id, user_name,
                        user_ldap, root_text, permalink, language, title,
                        last_threadharbor_reply_ts, last_user_reply_ts, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        row["slack_channel_id"],
                        row["root_ts"],
                        row["request_kind"] or "support",
                        _conversation_status(row["status"]),
                        row["source_channel_name"],
                        row["root_user_id"],
                        row["root_user_name"],
                        row["root_user_ldap"],
                        row["root_text"] or "",
                        row["root_permalink"],
                        row["user_language"] or "en",
                        row["codex_thread_title"],
                        row["first_threadharbor_reply_ts"],
                        row["last_dispatched_reply_ts"],
                        row["created_at"] or now,
                        now,
                    ),
                )
                bump("conversations", cursor)
                conn.execute(
                    "INSERT OR IGNORE INTO messages_seen (channel_id, ts, event_id, created_at) VALUES (?, ?, 'legacy', ?)",
                    (row["slack_channel_id"], row["root_ts"], now),
                )

        # -- conversations from engineering_threads ---------------------------
        if _has_table(legacy, "engineering_threads"):
            for row in legacy.execute("SELECT * FROM engineering_threads"):
                cursor = conn.execute(
                    """
                    INSERT OR IGNORE INTO conversations (
                        channel_id, root_ts, kind, status, channel_name, user_id, user_name,
                        user_ldap, root_text, permalink, language, title,
                        last_threadharbor_reply_ts, last_user_reply_ts, created_at, updated_at
                    ) VALUES (?, ?, 'engineering', ?, 'engineering', ?, ?, ?, ?, ?, 'en', ?, NULL, ?, ?, ?)
                    """,
                    (
                        row["engineering_channel_id"],
                        row["engineering_root_ts"],
                        _conversation_status(row["status"]),
                        row["root_user_id"],
                        row["root_user_name"],
                        row["root_user_ldap"],
                        row["root_text"] or "",
                        row["root_permalink"],
                        row["codex_thread_title"],
                        row["last_dispatched_reply_ts"],
                        row["created_at"] or now,
                        now,
                    ),
                )
                bump("conversations", cursor)
                conn.execute(
                    "INSERT OR IGNORE INTO messages_seen (channel_id, ts, event_id, created_at) VALUES (?, ?, 'legacy', ?)",
                    (row["engineering_channel_id"], row["engineering_root_ts"], now),
                )

        # -- triage decisions --------------------------------------------------
        if _has_table(legacy, "triage_decisions"):
            for row in legacy.execute("SELECT * FROM triage_decisions"):
                cursor = conn.execute(
                    """
                    INSERT OR IGNORE INTO triage_decisions
                        (channel_id, root_ts, decision, confidence, reason, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        row["slack_channel_id"],
                        row["root_ts"],
                        row["decision"],
                        row["confidence"],
                        row["reason"] or "",
                        row["created_at"] or now,
                    ),
                )
                bump("triage_decisions", cursor)

        # -- files --------------------------------------------------------------
        if _has_table(legacy, "support_files"):
            for row in legacy.execute("SELECT * FROM support_files"):
                cursor = conn.execute(
                    """
                    INSERT OR IGNORE INTO support_files
                        (file_id, channel_id, root_ts, message_ts, name, mimetype, filetype,
                         size, local_path, download_status, error, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        row["file_id"],
                        row["slack_channel_id"],
                        row["root_ts"],
                        row["message_ts"],
                        row["name"],
                        row["mimetype"],
                        row["filetype"],
                        row["size"],
                        row["local_path"],
                        row["download_status"] or "pending",
                        row["error"],
                        row["created_at"] or now,
                        now,
                    ),
                )
                bump("support_files", cursor)

        # -- debug investigations ------------------------------------------------
        if _has_table(legacy, "debug_investigations"):
            for row in legacy.execute("SELECT * FROM debug_investigations"):
                cursor = conn.execute(
                    """
                    INSERT OR IGNORE INTO debug_investigations
                        (channel_id, root_ts, file_id, source_path, extraction_dir, run_id,
                         jira_issue_key, jira_attachment_id, mr_url, ack_slack_ts,
                         user_result_slack_ts, engineering_result_slack_ts, status,
                         created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        row["slack_channel_id"],
                        row["root_ts"],
                        row["file_id"],
                        row["source_path"] or "",
                        row["extraction_dir"],
                        row["jira_issue_key"],
                        row["jira_attachment_id"],
                        row["mr_url"],
                        row["ack_slack_ts"],
                        row["user_result_slack_ts"],
                        row["engineering_result_slack_ts"],
                        _investigation_status(row["status"]),
                        row["created_at"] or now,
                        now,
                    ),
                )
                bump("debug_investigations", cursor)

        # -- bug followups -> debug_investigations (evidence-based fix runs) ------
        if _has_table(legacy, "bug_followups"):
            for row in legacy.execute("SELECT * FROM bug_followups"):
                status = row["status"] or ""
                if status == "debug_logs_requested":
                    continue  # still waiting on the reporter; agent will re-request if needed
                new_status = "legacy" if status == "thread_created" else "fix_requested"
                cursor = conn.execute(
                    """
                    INSERT OR IGNORE INTO debug_investigations
                        (channel_id, root_ts, file_id, source_path, extraction_dir, run_id,
                         jira_issue_key, status, created_at, updated_at)
                    VALUES (?, ?, ?, '', NULL, NULL, ?, ?, ?, ?)
                    """,
                    (
                        row["slack_channel_id"],
                        row["root_ts"],
                        f"evidence-{row['root_ts']}",
                        row["jira_issue_key"],
                        new_status,
                        row["created_at"] or now,
                        now,
                    ),
                )
                bump("bug_followups", cursor)

        # -- Jira intake -----------------------------------------------------------
        if _has_table(legacy, "jira_intake_records"):
            for row in legacy.execute("SELECT * FROM jira_intake_records"):
                cursor = conn.execute(
                    """
                    INSERT OR IGNORE INTO jira_intake
                        (channel_id, root_ts, jira_issue_key, action, issue_type, comment_id,
                         created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        row["slack_channel_id"],
                        row["root_ts"],
                        row["jira_issue_key"],
                        row["action"],
                        row["issue_type"],
                        row["comment_id"],
                        row["created_at"] or now,
                        now,
                    ),
                )
                bump("jira_intake", cursor)

        # -- Jira attachments --------------------------------------------------------
        for table, default_kind, kind_column in (
            ("jira_debug_attachments", "debug_zip", None),
            ("jira_evidence_attachments", "evidence", "evidence_kind"),
        ):
            if not _has_table(legacy, table):
                continue
            for row in legacy.execute(f"SELECT * FROM {table}"):  # noqa: S608 - fixed names
                kind = row[kind_column] if kind_column and row[kind_column] else default_kind
                cursor = conn.execute(
                    """
                    INSERT OR IGNORE INTO jira_attachments
                        (channel_id, root_ts, file_id, jira_issue_key, jira_attachment_id,
                         jira_filename, kind, upload_status, error, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        row["slack_channel_id"],
                        row["root_ts"],
                        row["file_id"],
                        row["jira_issue_key"],
                        row["jira_attachment_id"],
                        row["jira_filename"],
                        kind,
                        row["upload_status"] or "uploaded",
                        row["error"],
                        row["created_at"] or now,
                        now,
                    ),
                )
                bump("jira_attachments", cursor)

        # -- feature requests -----------------------------------------------------
        if _has_table(legacy, "feature_requests"):
            for row in legacy.execute("SELECT * FROM feature_requests"):
                cursor = conn.execute(
                    """
                    INSERT OR IGNORE INTO feature_requests
                        (channel_id, root_ts, jira_issue_key, action, response_ts, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        row["slack_channel_id"],
                        row["root_ts"],
                        row["jira_issue_key"],
                        row["action"],
                        row["response_ts"],
                        row["created_at"] or now,
                        now,
                    ),
                )
                bump("feature_requests", cursor)

        # -- DM + closeout dedupe ----------------------------------------------------
        if _has_table(legacy, "dm_responses"):
            for row in legacy.execute("SELECT * FROM dm_responses"):
                cursor = conn.execute(
                    """
                    INSERT OR IGNORE INTO dm_responses
                        (channel_id, message_ts, user_id, response_ts, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        row["slack_channel_id"],
                        row["message_ts"],
                        row["user_id"],
                        row["response_ts"],
                        row["created_at"] or now,
                    ),
                )
                bump("dm_responses", cursor)
        if _has_table(legacy, "closeout_responses"):
            for row in legacy.execute("SELECT * FROM closeout_responses"):
                cursor = conn.execute(
                    """
                    INSERT OR IGNORE INTO closeout_responses
                        (channel_id, root_ts, source_ts, reason, response_ts, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        row["slack_channel_id"],
                        row["root_ts"],
                        row["source_ts"],
                        row["reason"],
                        row["response_ts"],
                        row["created_at"] or now,
                    ),
                )
                bump("closeout_responses", cursor)

        # -- self-improvement requests (pending approvals keep waiting) --------------
        if _has_table(legacy, "self_improvement_requests"):
            for row in legacy.execute("SELECT * FROM self_improvement_requests"):
                cursor = conn.execute(
                    """
                    INSERT OR IGNORE INTO self_improvement_requests
                        (channel_id, root_ts, source_ts, requester_user_id, requester_user_name,
                         requester_user_ldap, source_text, permalink, approval_status,
                         approval_request_ts, approval_source_ts, approval_summary, approval_plan,
                         run_id, commit_sha, result_reply_ts, failure_error, status,
                         created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        row["slack_channel_id"],
                        row["root_ts"],
                        row["source_ts"],
                        row["requester_user_id"],
                        row["requester_user_name"],
                        row["requester_user_ldap"],
                        row["source_text"] or "",
                        row["permalink"],
                        row["approval_status"] or "pending",
                        row["approval_request_ts"],
                        row["approval_source_ts"],
                        row["approval_summary"],
                        row["approval_plan"],
                        row["commit_sha"],
                        row["result_reply_ts"],
                        row["failure_error"],
                        _SI_STATUS.get(row["status"], "queued"),
                        row["created_at"] or now,
                        now,
                    ),
                )
                bump("self_improvement_requests", cursor)

        conn.commit()
        set_state(conn, MIGRATION_MARKER, f"{now} from {path}")
        logger.info("migrated legacy state from %s: %s", path, counts)
        return counts
    finally:
        legacy.close()
