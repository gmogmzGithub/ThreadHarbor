"""One-line Agent View status updates derived from tool activity.

The reporter watching the thread sees the agent-card status ("Triaging...",
set at run start) refine into what the agent is actually doing right now
("Searching existing Jira tickets..."). Statuses are derived from tool calls
at the executor layer — deterministic for every agent and backend, no prompt
guidance or extra model turns involved. Posting a Slack message clears the
status, so replies naturally end each stretch.
"""

from __future__ import annotations

import logging
import time
from typing import Any

logger = logging.getLogger("threadharbor.statuses")

_TOOL_PREFIX = "mcp__threadharbor__"

# Slack expires an un-refreshed status, so re-push the same text periodically
# during long homogeneous stretches (e.g. many repo_shell calls in a row).
REFRESH_SECONDS = 120.0

# An agent-authored status (set_status tool) outranks tool-derived text for
# this long; tool calls inside the window only keep-alive the custom text.
# After it lapses without a new set_status, generic tool statuses resume so
# the indicator never freezes on a stale narration.
CUSTOM_HOLD_SECONDS = 240.0

# A tool-derived status holds at least this long before a DIFFERENT one may
# replace it — rapid tool bursts otherwise flip the card several times a
# minute, which watchers read as chaotic churn.
MIN_HOLD_SECONDS = 12.0

# Guarded (threadharbor MCP) tools → user-visible one-liners. None = too minor to
# surface; slack_reply and friends stay None because the reply itself is the
# user-visible outcome.
_THREADHARBOR_TOOL_STATUS: dict[str, str | None] = {
    "get_thread_transcript": "Reading the thread...",
    "read_support_reference": "Consulting the support catalogue...",
    "jira_search": "Searching existing Jira tickets...",
    "jira_get_issue": "Reading Jira tickets...",
    "jira_create_issue": "Filing a Jira ticket...",
    "jira_add_comment": "Updating the Jira ticket...",
    "record_jira_intake": "Updating the Jira ticket...",
    "attach_slack_file_to_jira": "Attaching logs to Jira...",
    "request_debug_logs": "Requesting debug logs...",
    "read_slack_thread": "Reading the linked Slack thread...",
    "read_engineering_activity": None,
    "extract_debug_zip": "Unpacking debug logs...",
    "extract_jira_debug_zip": "Unpacking debug logs...",
    "list_debug_files": "Reading debug logs...",
    "read_debug_file": "Reading debug logs...",
    "consult_codex": "Getting a second opinion...",
    "consult_claude": "Getting a second opinion...",
    "consult_both": "Convening a review panel...",
    "route_to_agent": "Routing to a specialist...",
    "start_debugging": "Dispatching a fix run...",
    "repo_shell": "Investigating the code...",
    "create_merge_request": "Opening a merge request...",
    "check_pipeline": "Waiting on CI...",
    "wait_for_pipeline": "Waiting on CI...",
    "wait_for_release_pipeline": "Waiting on CI...",
    "watch_release_pipeline": "Waiting on CI...",
    "merge_merge_request": "Merging the merge request...",
    "push_branch_update": "Pushing the fix branch...",
    "draft_implementation_plan": "Drafting the fix plan...",
    "consortium_review": "Convening a review panel...",
    "finalize_self_improvement": "Finalizing changes...",
    "publish_debug_result": None,
    "post_methodology_report": None,
    "notify_reporter": None,
    "ask_engineering": None,
    "check_investigation_thread": None,
    "set_status": None,  # handled by push_custom_status
    "publish_feature_request_result": "Publishing the feature request...",
    "post_investigation_update": "Posting an engineering update...",
    "get_user_info": None,
    "read_agent_skill": None,
    "list_agent_skills": None,
    "ack_debug_bundle": None,
    "slack_reply": None,
    "slack_reply_with_image": None,
    "edit_slack_reply": None,
    "delete_slack_reply": None,
    "react_to_message": None,
    "closeout": None,
}

# Claude Code built-in tools (debugging / self-improvement runs work in a
# worktree with the full toolset).
_BUILTIN_TOOL_STATUS: tuple[tuple[tuple[str, ...], str], ...] = (
    # Bash is deliberately unmapped: "Running commands..." says nothing, and
    # long command stretches should keep the last meaningful status alive
    # instead of overwriting it with filler.
    (("Bash",), None),
    (("Read", "Grep", "Glob", "LS", "NotebookRead"), "Reading code..."),
    (("Edit", "Write", "MultiEdit", "NotebookEdit"), "Writing changes..."),
    (("WebSearch", "WebFetch"), "Researching..."),
    (("Task", "Agent"), "Delegating research..."),
    # Skill loads can absorb minutes of reading; a stale seed card reads as a
    # stuck agent ("Getting started..." sat for 20 watched minutes once).
    (("Skill",), "Reading documentation..."),
    (("ToolSearch",), None),
)


