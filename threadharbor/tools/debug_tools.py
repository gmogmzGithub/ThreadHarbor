"""Debug-bundle tools: extraction, inspection, ack, and spawning fix runs."""

from __future__ import annotations

from pathlib import Path

from agents import RunContextWrapper, function_tool

from ..convo import update_conversation
from ..db import utcnow
from ..debugzip import extraction_dir_for, safe_extract_zip, summarize_extraction
from ..jira_client import normalize_jira_key
from ..privacy import assert_safe_public_text
from . import ToolCtx

MAX_READ_BYTES = 60_000


def _investigation(c: ToolCtx, file_id: str):
    return c.rt.conn.execute(
        "SELECT * FROM debug_investigations WHERE channel_id = ? AND root_ts = ? AND file_id = ?",
        (c.conv.channel_id, c.conv.root_ts, file_id),
    ).fetchone()


@function_tool
async def extract_debug_zip(ctx: RunContextWrapper[ToolCtx], file_id: str) -> str:
    """Safely extract a debug zip the user uploaded in this thread.

    Requires Jira intake first (record_jira_intake / jira_create_issue) so the
    bundle is always linked to a ticket. Idempotent.

    Args:
        file_id: Slack file id of the uploaded zip.
    """
    c = ctx.context
    conn = c.rt.conn
    fid = file_id.strip()
    intake = conn.execute(
        "SELECT jira_issue_key FROM jira_intake WHERE channel_id = ? AND root_ts = ?",
        (c.conv.channel_id, c.conv.root_ts),
    ).fetchone()
    if intake is None:
        return (
            "requires_jira_issue: no Jira intake recorded for this thread yet. "
            "Search Jira, create or select the issue, record intake, then retry."
        )
    row = conn.execute(
        "SELECT * FROM support_files WHERE file_id = ? AND channel_id = ? AND root_ts = ?",
        (fid, c.conv.channel_id, c.conv.root_ts),
    ).fetchone()
    if row is None:
        return f"Unknown file_id {fid} for this thread"
    if row["download_status"] != "downloaded" or not row["local_path"]:
        return f"File {fid} not downloaded (status={row['download_status']}, error={row['error']})"

    dest = extraction_dir_for(c.rt.cfg.debug_logs_dir, c.conv.channel_id, c.conv.root_ts, fid)
    extracted = safe_extract_zip(Path(row["local_path"]), dest)
    summary = summarize_extraction(extracted, dest)
    now = utcnow()
    conn.execute(
        """
        INSERT INTO debug_investigations (channel_id, root_ts, file_id, source_path, extraction_dir,
                                          jira_issue_key, status, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, 'extracted', ?, ?)
        ON CONFLICT(channel_id, root_ts, file_id) DO UPDATE SET
            extraction_dir = excluded.extraction_dir,
            jira_issue_key = excluded.jira_issue_key,
            updated_at = excluded.updated_at
        """,
        (
            c.conv.channel_id,
            c.conv.root_ts,
            fid,
            row["local_path"],
            str(dest),
            intake["jira_issue_key"],
            now,
            now,
        ),
    )
    conn.commit()
    c.extraction_dir = dest
    return f"Extracted debug bundle to {dest}\n\n{summary}"


