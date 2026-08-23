"""Jira tools: search/intake/attachments against the ISSUE project via REST."""

from __future__ import annotations

import json

from agents import RunContextWrapper, function_tool

from ..db import utcnow
from ..jira_client import (
    FEATURE_REQUEST_LABEL,
    JIRA_PROJECT_KEY,
    JiraError,
    jira_issue_url,
    normalize_jira_key,
)
from ..privacy import assert_safe_public_text
from ..textutil import link_jira_keys_for_jira_markdown
from . import ToolCtx

_SEARCH_FIELDS = ["summary", "status", "issuetype", "labels", "updated"]


def _issue_line(issue: dict) -> str:
    fields = issue.get("fields") or {}
    status = ((fields.get("status") or {}).get("name")) or "?"
    issue_type = ((fields.get("issuetype") or {}).get("name")) or "?"
    labels = ",".join(fields.get("labels") or [])
    return (
        f"{issue.get('key')}: {fields.get('summary', '')!r} "
        f"[{issue_type} | {status}{' | ' + labels if labels else ''}]"
    )


@function_tool
async def jira_search(ctx: RunContextWrapper[ToolCtx], jql: str, max_results: int = 15) -> str:
    """Search Jira with JQL (ISSUE project). Use before creating any ticket.

    Args:
        jql: JQL query, e.g. 'project = ISSUE AND statusCategory != Done AND text ~ "folder selector"'.
        max_results: Maximum issues to return (default 15).
    """
    jira = ctx.context.rt.require_jira()
    issues = await jira.search(jql, fields=_SEARCH_FIELDS, max_results=max_results)
    if not issues:
        return "No issues matched."
    return "\n".join(_issue_line(issue) for issue in issues)


@function_tool
async def jira_get_issue(ctx: RunContextWrapper[ToolCtx], issue_key: str) -> str:
    """Fetch one Jira issue: summary, status, labels, description, attachments.

    Args:
        issue_key: e.g. "ISSUE-123".
    """
    jira = ctx.context.rt.require_jira()
    key = normalize_jira_key(issue_key)
    issue = await jira.get_issue(
        key, fields=["summary", "status", "issuetype", "labels", "description", "attachment", "comment"]
    )
    fields = issue.get("fields") or {}
    description = str(fields.get("description") or "")[:4000]
    attachments = [
        {
            "id": item.get("id"),
            "filename": item.get("filename"),
            "size": item.get("size"),
        }
        for item in fields.get("attachment") or []
    ]
    comments = (fields.get("comment") or {}).get("comments") or []
    recent_comments = [
        f"- {((c.get('author') or {}).get('displayName')) or '?'}: {str(c.get('body') or '')[:400]}"
        for c in comments[-5:]
    ]
    return (
        f"{_issue_line(issue)}\nURL: {jira_issue_url(key)}\n\n"
        f"Description:\n{description or '(empty)'}\n\n"
        f"Attachments: {json.dumps(attachments) if attachments else '(none)'}\n\n"
        f"Recent comments:\n" + ("\n".join(recent_comments) if recent_comments else "(none)")
    )


async def _resolve_reporter_account(c, reporter_ldap: str) -> tuple[str | None, str]:
    """Resolve the Jira accountId for the ticket's true reporter.

    Returns (account_id, who) where who names the person for the tool result.
    Explicit reporter_ldap wins; otherwise the thread's reporter is used.
    """
    jira = c.rt.require_jira()
    ldap = reporter_ldap.strip().lstrip("@") or (c.conv.user_ldap or "").strip()
    who = ldap or (c.conv.user_name or "").strip()
    if ldap:
        try:
            account_id = await jira.find_account_id(f"{ldap}@example.com")
            if account_id:
                return account_id, who
        except JiraError:
            pass
    if not reporter_ldap and c.conv.user_name:
        try:
            account_id = await jira.find_account_id(c.conv.user_name.strip())
            if account_id:
                return account_id, c.conv.user_name.strip()
        except JiraError:
            pass
    return None, who


