"""Tools for the scheduled support sweep: reporter nudges + the eng summary."""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone

from agents import RunContextWrapper, function_tool

from ..db import utcnow
from ..privacy import assert_safe_public_text
from ..textutil import slack_linkify
from . import ToolCtx

logger = logging.getLogger("threadharbor.sweep_tools")

_SLACK_TS_RE = re.compile(r"^\d{10}\.\d{6}$")
_NUDGE_COOLDOWN_HOURS = 48


@function_tool
async def post_sweep_nudge(
    ctx: RunContextWrapper[ToolCtx], root_ts: str, text: str
) -> str:
    """Post a follow-up into a support thread in the sweep channel and record it.

    Posts `text` as a reply in the thread rooted at `root_ts` (same channel as
    the sweep) and records the nudge so future sweeps skip the thread. Refuses
    when the thread was already nudged in the last 48h — the no-nagging rule
    is enforced here, not by you. Tag the reporter in the text yourself.

    Args:
        root_ts: The target thread's root timestamp (a real Slack ts).
        text: The nudge message (Slack mrkdwn), tagging the original reporter.
    """
    c = ctx.context
    root_ts = root_ts.strip()
    if not _SLACK_TS_RE.match(root_ts):
        return (
            f"REJECTED: {root_ts!r} is not a Slack thread timestamp. Use the "
            "root ts exactly as it appears in the sweep digest."
        )
    channel_id = c.conv.channel_id
    cutoff = (
        datetime.now(timezone.utc) - timedelta(hours=_NUDGE_COOLDOWN_HOURS)
    ).strftime("%Y-%m-%dT%H:%M:%S")
    recent = c.rt.conn.execute(
        "SELECT asked_ts FROM sweep_nudges WHERE channel_id = ? AND root_ts = ? "
        "AND asked_ts >= ? ORDER BY asked_ts DESC LIMIT 1",
        (channel_id, root_ts, cutoff),
    ).fetchone()
    if recent is not None:
        return (
            f"REJECTED: this thread was already nudged at {recent['asked_ts']} "
            f"(<{_NUDGE_COOLDOWN_HOURS}h ago). Skip it this sweep."
        )
    body = slack_linkify(text.strip())
    if not body:
        return "REJECTED: empty nudge"
    assert_safe_public_text(body, surface="post_sweep_nudge")
    ts = await c.rt.slack.post_message(channel_id, body, thread_ts=root_ts)
    now = utcnow()
    c.rt.conn.execute(
        "INSERT OR IGNORE INTO sweep_nudges (channel_id, root_ts, asked_ts, created_at) "
        "VALUES (?, ?, ?, ?)",
        (channel_id, root_ts, now, now),
    )
    c.rt.conn.commit()
    c.recorder.event("nudge", f"nudged {channel_id}/{root_ts}")
    return f"Nudge posted in thread {root_ts} (ts={ts}) and recorded."


@function_tool
async def post_sweep_summary(ctx: RunContextWrapper[ToolCtx], text: str) -> str:
    """Post the prioritized daily summary to the engineering channel.

    The harness prefixes the engineering subteam tag — do NOT include any
    subteam/channel mention yourself. Call at most once per sweep; skip
    entirely when there is nothing needing engineering attention (an empty
    nudge-only day posts no summary).

    Args:
        text: The summary (Slack mrkdwn): prioritized items, each with the
            thread link, Jira key, and any relevant open MR links.
    """
    c = ctx.context
    cfg = c.rt.cfg
    if not cfg.engineering_channel_id:
        return "No engineering channel configured; summary not posted."
    if c.job_payload.get("_sweep_summary_posted"):
        return "Summary already posted this sweep — not posting again."
    body = slack_linkify(text.strip())
    if not body:
        return "REJECTED: empty summary"
    mention = cfg.engineering_mention or ""
    message = f"{mention} {body}".strip()
    assert_safe_public_text(message, surface="post_sweep_summary")
    ts = await c.rt.slack.post_message(cfg.engineering_channel_id, message)
    c.job_payload["_sweep_summary_posted"] = True
    c.recorder.event("sweep_summary", body[:300])
    logger.info("sweep summary posted ts=%s", ts)
    return f"Summary posted to the engineering channel (ts={ts})."
