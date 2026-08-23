"""Slack-facing tools. Every outbound message passes the privacy guard."""

from __future__ import annotations

import re

from agents import RunContextWrapper, function_tool

from ..convo import STATUS_CLOSED, update_conversation
from ..db import utcnow
from ..language import debug_log_request_sequence
from ..privacy import (
    PrivacyError,
    assert_safe_public_text,
    resolve_public_upload_path,
    unbacked_memory_claim,
)
from ..inputs import format_transcript
from ..textutil import slack_linkify
from . import ToolCtx

# Some models emit Slack control sequences already HTML-escaped
# ("&lt;@U123&gt;"), which Slack then renders as literal text instead of a
# mention/link. Un-escape just those control spans at the outbound boundary.
_ESCAPED_CONTROL_RE = re.compile(r"&lt;((?:[@#!]|https?://)[^\n]*?)&gt;")


def _unescape_slack_controls(text: str) -> str:
    return _ESCAPED_CONTROL_RE.sub(lambda m: f"<{m.group(1)}>", text)


def _recorded_guidance_this_run(c: ToolCtx) -> bool:
    """Did THIS run actually write durable guidance?"""
    row = c.rt.conn.execute(
        "SELECT 1 FROM agent_events WHERE run_id = ? AND kind = 'tool_call' "
        "AND payload LIKE '%record_standing_guidance%' LIMIT 1",
        (c.run_id,),
    ).fetchone()
    return row is not None


def _prepare_outbound(text: str, surface: str, c: ToolCtx | None = None) -> str:
    cleaned = _unescape_slack_controls((text or "").strip())
    if not cleaned:
        raise PrivacyError("Refusing to post an empty Slack message")
    # the maintainer's hard rule: never claim to have recorded guidance you have not
    # recorded. Enforced rather than trusted — he was told "Recorded — now my
    # standard guidance" on 2026-07-28 when only a 10-slot note had been
    # written, and asked again on 2026-07-30 specifically because of it.
    claim = unbacked_memory_claim(cleaned)
    if claim and c is not None and not _recorded_guidance_this_run(c):
        raise PrivacyError(
            f"Refusing to post: this says {claim!r}, but this run has not called "
            "record_standing_guidance, so nothing durable was written and the "
            "claim would be false. jot_note does NOT count — it is a short-term "
            "buffer that scrolls out within hours, which is exactly how a ruling "
            "the maintainer asked to be recorded was lost. Either call "
            "record_standing_guidance now and then say it, or drop the claim and "
            "describe only what you actually did.",
            code="unbacked_memory_claim",
            details={"surface": surface, "claim": claim},
        )
    assert_safe_public_text(cleaned, surface=surface)
    return slack_linkify(cleaned)



def _reply_target_ts(c) -> str | None:
    """Thread target for a reply: the conversation root — except group DMs,
    which are flat (threaded replies there go unseen; operator, 2026-08-13)."""
    from ..db import is_group_dm

    return None if is_group_dm(c.rt.conn, c.conv.channel_id) else c.conv.root_ts


@function_tool
async def set_status(ctx: RunContextWrapper[ToolCtx], text: str) -> str:
    """Update this thread's live status indicator with what you're doing now.

    Not a message: users see it as the thread's working indicator. Call it
    whenever your focus shifts so watchers see progress instead of a frozen
    status — e.g. "Tracing the OAuth broker startup", "Reproducing the
    failing health check", "Testing the fix against mcpo containers".

    Args:
        text: One short present-tense line (aim under 60 characters);
            a trailing "..." is added for you.
    """
    from ..statuses import push_custom_status

    line = " ".join((text or "").split()).strip().rstrip(".…")
    if not line:
        return "REJECTED: empty status"
    if len(line) > 60:
        line = line[:59].rstrip() + "…"
    line += "..."
    assert_safe_public_text(line, surface="set_status")
    if await push_custom_status(ctx.context, line):
        return f"Status set: {line}"
    return "Status updates are not available for this thread; continue without them."