@function_tool
async def jira_create_issue(
    ctx: RunContextWrapper[ToolCtx],
    issue_type: str,
    summary: str,
    description: str,
    labels: str = "",
    reporter_ldap: str = "",
) -> str:
    """Create a new ISSUE Jira issue and record it as this thread's Jira intake.

    Only create after searching for active duplicates. Include the reporter,
    steps, expected/actual behavior, and the Slack thread link in the description.

    The Jira Reporter field is set automatically to the Slack thread's reporter
    — never to ThreadHarbor's credentials. Pass reporter_ldap only when the ticket is
    on behalf of someone other than the thread starter. Bug tickets get their
    parent epic set automatically by the harness (the customer-support epic) —
    do not mention or manage epics yourself.

    Args:
        issue_type: "Bug" or "New Feature".
        summary: One-line issue summary.
        description: Full issue description (Jira wiki markup or plain text).
        labels: Comma-separated labels, e.g. "feature_request".
        reporter_ldap: Override reporter (the configured directory identifier); leave
            empty to use the thread's reporter.
    """
    c = ctx.context
    jira = c.rt.require_jira()
    label_list = [item.strip() for item in labels.split(",") if item.strip()]
    body = link_jira_keys_for_jira_markdown(description.strip())
    if c.conv.permalink and c.conv.permalink not in body:
        body += f"\n\nSlack thread: {c.conv.permalink}"
    account_id, who = await _resolve_reporter_account(c, reporter_ldap)
    # Epic routing is a harness rule (the maintainer), never the model's call: EVERY Bug
    # rolls up to the customer-support epic, whatever channel reported it. The
    # separate Incident release epic and its `Incident` label were retired
    # 2026-07-25 — Incident shipped, the release lines converged into the single
    # `beta` channel, and there is one home for bugs now. Feature requests are
    # never auto-parented.
    parent_key = None
    if issue_type.strip().lower() == "bug" and c.rt.cfg.jira_support_epic:
        parent_key = c.rt.cfg.jira_support_epic
    create_kwargs = dict(
        issue_type=issue_type.strip(),
        summary=summary.strip(),
        description=body,
        labels=label_list,
        project_key=JIRA_PROJECT_KEY,
        parent_key=parent_key,
    )
    try:
        key = await jira.create_issue(reporter_account_id=account_id, **create_kwargs)
        reporter_note = (
            f" Reporter set to {who}."
            if account_id
            else " Could not resolve the reporter's Jira account; make sure the description credits them."
        )
    except JiraError as exc:
        if account_id and "reporter" in str(exc).lower():
            key = await jira.create_issue(reporter_account_id=None, **create_kwargs)
            reporter_note = (
                " Jira rejected the Reporter field; created without it — make sure the "
                "description credits the reporter."
            )
        elif parent_key and "parent" in str(exc).lower():
            create_kwargs["parent_key"] = None
            key = await jira.create_issue(reporter_account_id=account_id, **create_kwargs)
            reporter_note = (
                f" Jira rejected the parent epic {parent_key}; created without it — "
                "flag the missing epic link to the operators."
            )
            parent_key = None
        else:
            raise
    _record_intake(c, key, "created", issue_type.strip(), None)
    epic_note = f" Parented under epic {parent_key}." if parent_key else ""
    return f"Created {key} ({jira_issue_url(key)}) and recorded Jira intake.{epic_note}{reporter_note}"


@function_tool
async def jira_add_comment(ctx: RunContextWrapper[ToolCtx], issue_key: str, body: str) -> str:
    """Add a comment to a Jira issue.

    Args:
        issue_key: e.g. "ISSUE-123".
        body: Comment text (English). Bare ISSUE keys get linked automatically.
    """
    c = ctx.context
    jira = c.rt.require_jira()
    key = normalize_jira_key(issue_key)
    text = link_jira_keys_for_jira_markdown(body.strip())
    assert_safe_public_text(text, surface="jira_add_comment")
    comment_id = await jira.add_comment(key, text)
    return f"Commented on {key} (comment id {comment_id})"


