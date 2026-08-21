"""Unsolicited direct messages — the one thing ThreadHarbor can do that reaches
somebody who never asked it anything.

Everything else ThreadHarbor posts is a reply inside a thread a human already started.
A DM arrives cold, in a channel the recipient cannot mute as easily, from an app
they may not recognise. On 2026-07-30 the concrete need was real — 64 people are
on a build line that stops working on August 30 and only one of them had ever
messaged ThreadHarbor — but the same capability pointed at a public help thread is a
way to spam the company.

So the guardrails are mechanical, not advisory:

- Only the engineering role gets this tool. Public-facing roles (support,
  triage, incident, feature, receptionist) handle text written by strangers and
  are a prompt-injection surface; none of them can send a DM at all.
- Every send names the human who authorized it, recorded in dm_sends. There is
  no way to call this tool without citing an authorization.
- A per-run cap bounds the blast radius of one confused run.
- The same message is never sent to the same person twice.
- Reporter-facing guards (assert_safe_public_text and the canned-text and
  fake-mention refusals) apply exactly as they do in a thread.
"""

from __future__ import annotations

import hashlib
import logging

from agents import RunContextWrapper, function_tool

from ..db import utcnow
from ..privacy import (
    SLACK_MENTIONABLE_ID,
    assert_safe_public_text,
)
from ..textutil import slack_linkify
from . import ToolCtx

logger = logging.getLogger("threadharbor.dm")

# One run may not DM more people than this. Sized to let a real campaign through
# in one pass (the 999-fff list is 64) while still bounding a runaway loop; a
# larger campaign is a deliberate second run, which is a feature.
MAX_DMS_PER_RUN = 80
MAX_DM_CHARS = 3000


def _fingerprint(text: str) -> str:
    return hashlib.sha256(" ".join(text.split()).encode("utf-8")).hexdigest()[:32]


def _author_role(c: ToolCtx) -> str:
    row = c.rt.conn.execute("SELECT role FROM agent_runs WHERE id = ?", (c.run_id,)).fetchone()
    return str(row["role"]) if row else "unknown"


@function_tool
async def dm_user(
    ctx: RunContextWrapper[ToolCtx],
    user_id: str,
    text: str,
    authorized_by: str,
) -> str:
    """Send one direct message, as ThreadHarbor, to somebody who did not ask for it.

    Use ONLY for outreach a named human has explicitly told you to send — a
    deprecation notice, a migration deadline, a follow-up they asked you to
    deliver. Never to answer a question (answer in the thread), never to chase
    somebody, never on your own initiative because it seems helpful.

    Before the first send of a campaign: post the exact text and the recipient
    list in the thread, and wait for a human to say go. "Draft it" is not "send
    it". One message per person, written for that person; do not paste a
    template you would be embarrassed to have quoted back.

    Args:
        user_id: Slack user id (U…/W…) of the recipient.
        text: The message, as you would write it to that person. Max 3000 chars.
        authorized_by: Slack user id of the human who told you to send this.
            Recorded against the send. If nobody has said go, you do not have
            this, and you must not call the tool.
    """
    c = ctx.context
    conn = c.rt.conn
    recipient = (user_id or "").strip()
    approver = (authorized_by or "").strip()
    body = " ".join((text or "").split()).strip()


    if not SLACK_MENTIONABLE_ID.match(recipient):
        return (
            f"REJECTED: {recipient!r} is not a Slack user id. Pass the U…/W… id, not a "
            "name or ldap — resolve it first rather than guessing."
        )
    if not SLACK_MENTIONABLE_ID.match(approver):
        return (
            "REJECTED: authorized_by must be the Slack user id of the human who told you "
            "to send this. If no one has told you to send it, do not send it — post the "
            "draft and the recipient list in the thread and ask."
        )
    if not body:
        return "REJECTED: empty message"
    if len(body) > MAX_DM_CHARS:
        return f"REJECTED: {len(body)} chars (max {MAX_DM_CHARS}). Shorten it."
    if recipient == approver:
        pass  # a human asking for a copy themselves is fine

    bot_id = getattr(c.rt, "bot_user_id", "") or ""
    if recipient == bot_id:
        return "REJECTED: that is ThreadHarbor's own user id."

    sent_this_run = conn.execute(
        "SELECT COUNT(DISTINCT user_id) FROM dm_sends WHERE run_id = ?", (c.run_id,)
    ).fetchone()[0]
    if sent_this_run >= MAX_DMS_PER_RUN:
        return (
            f"REJECTED: this run has already DMed {sent_this_run} people, the per-run "
            f"limit ({MAX_DMS_PER_RUN}). Report how far the campaign got, who is left, "
            "and stop — do not work around this."
        )

    fingerprint = _fingerprint(body)
    duplicate = conn.execute(
        "SELECT created_at FROM dm_sends WHERE user_id = ? AND text_hash = ? LIMIT 1",
        (recipient, fingerprint),
    ).fetchone()
    if duplicate is not None:
        return (
            f"ALREADY SENT: <@{recipient}> got this exact message at "
            f"{duplicate['created_at']}. Skipping — nobody should get the same notice "
            "twice. Move on to the next recipient."
        )

    rendered = slack_linkify(body)
    assert_safe_public_text(rendered, surface="dm_user")

    try:
        dm_channel = await c.rt.slack.open_dm(recipient)
    except Exception as exc:  # noqa: BLE001 - report, never raise into the model
        detail = str(exc)
        if "missing_scope" in detail:
            return (
                "REJECTED: ThreadHarbor's Slack app lacks the im:write scope, so it cannot open a "
                "DM with anyone who has not messaged it first. This needs a workspace admin "
                "to apply slack/manifest.yaml and reinstall the app. Say that plainly — do "
                "not fall back to asking somebody else to send it as themselves unless they "
                "offer."
            )
        return f"Could not open a DM with <@{recipient}>: {detail[:200]}"

    try:
        message_ts = await c.rt.slack.post_message(dm_channel, rendered)
    except Exception as exc:  # noqa: BLE001
        return f"Could not deliver the DM to <@{recipient}>: {str(exc)[:200]}"

    conn.execute(
        """
        INSERT INTO dm_sends (user_id, run_id, author_role, authorized_by, text_hash,
                              dm_channel_id, message_ts, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (recipient, c.run_id, _author_role(c), approver, fingerprint,
         dm_channel, message_ts, utcnow()),
    )
    conn.commit()
    logger.info(
        "dm.sent to=%s run=%s authorized_by=%s chars=%s",
        recipient, c.run_id, approver, len(body),
    )
    remaining = MAX_DMS_PER_RUN - (sent_this_run + 1)
    return (
        f"Sent to <@{recipient}>. {remaining} DMs left in this run's budget. "
        "Recorded with the authorization. When the campaign is done, report in the "
        "thread how many were sent and name anyone who failed."
    )