@function_tool
async def extract_jira_debug_zip(
    ctx: RunContextWrapper[ToolCtx], issue_key: str, attachment_id: str
) -> str:
    """Download a debug zip already attached to a Jira issue and safely extract it.

    Use when the reporter filed the Jira ticket themselves and attached the
    bundle there (common in incident review) so you never ask them to
    collect logs twice. Records Jira intake for this thread if missing.

    Args:
        issue_key: The Jira issue, e.g. "ISSUE-123".
        attachment_id: Jira attachment id (see jira_get_issue attachments).
    """
    c = ctx.context
    conn = c.rt.conn
    jira = c.rt.require_jira()
    key = normalize_jira_key(issue_key)
    intake = conn.execute(
        "SELECT jira_issue_key FROM jira_intake WHERE channel_id = ? AND root_ts = ?",
        (c.conv.channel_id, c.conv.root_ts),
    ).fetchone()
    if intake is None:
        from .jira_tools import _record_intake

        _record_intake(c, key, "updated", "Bug", None)
    zip_dir = c.rt.cfg.jira_debug_logs_dir / c.conv.channel_id / c.conv.root_ts
    zip_dir.mkdir(parents=True, exist_ok=True)
    zip_path = zip_dir / f"{key}-{attachment_id}.zip"
    await jira.download_attachment(attachment_id, zip_path)
    file_id = f"jira-{key}-{attachment_id}"
    dest = extraction_dir_for(c.rt.cfg.debug_logs_dir, c.conv.channel_id, c.conv.root_ts, file_id)
    extracted = safe_extract_zip(zip_path, dest)
    summary = summarize_extraction(extracted, dest)
    now = utcnow()
    conn.execute(
        """
        INSERT INTO debug_investigations (channel_id, root_ts, file_id, source_path, extraction_dir,
                                          jira_issue_key, jira_attachment_id, status, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, 'extracted', ?, ?)
        ON CONFLICT(channel_id, root_ts, file_id) DO UPDATE SET
            extraction_dir = excluded.extraction_dir,
            jira_issue_key = excluded.jira_issue_key,
            jira_attachment_id = excluded.jira_attachment_id,
            updated_at = excluded.updated_at
        """,
        (
            c.conv.channel_id,
            c.conv.root_ts,
            file_id,
            str(zip_path),
            str(dest),
            key,
            attachment_id,
            now,
            now,
        ),
    )
    conn.commit()
    c.extraction_dir = dest
    return f"Extracted Jira debug bundle to {dest} (file_id={file_id})\n\n{summary}"


@function_tool
async def ack_debug_bundle(ctx: RunContextWrapper[ToolCtx], file_id: str, message: str) -> str:
    """Acknowledge an uploaded debug bundle with YOUR OWN words, once per bundle.

    Compose `message` yourself for this specific thread — never a template. Say
    you have the logs and are looking; commit ONLY to what the situation calls
    for. Do NOT promise a fix, a ticket, or an engineer hand-off unless the
    reporter/operator actually asked for one — an operator who says "just look
    into the logs" must not be answered with "I'll work on a fix". Reply in the
    reporter's language.

    Args:
        file_id: Slack file id of the uploaded zip.
        message: Your acknowledgment text (composed, contextual, non-committal).
    """
    c = ctx.context
    row = _investigation(c, file_id.strip())
    if row is not None and row["ack_slack_ts"]:
        return "Debug bundle already acknowledged"
    text = message.strip()
    if not text:
        return "message is required — compose a contextual acknowledgment (no templates)"
    assert_safe_public_text(text, surface="ack_debug_bundle")
    ts = await c.rt.slack.post_message(c.conv.channel_id, text, thread_ts=c.conv.root_ts)
    if row is not None:
        c.rt.conn.execute(
            "UPDATE debug_investigations SET ack_slack_ts = ?, updated_at = ? WHERE channel_id = ? AND root_ts = ? AND file_id = ?",
            (ts, utcnow(), c.conv.channel_id, c.conv.root_ts, file_id.strip()),
        )
        c.rt.conn.commit()
    c.conv = update_conversation(c.rt.conn, c.conv, last_threadharbor_reply_ts=ts)
    return f"Acknowledged debug bundle (ts={ts})"


