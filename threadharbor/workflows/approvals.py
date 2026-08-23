"""Self-improvement approval gate.

Non-approver requests post an approval ask tagging the approver and wait for an
explicit approval reply in the same Slack thread before any agent run starts.
Approver-authored requests skip the gate unless the message explicitly asks for
confirmation anyway (ported behavior).
"""

from __future__ import annotations

import re

from ..convo import Conversation
from ..db import utcnow
from ..events import Inbound
from ..privacy import assert_safe_public_text
from ..runtime import Runtime

APPROVAL_RE = re.compile(r"\b(approve|approved|yes|confirmed|confirm|proceed|go ahead|do it|ship it)\b", re.IGNORECASE)
REJECTION_RE = re.compile(r"\b(reject|rejected|no|don'?t|hold off|stop|cancel|decline)\b", re.IGNORECASE)
FORCE_APPROVAL_RE = re.compile(
    r"(require\s+(approval|confirmation)|ask\s+for\s+(approval|confirmation)|confirm\s+(with|before))",
    re.IGNORECASE,
)


def message_forces_approval(text: str) -> bool:
    return bool(FORCE_APPROVAL_RE.search(text or ""))


def requester_is_approver(rt: Runtime, user_id: str | None, ldap: str | None) -> bool:
    if user_id and user_id == rt.cfg.approver_user_id:
        return True
    return bool(ldap) and ldap.lower() in rt.cfg.approver_ldaps


def has_pending_approval(rt: Runtime, channel_id: str, root_ts: str) -> bool:
    row = rt.conn.execute(
        """
        SELECT 1 FROM self_improvement_requests
        WHERE channel_id = ? AND root_ts = ? AND approval_status = 'pending'
        LIMIT 1
        """,
        (channel_id, root_ts),
    ).fetchone()
    return row is not None


async def create_request(
    rt: Runtime,
    conv: Conversation,
    *,
    source_ts: str,
    source_text: str,
    requester_user_id: str | None,
    requester_user_name: str | None,
    requester_user_ldap: str | None,
    approval_summary: str | None,
    approval_plan: str | None,
) -> str:
    """Create a self-improvement request; returns 'queued' or 'awaiting_approval'."""
    conn = rt.conn
    existing = conn.execute(
        "SELECT status FROM self_improvement_requests WHERE channel_id = ? AND root_ts = ? AND source_ts = ?",
        (conv.channel_id, conv.root_ts, source_ts),
    ).fetchone()
    if existing is not None:
        return f"already_recorded ({existing['status']})"

    approved_by_default = requester_is_approver(rt, requester_user_id, requester_user_ldap) and not message_forces_approval(
        source_text
    )
    approval_status = "not_required" if approved_by_default else "pending"
    status = "queued" if approved_by_default else "awaiting_approval"
    now = utcnow()
    conn.execute(
        """
        INSERT INTO self_improvement_requests (
            channel_id, root_ts, source_ts, requester_user_id, requester_user_name,
            requester_user_ldap, source_text, permalink, approval_status,
            approval_summary, approval_plan, status, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            conv.channel_id,
            conv.root_ts,
            source_ts,
            requester_user_id,
            requester_user_name,
            requester_user_ldap,
            source_text,
            conv.permalink,
            approval_status,
            approval_summary,
            approval_plan,
            status,
            now,
            now,
        ),
    )
    conn.commit()

    if approved_by_default:
        assert rt.manager is not None
        await rt.manager.enqueue_self_improvement(conv, source_ts)
        return "queued"

    mention = rt.cfg.approver_mention or f"<@{rt.cfg.approver_user_id}>"
    text = (
        f"{mention} ThreadHarbor self-improvement request for review.\n"
        f"- *Request:* {approval_summary or source_text[:300]}\n"
        f"- *Plan:* {approval_plan or '(no plan provided)'}\n"
        f"Reply with \"approve\" in this thread to start, or \"reject\" to drop it."
    )
    assert_safe_public_text(text, surface="self_improvement_approval_request")
    request_ts = await rt.slack.post_message(conv.channel_id, text, thread_ts=conv.root_ts)
    conn.execute(
        """
        UPDATE self_improvement_requests SET approval_request_ts = ?, updated_at = ?
        WHERE channel_id = ? AND root_ts = ? AND source_ts = ?
        """,
        (request_ts, utcnow(), conv.channel_id, conv.root_ts, source_ts),
    )
    conn.commit()
    rt.bus.publish("self_improvement.awaiting_approval", channel_id=conv.channel_id, root_ts=conv.root_ts)
    return "awaiting_approval"


async def handle_reply(rt: Runtime, inbound: Inbound) -> None:
    """Check whether a reply in a thread with pending requests approves/rejects them."""
    conn = rt.conn
    rows = conn.execute(
        """
        SELECT * FROM self_improvement_requests
        WHERE channel_id = ? AND root_ts = ? AND approval_status = 'pending'
        ORDER BY source_ts
        """,
        (inbound.channel_id, inbound.thread_ts or inbound.ts),
    ).fetchall()
    if not rows:
        return
    if inbound.user_id != rt.cfg.approver_user_id:
        return
    text = inbound.text or ""
    approved = bool(APPROVAL_RE.search(text))
    rejected = not approved and bool(REJECTION_RE.search(text))
    if not approved and not rejected:
        return
    from ..convo import get_conversation

    for row in rows:
        if approved:
            conn.execute(
                """
                UPDATE self_improvement_requests
                SET approval_status = 'approved', approval_source_ts = ?, status = 'queued', updated_at = ?
                WHERE channel_id = ? AND root_ts = ? AND source_ts = ?
                """,
                (inbound.ts, utcnow(), row["channel_id"], row["root_ts"], row["source_ts"]),
            )
            conn.commit()
            conv = get_conversation(conn, row["channel_id"], row["root_ts"])
            if conv is not None and rt.manager is not None:
                await rt.manager.enqueue_self_improvement(conv, row["source_ts"])
            rt.bus.publish("self_improvement.approved", channel_id=row["channel_id"], root_ts=row["root_ts"])
        else:
            conn.execute(
                """
                UPDATE self_improvement_requests
                SET approval_status = 'rejected', approval_source_ts = ?, status = 'rejected', updated_at = ?
                WHERE channel_id = ? AND root_ts = ? AND source_ts = ?
                """,
                (inbound.ts, utcnow(), row["channel_id"], row["root_ts"], row["source_ts"]),
            )
            conn.commit()
            rt.bus.publish("self_improvement.rejected", channel_id=row["channel_id"], root_ts=row["root_ts"])