def _record_intake(c: ToolCtx, key: str, action: str, issue_type: str, comment_id: str | None) -> None:
    now = utcnow()
    c.rt.conn.execute(
        """
        INSERT INTO jira_intake (channel_id, root_ts, jira_issue_key, action, issue_type, comment_id, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(channel_id, root_ts) DO UPDATE SET
            jira_issue_key = excluded.jira_issue_key,
            action = excluded.action,
            issue_type = excluded.issue_type,
            comment_id = excluded.comment_id,
            updated_at = excluded.updated_at
        """,
        (c.conv.channel_id, c.conv.root_ts, key, action, issue_type, comment_id, now, now),
    )
    c.rt.conn.commit()


@function_tool
async def record_jira_intake(
    ctx: RunContextWrapper[ToolCtx],
    issue_key: str,
    action: str,
    issue_type: str,
    comment_id: str = "",
    summary: str = "",
) -> str:
    """Record which Jira issue this Slack thread maps to (created or updated).

    Required before extracting a debug zip or starting a debug-fix run when you
    selected an existing issue instead of creating one.

    Args:
        issue_key: e.g. "ISSUE-123".
        action: "created" or "updated".
        issue_type: e.g. "Bug" or "New Feature".
        comment_id: Jira comment id when you commented on an existing issue.
        summary: The issue's one-line summary — always pass it; it becomes the
            channel memory other agents rely on to avoid duplicate filings.
    """
    c = ctx.context
    key = normalize_jira_key(issue_key)
    verb = action.strip().lower()
    _record_intake(c, key, verb, issue_type.strip(), comment_id.strip() or None)
    # Channel memory: future threads in this channel see recent intake and
    # stop re-filing tickets for asks that already have a home (an agent once
    # duplicated a same-day cross-chat-memory request because nothing recalled
    # the earlier filing).
    from ..notes import add_note

    gist = " ".join(summary.split()).strip()
    note = f"[auto] Jira intake: {verb} {key} ({issue_type.strip()})"
    if gist:
        note += f" — {gist}"
    if c.conv.permalink:
        note += f" — thread {c.conv.permalink}"
    add_note(
        c.rt.conn,
        scope="channel",
        channel_id=c.conv.channel_id,
        root_ts=c.conv.root_ts,
        author_role="jira_intake",
        text=note,
    )
    return f"Recorded Jira intake {key} ({verb})"


@function_tool
async def attach_slack_file_to_jira(
    ctx: RunContextWrapper[ToolCtx], file_id: str, issue_key: str, kind: str = "debug_zip"
) -> str:
    """Attach a file the user uploaded in this Slack thread to a Jira issue.

    Args:
        file_id: Slack file id from the thread (see transcript "file_id=..." notes).
        issue_key: Target Jira issue, e.g. "ISSUE-123".
        kind: "debug_zip" for debug bundles, "evidence" for screenshots/videos.
    """
    c = ctx.context
    jira = c.rt.require_jira()
    key = normalize_jira_key(issue_key)
    row = c.rt.conn.execute(
        "SELECT * FROM support_files WHERE file_id = ? AND channel_id = ? AND root_ts = ?",
        (file_id.strip(), c.conv.channel_id, c.conv.root_ts),
    ).fetchone()
    sibling = False
    if row is None:
        # Evidence often lands in a sibling thread of the SAME channel (a
        # reporter's screenshot thread vs. the thread ordering the work —
        # ISSUE-269's screenshot could not be attached this way). Same-channel
        # files are visible to everyone in that channel, so the fallback
        # widens nothing; cross-CHANNEL lookups stay forbidden (a DM file
        # must never be attachable from a public-channel run).
        row = c.rt.conn.execute(
            "SELECT * FROM support_files WHERE file_id = ? AND channel_id = ? "
            "ORDER BY rowid DESC LIMIT 1",
            (file_id.strip(), c.conv.channel_id),
        ).fetchone()
        sibling = row is not None
    if row is None:
        return f"Unknown file_id {file_id} in this channel"
    local_path = row["local_path"]
    if not local_path or row["download_status"] != "downloaded":
        return f"File {file_id} is not downloaded (status={row['download_status']}, error={row['error']})"
    result = await jira.attach_file(key, __import__("pathlib").Path(local_path))
    now = utcnow()
    c.rt.conn.execute(
        """
        INSERT INTO jira_attachments (channel_id, root_ts, file_id, jira_issue_key, jira_attachment_id,
                                      jira_filename, kind, upload_status, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, 'uploaded', ?, ?)
        ON CONFLICT(channel_id, root_ts, file_id, jira_issue_key) DO UPDATE SET
            jira_attachment_id = excluded.jira_attachment_id,
            jira_filename = excluded.jira_filename,
            upload_status = 'uploaded',
            updated_at = excluded.updated_at
        """,
        (
            # Record under the FILE's home thread so the uniqueness key
            # matches where the file actually lives (sibling fallback).
            row["channel_id"],
            row["root_ts"],
            file_id.strip(),
            key,
            str(result.get("id") or ""),
            result.get("filename"),
            kind.strip() or "debug_zip",
            now,
            now,
        ),
    )
    if kind.strip() == "debug_zip":
        c.rt.conn.execute(
            """
            UPDATE debug_investigations SET jira_issue_key = ?, jira_attachment_id = ?, updated_at = ?
            WHERE channel_id = ? AND root_ts = ? AND file_id = ?
            """,
            (key, str(result.get("id") or ""), now, c.conv.channel_id, c.conv.root_ts, file_id.strip()),
        )
    c.rt.conn.commit()
    suffix = " (file found in a sibling thread of this channel)" if sibling else ""
    return f"Attached {result.get('filename')} to {key} (attachment id {result.get('id')}){suffix}"