@function_tool
def find_recent_debug_bundles(ctx: RunContextWrapper[ToolCtx], hours: int = 24) -> str:
    """List debug bundles collected recently, so you can REUSE one before asking
    a reporter to collect logs again.

    A debug bundle captures roughly the last 24 hours of diagnostics for that
    machine — not just the instant of one problem — so a bundle a reporter
    already shared, even in another thread for another issue, often already
    contains what a NEW issue needs. Consult this BEFORE request_debug_logs.
    Each entry shows how long ago it was collected: judge time-drift yourself —
    if the new symptom clearly happened AFTER the bundle was taken (e.g. a fresh
    install since), or needs diagnostics that capture can't hold, ask for a
    fresh one instead. Bundles from THIS thread's reporter are marked (same
    reporter). To actually reuse one, call reuse_debug_bundle(file_id).

    Args:
        hours: look-back window in hours (default 24, the bundle's own span).
    """
    from datetime import datetime, timedelta, timezone

    c = ctx.context
    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(hours=max(1, hours))).isoformat(timespec="seconds")
    rows = c.rt.conn.execute(
        "SELECT di.channel_id, di.root_ts, di.file_id, di.jira_issue_key, di.created_at, "
        "di.extraction_dir, c.user_id, c.user_name "
        "FROM debug_investigations di "
        "LEFT JOIN conversations c ON c.channel_id = di.channel_id AND c.root_ts = di.root_ts "
        "WHERE di.created_at >= ? ORDER BY di.created_at DESC",
        (cutoff,),
    ).fetchall()
    if not rows:
        return (
            f"No debug bundles collected in the last {hours}h. If logs would materially "
            "help this issue, request a fresh one with request_debug_logs."
        )
    reporter = c.conv.user_id
    lines = []
    for r in rows:
        try:
            secs = (now - datetime.fromisoformat(r["created_at"])).total_seconds()
            age = f"{int(secs // 3600)}h{int((secs % 3600) // 60)}m ago"
        except (TypeError, ValueError):
            age = "unknown age"
        same = " (same reporter)" if reporter and r["user_id"] == reporter else ""
        who = r["user_name"] or r["user_id"] or "unknown"
        jira = f" · {r['jira_issue_key']}" if r["jira_issue_key"] else ""
        on_disk = bool(r["extraction_dir"] and Path(r["extraction_dir"]).is_dir())
        disk = "" if on_disk else " · NOTE: no longer extracted on disk (would need a fresh bundle)"
        lines.append(
            f"- file_id={r['file_id']} · collected {age} · by {who}{same}{jira}{disk}"
        )
    return (
        f"Debug bundles from the last {hours}h (newest first):\n"
        + "\n".join(lines)
        + "\n\nReuse a still-on-disk bundle with reuse_debug_bundle(file_id) only if it "
        "predates nothing about the new symptom; otherwise request a fresh one."
    )


@function_tool
def reuse_debug_bundle(ctx: RunContextWrapper[ToolCtx], file_id: str) -> str:
    """Point THIS investigation at a debug bundle already extracted earlier
    (possibly in another thread), so you can inspect it with list_debug_files /
    read_debug_file without asking the reporter to collect logs again.

    Use only after judging the bundle is time-relevant to the new symptom (see
    find_recent_debug_bundles for ages). If you reuse one, tell the reporter you
    are using the logs they already shared, and if it turns out not to cover the
    new issue, then ask for a fresh bundle.

    Args:
        file_id: Slack file id of the previously shared bundle to reuse.
    """
    c = ctx.context
    row = c.rt.conn.execute(
        "SELECT * FROM debug_investigations WHERE file_id = ? AND extraction_dir IS NOT NULL "
        "ORDER BY created_at DESC LIMIT 1",
        (file_id.strip(),),
    ).fetchone()
    if row is None:
        return (
            f"No extracted bundle found for file_id {file_id}. Use find_recent_debug_bundles "
            "to see what exists, or request a fresh bundle."
        )
    dest = Path(row["extraction_dir"])
    if not dest.is_dir():
        return (
            f"The earlier extraction for {file_id} is no longer on disk — ask the reporter "
            "for a fresh bundle."
        )
    c.extraction_dir = dest
    origin = row["jira_issue_key"] or "an earlier issue"
    return (
        f"Reusing debug bundle {file_id} (collected {row['created_at']}, originally for "
        f"{origin}). Its files are available now via list_debug_files / read_debug_file."
    )


def _resolve_extraction_dir(c: ToolCtx) -> Path | None:
    if c.extraction_dir and c.extraction_dir.is_dir():
        return c.extraction_dir
    row = c.rt.conn.execute(
        """
        SELECT extraction_dir FROM debug_investigations
        WHERE channel_id = ? AND root_ts = ? AND extraction_dir IS NOT NULL
        ORDER BY updated_at DESC LIMIT 1
        """,
        (c.conv.channel_id, c.conv.root_ts),
    ).fetchone()
    if row and row["extraction_dir"]:
        path = Path(row["extraction_dir"])
        if path.is_dir():
            c.extraction_dir = path
            return path
    return None


