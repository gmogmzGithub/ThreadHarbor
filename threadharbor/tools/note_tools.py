"""Agent memory tools: the jot_note buffer and the permanent guidance store."""

from __future__ import annotations

import logging

from agents import RunContextWrapper, function_tool

from ..notes import (
    MAX_CHANNEL_NOTES,
    MAX_GLOBAL_NOTES,
    MAX_NOTE_CHARS,
    MAX_STANDING_CHARS,
    MAX_STANDING_ENTRIES,
    NOTE_SCOPES,
    STANDING_PRESSURE_RATIO,
    add_note,
    add_standing_guidance,
    duplicate_standing_entry,
    rule_shaped,
    retire_standing_guidance,
)
from . import ToolCtx

logger = logging.getLogger("threadharbor.notes")


def _author_role(c: ToolCtx) -> str:
    row = c.rt.conn.execute("SELECT role FROM agent_runs WHERE id = ?", (c.run_id,)).fetchone()
    return str(row["role"]) if row else "unknown"


def _rule_owners(c: ToolCtx) -> tuple[str, ...]:
    channel_cfg = c.rt.cfg.channel(c.conv.channel_id)
    return channel_cfg.rule_owner_ids if channel_cfg else ()


def _owner_mentions(owners: tuple[str, ...]) -> str:
    return ", ".join(f"<@{user}>" for user in owners)


