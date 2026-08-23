"""New-channel onboarding tools: finish (or dismiss) an operator-DM setup.

The harness DMs the operator when ThreadHarbor lands in an unconfigured channel
(threadharbor/channelsetup.py); the operator's threaded answer reaches an assistant
run, which calls one of these to conclude the setup."""

from __future__ import annotations

import json
import logging
import re

from agents import RunContextWrapper, function_tool

from ..channelsetup import (
    dynamic_channel_key,
    post_channel_intro,
    save_dynamic_channel,
    setup_pending_key,
)
from ..config import ChannelConfig
from ..db import clear_state, get_state, set_state, utcnow
from . import ToolCtx

logger = logging.getLogger("threadharbor.channelsetup")

_USER_ID_RE = re.compile(r"\b[UW][A-Z0-9]{6,}\b")
_ANYONE_RE = re.compile(r"^\s*(anyone|everyone|everybody|open|all)\b", re.IGNORECASE)


def _parse_owner_ids(raw: str) -> tuple[str, ...] | None:
    """Owner ids from the operator's phrasing; None means 'could not parse'.

    Accepts "<@U123ABC456> and <@W987ZYX654>", bare ids, or an
    anyone/everyone/open answer (→ empty tuple: the channel stays open)."""
    text = (raw or "").strip()
    if not text or _ANYONE_RE.match(text):
        return ()
    ids = tuple(dict.fromkeys(_USER_ID_RE.findall(text.upper())))
    return ids or None


@function_tool
async def register_new_channel(
    ctx: RunContextWrapper[ToolCtx],
    channel_id: str,
    rule_owner_ids: str,
    profile: str = "generic",
    context_notes: str = "",
) -> str:
    """Finish a pending new-channel setup: register it and post ThreadHarbor's intro.

    Call this ONLY from the operator-DM setup thread, after the operator has
    answered who may change ThreadHarbor's behavior in the new channel. Registration
    is durable (survives restarts) and posts the one-time self-introduction
    in the channel, naming the owners when it is locked.

    Args:
        channel_id: The channel being set up (from the setup ask, e.g.
            "C0ABC123DEF").
        rule_owner_ids: Who may change ThreadHarbor's behavior there — Slack user
            ids or @-mentions, e.g. "<@U000OWNER> <@U000CHANNELOWNER>". Pass
            "anyone" when the operator leaves the channel open: then nobody's
            approval is needed and anyone in the channel can teach ThreadHarbor.
        profile: "generic" (default — another team's channel, @mention-gated
            assistant) or "integration" (full integration support pipeline; only when the
            operator explicitly says so).
        context_notes: Anything the operator said the channel's future runs
            should know (purpose, resources, tone). Recorded as the NEW
            channel's memory, attributed to the operator.
    """
    c = ctx.context
    conn = c.rt.conn
    target = (channel_id or "").strip()
    pending_raw = get_state(conn, setup_pending_key(target))
    if pending_raw is None:
        return (
            f"REJECTED: no pending setup for {target or '(empty)'} — this tool "
            "only concludes a setup the harness started. Check the channel id "
            "in the setup ask at the top of this thread."
        )
    pending = json.loads(pending_raw)
    if pending.get("dismissed"):
        return f"REJECTED: the setup for {target} was already dismissed."
    owners = _parse_owner_ids(rule_owner_ids)
    if owners is None:
        return (
            "REJECTED: could not read any Slack user id out of "
            f"{rule_owner_ids!r}. Pass ids or @-mentions (e.g. \"<@U000OWNER>\"), "
            "or the word \"anyone\" to leave the channel open."
        )
    chosen_profile = profile.strip().lower() if profile else "generic"
    if chosen_profile not in ("generic", "integration"):
        chosen_profile = "generic"
    name = str(pending.get("name") or target)
    entry = ChannelConfig(
        id=target, name=name, profile=chosen_profile, rule_owner_ids=owners
    )
    c.rt.cfg.register_channel(entry)
    save_dynamic_channel(
        conn, channel_id=target, name=name,
        profile=chosen_profile, rule_owner_ids=owners,
    )
    clear_state(conn, setup_pending_key(target))
    notes = " ".join((context_notes or "").split()).strip()
    if notes:
        from ..notes import add_note

        add_note(
            conn, scope="channel", channel_id=target, root_ts="",
            author_role="assistant",
            text=f"Channel setup (operator, {utcnow()}): {notes}"[:1000],
        )
    posted = await post_channel_intro(c.rt, target, name, rule_owner_ids=owners)
    c.recorder.event(
        "note",
        f"channel_setup[{target}] #{name} profile={chosen_profile} "
        f"owners={','.join(owners) or 'anyone'} intro={'posted' if posted else 'skipped'}",
    )
    logger.info(
        "channel setup concluded: #%s (%s) profile=%s owners=%s intro_posted=%s",
        name, target, chosen_profile, ",".join(owners) or "anyone", posted,
    )
    lock = (
        f"owner-locked to {', '.join(owners)}" if owners
        else "open — anyone in the channel can teach ThreadHarbor"
    )
    return (
        f"Registered #{name} ({target}), profile {chosen_profile}, {lock}. "
        f"Intro {'posted' if posted else 'was already posted earlier'} in the "
        "channel. Registration survives restarts. Now confirm to the operator "
        "in one short line what was set up."
    )


@function_tool
async def dismiss_channel_setup(
    ctx: RunContextWrapper[ToolCtx], channel_id: str, reason: str
) -> str:
    """Decline a pending new-channel setup: no registration, no intro, ever.

    For when the operator says to ignore the channel (added by accident,
    lurk-only, someone else's experiment). ThreadHarbor stays a silent member.

    Args:
        channel_id: The channel from the setup ask.
        reason: The operator's words for why, kept for the record.
    """
    c = ctx.context
    conn = c.rt.conn
    target = (channel_id or "").strip()
    key = setup_pending_key(target)
    pending_raw = get_state(conn, key)
    if pending_raw is None:
        return f"REJECTED: no pending setup for {target or '(empty)'}."
    pending = json.loads(pending_raw)
    pending["dismissed"] = True
    pending["dismiss_reason"] = " ".join((reason or "").split())[:300]
    pending["dismissed_at"] = utcnow()
    set_state(conn, key, json.dumps(pending))
    c.recorder.event("note", f"channel_setup[{target}] dismissed: {pending['dismiss_reason']}")
    logger.info("channel setup dismissed for %s: %s", target, pending["dismiss_reason"])
    return (
        f"Dismissed the setup for {target} — ThreadHarbor stays a silent member and "
        "will not ask again. Confirm to the operator in one short line."
    )
