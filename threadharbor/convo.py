"""Conversation rows: one per Slack thread the bot works in."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, replace

from .db import utcnow

KIND_SUPPORT = "support"
KIND_FEATURE = "feature_request"
KIND_INCIDENT = "incident"
KIND_ENGINEERING = "engineering"
KIND_ASSISTANT = "assistant"  # generic-profile channels (non-integration teams)

STATUS_NEW = "new"
STATUS_TRIAGING = "triaging"
STATUS_ACTIVE = "active"
STATUS_IGNORED = "ignored"
STATUS_CLOSED = "closed"


@dataclass
class Conversation:
    channel_id: str
    root_ts: str
    kind: str = KIND_SUPPORT
    status: str = STATUS_NEW
    channel_name: str | None = None
    user_id: str | None = None
    user_name: str | None = None
    user_ldap: str | None = None
    root_text: str = ""
    permalink: str | None = None
    language: str = "en"
    title: str | None = None
    last_threadharbor_reply_ts: str | None = None
    last_user_reply_ts: str | None = None
    current_agent: str = ""  # which agent owns followups in this thread

    @property
    def key(self) -> str:
        return f"{self.channel_id}:{self.root_ts}"


def _from_row(row: sqlite3.Row) -> Conversation:
    return Conversation(
        channel_id=row["channel_id"],
        root_ts=row["root_ts"],
        kind=row["kind"],
        status=row["status"],
        channel_name=row["channel_name"],
        user_id=row["user_id"],
        user_name=row["user_name"],
        user_ldap=row["user_ldap"],
        root_text=row["root_text"],
        permalink=row["permalink"],
        language=row["language"],
        title=row["title"],
        last_threadharbor_reply_ts=row["last_threadharbor_reply_ts"],
        last_user_reply_ts=row["last_user_reply_ts"],
        current_agent=(row["current_agent"] if "current_agent" in row.keys() else "") or "",
    )


def get_conversation(conn: sqlite3.Connection, channel_id: str, root_ts: str) -> Conversation | None:
    row = conn.execute(
        "SELECT * FROM conversations WHERE channel_id = ? AND root_ts = ?",
        (channel_id, root_ts),
    ).fetchone()
    return _from_row(row) if row else None


def latest_active_conversation(
    conn: sqlite3.Connection, channel_id: str
) -> Conversation | None:
    """The most recent ACTIVE conversation in a channel.

    Group DMs are flat: a top-level human message continues the newest live
    conversation there rather than starting (or being dropped as) chatter.
    """
    row = conn.execute(
        "SELECT * FROM conversations WHERE channel_id = ? AND status = ? "
        "ORDER BY rowid DESC LIMIT 1",
        (channel_id, STATUS_ACTIVE),
    ).fetchone()
    return _from_row(row) if row else None


def insert_conversation(conn: sqlite3.Connection, conv: Conversation) -> Conversation:
    """Insert if new; returns the stored conversation (existing row wins)."""
    existing = get_conversation(conn, conv.channel_id, conv.root_ts)
    if existing is not None:
        return existing
    now = utcnow()
    conn.execute(
        """
        INSERT INTO conversations (
            channel_id, root_ts, kind, status, channel_name, user_id, user_name, user_ldap,
            root_text, permalink, language, title, last_threadharbor_reply_ts, last_user_reply_ts,
            current_agent, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            conv.channel_id,
            conv.root_ts,
            conv.kind,
            conv.status,
            conv.channel_name,
            conv.user_id,
            conv.user_name,
            conv.user_ldap,
            conv.root_text,
            conv.permalink,
            conv.language,
            conv.title,
            conv.last_threadharbor_reply_ts,
            conv.last_user_reply_ts,
            conv.current_agent,
            now,
            now,
        ),
    )
    conn.commit()
    return conv


_UPDATABLE = {
    "kind",
    "status",
    "channel_name",
    "user_id",
    "user_name",
    "user_ldap",
    "root_text",
    "permalink",
    "language",
    "title",
    "last_threadharbor_reply_ts",
    "last_user_reply_ts",
    "current_agent",
}


def update_conversation(conn: sqlite3.Connection, conv: Conversation, **fields) -> Conversation:
    unknown = set(fields) - _UPDATABLE
    if unknown:
        raise ValueError(f"Unknown conversation fields: {sorted(unknown)}")
    if not fields:
        return conv
    assignments = ", ".join(f"{name} = ?" for name in fields)
    conn.execute(
        f"UPDATE conversations SET {assignments}, updated_at = ? WHERE channel_id = ? AND root_ts = ?",
        (*fields.values(), utcnow(), conv.channel_id, conv.root_ts),
    )
    conn.commit()
    return replace(conv, **fields)


def open_conversations(conn: sqlite3.Connection) -> list[Conversation]:
    rows = conn.execute(
        "SELECT * FROM conversations WHERE status IN ('new', 'triaging', 'active') ORDER BY updated_at DESC"
    ).fetchall()
    return [_from_row(row) for row in rows]


def recent_conversations(
    conn: sqlite3.Connection, *, since: str | None = None, limit: int = 60
) -> list[Conversation]:
    """Most-recently-updated conversations regardless of status, newest first.

    The reaction reconciler needs to reach threads a reporter might react to
    after they were resolved/closed (which open_conversations excludes), so
    this filters by recency, not status. `since` is an ISO utcnow() string;
    updated_at is the same format, so a lexicographic compare is chronological.
    """
    if since is None:
        rows = conn.execute(
            "SELECT * FROM conversations ORDER BY updated_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM conversations WHERE updated_at >= ? ORDER BY updated_at DESC LIMIT ?",
            (since, limit),
        ).fetchall()
    return [_from_row(row) for row in rows]