@function_tool
async def publish_feature_request_result(
    ctx: RunContextWrapper[ToolCtx], issue_key: str, action: str, user_message: str
) -> str:
    """Post the user-facing reply for a filed/updated feature request and record it.

    Args:
        issue_key: The ISSUE ticket, e.g. "ISSUE-150".
        action: "created" or "updated".
        user_message: The reply to post in the thread — YOU compose it, in the
            reporter's language, reflecting what the thread ACTUALLY says. If an
            operator already said it's shipping (e.g. "coming tonight"), say
            that; otherwise thank the requester and note it's tracked. NEVER a
            generic "the team will review and prioritize it" — that ignores the
            thread and reads as boilerplate. Reference the ticket if useful. No
            internal machinery, no local paths. Links: Jira keys bare (they
            auto-link); every other URL as `<url|Descriptive Title>`, never
            raw — a plain-text "ISSUE-412" shipped through this tool and the
            operator caught it within hours (2026-08-07).
    """
    c = ctx.context
    key = normalize_jira_key(issue_key)
    text = (user_message or "").strip()
    if not text:
        return (
            "REJECTED: compose the reply yourself (user_message), in the reporter's "
            "language and grounded in the thread — thank the requester, and if the "
            "thread already says more (e.g. it's shipping soon), reflect that. Never "
            "post generic 'the team will review and prioritize' boilerplate."
        )
    assert_safe_public_text(text, surface="publish_feature_request_result")
    ts = await c.rt.slack.post_message(c.conv.channel_id, text, thread_ts=c.conv.root_ts)
    now = utcnow()
    c.rt.conn.execute(
        """
        INSERT INTO feature_requests (channel_id, root_ts, jira_issue_key, action, response_ts, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(channel_id, root_ts) DO UPDATE SET
            jira_issue_key = excluded.jira_issue_key,
            action = excluded.action,
            response_ts = excluded.response_ts,
            updated_at = excluded.updated_at
        """,
        (c.conv.channel_id, c.conv.root_ts, key, action.strip().lower(), ts, now, now),
    )
    c.rt.conn.commit()
    # This IS the run's user-visible reply — mark it like slack_reply does,
    # or the delivery guard reads the run as silent and dispatches a
    # recovery twin (run 3106 re-verified an already-answered thread,
    # 2026-08-14).
    from ..convo import update_conversation

    c.job_payload["_replied_this_run"] = True
    c.conv = update_conversation(c.rt.conn, c.conv, last_threadharbor_reply_ts=ts)
    return f"Posted feature-request result for {key} (ts={ts})"
