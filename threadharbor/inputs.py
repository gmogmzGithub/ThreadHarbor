"""Builders for the input text handed to agents for each job kind."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from .convo import Conversation
from .language import language_name, user_language_instruction

MAX_TRANSCRIPT_MESSAGES = 60
MAX_MESSAGE_CHARS = 2000


def _ts_to_human(ts: str) -> str:
    try:
        moment = datetime.fromtimestamp(float(ts), tz=timezone.utc)
        return moment.strftime("%Y-%m-%d %H:%M UTC")
    except (TypeError, ValueError):
        return ts


def annotate_bot_mentions(text: str, bot_user_id: str | None) -> str:
    """Make the bot's own mention unmistakably self-referential in agent input.

    On 2026-08-03 a receptionist read "<@U000REPORTER>... can you review this
    please?" and classified it as one human asking ANOTHER HUMAN for a review
    — nothing in its input said which user id is ThreadHarbor's own, so a direct
    @ThreadHarbor ask in the engineering channel was dropped on the floor and the
    asker sat unanswered for hours. The guard NOTE below the transcript
    already existed and did not save it; the annotation has to sit inside the
    message text itself, right where the id is read.
    """
    if not bot_user_id or not text:
        return text
    return text.replace(f"<@{bot_user_id}>", f"<@{bot_user_id}> (THIS IS YOU, ThreadHarbor)")


def format_transcript(messages: list[dict[str, Any]], bot_user_id: str | None) -> str:
    """Compact readable transcript of a Slack thread."""
    lines: list[str] = []
    for message in messages[-MAX_TRANSCRIPT_MESSAGES:]:
        author = message.get("user") or message.get("bot_id") or "unknown"
        if bot_user_id and message.get("user") == bot_user_id:
            author = "ThreadHarbor (you)"
        elif message.get("bot_id") and not message.get("user"):
            author = f"bot:{message.get('bot_id')}"
        else:
            author = f"<@{author}>"
        text = annotate_bot_mentions(str(message.get("text") or "").strip(), bot_user_id)
        if len(text) > MAX_MESSAGE_CHARS:
            text = text[:MAX_MESSAGE_CHARS] + " …[truncated]"
        files = message.get("files") or []
        file_notes = ""
        if files:
            names = ", ".join(
                f"{item.get('name') or item.get('id')} (file_id={item.get('id')})" for item in files
            )
            file_notes = f" [attached: {names}]"
        # Link unfurls ride along as attachments and often carry the referenced
        # message's full text (e.g. a permalink to a report in another channel)
        # — dropping them once hid the very report an engineer was pointing at.
        unfurl_notes = ""
        for attachment in message.get("attachments") or []:
            quoted = str(attachment.get("text") or attachment.get("fallback") or "").strip()
            if not quoted:
                continue
            if len(quoted) > MAX_MESSAGE_CHARS:
                quoted = quoted[:MAX_MESSAGE_CHARS] + " …[truncated]"
            source = str(
                attachment.get("author_name") or attachment.get("title") or "linked content"
            ).strip()
            unfurl_notes += f"\n    [linked content — {source}]: {quoted}"
        lines.append(f"[{_ts_to_human(str(message.get('ts')))}] {author}: {text}{file_notes}{unfurl_notes}")
    return "\n".join(lines) if lines else "(no messages)"


def _conversation_header(conv: Conversation) -> str:
    reporter = conv.user_name or conv.user_id or "unknown"
    ldap = conv.user_ldap or "unknown"
    channel = f"#{conv.channel_name}" if conv.channel_name else conv.channel_id
    permalink = conv.permalink or "(no permalink)"
    return (
        f"Slack thread: {permalink}\n"
        f"Channel: {channel} (channel_id={conv.channel_id}, root_ts={conv.root_ts})\n"
        f"Reporter: {reporter} (ldap: {ldap}, user_id: {conv.user_id or 'unknown'})\n"
        f"User language: {language_name(conv.language)}"
    )


def _notes_section(internal_notes: str) -> str:
    block = (internal_notes or "").strip()
    return f"\n{block}\n" if block else ""


def initial_input(
    conv: Conversation,
    transcript: str,
    files_note: str,
    internal_notes: str = "",
    bot_user_id: str | None = None,
) -> str:
    mention_note = ""
    if bot_user_id and f"<@{bot_user_id}>" in (conv.root_text or ""):
        # Deterministic guard, mirroring followup_input's: a receptionist
        # dismissed "@ThreadHarbor what are you working on currently?" as peer
        # conversation — the same failure the followup guard was built for,
        # recurring on initial intake where no guard existed. Keep it scoped
        # to asks: the first version made the receptionist thank the operator
        # for a channel announcement that merely named the bot.
        mention_note = (
            "\nNOTE: the root message @-mentions you. If it asks or directs "
            "anything of you, it is addressed TO you — handle it (answer or "
            "route per your instructions), never as peer conversation. If it "
            "only names you while speaking to the channel (announcement, "
            "credits, feedback call), your audience rules apply as usual.\n"
        )
    root_text = annotate_bot_mentions(conv.root_text.strip(), bot_user_id)
    return (
        f"New {conv.kind.replace('_', ' ')} thread assigned to you.\n\n"
        f"{_conversation_header(conv)}\n\n"
        f"Root message:\n\"\"\"\n{root_text or '(empty)'}\n\"\"\"\n\n"
        f"Thread so far:\n{transcript}\n"
        f"{files_note}"
        f"{mention_note}"
        f"{_notes_section(internal_notes)}"
        f"\n{user_language_instruction(conv.language)}\n"
        "Read the thread, handle the request per your instructions, and reply in the "
        "Slack thread with your tools. If everything is already resolved, say so briefly."
    )


def followup_input(
    conv: Conversation,
    transcript: str,
    new_messages: list[dict[str, Any]],
    bot_user_id: str | None,
    files_note: str,
    internal_notes: str = "",
) -> str:
    formatted = format_transcript(new_messages, bot_user_id)
    mention_note = ""
    if bot_user_id and any(
        f"<@{bot_user_id}>" in str(message.get("text") or "") for message in new_messages
    ):
        # Deterministic guard: a Haiku receptionist once dismissed a direct
        # "@ThreadHarbor what can you do?" as peer conversation and went silent.
        mention_note = (
            "\nIMPORTANT: a new message @-mentions you directly — it is addressed "
            "TO you, not conversation among teammates. Answer it; never classify "
            "a direct mention as needing no response.\n"
        )
    return (
        f"New activity in the Slack thread you are handling ({conv.permalink or conv.key}):\n\n"
        f"Full thread so far:\n{transcript}\n\n"
        f"New since your last reply (respond to these):\n{formatted}\n"
        f"{files_note}"
        f"{mention_note}"
        f"{_notes_section(internal_notes)}"
        f"\n{user_language_instruction(conv.language)}\n"
        "Read the whole thread before responding so you never repeat yourself or "
        "contradict earlier replies. If the newest message is a pure closer — thanks, "
        "'perfect', 'no further action needed' — closeout is your FIRST and ONLY "
        "action: no research, no verification, no other tools first (a 'Researching...' "
        "status once sat over a goodbye). Call closeout with a short closing line "
        "written in your own words for this thread — never a stock phrase, and only "
        "one closing line per thread. If you already replied in this run, pass an "
        "empty closeout message so it closes silently. Not every message needs a "
        "response; if no action is needed, reply here with a one-line reason and do "
        "not post to Slack."
    )


def classifier_input(
    conv: Conversation, transcript: str, allowed: list[str], bot_user_id: str | None = None
) -> str:
    options = ", ".join(allowed)
    root_text = annotate_bot_mentions(conv.root_text.strip(), bot_user_id)
    return (
        "Classify this Slack message for ThreadHarbor.\n\n"
        f"{_conversation_header(conv)}\n\n"
        f"Message:\n\"\"\"\n{root_text or '(empty)'}\n\"\"\"\n\n"
        f"Thread context:\n{transcript}\n\n"
        f"Allowed decisions: {options}.\n"
        "Pick exactly one decision with a confidence between 0 and 1 and a short reason. "
        "For self_improvement also provide approval_summary and approval_plan (brief, "
        "public-safe)."
    )


def debugging_input(
    conv: Conversation,
    *,
    worktree: str,
    branch: str,
    extraction_summary: str,
    jira_key: str,
    evidence_summary: str,
    internal_notes: str = "",
) -> str:
    return (
        "Debug investigation and fix task.\n\n"
        f"{_conversation_header(conv)}\n\n"
        f"Jira issue: {jira_key}\n"
        f"Git worktree (your working copy, on a new branch): {worktree}\n"
        f"Branch to base your understanding on: {branch}\n"
        f"Evidence summary from the support thread:\n{evidence_summary or '(none provided)'}\n\n"
        f"Extracted debug bundle:\n{extraction_summary or '(no debug bundle for this task)'}\n\n"
        f"{_notes_section(internal_notes)}"
        "Investigate the root cause using the debug files and the repository. If a code fix "
        "is warranted: implement the smallest correct fix in the worktree, run focused "
        "validation, commit, push, and open a merge request (mention the Jira key in the MR "
        "title). Any implementation plan you submit for approval must include an "
        "architecture/flow diagram of what you will build, posted via post_plan_diagram. "
        "Comment on the Jira issue with the MR link, validation summary, and a "
        "user-safe workaround. Finish by calling publish_debug_result. All output in English."
    )


def self_improvement_input(
    conv: Conversation,
    *,
    worktree: str,
    source_text: str,
    approval_summary: str | None,
    approval_plan: str | None,
) -> str:
    return (
        "Self-improvement task for the ThreadHarbor repository.\n\n"
        f"{_conversation_header(conv)}\n\n"
        f"Request:\n\"\"\"\n{source_text.strip()}\n\"\"\"\n\n"
        f"Approved summary: {approval_summary or '(none)'}\n"
        f"Approved plan: {approval_plan or '(none)'}\n"
        f"Git worktree (your working copy, on a new branch): {worktree}\n\n"
        "Make the smallest useful repository change that satisfies the request. Preserve "
        "all privacy guardrails and safety checks. Validate with the repo's tests while "
        "developing (repo_shell). When done, call finalize_self_improvement with a concise "
        "commit message and a one-sentence summary; it validates, commits, pushes to main, "
        "and posts the Slack receipt. Never run git commit or git push yourself."
    )