# Soft ceiling for user-facing replies; one bounce per run, then pass-through
# (some catalogue step lists legitimately run long).
MAX_REPLY_CHARS = 1200

# A reply that mostly restates what ThreadHarbor already posted reads as malfunction —
# three restatement pairs landed in one thread on 2026-08-17 and the reporter
# said "It looks like you just repeated yourself". Bigram containment against
# ThreadHarbor's own recent messages; calibrated on live traffic where every pair at
# or above 0.30 was a confirmed repeat and fresh answers sat near 0.03. One
# bounce per run (house pattern), allow_restate for explicit user asks.
RESTATE_LIMIT = 0.30
RESTATE_MIN_BIGRAMS = 25
RESTATE_WINDOW_SECONDS = 45 * 60
RESTATE_PRIOR_COUNT = 5


async def _recent_threadharbor_messages(c: ToolCtx) -> list[str]:
    """ThreadHarbor's own last few messages in this conversation, newest last."""
    import time

    from ..db import is_group_dm

    if is_group_dm(c.rt.conn, c.conv.channel_id):
        messages = await c.rt.slack.fetch_history(c.conv.channel_id, limit=20)
    else:
        messages = await c.rt.slack.fetch_thread(c.conv.channel_id, c.conv.root_ts)
    cutoff = time.time() - RESTATE_WINDOW_SECONDS
    texts = [
        str(m.get("text") or "")
        for m in messages
        if m.get("user") == c.rt.bot_user_id and float(m.get("ts") or 0) >= cutoff
    ]
    return [t for t in texts if t][-RESTATE_PRIOR_COUNT:]


@function_tool
async def slack_reply(
    ctx: RunContextWrapper[ToolCtx], text: str, allow_restate: bool = False
) -> str:
    """Post a reply in this conversation's Slack thread as ThreadHarbor.

    Use Slack mrkdwn (*bold*, _italic_); bullets are the "•" character (nested
    "◦"), never "-" or "*" list markers, and never Markdown headings or
    tables. Keep replies brief: answer first, under ~80 words when possible;
    messages over 1200 characters are rejected once so you can tighten them.

    A reply that mostly restates ThreadHarbor's own recent messages in this thread is
    rejected once — the humans already read them; post only the delta, or
    close out silently when nothing new is needed.

    LINKS: never paste a raw URL. Write `<url|Descriptive Title>` where the
    title names the thing ("AWS Bedrock Capacity Increase Request"), and
    write Jira keys bare (ISSUE-412) — they are auto-linked. Raw Google/Drive
    URLs especially are banned (operator rule): a renderer backstop labels
    what you leave bare, but a generic "Google Doc" label is a miss, not a
    pass.

    Args:
        text: The message to post.
        allow_restate: Set true ONLY when the user explicitly asked you to
            repeat or resend something ThreadHarbor already posted.
    """
    from ..slackstream import REPLY_STREAMER_KEY

    c = ctx.context
    streamer = c.job_payload.pop(REPLY_STREAMER_KEY, None)
    cleaned = (text or "").strip()
    if len(cleaned) > MAX_REPLY_CHARS and not c.job_payload.get("_length_nudged"):
        c.job_payload["_length_nudged"] = True
        if streamer is not None:
            # The rejected draft may be half-streamed already — withdraw it;
            # the resend composes (and streams) fresh.
            await streamer.abort()
        return (
            f"REJECTED: reply is {len(cleaned)} characters (limit {MAX_REPLY_CHARS}). "
            "Cut openers, reasoning narration, and background. Send only the answer "
            "and the essential steps; offer details later if the user asks. Resend."
        )
    if not allow_restate and not c.job_payload.get("_restate_nudged"):
        try:
            priors = await _recent_threadharbor_messages(c)
        except Exception:  # noqa: BLE001 - never block a reply on a fetch hiccup
            priors = []
        from ..textutil import restatement_ratio

        ratio, size = restatement_ratio(cleaned, priors)
        if size >= RESTATE_MIN_BIGRAMS and ratio >= RESTATE_LIMIT:
            c.job_payload["_restate_nudged"] = True
            if streamer is not None:
                await streamer.abort()
            return (
                f"REJECTED: about {int(ratio * 100)}% of this reply restates what "
                "ThreadHarbor already posted in this thread minutes ago. The humans read "
                "those messages — repeats read as malfunction. Post ONLY what is "
                "genuinely new (a short delta), or close out silently if nothing "
                "new is needed. Only if the user explicitly asked you to repeat "
                "or resend, call slack_reply again with allow_restate=true."
            )
    try:
        body = _prepare_outbound(text, "slack_reply", c)
    except Exception:
        if streamer is not None:
            await streamer.abort()  # never leave refused text standing
        raise
    ts = None
    if streamer is not None:
        # The streamed draft becomes the real message: the fully-gated body
        # lands byte-identical to what a normal post would have sent.
        ts = await streamer.finalize(body)
    if ts is None:
        ts = await c.rt.slack.post_message(c.conv.channel_id, body, thread_ts=_reply_target_ts(c))
    c.job_payload["_replied_this_run"] = True
    c.conv = update_conversation(c.rt.conn, c.conv, last_threadharbor_reply_ts=ts)
    from ..statuses import reassert_status

    await reassert_status(c)
    return f"Posted reply ts={ts}"