def status_for_tool(tool_name: str) -> str | None:
    name = tool_name.removeprefix(_TOOL_PREFIX)
    if name in _THREADHARBOR_TOOL_STATUS:
        return _THREADHARBOR_TOOL_STATUS[name]
    for names, status in _BUILTIN_TOOL_STATUS:
        if name in names:
            return status
    return None


async def push_tool_status(toolctx: Any, tool_name: str) -> None:
    """Reflect a tool call in the thread's Agent View status (best-effort).

    Dedupes consecutive identical statuses and stops trying after the first
    thread that rejects setStatus. Consult sub-runs stay silent so the main
    agent's "Getting a second opinion..." isn't clobbered.
    """
    if getattr(toolctx, "is_consult", False):
        return
    payload = toolctx.job_payload
    if payload.get("_status_unsupported") or payload.get("_status_quiet"):
        return
    now = time.time()
    if now - float(payload.get("_custom_status_ts") or 0) < CUSTOM_HOLD_SECONDS:
        status = payload.get("_last_status")  # keep-alive the agent's own text
    else:
        status = status_for_tool(tool_name)
    if not status:
        return
    if (
        payload.get("_last_status") == status
        and now - float(payload.get("_last_status_ts") or 0) < REFRESH_SECONDS
    ):
        return
    if (
        payload.get("_last_status")
        and payload.get("_last_status") != status
        and now - float(payload.get("_last_status_ts") or 0) < MIN_HOLD_SECONDS
    ):
        # A burst of quick tools flips the card several times a minute, which
        # watchers read as chaotic churn. Let each status breathe; the next
        # tool call after the hold updates it.
        return
    if payload.get("_last_status") != status:
        payload["_status_anchor_ts"] = now  # keepalive's phase-elapsed base
    payload["_last_status"] = status
    payload["_last_status_ts"] = now
    await _send(toolctx, status)


async def push_custom_status(toolctx: Any, text: str) -> bool:
    """Agent-authored status (set_status tool). Returns False if unavailable."""
    if getattr(toolctx, "is_consult", False):
        return False
    payload = toolctx.job_payload
    if payload.get("_status_unsupported") or payload.get("_status_quiet"):
        # A quiet run (humans talking, no bot mention) shows nothing — not
        # even agent-authored cards. Eleven "Triaging..." flashes interrupted
        # one 40-minute human conversation on 2026-08-05 ("the humans are
        # talking. Let the humans talk").
        return False
    now = time.time()
    if payload.get("_last_status") != text:
        payload["_status_anchor_ts"] = now
    payload["_last_status"] = text
    payload["_last_status_ts"] = now
    payload["_custom_status_ts"] = now
    await _send(toolctx, text)
    return not payload.get("_status_unsupported")


# Errors that mean this thread will never accept status updates; anything
# else (rate limits, transient invalid_arguments right after restarts) just
# skips one push — the refresh interval retries naturally.
_HARD_STATUS_ERRORS = (
    "not_an_assistant_thread",
    "channel_not_found",
    "missing_scope",
    "not_allowed_token_type",
    "feature_not_enabled",
    "invalid_auth",
    "account_inactive",
)


async def push_seed_status(toolctx: Any, text: str) -> None:
    """Run-start status seed: record it and fan out to every status target.

    Resurrected fix runs carry investigation_started_at so the reporter's
    whole-run clock survives the restart instead of resetting to zero."""
    now = time.time()
    payload = toolctx.job_payload
    payload["_last_status"] = text
    payload["_last_status_ts"] = now
    payload["_status_anchor_ts"] = now
    try:
        payload["_run_started_ts"] = float(payload.get("investigation_started_at") or now)
    except (TypeError, ValueError):
        payload["_run_started_ts"] = now
    await _send(toolctx, text)


