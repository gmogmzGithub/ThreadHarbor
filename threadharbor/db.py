"""SQLite state for the bot.

One database file (.local/threadharbor.sqlite) holds conversations, agent runs and
their event transcripts, dedupe records, and the workflow bookkeeping tables
carried over from the legacy router (files, debug investigations, Jira intake,
DM/closeout responses, self-improvement requests).

Agents SDK conversation memory lives in a separate file (threadharbor-sessions.sqlite)
managed by SQLiteSession; keep the two apart to avoid lock contention.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS router_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS messages_seen (
    channel_id TEXT NOT NULL,
    ts TEXT NOT NULL,
    event_id TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (channel_id, ts)
);

CREATE TABLE IF NOT EXISTS conversations (
    channel_id TEXT NOT NULL,
    root_ts TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'support',
    status TEXT NOT NULL DEFAULT 'new',
    channel_name TEXT,
    user_id TEXT,
    user_name TEXT,
    user_ldap TEXT,
    root_text TEXT NOT NULL DEFAULT '',
    permalink TEXT,
    language TEXT NOT NULL DEFAULT 'en',
    title TEXT,
    last_threadharbor_reply_ts TEXT,
    last_user_reply_ts TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (channel_id, root_ts)
);
CREATE INDEX IF NOT EXISTS conversations_status_idx ON conversations (status, updated_at);

CREATE TABLE IF NOT EXISTS agent_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel_id TEXT NOT NULL,
    root_ts TEXT NOT NULL,
    role TEXT NOT NULL,
    model TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'queued',
    job_json TEXT NOT NULL DEFAULT '{}',
    input_summary TEXT NOT NULL DEFAULT '',
    final_output TEXT,
    error TEXT,
    turns INTEGER NOT NULL DEFAULT 0,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    started_at TEXT,
    ended_at TEXT
);
CREATE INDEX IF NOT EXISTS agent_runs_status_idx ON agent_runs (status, created_at);
CREATE INDEX IF NOT EXISTS agent_runs_conv_idx ON agent_runs (channel_id, root_ts, created_at);

CREATE TABLE IF NOT EXISTS agent_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL,
    seq INTEGER NOT NULL,
    ts TEXT NOT NULL,
    kind TEXT NOT NULL,
    payload TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS agent_events_run_idx ON agent_events (run_id, seq);

CREATE TABLE IF NOT EXISTS triage_decisions (
    channel_id TEXT NOT NULL,
    root_ts TEXT NOT NULL,
    decision TEXT NOT NULL,
    confidence REAL NOT NULL DEFAULT 0,
    reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    PRIMARY KEY (channel_id, root_ts)
);

CREATE TABLE IF NOT EXISTS support_files (
    file_id TEXT PRIMARY KEY,
    channel_id TEXT NOT NULL,
    root_ts TEXT NOT NULL,
    message_ts TEXT NOT NULL,
    name TEXT,
    mimetype TEXT,
    filetype TEXT,
    size INTEGER,
    local_path TEXT,
    download_status TEXT NOT NULL DEFAULT 'pending',
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS support_files_thread_idx ON support_files (channel_id, root_ts, message_ts);

CREATE TABLE IF NOT EXISTS debug_investigations (
    channel_id TEXT NOT NULL,
    root_ts TEXT NOT NULL,
    file_id TEXT NOT NULL,
    source_path TEXT NOT NULL,
    extraction_dir TEXT,
    run_id INTEGER,
    jira_issue_key TEXT,
    jira_attachment_id TEXT,
    mr_url TEXT,
    ack_slack_ts TEXT,
    user_result_slack_ts TEXT,
    engineering_result_slack_ts TEXT,
    status TEXT NOT NULL DEFAULT 'extracted',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (channel_id, root_ts, file_id)
);

CREATE TABLE IF NOT EXISTS jira_intake (
    channel_id TEXT NOT NULL,
    root_ts TEXT NOT NULL,
    jira_issue_key TEXT NOT NULL,
    action TEXT NOT NULL,
    issue_type TEXT NOT NULL,
    comment_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (channel_id, root_ts)
);

CREATE TABLE IF NOT EXISTS jira_attachments (
    channel_id TEXT NOT NULL,
    root_ts TEXT NOT NULL,
    file_id TEXT NOT NULL,
    jira_issue_key TEXT NOT NULL,
    jira_attachment_id TEXT,
    jira_filename TEXT,
    kind TEXT NOT NULL DEFAULT 'debug_zip',
    upload_status TEXT NOT NULL DEFAULT 'pending',
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (channel_id, root_ts, file_id, jira_issue_key)
);

CREATE TABLE IF NOT EXISTS ci_watches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel_id TEXT NOT NULL,
    root_ts TEXT NOT NULL,
    pipeline_id INTEGER NOT NULL,
    success_note TEXT,
    requested_by TEXT,
    status TEXT NOT NULL DEFAULT 'watching',
    last_pipeline_status TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS steering_notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL,
    author TEXT,
    text TEXT NOT NULL,
    created_at TEXT NOT NULL,
    delivered_at TEXT
);

CREATE TABLE IF NOT EXISTS agent_notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    scope TEXT NOT NULL,
    channel_id TEXT,
    root_ts TEXT,
    author_role TEXT NOT NULL,
    text TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- Permanent guidance: the durable half of agent memory. agent_notes is a
-- recency-capped buffer, so a rule written there stops reaching runs within
-- hours on a busy day; entries here are injected into every run until an
-- agent supersedes or retires one (threadharbor/notes.py).
CREATE TABLE IF NOT EXISTS standing_guidance (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    text TEXT NOT NULL,
    author_role TEXT NOT NULL,
    source_url TEXT NOT NULL DEFAULT '',
    supersedes INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    retired_at TEXT,
    retired_by TEXT NOT NULL DEFAULT '',
    retired_reason TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS member_greetings (
    channel_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    greeted_at TEXT NOT NULL,
    PRIMARY KEY (channel_id, user_id)
);

CREATE TABLE IF NOT EXISTS release_announcements (
    pipeline_id INTEGER PRIMARY KEY,
    sha TEXT NOT NULL,
    build_tag TEXT NOT NULL,
    branch TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'seeded',
    channel_id TEXT,
    message_ts TEXT,
    draft_text TEXT,
    approval_channel_id TEXT,
    approval_ts TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sweep_nudges (
    channel_id TEXT NOT NULL,
    root_ts TEXT NOT NULL,
    asked_ts TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (channel_id, root_ts, asked_ts)
);
CREATE TABLE IF NOT EXISTS release_feedback (
    pipeline_id INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    text TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS release_feedback_pipeline_idx ON release_feedback (pipeline_id, created_at);

CREATE TABLE IF NOT EXISTS feature_requests (
    channel_id TEXT NOT NULL,
    root_ts TEXT NOT NULL,
    jira_issue_key TEXT NOT NULL,
    action TEXT NOT NULL,
    response_ts TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (channel_id, root_ts)
);

CREATE TABLE IF NOT EXISTS dm_responses (
    channel_id TEXT NOT NULL,
    message_ts TEXT NOT NULL,
    user_id TEXT,
    response_ts TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (channel_id, message_ts)
);

-- Every outbound DM ThreadHarbor initiates, for audit and for de-duplication. Unsolicited
-- DMs are the one thing ThreadHarbor can do that reaches someone who never asked it
-- anything, so each row records who authorized it.
CREATE TABLE IF NOT EXISTS dm_sends (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL,
    run_id INTEGER,
    author_role TEXT,
    authorized_by TEXT NOT NULL,
    text_hash TEXT NOT NULL,
    dm_channel_id TEXT,
    message_ts TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS closeout_responses (
    channel_id TEXT NOT NULL,
    root_ts TEXT NOT NULL,
    source_ts TEXT NOT NULL,
    reason TEXT NOT NULL,
    response_ts TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (channel_id, root_ts, source_ts)
);

CREATE TABLE IF NOT EXISTS self_improvement_requests (
    channel_id TEXT NOT NULL,
    root_ts TEXT NOT NULL,
    source_ts TEXT NOT NULL,
    requester_user_id TEXT,
    requester_user_name TEXT,
    requester_user_ldap TEXT,
    source_text TEXT NOT NULL DEFAULT '',
    permalink TEXT,
    approval_status TEXT NOT NULL DEFAULT 'pending',
    approval_request_ts TEXT,
    approval_source_ts TEXT,
    approval_summary TEXT,
    approval_plan TEXT,
    run_id INTEGER,
    commit_sha TEXT,
    result_reply_ts TEXT,
    failure_error TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (channel_id, root_ts, source_ts)
);
CREATE INDEX IF NOT EXISTS self_improvement_status_idx ON self_improvement_requests (status, updated_at);
"""


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect(path: Path | str) -> sqlite3.Connection:
    db_path = Path(path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def ensure_column(conn: sqlite3.Connection, table: str, column: str, definition: str) -> None:
    columns = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
    if column not in columns:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    # Post-launch migrations for existing databases.
    ensure_column(conn, "conversations", "current_agent", "TEXT NOT NULL DEFAULT ''")
    ensure_column(conn, "debug_investigations", "investigation_channel_id", "TEXT")
    ensure_column(conn, "debug_investigations", "investigation_root_ts", "TEXT")
    # Human plan-approval gate (2026-07-25): a build parks at
    # status='plan_approval_pending' after publishing its reviewed plan as a
    # Google Doc; implementation resumes only when an engineer authorizes it.
    ensure_column(conn, "debug_investigations", "plan_doc_url", "TEXT")
    ensure_column(conn, "debug_investigations", "plan_submitted_at", "TEXT")
    ensure_column(conn, "release_announcements", "draft_text", "TEXT")
    ensure_column(conn, "release_announcements", "approval_channel_id", "TEXT")
    ensure_column(conn, "release_announcements", "approval_ts", "TEXT")
    conn.commit()


def is_group_dm(conn: sqlite3.Connection, channel_id: str) -> bool:
    """Whether this channel is a registered group DM (MPIM).

    Registered at live sighting / catch-up (IntakeService). Group DMs are
    flat surfaces: replies post top-level, transcripts come from channel
    history, and conversations are logical, not thread-anchored.
    """
    return get_state(conn, f"mpim:{channel_id}") is not None


def get_state(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM router_state WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def clear_state(conn: sqlite3.Connection, key: str) -> None:
    conn.execute("DELETE FROM router_state WHERE key = ?", (key,))
    conn.commit()


def set_state(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        """
        INSERT INTO router_state (key, value, updated_at) VALUES (?, ?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
        """,
        (key, value, utcnow()),
    )
    conn.commit()


def mark_message_seen(conn: sqlite3.Connection, channel_id: str, ts: str, event_id: str | None) -> bool:
    """Record a message as processed. Returns False when it was already seen."""
    cursor = conn.execute(
        "INSERT OR IGNORE INTO messages_seen (channel_id, ts, event_id, created_at) VALUES (?, ?, ?, ?)",
        (channel_id, ts, event_id, utcnow()),
    )
    conn.commit()
    return cursor.rowcount > 0