@function_tool
async def edit_slack_reply(ctx: RunContextWrapper[ToolCtx], message_ts: str, new_text: str) -> str:
    """Edit one of ThreadHarbor's earlier replies in this thread (chat.update).

    Args:
        message_ts: The ts of the ThreadHarbor message to edit.
        new_text: Replacement message text.
    """
    c = ctx.context
    body = _prepare_outbound(new_text, "edit_slack_reply", c)
    await c.rt.slack.update_message(c.conv.channel_id, message_ts, body)
    return f"Edited message ts={message_ts}"


@function_tool
async def delete_slack_reply(ctx: RunContextWrapper[ToolCtx], message_ts: str) -> str:
    """Delete one of ThreadHarbor's earlier replies in this thread.

    Args:
        message_ts: The ts of the ThreadHarbor message to delete.
    """
    c = ctx.context
    await c.rt.slack.delete_message(c.conv.channel_id, message_ts)
    return f"Deleted message ts={message_ts}"


@function_tool
async def react_to_message(ctx: RunContextWrapper[ToolCtx], emoji_name: str, message_ts: str = "") -> str:
    """Add an emoji reaction to a message in this thread.

    Reactions are seasoning, not receipts. Use one sparingly, when it genuinely
    lands — a :+1: acknowledging a good catch, a :tada: on a fix that worked.
    NEVER react to every message to show you have seen it: ThreadHarbor once auto-added
    :eyes: to each new message and a reporter counted 18 of them before asking it
    to stop ("the eyeball emoji is a bit much"), so that behaviour is gone. If
    you find yourself reacting to consecutive messages, stop and reply instead —
    or say nothing.

    Args:
        emoji_name: Emoji name without colons, e.g. "white_check_mark" or "ty".
        message_ts: Message to react to; empty reacts to the thread root.
    """
    c = ctx.context
    target = message_ts.strip() or c.conv.root_ts
    await c.rt.slack.add_reaction(c.conv.channel_id, target, emoji_name.strip().strip(":"))
    return f"Reacted :{emoji_name}: to ts={target}"


@function_tool
async def slack_reply_with_image(
    ctx: RunContextWrapper[ToolCtx], asset_path: str, message: str, alt_text: str = ""
) -> str:
    """Post a reply with an image attached from the repo's public assets directory.

    Args:
        asset_path: Path under assets/, e.g. "assets/bug-icon.png".
        message: Message text accompanying the image.
        alt_text: Screen-reader alt text for the image.
    """
    c = ctx.context
    path = resolve_public_upload_path(asset_path)
    body = _prepare_outbound(message, "slack_reply_with_image", c)
    ts = await c.rt.slack.upload_file_reply(
        c.conv.channel_id,
        c.conv.root_ts,
        path,
        body,
        alt_text=alt_text or None,
        visibility_timeout_seconds=c.rt.cfg.file_reply_visibility_timeout_seconds,
    )
    c.job_payload["_replied_this_run"] = True
    c.conv = update_conversation(c.rt.conn, c.conv, last_threadharbor_reply_ts=ts)
    return f"Posted image reply ts={ts}"