async def push_keepalive(toolctx: Any) -> None:
    """Timer-driven re-push of the current status to every status target.

    Long single tool calls starve the tool-driven pushes (a 15-minute plan
    draft left both watched threads looking dead), and the old inline
    keepalive refreshed only the conversation thread — with the detail text
    meant for the engineering audience. Route through _send so each audience
    keeps its own card and its elapsed marker keeps ticking between tool
    calls: watchers see a live, advancing card instead of a frozen line."""
    payload = getattr(toolctx, "job_payload", None)
    if payload is None:
        return
    text = payload.get("_last_status")
    if not text or payload.get("_status_unsupported"):
        return
    refresh = getattr(toolctx, "refresh_conversation", None)
    if refresh is not None:
        try:
            # Conversation fields steer the fanout (the reporter-facing text
            # is language-dependent); re-read them so a mid-run correction
            # (e.g. a wrong language flip) takes effect without a restart.
            refresh()
        except Exception:  # noqa: BLE001 - cosmetic
            logger.debug("keepalive conversation refresh failed", exc_info=True)
    payload["_last_status_ts"] = time.time()
    count = int(payload.get("_keepalive_count") or 0) + 1
    payload["_keepalive_count"] = count
    # INFO on the first push and every ~15 minutes after; a silent keepalive
    # once cost an evening of guessing whether it ran at all.
    log = logger.info if count == 1 or count % 20 == 0 else logger.debug
    log("status keepalive push #%d (%s)", count, text)
    await _send(toolctx, text)


async def reassert_status(toolctx: Any) -> None:
    """Re-send the current status right after the bot posts a message.

    Slack clears an agent_view thread's status whenever the assistant posts,
    so every outbound message opened a dead window (no indicator) until the
    next throttled push — watchers read that as ThreadHarbor having stopped. Posting
    tools call this immediately after a successful post.

    A quiet run (started without a bot mention while humans talked) stops
    being quiet here: it just posted, so it is visibly in the conversation
    and later statuses are informative rather than an interruption."""
    payload = getattr(toolctx, "job_payload", None)
    if payload is not None:
        payload.pop("_status_quiet", None)
    if payload is None:
        return
    status = payload.get("_last_status")
    if not status or payload.get("_status_unsupported"):
        return
    payload["_last_status_ts"] = time.time()
    await _send(toolctx, status)


def _status_targets(toolctx: Any, card_text: str) -> list[tuple[str, str, str, str]]:
    """(channel, root, card_text, elapsed anchor key) per audience thread.

    A debugging run with a separate investigation thread keeps two audiences
    informed at once: the reporter's thread gets a friendly generic card whose
    elapsed marker counts the whole run (their question is "how long has this
    been worked on"), the engineering investigation thread gets the detailed
    narration whose marker counts the current phase."""
    conv = toolctx.conv
    payload = getattr(toolctx, "job_payload", {}) or {}
    inv_channel = str(payload.get("investigation_channel_id") or "")
    inv_root = str(payload.get("investigation_root_ts") or "")
    if inv_channel and inv_root and (inv_channel, inv_root) != (conv.channel_id, conv.root_ts):
        friendly = (
            "修正に取り組んでいます..." if getattr(conv, "language", "") == "ja"
            else "Working on a fix..."
        )
        return [
            (conv.channel_id, conv.root_ts, friendly, "_run_started_ts"),
            (inv_channel, inv_root, card_text, "_status_anchor_ts"),
        ]
    return [(conv.channel_id, conv.root_ts, card_text, "_status_anchor_ts")]


def _elapsed_marker(payload: Any, anchor_key: str, now: float) -> str:
    """" · 12m" once the anchor is ≥2 minutes old; "" before that or unset.

    Every push carries this (tool-driven, seed, reassert, keepalive) — when
    only the keepalive appended it, tool pushes kept stomping the marker off
    the card and the elapsed time showed inconsistently."""
    anchor = float(payload.get(anchor_key) or 0)
    if not anchor:
        return ""
    minutes = int(max(0.0, now - anchor) / 60)
    return f" · {minutes}m" if minutes >= 2 else ""


async def _send(toolctx: Any, card_text: str) -> None:
    now = time.time()
    payload = toolctx.job_payload
    for channel, root, text, anchor_key in _status_targets(toolctx, card_text):
        marker = _elapsed_marker(payload, anchor_key, now)
        try:
            await toolctx.rt.slack.set_thread_status(
                channel, root, "is working...", card_text=text + marker,
            )
        except Exception as exc:  # noqa: BLE001 — status is cosmetic, never break a run
            message = str(exc)
            if any(code in message for code in _HARD_STATUS_ERRORS):
                toolctx.job_payload["_status_unsupported"] = True
                logger.info(
                    "thread status updates disabled for %s:%s (%s)", channel, root, exc,
                )
            else:
                logger.debug(
                    "thread status push skipped for %s:%s (%s)", channel, root, exc,
                )