@function_tool
async def jot_note(
    ctx: RunContextWrapper[ToolCtx],
    text: str,
    scope: str = "conversation",
    taught_by: str = "",
) -> str:
    """Jot a hidden note for other ThreadHarbor agents. Users never see notes.

    Notes are a short-term working buffer, not memory you can rely on: only
    the most recent handful of channel/global notes reach future runs. Use it
    for context that helps whoever picks this up soon — research you already
    did, what you tried, who reported what, what a ticket ended up as.

    A rule belongs in exactly ONE place. Anything that should still hold next
    week — a rule, a standing answer, a product decision — goes to
    record_standing_guidance, and then does NOT need a note: both blocks reach
    every future run, so repeating the rule here only burns a slot that recent
    context needed. Record the rule there, and note only what it leaves out.

    Scope by who will NEED it, not by where you happen to be. A symptom that
    maps to a ticket, a recovery step, a "future reports go here, don't refile"
    ruling — the next person to hit that symptom will post in a different
    channel, so those go to record_standing_guidance. A bug-bash diagnosis
    written as a channel note on 2026-07-29 ended with "future stuck-Restarting
    application reports → ISSUE-318, don't refile", where no #help thread could
    ever read it. Channel scope is for what is genuinely local: that channel's
    conventions, its people, its in-flight threads.

    EXCEPTION — behavior asks in a channel: when someone in a channel teaches
    you how to behave THERE ("answer in Spanish here", "don't suggest restarts
    in this channel", "always link our runbook first"), record it as
    scope="channel_rule". Channel rules never expire and bind every future run
    in that channel — this is what makes "you can teach me and I'll adjust"
    true. record_standing_guidance is integration-wide and never reaches other teams'
    channels, so a channel-local behavior ask that goes there is lost. Rules
    are capped per channel; consolidate rather than hoard.

    OWNER-LOCKED channels (your input shows a CHANNEL OWNERS line): only the
    owners' word can set channel rules or taught channel knowledge. Always
    pass taught_by when a person taught you the thing; if they are not an
    owner, this tool refuses and you run the consent flow instead (tag the
    owners, record only after an owner agrees).

    Args:
        text: One compact, self-contained fact (max 1000 chars). Include
            ticket keys and Slack permalinks so future agents can verify.
        scope: "conversation" (default) = handoff within this thread only;
            "channel" = facts local to this channel and its threads (14-day
            recall); "channel_rule" = a lasting behavior ask for THIS channel,
            never expires; "global" = short-lived product-wide context
            (durable integration-wide rules belong in record_standing_guidance).
        taught_by: Slack user id of the person whose message taught you this
            (e.g. "U000CHANNELOWNER"), REQUIRED whenever a human asked for or
            supplied it. Leave empty ONLY for facts you verified yourself
            while working — never to sidestep an owner lock.
    """
    c = ctx.context
    choice = (scope or "").strip().lower()
    if choice not in NOTE_SCOPES:
        return f"REJECTED: scope must be one of {', '.join(NOTE_SCOPES)}"
    body = " ".join((text or "").split()).strip()
    if not body:
        return "REJECTED: empty note"
    if len(body) > MAX_NOTE_CHARS:
        return f"REJECTED: note is {len(body)} chars (max {MAX_NOTE_CHARS}); tighten it"
    if choice in ("channel", "channel_rule"):
        owners = _rule_owners(c)
        teacher = (taught_by or "").strip().removeprefix("<@").removesuffix(">")
        if owners and choice == "channel_rule" and teacher not in owners:
            logger.info(
                "note.owner_gate scope=channel_rule channel=%s taught_by=%s run=%s",
                c.conv.channel_id, teacher or "(none)", c.run_id,
            )
            return (
                f"REJECTED: this channel is owner-locked — only {_owner_mentions(owners)} "
                "can set durable rules here. Do not record or adopt the suggestion. "
                "Instead: acknowledge the suggester and, in the same reply, tag the "
                "owner(s) with a one-line summary of the proposed rule asking for their "
                "consent. Only after an owner agrees in this conversation, call jot_note "
                "again with taught_by set to that owner's user id. If an owner DID teach "
                "you this, retry with taught_by set to their user id."
            )
        if owners and choice == "channel" and teacher and teacher not in owners:
            logger.info(
                "note.owner_gate scope=channel channel=%s taught_by=%s run=%s",
                c.conv.channel_id, teacher, c.run_id,
            )
            return (
                f"REJECTED: this channel is owner-locked — taught channel knowledge "
                f"needs an owner ({_owner_mentions(owners)}). Tag the owner(s) asking "
                "for consent and record only after one agrees (taught_by=<owner id>). "
                "Facts you verified YOURSELF while working may be jotted with "
                "taught_by empty — but never launder a user's claim that way."
            )
    if choice == "global":
        shaped = rule_shaped(body)
        if shaped:
            return (
                f"REJECTED: {shaped!r} makes this a durable RULE, and global notes are a "
                f"{MAX_GLOBAL_NOTES}-slot buffer — it would scroll out of sight within days. "
                "Three rules written this way have already vanished, including 'when directing a "
                "user to an in-app UI element, verify it' — whose absence produced an invented "
                "click path the same week. Call record_standing_guidance instead: that store is "
                "permanent and reaches every future run. If part of this is genuinely just "
                "this-week context (who reported it, which build, what you ruled out), record the "
                'RULE as standing guidance and keep the specifics here with scope="conversation".'
            )
        duplicate = duplicate_standing_entry(c.rt.conn, body)
        if duplicate:
            return (
                f"REJECTED: this mostly restates standing guidance #{duplicate}, which every run "
                f"already sees — repeating it as a global note just burns one of the {MAX_GLOBAL_NOTES} "
                "slots that exist for RECENT context. If the rule itself needs to change, call "
                f"record_standing_guidance(..., supersedes={duplicate}). If you want this thread's "
                "specifics on record — who reported it, which ticket, what you ruled out — keep those "
                'and drop the rule text, or use scope="conversation".'
            )
    try:
        note_id = add_note(
            c.rt.conn,
            scope=choice,
            channel_id=c.conv.channel_id,
            root_ts=c.conv.root_ts,
            author_role=_author_role(c),
            text=body,
        )
    except ValueError as exc:  # the channel-rule cap: consolidate, don't hoard
        return f"REJECTED: {exc}"
    c.recorder.event("note", f"jot_note[{choice}] {body[:200]}")
    if choice == "channel_rule":
        logger.info(
            "note.saved scope=channel_rule author=%s run=%s channel=%s text=%s",
            _author_role(c), c.run_id, c.conv.channel_id, body,
        )
        return (
            f"Recorded durable channel rule {note_id}. It never expires and will bind "
            "every future ThreadHarbor run in this channel."
        )
    if choice not in ("channel", "global"):
        return f"Noted (conversation, note {note_id})."
    logger.info(
        "note.saved scope=%s author=%s run=%s text=%s", choice, _author_role(c), c.run_id, body
    )
    cap = MAX_GLOBAL_NOTES if choice == "global" else MAX_CHANNEL_NOTES
    return (
        f"Noted ({choice}, note {note_id}) — but this is the short-term buffer: only the "
        f"{cap} most recent {choice} notes are shown to future runs, so on a busy day this "
        "scrolls out of reach within hours. If what you just learned is a RULE, a standing "
        "answer, or a decision that should still hold next week, call "
        "record_standing_guidance now — that store is permanent. Until you do, you have not "
        "durably recorded anything, so do not tell anyone you have."
    )