@function_tool
async def request_debug_logs(ctx: RunContextWrapper[ToolCtx], context_message: str = "") -> str:
    """Send the standard visual debug-log collection request in this thread.

    Posts the step-by-step instructions with screenshots, tagging the reporter.
    Use this instead of typing debug-log instructions yourself.

    Args:
        context_message: Optional lead-in explaining why logs are needed.
    """
    c = ctx.context
    # Never ask for logs the reporter already gave. A support run once posted
    # the whole "click the bug icon → Collect Debug Info" sequence with a
    # debug zip already attached in the thread — "we look stupid as fuck."
    existing = c.rt.conn.execute(
        "SELECT name FROM support_files WHERE channel_id = ? AND root_ts = ? "
        "AND download_status = 'downloaded' AND ("
        "  lower(filetype) IN ('zip', 'gz', 'tgz') OR lower(name) LIKE '%.zip' "
        "  OR lower(name) LIKE 'debug%' OR lower(name) LIKE '%debug_logs%')",
        (c.conv.channel_id, c.conv.root_ts),
    ).fetchall()
    if existing:
        names = ", ".join(str(r["name"]) for r in existing if r["name"]) or "a debug bundle"
        return (
            f"A debug bundle is ALREADY attached in this thread ({names}). Do NOT "
            "ask for logs again — extract and investigate it: ensure Jira intake, "
            "then extract_debug_zip on that file_id and read it with "
            "list_debug_files / read_debug_file."
        )
    sequence = debug_log_request_sequence(context_message.strip() or None, c.conv.language)
    if not sequence:
        return "No debug-log request sequence configured"
    # Fold image-less steps into the previous message's caption: a trailing
    # bare one-liner ("That will generate a zip file…") posted 0.3s after a
    # screenshot reads as fragmented chatter, not one instruction.
    posts: list[dict] = []
    for step in sequence:
        if step.get("file") or not posts:
            posts.append(dict(step))
        else:
            joined = f"{posts[-1].get('text') or ''}\n{step.get('text') or ''}".strip()
            posts[-1]["text"] = joined
    posted = 0
    ts = c.conv.last_threadharbor_reply_ts or c.conv.root_ts
    for index, step in enumerate(posts):
        text = step.get("text") or ""
        if index == 0 and c.conv.user_id:
            text = f"<@{c.conv.user_id}> {text}"
        assert_safe_public_text(text, surface="request_debug_logs")
        image = step.get("file")
        if image:
            path = resolve_public_upload_path(str(image))
            ts = await c.rt.slack.upload_file_reply(
                c.conv.channel_id,
                c.conv.root_ts,
                path,
                text,
                alt_text=step.get("alt_text"),
                visibility_timeout_seconds=c.rt.cfg.file_reply_visibility_timeout_seconds,
            )
        else:
            ts = await c.rt.slack.post_message(c.conv.channel_id, text, thread_ts=_reply_target_ts(c))
        posted += 1
    c.conv = update_conversation(c.rt.conn, c.conv, last_threadharbor_reply_ts=ts)
    return f"Posted debug-log request ({posted} messages)"


# Closing lines are one or two short sentences, never essays.
MAX_CLOSEOUT_CHARS = 300