@function_tool
def list_debug_files(ctx: RunContextWrapper[ToolCtx], subdir: str = "") -> str:
    """List files in this thread's extracted debug bundle.

    Args:
        subdir: Optional subdirectory (relative) to list.
    """
    c = ctx.context
    base = _resolve_extraction_dir(c)
    if base is None:
        return "No extracted debug bundle for this thread. Run extract_debug_zip first."
    target = (base / subdir.strip().lstrip("/")).resolve() if subdir.strip() else base
    if not str(target).startswith(str(base.resolve())):
        return "Invalid subdir"
    if not target.is_dir():
        return f"Not a directory: {subdir}"
    lines = []
    for path in sorted(target.rglob("*")):
        if path.is_file():
            lines.append(f"{path.relative_to(base)} ({path.stat().st_size} bytes)")
        if len(lines) >= 300:
            lines.append("… (truncated)")
            break
    return "\n".join(lines) or "(empty)"


@function_tool
def read_debug_file(
    ctx: RunContextWrapper[ToolCtx], relative_path: str, start_line: int = 1, max_lines: int = 200
) -> str:
    """Read part of a file from the extracted debug bundle.

    Args:
        relative_path: File path relative to the extraction directory.
        start_line: 1-based first line to read.
        max_lines: Number of lines to return (default 200).
    """
    c = ctx.context
    base = _resolve_extraction_dir(c)
    if base is None:
        return "No extracted debug bundle for this thread. Run extract_debug_zip first."
    target = (base / relative_path.strip().lstrip("/")).resolve()
    if not str(target).startswith(str(base.resolve())) or not target.is_file():
        return f"Invalid path: {relative_path}"
    try:
        data = target.read_bytes()[: MAX_READ_BYTES * 4]
        text = data.decode("utf-8", errors="replace")
    except OSError as exc:
        return f"Could not read {relative_path}: {exc}"
    lines = text.splitlines()
    start = max(start_line - 1, 0)
    chunk = lines[start : start + max(1, min(max_lines, 1000))]
    body = "\n".join(chunk)[:MAX_READ_BYTES]
    return f"{relative_path} lines {start + 1}-{start + len(chunk)} of {len(lines)}:\n{body}"


@function_tool
async def start_debugging(
    ctx: RunContextWrapper[ToolCtx],
    jira_key: str,
    evidence_summary: str,
    problem_summary: str,
    file_id: str = "",
    repo: str = "",
    base_branch: str = "",
) -> str:
    """Queue the debugging agent for this thread's bug (plan, adversarial review,
    implement, code review, MR, green pipeline).

    Use after Jira intake is recorded and evidence is sufficient (an extracted
    debug bundle, or a self-contained issue with clear Slack evidence). One fix
    run per thread; repeated calls report the existing run. When a human asks
    for changes to an already-published fix (branch retarget, revision,
    follow-up work), call this again with their exact request leading the
    evidence_summary — a fresh revision run starts on the same ticket.

    Args:
        jira_key: The ISSUE Bug ticket, e.g. "ISSUE-123".
        evidence_summary: Concise English summary of symptoms, findings, repro,
            and suspected area — this is the fix agent's briefing.
        problem_summary: ONE short line describing what is broken in the
            product from the user's point of view — it headlines the
            engineering investigation thread. Product behavior only: no user
            names, no root-cause theories, no investigation detail. Example:
            "MCP integrations show signed out after every app update and
            re-auth fails".
        file_id: Slack file id of the debug zip backing this run ("" if none).
        repo: LEAVE EMPTY for normal work — it defaults to the configured service
            product repo. Set to a [[repositories]] registry name ONLY when an
            operator has explicitly asked you to work in a different repo in
            this thread; never guess a repo. Support and Incident bugs are
            always the product repo and must not set this.
        base_branch: Optional branch override for a foreign-repo build; empty
            uses that repo's default branch. Ignored for the product repo.
    """
    c = ctx.context
    manager = c.rt.manager
    if manager is None:
        return "Agent manager unavailable"
    result = await manager.request_debugging(
        c.conv,
        jira_key=jira_key.strip(),
        evidence_summary=evidence_summary.strip(),
        problem_summary=problem_summary.strip(),
        file_id=file_id.strip(),
        repo=repo.strip(),
        base_branch=base_branch.strip(),
    )
    return result