@function_tool
async def record_standing_guidance(
    ctx: RunContextWrapper[ToolCtx],
    text: str,
    source_url: str = "",
    supersedes: int = 0,
) -> str:
    """Record permanent guidance every future ThreadHarbor run will see. Users never see it.

    This is the only durable memory you have. Entries are injected into every
    run with no expiry, so use it the moment you learn something that should
    change how ThreadHarbor answers from now on:

    - an engineer or leader tells you how something should be handled, or
      corrects an answer you gave;
    - you verify a fact in the repo or the product that you had to dig for and
      will be asked again (a path, a flow, where a button lives);
    - you settle a recurring judgement call (when to file vs. comment, which
      ticket owns an area);
    - a user's evidence proves an existing rule wrong — record the corrected
      rule with supersedes set to the old entry's id.

    Write it as an instruction to your future self, self-contained, with the
    ticket keys and permalinks needed to re-verify it. State what is true and
    what to do, not the story of how you found out.

    Anyone who asks you to remember something is asking for this tool. Once it
    returns successfully you may truthfully say you have recorded the
    guidance — never say so before that, and never on the strength of a
    jot_note alone.

    Args:
        text: The rule or standing answer, max 900 chars.
        source_url: Slack permalink, Jira key/URL, or repo path backing it.
        supersedes: id of the active entry this replaces (from the STANDING
            GUIDANCE block in your input). Retires that entry in the same
            step; leave 0 when adding something new. Use it rather than
            adding a near-duplicate that contradicts an older rule.
    """
    c = ctx.context
    role = _author_role(c)
    try:
        guidance_id, active = add_standing_guidance(
            c.rt.conn,
            text=text,
            author_role=role,
            source_url=source_url,
            supersedes=supersedes,
        )
    except ValueError as exc:
        return f"REJECTED: {exc}"
    body = " ".join((text or "").split()).strip()
    c.recorder.event("note", f"standing_guidance[#{guidance_id}] {body[:200]}")
    logger.info(
        "standing_guidance.recorded id=%s author=%s run=%s supersedes=%s active=%s text=%s",
        guidance_id, role, c.run_id, int(supersedes or 0), active, body,
    )
    if active >= int(MAX_STANDING_ENTRIES * STANDING_PRESSURE_RATIO):
        # The supervisor watches for this line and promotes entries into the
        # version-controlled skill references, freeing slots.
        logger.warning(
            "standing_guidance.pressure active=%s cap=%s", active, MAX_STANDING_ENTRIES
        )
    replaced = f" replacing #{int(supersedes)}," if supersedes else ""
    return (
        f"Recorded as standing guidance #{guidance_id},{replaced} permanent and injected into "
        f"every future run ({active}/{MAX_STANDING_ENTRIES} active). This one you may "
        "truthfully say you have recorded."
    )


@function_tool
async def retire_guidance(ctx: RunContextWrapper[ToolCtx], guidance_id: int, reason: str) -> str:
    """Drop a standing guidance entry that no longer holds. Users never see this.

    Use it when a rule is simply wrong or obsolete and nothing replaces it —
    the product changed, or it was recorded in error. When a corrected version
    exists, prefer record_standing_guidance(..., supersedes=<id>) so the
    replacement lands in the same step. Wrong guidance that stays in the block
    keeps being followed, so retire it as soon as you are sure.

    Args:
        guidance_id: id from the STANDING GUIDANCE block in your input.
        reason: what makes it wrong or obsolete, and how you know.
    """
    c = ctx.context
    role = _author_role(c)
    try:
        dropped = retire_standing_guidance(
            c.rt.conn, guidance_id=int(guidance_id), reason=reason, author_role=role
        )
    except ValueError as exc:
        return f"REJECTED: {exc}"
    if not dropped:
        return (
            f"REJECTED: no active standing guidance #{int(guidance_id)} "
            "(already retired, or wrong id — check the ids in your input block)."
        )
    why = " ".join((reason or "").split()).strip()
    c.recorder.event("note", f"standing_guidance.retired[#{int(guidance_id)}] {why[:200]}")
    logger.info(
        "standing_guidance.retired id=%s author=%s run=%s reason=%s",
        int(guidance_id), role, c.run_id, why,
    )
    return (
        f"Retired standing guidance #{int(guidance_id)}; future runs will not see it. If a "
        f"corrected rule should take its place, record it now (max {MAX_STANDING_CHARS} chars)."
    )