@function_tool
async def set_thread_language(ctx: RunContextWrapper[ToolCtx], language: str) -> str:
    """Set this thread's language for harness-rendered text (the reporter-side
    status card, the debug-log walkthrough, check-in lines).

    This is YOUR decision from reading the thread — there is no automatic
    detection. Call with "ja" when the reporter is writing in Japanese, and
    "en" if the thread's language is English or switches back. Quoted Japanese
    (filenames, log lines) inside English messages does NOT make a thread
    Japanese. Your own replies should match the reporter's language either
    way.

    Args:
        language: "en" or "ja".
    """
    c = ctx.context
    lang = (language or "").strip().lower()
    if lang not in {"en", "ja"}:
        return f"Unsupported language {language!r}: use \"en\" or \"ja\"."
    update_conversation(c.rt.conn, c.conv, language=lang)
    c.conv = c.refresh_conversation()
    from ..statuses import reassert_status

    await reassert_status(c)  # the status card switches language immediately
    return f"Thread language set to {lang}; harness-rendered text will follow it."


@function_tool
async def closeout(ctx: RunContextWrapper[ToolCtx], reason: str, message: str = "", source_ts: str = "") -> str:
    """Close out this support thread: mark the root with a white check mark and,
    when fitting, post a short closing line. Use when the issue is resolved or the
    user thanked ThreadHarbor and nothing is pending.

    Write `message` yourself: one or two short sentences in the user's language,
    specific to this thread. Never reuse a stock phrase. Leave `message` empty when
    you already replied during this run (or a closing line was already posted
    earlier) — the thread then closes silently with just the reaction, so the user
    is never double-messaged.

    A closing line must be FACTUAL: never claim the issue is fixed, working, or
    that the user is satisfied unless a human said so in this thread. After a
    fix pipeline, state actual status ("MR open for review; updates will land
    here") or close silently.

    Args:
        reason: "resolved" or "thanks".
        message: your own short closing line (under 300 chars), or empty to close
            without posting.
        source_ts: ts of the user reply that triggered the closeout (optional).
    """
    c = ctx.context
    conn = c.rt.conn
    reason_clean = reason.strip().lower() or "resolved"
    source = source_ts.strip() or c.conv.last_user_reply_ts or c.conv.root_ts
    existing = conn.execute(
        "SELECT response_ts FROM closeout_responses WHERE channel_id = ? AND root_ts = ? AND source_ts = ?",
        (c.conv.channel_id, c.conv.root_ts, source),
    ).fetchone()
    if existing:
        return "Closeout already posted for that reply"

    text = (message or "").strip()
    if len(text) > MAX_CLOSEOUT_CHARS and not c.job_payload.get("_closeout_nudged"):
        c.job_payload["_closeout_nudged"] = True
        return (
            f"REJECTED: closeout message is {len(text)} characters (limit {MAX_CLOSEOUT_CHARS}). "
            "A closing line is one or two short sentences. Resend."
        )
    ts: str | None = None
    posted_note = "closed silently (no extra message)"
    if not c.job_payload.get("_replied_this_run"):
        # No canned backstop: if the agent chose not to compose a closing line,
        # close silently (the ✅ below still marks it resolved) rather than post
        # a template. All user-facing text is agent-composed.
        if text:
            body = _prepare_outbound(text, "closeout", c)
            ts = await c.rt.slack.post_message(c.conv.channel_id, body, thread_ts=_reply_target_ts(c))
            posted_note = f"posted closing line (ts={ts})"
    c.job_payload["_closed_out"] = True
    await c.rt.slack.add_reaction(c.conv.channel_id, c.conv.root_ts, "white_check_mark")
    conn.execute(
        """
        INSERT OR REPLACE INTO closeout_responses (channel_id, root_ts, source_ts, reason, response_ts, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (c.conv.channel_id, c.conv.root_ts, source, reason_clean, ts or "", utcnow()),
    )
    conn.commit()
    fields: dict[str, str] = {"status": STATUS_CLOSED}
    if ts:
        fields["last_threadharbor_reply_ts"] = ts
    c.conv = update_conversation(conn, c.conv, **fields)
    return f"Closed out thread; {posted_note}"


@function_tool
async def get_thread_transcript(ctx: RunContextWrapper[ToolCtx]) -> str:
    """Fetch the full Slack thread for this conversation as a readable transcript."""
    c = ctx.context
    messages = await c.rt.slack.fetch_thread(c.conv.channel_id, c.conv.root_ts)
    return format_transcript(messages, c.rt.bot_user_id)


_SLACK_PERMALINK_RE = re.compile(
    r"https?://[\w.-]+\.slack\.com/archives/([A-Z0-9]+)/p(\d{10})(\d{6})(?:\?(\S*))?"
)
_SLACK_CLIENT_LINK_RE = re.compile(r"https?://app\.slack\.com/client/[A-Z0-9]+/([A-Z0-9]+)")
_SLACK_CHANNEL_REF_RE = re.compile(r"<#([A-Z0-9]+)(?:\|[^>]*)?>|\b(C[A-Z0-9]{7,})\b")


def _parse_slack_link(link: str) -> tuple[str, str]:
    """(channel_id, thread_ts) from a permalink/client link/channel ref; ts may be ''."""
    match = _SLACK_PERMALINK_RE.search(link or "")
    if match:
        ts = f"{match.group(2)}.{match.group(3)}"
        query = match.group(4) or ""
        thread = re.search(r"thread_ts=(\d+\.\d+)", query)
        return match.group(1), thread.group(1) if thread else ts
    match = _SLACK_CLIENT_LINK_RE.search(link or "")
    if match:
        return match.group(1), ""
    match = _SLACK_CHANNEL_REF_RE.search(link or "")
    if match:
        return match.group(1) or match.group(2) or "", ""
    return "", ""


@function_tool
async def read_engineering_activity(ctx: RunContextWrapper[ToolCtx]) -> str:
    """Digest of recent #ISSUE-core-dev activity (live-maintained by the harness).

    Check before starting work that engineering may already have underway —
    investigation threads, fixes in flight, tickets referenced. Entries carry
    the thread ts (openable via read_slack_thread) plus Jira/MR references."""
    from .. import channel_memory

    return channel_memory.current_digest(ctx.context.rt)


@function_tool
async def post_engineering_thread(ctx: RunContextWrapper[ToolCtx], text: str) -> str:
    """Start a NEW top-level thread in the engineering channel, as ThreadHarbor.

    For work the whole team needs to see and discuss on its own thread — an
    upstream incident, a capacity request, a cross-cutting finding. Not for
    replies (use slack_reply in your own thread) and not for investigation
    updates (those have their own thread). This tool exists because its
    absence caused an identity incident: with no way to open an engineering
    thread, a run reached for a bridge Slack tool and the post went out
    under the OPERATOR's name (2026-08-06). ThreadHarbor posts as ThreadHarbor — always.

    Args:
        text: The message in Slack mrkdwn. Lead with a bold one-line
            headline, then a few "•" bullets. Link every document with
            `<url|Descriptive Title>` — never a bare URL. Link back to the
            originating thread so the context is one click away.
    """
    c = ctx.context
    cfg = c.rt.cfg
    if not cfg.engineering_channel_id:
        return "No engineering channel configured; nothing posted."
    body = _prepare_outbound(text, "post_engineering_thread", c)
    ts = await c.rt.slack.post_message(cfg.engineering_channel_id, body)
    c.recorder.event("engineering_post", body[:300])
    permalink = await c.rt.slack.get_permalink(cfg.engineering_channel_id, ts)
    return f"Posted a new engineering thread (ts={ts}): {permalink}"


@function_tool
async def read_slack_thread(ctx: RunContextWrapper[ToolCtx], link: str, limit: int = 30) -> str:
    """Read a Slack thread or channel that a human linked in this conversation.

    Accepts a message permalink (…/archives/CID/p123…), an app.slack.com client
    link, a <#channel> reference, or a bare channel id. A permalink returns that
    thread; a channel-only link returns the most recent messages. Public
    channels are joined on demand; private channels are read ONLY if ThreadHarbor was
    already invited. Files found there are downloaded and recorded for this
    conversation so extract_debug_zip / attach_slack_file_to_jira work on their
    file_ids.

    PRIVACY: use the content only for this support task; never repost raw
    contents to any public surface.

    Args:
        link: The Slack link or channel reference the human shared.
        limit: For channel-only links, how many recent messages (max 100).
    """
    c = ctx.context
    channel, ts = _parse_slack_link(link)
    if not channel:
        return "Could not parse a Slack channel or message link from that text."
    try:
        info = await c.rt.slack.channel_info(channel)
    except Exception as exc:  # noqa: BLE001 - surface actionable guidance
        if "missing_scope" in str(exc):
            return (
                "ThreadHarbor's Slack app is missing public-channel scopes (channels:read / "
                "channels:history / channels:join). The manifest in slack/manifest.yaml "
                "already includes them; an admin must re-apply it in Slack app settings. "
                "Until then, ask the human to paste the report content (and re-upload any "
                "debug zip) directly in this thread."
            )
        return f"Could not look up channel {channel}: {exc}"
    name = info.get("name") or channel
    if info.get("is_private") and not info.get("is_member"):
        return (
            f"#{name} is a private channel ThreadHarbor is not in — for privacy ThreadHarbor never joins "
            "private channels on its own. Ask the human to invite @threadharbor there or paste the "
            "content here."
        )
    if not info.get("is_member") and not info.get("is_private"):
        try:
            await c.rt.slack.join_channel(channel)
        except Exception as exc:  # noqa: BLE001
            return f"Could not join public channel #{name}: {exc}"
    if ts:
        messages = await c.rt.slack.fetch_thread(channel, ts)
        header = f"#{name} ({channel}) — thread {ts}"
    else:
        messages = await c.rt.slack.fetch_recent(channel, limit=min(max(limit, 1), 100))
        header = f"#{name} ({channel}) — {len(messages)} most recent messages"
    files_note = ""
    manager = getattr(c.rt, "manager", None)
    if manager is not None:
        try:
            files_note = await manager._record_thread_files(c.conv, messages)
        except Exception:  # noqa: BLE001 - transcript is still useful without files
            files_note = "\n(Some linked files could not be downloaded.)"
    transcript = format_transcript(messages, c.rt.bot_user_id)
    out = f"{header}\n{transcript}{files_note}"
    if len(out) > 20_000:
        out = out[:20_000] + "\n… [truncated]"
    return out


@function_tool
async def get_user_info(ctx: RunContextWrapper[ToolCtx], user_id: str) -> str:
    """Look up a Slack user's display name and ldap.

    Args:
        user_id: Slack user id, e.g. "U012ABC".
    """
    c = ctx.context
    identity = await c.rt.slack.user_identity(user_id.strip("<@>"))
    return f"name={identity.get('name')} ldap={identity.get('ldap')}"


@function_tool
def read_support_reference(ctx: RunContextWrapper[ToolCtx], name: str) -> str:
    """Read a support catalogue reference document.

    Read the one that covers the thread's subject BEFORE answering from what
    you already know — these files are kept current against the product and
    your recollection is not.

    Args:
        name: One of the files under skills/support-catalogue/references:
            "issue-catalogue.md" (known issues, causes, resolutions),
            "common-questions.md" (standard answers and closers),
            "jira-intake.md" (dupe search, filing bar, grouping rules),
            "marketplace-integration.md" (REQUIRED reading for
            publishing/installing/updating agents and skills, the Solutions
            Marketplace and Discover pages, the Marketplaces tab, read-only
            agents, sync conflicts, and their error codes),
            "issue-catalogue.md" (generic incident record template).
    """
    c = ctx.context
    references_dir = c.rt.cfg.skills_dir / "support-catalogue" / "references"
    clean = name.strip().lstrip("/")
    candidate = (references_dir / clean).resolve()
    if not str(candidate).startswith(str(references_dir.resolve())) or candidate.suffix != ".md":
        available = ", ".join(sorted(p.name for p in references_dir.glob("*.md")))
        return f"Invalid reference. Available: {available}"
    if not candidate.is_file():
        available = ", ".join(sorted(p.name for p in references_dir.glob("*.md")))
        return f"Reference not found. Available: {available}"
    return candidate.read_text(encoding="utf-8")
