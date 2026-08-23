"""Investigation-thread tools for the debugging agent.

Every debugging run gets a dedicated companion thread in the engineering
channel. All technical/progress chatter goes there — engineers collaborate in
that thread — and the reporter's support thread stays quiet except for the
rare, explicitly user-relevant note via notify_reporter.
"""

from __future__ import annotations

import logging
import re
import xml.etree.ElementTree as ElementTree
from pathlib import Path

from agents import RunContextWrapper, function_tool

from ..convo import update_conversation
from ..inputs import format_transcript
from ..privacy import (
    assert_safe_public_text,
    internal_process_jargon,
)
from ..textutil import jira_key_markdown_link, slack_linkify
from . import ToolCtx

logger = logging.getLogger("threadharbor.investigation_tools")


def investigation_thread(c: ToolCtx) -> tuple[str, str] | None:
    channel = str(c.job_payload.get("investigation_channel_id") or "")
    root = str(c.job_payload.get("investigation_root_ts") or "")
    if channel and root:
        return channel, root
    return None


# --- plan diagrams -----------------------------------------------------------
#
# Plan-approval posts must include a diagram of what will be built (ported
# from dusmith's otto fork at the maintainer's request, 2026-08-21). The SVG is
# MODEL-AUTHORED UNTRUSTED input that cairosvg/qlmanage execute as a
# document, so it is sanitized as active content: shapes and text only, no
# scripts, styles, images, hrefs, or resource references of any kind.

_SVG_ALLOWED_TAGS = frozenset({
    "svg", "g", "defs", "marker", "rect", "circle", "ellipse", "line",
    "polyline", "polygon", "path", "text", "tspan", "title", "desc",
})
# An optional leading XML declaration is allowed; ANY other "<!"/"<?" markup
# (DTDs, entity definitions, comments, CDATA, processing instructions) is
# rejected pre-parse: ElementTree drops comments/PIs from the tree, so their
# content would evade the post-parse privacy walk yet still ship verbatim in
# the SVG-source fallback upload.
_SVG_XML_DECL_RE = re.compile(r"^\s*<\?xml[^>]*\?>")
# Resource loads and protocol handlers, checked against DECODED attribute
# values (post-parse) so entity-encoding cannot smuggle them past.
_SVG_RESOURCE_RE = re.compile(r"(?i)url\s*\(|@import|(?:https?|file|data|javascript)\s*:")

MAX_PLAN_SVG_CHARS = 100_000
MIN_PLAN_DIAGRAM_PX = 200
MAX_PLAN_DIAGRAM_PX = 1600
MAX_PLAN_DIAGRAM_AREA = 2_000_000


def sanitize_plan_svg(svg_text: str) -> tuple[str | None, str]:
    """Validate model-authored SVG as untrusted active content.

    Returns (error, decoded_text): error is None when the SVG is safe to
    render; decoded_text is every text node and attribute value after XML
    entity decoding, for the caller's privacy gate.
    """
    body = _SVG_XML_DECL_RE.sub("", svg_text)
    if "<!" in body or "<?" in body:
        return "comments, CDATA, processing instructions, and DTDs are not allowed", ""
    try:
        root = ElementTree.fromstring(svg_text)
    except ElementTree.ParseError as exc:
        return f"not well-formed XML ({exc})", ""
    if root.tag.rsplit("}", 1)[-1].lower() != "svg":
        return "root element must be <svg>", ""
    decoded: list[str] = []
    for elem in root.iter():
        tag = elem.tag.rsplit("}", 1)[-1].lower()
        if tag not in _SVG_ALLOWED_TAGS:
            return f"element <{tag}> is not allowed (plain shapes and text only)", ""
        for name, value in elem.attrib.items():
            attr = name.rsplit("}", 1)[-1].lower()
            if "href" in attr or attr in {"style", "src"} or attr.startswith("on"):
                return f"attribute {attr!r} is not allowed", ""
            if _SVG_RESOURCE_RE.search(value):
                return f"attribute {attr!r} carries a URL/resource reference", ""
            decoded.append(value)
        if elem.text and elem.text.strip():
            decoded.append(elem.text.strip())
        if elem.tail and elem.tail.strip():
            decoded.append(elem.tail.strip())
    return None, "\n".join(decoded)


@function_tool
async def post_plan_diagram(
    ctx: RunContextWrapper[ToolCtx],
    svg: str,
    width: int,
    height: int,
    caption: str = "",
    alt_text: str = "",
) -> str:
    """Render an architecture/flow diagram you author as SVG and post it to
    this investigation's engineering thread.

    REQUIRED before submit_plan_for_approval — every plan submitted for human
    approval must include one legible diagram of what will be built: boxes and
    arrows for the components and flows the plan changes. Plain shapes and
    text only; <style>, <script>, <image>, <foreignObject>, href/url() and any
    external reference are rejected.

    Args:
        svg: Complete standalone <svg> markup (shapes + text only).
        width: Canvas width in px, matching the svg's width attribute (200-1600).
        height: Canvas height in px (200-1600).
        caption: Optional short caption posted with the image (English, mrkdwn).
        alt_text: Screen-reader alt text; defaults to "Implementation plan diagram".
    """
    c = ctx.context
    thread = investigation_thread(c)
    if thread is None:
        return "No investigation thread exists for this run — cannot post a plan diagram."
    channel, root = thread
    # Plan diagrams are technical artifacts: internal surfaces only, same rule
    # as the methodology recap.
    if not (c.rt.cfg.is_engineering_channel(channel) or c.rt.cfg.is_dm_channel(channel)):
        logger.warning("plan diagram suppressed: %s/%s is not an internal surface", channel, root)
        return "REJECTED: the investigation thread is not an internal surface; no diagram posted."
    if not (MIN_PLAN_DIAGRAM_PX <= width <= MAX_PLAN_DIAGRAM_PX
            and MIN_PLAN_DIAGRAM_PX <= height <= MAX_PLAN_DIAGRAM_PX
            and width * height <= MAX_PLAN_DIAGRAM_AREA):
        return (
            f"REJECTED: width/height must each be {MIN_PLAN_DIAGRAM_PX}-{MAX_PLAN_DIAGRAM_PX}px "
            f"with area <= {MAX_PLAN_DIAGRAM_AREA}px². Resize the diagram."
        )
    svg_text = svg.strip()
    if len(svg_text) > MAX_PLAN_SVG_CHARS:
        return f"REJECTED: SVG is {len(svg_text)} chars (max {MAX_PLAN_SVG_CHARS}). Simplify it."
    error, decoded = sanitize_plan_svg(svg_text)
    if error:
        return f"REJECTED: unsafe or invalid SVG — {error}. Author plain shapes and text only."
    alt = alt_text.strip() or "Implementation plan diagram"
    body = slack_linkify(caption.strip())
    assert_safe_public_text(decoded, surface="post_plan_diagram")
    assert_safe_public_text(f"{body}\n{alt}", surface="post_plan_diagram")

    from ..diagram import render_png

    workdir = c.rt.cfg.local_dir / "scratch" / f"run-{c.run_id}"
    try:
        upload = render_png(svg_text, width, height, workdir, basename="plan-diagram")
        degraded = ""
        # The plan document embeds this exact PNG (submit_plan_for_approval
        # threads it into the styled .docx); the SVG fallback below stashes
        # nothing because there is no embeddable PNG in that case.
        c.job_payload["_plan_diagram_path"] = str(upload)
        c.job_payload["_plan_diagram_px"] = [width, height]
    except Exception:  # noqa: BLE001 - fall back to the SVG source file
        # A run must never be stranded at the submit gate because no PNG
        # renderer exists on this host: post the sanitized SVG itself.
        logger.warning("plan diagram PNG render failed; posting SVG source", exc_info=True)
        # The fallback uploads these exact bytes: gate them too, not just the
        # decoded text walk (belt and braces — the sanitizer already rejects
        # comments/PIs, the only markup ElementTree omits from that walk).
        assert_safe_public_text(svg_text, surface="post_plan_diagram")
        workdir.mkdir(parents=True, exist_ok=True)
        upload = workdir / "plan-diagram.svg"
        upload.write_text(svg_text, encoding="utf-8")
        degraded = " (PNG rendering unavailable; posted as SVG source)"
    ts = await c.rt.slack.upload_file_reply(channel, root, upload, body, alt_text=alt)
    c.job_payload["_plan_diagram_posted"] = ts
    from ..statuses import reassert_status

    await reassert_status(c)
    return f"Plan diagram posted (ts={ts}){degraded}. The submit_plan_for_approval diagram gate is satisfied."


@function_tool
async def post_investigation_update(ctx: RunContextWrapper[ToolCtx], text: str) -> str:
    """Post a technical/progress update to this investigation's engineering thread.

    Use this for ALL findings, plan/review outcomes, obstacles, and status notes.
    Never post technical detail to the reporter's thread.

    Args:
        text: The update (English, Slack mrkdwn).
    """
    c = ctx.context
    thread = investigation_thread(c)
    if thread is None:
        return (
            "No investigation thread exists for this run (engineering channel not "
            "configured). Keep technical notes internal; do not post them to the reporter."
        )
    cleaned = text.strip()
    if len(cleaned) > 700 and not c.job_payload.get("_inv_length_nudged"):
        c.job_payload["_inv_length_nudged"] = True
        return (
            f"REJECTED: update is {len(cleaned)} characters (aim under 500, hard nudge at "
            "700). If a human must act, the FIRST line names who and what. Then the phase "
            "outcome in bold and at most 4 tight bullets; logistics narration and deep "
            "detail belong on the Jira ticket. Resend."
        )
    body = slack_linkify(cleaned)
    assert_safe_public_text(body, surface="post_investigation_update")
    channel, root = thread
    ts = await c.rt.slack.post_message(channel, body, thread_ts=root)
    from ..statuses import reassert_status

    await reassert_status(c)
    return f"Posted investigation update (ts={ts})"


@function_tool
async def post_methodology_report(ctx: RunContextWrapper[ToolCtx]) -> str:
    """Schedule the final methodology recap for the investigation thread.

    The recap (phases, agents, models, review-loop rounds, full-lifecycle
    cost by agent and by model with tokenomics, end-to-end duration) posts
    automatically right AFTER this run completes — the only way its
    economics can include this run's own cost. Call exactly once, as your
    final act after publish_debug_result, then wrap up.
    """
    c = ctx.context
    thread = investigation_thread(c)
    if thread is None:
        return "No investigation thread exists for this run; skip the methodology report."
    channel, root = thread
    c.job_payload["_methodology_on_finish"] = {"channel": channel, "root": root}
    return (
        "Methodology recap scheduled: it posts to the investigation thread immediately "
        "after this run completes, with this run's own cost included. This was your "
        "final act — wrap up now."
    )


async def render_and_post_methodology(
    rt, *, conv_channel: str, conv_root: str, run_id: int, jira_key: str,
    channel: str, root: str, fallback_title: str = "",
) -> str:
    """Render the methodology recap + diagram and post both to a thread.

    Called by the manager after the producing run's usage is recorded, so
    the economics include the run that shipped the fix."""
    from ..diagram import (
        build_svg, economics_text, gather_economics, gather_methodology, render_png,
    )

    # Recaps expose internal economics (per-agent costs, models, tokenomics),
    # so they post ONLY to internal surfaces: the engineering channel or an
    # operator DM. Never gate this on which agent owns the origin thread — a
    # reporter's public thread routed to the engineering agent is still a
    # reporter's public thread (a recap leaked into a security reporter's
    # bug-bash thread exactly that way, 2026-07-22).
    if not (rt.cfg.is_engineering_channel(channel) or rt.cfg.is_dm_channel(channel)):
        logger.warning(
            "methodology recap suppressed: target %s/%s is not an internal surface",
            channel, root,
        )
        return "Methodology recap suppressed: target thread is not an internal surface."
    data = gather_methodology(
        rt.conn, conv_channel, conv_root, run_id,
        jira_key=jira_key, fallback_title=fallback_title,
    )
    data.economics = gather_economics(
        rt.conn, conv_channel, conv_root, pricing_overrides=rt.cfg.model_pricing,
    )
    svg, width, height = build_svg(data)
    workdir = rt.cfg.local_dir / "scratch" / f"run-{run_id}"
    png = render_png(svg, width, height, workdir)
    # Bulleted text mirror of the diagram so the breakdown stays searchable
    # in Slack history without opening the image. Posted as its own message
    # so it renders as native rich_text lists; the diagram follows.
    recap = economics_text(data)
    assert_safe_public_text(recap, surface="post_methodology_report")
    await rt.slack.post_message(channel, recap, thread_ts=root)
    await rt.slack.upload_file_reply(
        channel, root, png, "", alt_text="Fix methodology diagram"
    )
    return "Methodology recap and diagram posted to the investigation thread."


@function_tool
async def check_investigation_thread(ctx: RunContextWrapper[ToolCtx]) -> str:
    """Read the investigation thread — engineer replies may contain answers or
    direction. Check before finalizing decisions you asked about."""
    c = ctx.context
    thread = investigation_thread(c)
    if thread is None:
        return "No investigation thread exists for this run."
    channel, root = thread
    messages = await c.rt.slack.fetch_thread(channel, root)
    return format_transcript(messages, c.rt.bot_user_id)


@function_tool
async def ask_engineering(ctx: RunContextWrapper[ToolCtx], question: str, context: str = "") -> str:
    """Ask the integration engineers a question in this investigation's thread (non-blocking).

    After calling this, use notify_reporter to tell the reporter (plain language)
    that you asked engineering for input. Continue non-blocked work and use
    check_investigation_thread later for their answer.

    Args:
        question: One crisp English question engineers can answer.
        context: Brief technical background.
    """
    c = ctx.context
    thread = investigation_thread(c)
    if thread is None:
        return (
            "No investigation thread exists (engineering channel not configured). "
            "Escalate in the reporter's thread per the leadership-escalation skill instead."
        )
    channel, root = thread
    if c.rt.cfg.is_dm_channel(channel):
        # A DM investigation is private — an engineering usergroup mention
        # lands where no engineer can see or be notified. The operator who
        # commissioned the build is the engineering contact there.
        who = f"<@{c.conv.user_id}> " if c.conv.user_id else ""
        body = f"{who}*Question for you (engineering input needed):* {question.strip()}"
    else:
        mention = f"{c.rt.cfg.engineering_mention} " if c.rt.cfg.engineering_mention else ""
        body = f"{mention}*Question for engineering:* {question.strip()}"
    if context.strip():
        body += f"\n{context.strip()}"
    body = slack_linkify(body)
    assert_safe_public_text(body, surface="ask_engineering")
    await c.rt.slack.post_message(channel, body, thread_ts=root)
    permalink = await c.rt.slack.get_permalink(channel, root)
    from ..statuses import reassert_status

    await reassert_status(c)
    return (
        f"Question posted in the investigation thread ({permalink}). Now notify_reporter "
        "that engineering input was requested, and continue non-blocked work."
    )


@function_tool
async def notify_reporter(ctx: RunContextWrapper[ToolCtx], text: str) -> str:
    """Post a short, plain-language note in the REPORTER's support thread.

    Use for genuinely user-relevant moments:
    - You asked engineering for input and the reporter should know.
    - The reporter must act (provide info, test something).
    - The reporter shared new information (screenshots, logs, details) that
      changes your approach or adds to your investigation — acknowledge it so
      they know you received it and how it affects your work.
    - The thread has gone quiet and the reporter is clearly waiting — a brief,
      substantive status note (not a process dump).

    Do NOT use for: internal process events (infrastructure failures, restarts,
    review rounds, workspace or worktree issues — these belong in the
    investigation thread, or nowhere), bystander chatter that needs no reply, or
    information you are already acting on with no change in approach. Never
    acknowledge mechanically — if staying silent is what a thoughtful engineer
    would do here, stay silent. The final outcome is delivered by
    publish_debug_result, not by this tool.

    Args:
        text: One or two friendly sentences in the reporter's language, no
            internals, no file paths, no technical detail.
    """

    c = ctx.context
    body = slack_linkify(text.strip())
    jargon = internal_process_jargon(body)
    if jargon:
        return (
            f"REJECTED: {jargon!r} is internal machinery — the reporter cannot act "
            "on it and it changes nothing they see. Post process events to the "
            "investigation thread instead, or nowhere. Only notify the reporter "
            "when they must act or their visible outcome changes."
        )
    assert_safe_public_text(body, surface="notify_reporter")
    ts = await c.rt.slack.post_message(c.conv.channel_id, body, thread_ts=c.conv.root_ts)
    c.conv = update_conversation(c.rt.conn, c.conv, last_threadharbor_reply_ts=ts)
    from ..statuses import reassert_status

    await reassert_status(c)
    return f"Reporter notified (ts={ts})"


def _investigation_row(c):
    """This run's debug_investigations row: by run claim, else by file id."""
    row = c.rt.conn.execute(
        "SELECT * FROM debug_investigations "
        "WHERE run_id = ? ORDER BY updated_at DESC LIMIT 1",
        (c.run_id,),
    ).fetchone()
    if row is None:
        file_id = str(c.job_payload.get("file_id") or "")
        if file_id:
            row = c.rt.conn.execute(
                "SELECT * FROM debug_investigations "
                "WHERE channel_id = ? AND root_ts = ? AND file_id = ?",
                (c.conv.channel_id, c.conv.root_ts, file_id),
            ).fetchone()
    return row


def _same_doc(a: str, b: str) -> bool:
    """Two Drive/Docs links point at the same document (compare by file id)."""
    ids = []
    for url in (a, b):
        match = re.search(r"/d/([\w-]{5,})", url or "")
        ids.append(match.group(1) if match else (url or "").strip().rstrip("/"))
    return bool(ids[0]) and ids[0] == ids[1]


@function_tool
async def submit_plan_for_approval(
    ctx: RunContextWrapper[ToolCtx], message: str, plan_text: str = "", doc_url: str = ""
) -> str:
    """Submit your consortium-approved implementation plan for HUMAN review,
    then end your run. Implementation never happens in the same run as
    planning: a fresh run is dispatched once an engineer authorizes it.

    A plan diagram must already be posted this run via post_plan_diagram;
    submission is rejected without one.

    Pass the FULL plan as plan_text — this tool renders it into the
    house-style plan document (cover, metadata table, styled headings) and
    publishes it itself, falling back to posting it in the investigation
    thread if Drive is unreachable. Do NOT create any document yourself:
    no .docx, no Drive upload, no local HTTP server. Plan publishing was the
    single most failure-prone step agents performed (four builds burned on
    it), so it is code now.

    Args:
        plan_text: The complete plan in STANDARD MARKDOWN (# / ## / ###
            headings, - bullets, 1. numbered lists, **bold**, `code`,
            ``` fences, [text](url) links, | pipe | tables |). Shape it as:
            line 1 `# <short descriptive title>` (no ticket number — that is
            added for you); then `Review status: <consortium verdict>` and
            any other `Key: value` facts worth the metadata table (e.g.
            `Target branch: beta`, `Existing fix: ...`, `Constraint: ...`);
            then the body under these exact H2 sections, in this order:
            `## Executive summary`, `## Problem and evidence`,
            `## Implementation plan` (H3 per numbered step, each ending
            with a `Files:` line naming the paths in backticks),
            `## Validation strategy`, `## Review history and outstanding
            objections`, `## Risks, checkpoints, and rollback`,
            `## Acceptance criteria`. Prefix any unresolved-objection or
            data-risk callout paragraph with `Important:` — it renders as
            a red flag line.
            LENGTH IS PART OF THE CONTRACT (the maintainer, 2026-08-06: plans were
            "ABSOLUTELY GINORMOUS... 10 pages"; he wants "2 pages at most"
            with longer as the rare exception): the rendered document must
            fit ~2 pages — about 600-900 words of body. Executive summary
            <= 4 sentences; 3-6 implementation steps of 2-4 tight sentences
            each; other sections <= 5 one-line bullets; LINK to evidence
            (threads, dashboards, code) instead of restating it; omit any
            section with nothing real to say. Only a genuinely complex
            change (multi-repo migration, breaking API rework) may exceed
            2 pages — and then the Executive summary's first line must say
            why the length is warranted.
        message: YOUR review ask, composed for THIS investigation: what the
            plan does in one or two sentences, what you want reviewers to
            scrutinize, and that a reply here authorizes implementation.
            The engineering team mention and the doc link are added for you.
            Any OTHER url you include goes as `<url|Descriptive Title>`,
            never raw; Jira keys bare (auto-linked).
        doc_url: ONLY if a Google Doc for this plan already exists (an
            engineer shared one, or a prior run made it): its link. Normally
            leave empty and let the tool publish plan_text.
    """
    c = ctx.context
    thread = investigation_thread(c)
    if thread is None:
        return "No investigation thread for this run — cannot submit a plan for approval."
    channel, root = thread
    text = (message or "").strip()
    if not text:
        return (
            "REJECTED: compose the review ask yourself (message) — what the plan "
            "does, what to scrutinize, and that a reply here authorizes "
            "implementation."
        )
    doc = (doc_url or "").strip()
    if doc and not doc.lower().startswith("http"):
        return "doc_url must be a link (or empty — the tool publishes plan_text for you)."
    # Diagram gate (ported from dusmith's otto fork, 2026-08-21): checked
    # before any document is minted, so a rejected submission has no side
    # effects to unwind.
    if not c.job_payload.get("_plan_diagram_posted"):
        return (
            "REJECTED: no plan diagram has been posted this run. Every plan "
            "submitted for approval must include an architecture/flow diagram "
            "of what will be built — author an SVG and post it with "
            "post_plan_diagram first, then resubmit."
        )
    if doc:
        parked = _investigation_row(c)
        already = str(parked["plan_doc_url"] or "") if parked is not None else ""
        if already and _same_doc(doc, already):
            return (
                "REJECTED: that doc_url is already the parked plan document — "
                "re-submitting it changes nothing. Pass the FULL plan as "
                "plan_text (markdown, per this tool's contract) and leave "
                "doc_url empty so the tool renders and publishes it properly. "
                "On 2026-08-03 a revision run took this shortcut and the "
                "operator's formatting re-publication silently no-opped."
            )
    plan_body = (plan_text or "").strip()
    if not doc and not plan_body:
        return (
            "REJECTED: pass the full plan as plan_text — this tool publishes it "
            "(Google Doc, with an in-thread fallback). Do not build a document "
            "yourself."
        )

    doc_note = ""
    if not doc and plan_body:
        from ..plandoc import create_plan_doc

        jira_key = str(c.job_payload.get("jira_key") or "").strip()
        title = f"{jira_key + ' — ' if jira_key else ''}implementation plan (ThreadHarbor)"
        meta_rows: list[tuple[str, str]] = []
        if jira_key:
            meta_rows.append(
                ("Jira", jira_key_markdown_link(jira_key))
            )
        if c.conv.permalink:
            meta_rows.append(("Investigation", f"[reporter thread]({c.conv.permalink})"))
        workspace = str(getattr(c.rt.cfg, "workspace_url", "") or "").rstrip("/")
        if workspace:
            review_link = f"{workspace}/archives/{channel}/p{root.replace('.', '')}"
            meta_rows.append(("Engineering thread", f"[plan review thread]({review_link})"))
        diagram_path = str(c.job_payload.get("_plan_diagram_path") or "")
        raw_px = c.job_payload.get("_plan_diagram_px") or []
        diagram_px: tuple[int, int] | None = None
        if isinstance(raw_px, (list, tuple)) and len(raw_px) == 2:
            diagram_px = (int(raw_px[0]), int(raw_px[1]))
        doc, doc_note = await create_plan_doc(
            c.rt.cfg,
            title=title,
            plan_text=plan_body,
            jira_key=jira_key,
            meta_rows=meta_rows,
            diagram_png_path=diagram_path if diagram_path and Path(diagram_path).is_file() else None,
            diagram_px=diagram_px,
        )

    conn = c.rt.conn
    row = _investigation_row(c)
    if row is None:
        return "No debug investigation is associated with this run — cannot park it."

    from ..db import utcnow

    conn.execute(
        "UPDATE debug_investigations SET status = 'plan_approval_pending', "
        "plan_doc_url = ?, plan_submitted_at = ?, updated_at = ? "
        "WHERE channel_id = ? AND root_ts = ? AND file_id = ?",
        (doc, utcnow(), utcnow(), row["channel_id"], row["root_ts"], row["file_id"]),
    )
    conn.commit()

    # Cross-run filesystem handoff (operator directive 2026-08-20): the plan
    # also lands outside any worktree, so implementation runs can read it
    # after the planning worktree is pruned — third channel beside the doc
    # URL and the prior-run brief. One file per conversation, overwritten on
    # resubmission.
    if plan_body:
        try:
            plans_dir = c.rt.cfg.local_dir / "plans"
            plans_dir.mkdir(parents=True, exist_ok=True)
            plan_key = c.conv.key.replace(":", "_").replace(".", "_")
            (plans_dir / f"{plan_key}.md").write_text(plan_body, encoding="utf-8")
        except OSError:
            logger.exception("could not persist plan file for %s", c.conv.key)

    # A standalone investigation thread (origin = a support channel) has no
    # conversations row, so replies to it would be IGNORED by intake — and the
    # whole gate turns on an engineer's reply. Adopt the thread for the
    # engineering agent; when the investigation thread IS the origin
    # conversation, the row already exists and stays untouched.
    from ..config import ROLE_ENGINEERING
    from ..convo import (
        KIND_ENGINEERING,
        STATUS_ACTIVE,
        Conversation,
        get_conversation,
        insert_conversation,
    )

    if get_conversation(conn, channel, root) is None:
        permalink = None
        try:
            permalink = await c.rt.slack.get_permalink(channel, root)
        except Exception:  # noqa: BLE001 - permalink is cosmetic
            logger.debug("could not fetch inv-thread permalink", exc_info=True)
        insert_conversation(
            conn,
            Conversation(
                channel_id=channel,
                root_ts=root,
                kind=KIND_ENGINEERING,
                status=STATUS_ACTIVE,
                channel_name="engineering",
                root_text=f"Plan review: {c.job_payload.get('jira_key') or 'investigation'}",
                permalink=permalink,
                current_agent=ROLE_ENGINEERING,
            ),
        )

    # Doc creation failed: the TOOL posts the plan in-thread. This fallback
    # used to be the agent's job, described in a prompt — and a run dispatched
    # before a prompt fix follows the old text forever, which is how ISSUE-390
    # parked with no doc and no in-thread plan on 2026-07-31. Mechanical now.
    fallback_note = ""
    if not doc and plan_body:
        posted = 0
        for chunk in _plan_chunks(plan_body):
            try:
                safe = assert_safe_public_text(
                    chunk, surface="submit_plan_for_approval:plan"
                )
            except Exception:  # noqa: BLE001 - one bad chunk must not kill the plan
                safe = (
                    "[a section of the plan was withheld by the outbound privacy "
                    "guard — the full plan is on the Jira ticket]"
                )
            posted += 1
            await c.rt.slack.post_message(
                channel,
                f"*Plan ({posted}):*\n{safe}" if posted > 1 else f"*Approved plan:*\n{safe}",
                thread_ts=root,
            )
        fallback_note = (
            f"Doc creation failed ({doc_note or 'no reason reported'}); the full plan "
            f"was posted in this thread in {posted} message(s) instead."
        )

    mention = c.rt.cfg.engineering_mention or ""
    body = slack_linkify(text)
    if doc and doc not in body:
        # The link rides ON the label ("Plan document"), never as a raw URL —
        # a bare Drive link with its query junk shipped 2026-08-07 and the
        # operator had already banned exactly that the day before.
        body = f"{body}\n\n<{doc}|Plan document>"
        if doc_note:
            body = f"{body}\n_({doc_note})_"
    elif fallback_note:
        body = f"{body}\n\n_The full plan is posted above (Google Doc unavailable)._"
    if mention and mention not in body:
        body = f"{mention} {body}"
    assert_safe_public_text(body, surface="submit_plan_for_approval")
    ts = await c.rt.slack.post_message(channel, body, thread_ts=root)
    where = f"Plan doc: {doc}" if doc else fallback_note
    return (
        f"Plan submitted for human review (ts={ts}). {where} "
        "END YOUR RUN NOW with a short final summary of the investigation and "
        "where the plan lives — do NOT implement anything, and do NOT try to "
        "create any document yourself. A fresh run starts when an engineer "
        "replies here authorizing implementation."
    )


# Slack truncates around 40k characters per message; stay far below it so the
# fallback renders as readable posts rather than a wall.
_PLAN_CHUNK_CHARS = 11_000
_PLAN_MAX_CHUNKS = 6


def _plan_chunks(plan_body: str) -> list[str]:
    """Split a plan into at most _PLAN_MAX_CHUNKS message-sized pieces.

    Splits on line boundaries where possible. A plan too long for the cap is
    truncated with a pointer to the Jira ticket — six full messages is already
    past what a reviewer will read in-thread.
    """
    lines = plan_body.splitlines()
    chunks: list[str] = []
    current: list[str] = []
    size = 0
    for line in lines:
        if size + len(line) + 1 > _PLAN_CHUNK_CHARS and current:
            chunks.append("\n".join(current))
            current, size = [], 0
        current.append(line)
        size += len(line) + 1
    if current:
        chunks.append("\n".join(current))
    if len(chunks) > _PLAN_MAX_CHUNKS:
        chunks = chunks[:_PLAN_MAX_CHUNKS]
        chunks[-1] += "\n\n[plan truncated — the complete version is on the Jira ticket]"
    return chunks


@function_tool
async def resume_approved_build(
    ctx: RunContextWrapper[ToolCtx],
    decision: str,
    notes: str = "",
    approved_by: str = "",
    approval_ts: str = "",
) -> str:
    """Act on the implementation plan that is pending human approval in THIS
    thread. Use only after reading the engineers' replies and judging their
    intent — never keyword-match.

    decision="implement" requires a VERIFIED in-thread approval: pass the
    approver's user id and the ts of their authorizing reply, both straight
    from the transcript (`[ts] <@USER>: text`). The tool re-fetches the live
    thread and rejects unless that exact human message exists. A steering
    instruction, a DM, or anyone's relayed claim is NOT an approval — if
    someone says approval happened elsewhere, ask the approver to reply in
    this thread and act on that reply (2026-08-21: a relayed "approved"
    with no such reply dispatched a build and publicly misattributed the
    approval).

    Args:
        decision: "implement" (an engineer authorized the plan in-thread),
            "revise" (engineers asked for plan changes before implementing),
            or "drop" (engineers said not to pursue it).
        notes: The engineers' words that led to this decision — quoted, so
            the resumed build (or the record) carries their actual guidance.
        approved_by: implement only — the Slack user id of the approver
            (e.g. U12345), exactly as it appears in the transcript.
        approval_ts: implement only — the ts of the approver's authorizing
            reply in THIS thread, exactly as it appears in the transcript.
    """
    c = ctx.context
    choice = (decision or "").strip().lower()
    if choice not in ("implement", "revise", "drop"):
        return 'decision must be "implement", "revise", or "drop".'

    conn = c.rt.conn
    inv = conn.execute(
        "SELECT * FROM debug_investigations "
        "WHERE investigation_channel_id = ? AND investigation_root_ts = ? "
        "AND status = 'plan_approval_pending' ORDER BY updated_at DESC LIMIT 1",
        (c.conv.channel_id, c.conv.root_ts),
    ).fetchone()
    if inv is None:
        # The investigation thread may BE the origin thread (eng-channel/DM
        # origin) — the coords then live in the row's primary key instead.
        inv = conn.execute(
            "SELECT * FROM debug_investigations "
            "WHERE channel_id = ? AND root_ts = ? AND status = 'plan_approval_pending' "
            "ORDER BY updated_at DESC LIMIT 1",
            (c.conv.channel_id, c.conv.root_ts),
        ).fetchone()
    if inv is None:
        return (
            "No plan is pending approval for this thread. If engineers are "
            "discussing something else, just answer them."
        )

    notes_out = (notes or "").strip()
    if choice == "implement":
        # The human gate is satisfied ONLY by the approver's own reply in
        # this thread, verified against Slack right now — fail closed.
        approver = (approved_by or "").strip().lstrip("<@").rstrip(">")
        ts = (approval_ts or "").strip()
        if not approver or not ts:
            return (
                "REJECTED: implement requires approved_by (the approver's user "
                "id) and approval_ts (the ts of their authorizing reply in THIS "
                "thread), both from the transcript. A steering instruction or a "
                "relayed claim is not an approval — if the approval supposedly "
                "happened elsewhere, ask the approver to reply here first."
            )
        try:
            thread = await c.rt.slack.fetch_thread(c.conv.channel_id, c.conv.root_ts)
        except Exception as exc:  # noqa: BLE001 - fail closed, never dispatch unverified
            logger.warning("approval verification: fetch_thread failed: %s", exc)
            return (
                "REJECTED: could not verify the approval against the live "
                "thread (Slack fetch failed). Nothing was dispatched — retry "
                "shortly, or ask the approver to reply again."
            )
        message = next((m for m in thread if str(m.get("ts") or "") == ts), None)
        if message is None:
            return (
                f"REJECTED: no message with ts {ts} exists in this thread — "
                "pass the approving reply's exact ts from the transcript."
            )
        author = str(message.get("user") or "")
        if message.get("bot_id") or (c.rt.bot_user_id and author == c.rt.bot_user_id):
            return (
                "REJECTED: the message at that ts is bot-authored. Only a "
                "human's own reply in this thread authorizes implementation."
            )
        if author != approver:
            return (
                f"REJECTED: the message at ts {ts} was authored by "
                f"<@{author or 'unknown'}>, not <@{approver}>. Pass the "
                "approver's own reply."
            )
        notes_out = f"Approved in-thread by <@{approver}> at {ts}. {notes_out}".strip()

    from ..db import utcnow

    if choice == "drop":
        conn.execute(
            "UPDATE debug_investigations SET status = 'abandoned', updated_at = ? "
            "WHERE channel_id = ? AND root_ts = ? AND file_id = ?",
            (utcnow(), inv["channel_id"], inv["root_ts"], inv["file_id"]),
        )
        conn.commit()
        return (
            "Plan dropped; the investigation is closed as abandoned. Confirm in "
            "the thread in your own words, including why."
        )

    # Recover the parked build's original brief (evidence, repo, branch) from
    # the plan-phase run so the resumed run keeps its context.
    prior_payload: dict = {}
    if inv["run_id"]:
        prior = conn.execute(
            "SELECT job_json FROM agent_runs WHERE id = ?", (inv["run_id"],)
        ).fetchone()
        if prior is not None:
            import json as _json

            try:
                prior_payload = _json.loads(prior["job_json"]).get("payload", {})
            except ValueError:
                prior_payload = {}

    conn.execute(
        "UPDATE debug_investigations SET status = 'fix_requested', run_id = NULL, "
        "updated_at = ? WHERE channel_id = ? AND root_ts = ? AND file_id = ?",
        (utcnow(), inv["channel_id"], inv["root_ts"], inv["file_id"]),
    )
    conn.commit()

    from ..convo import get_conversation as _get_conversation

    origin_conv = _get_conversation(conn, inv["channel_id"], inv["root_ts"])
    if origin_conv is None:
        return "Cannot find the origin conversation for this investigation."

    manager = getattr(c.rt, "manager", None)
    if manager is None:
        return "Agent manager unavailable"

    result = await manager.request_debugging(
        origin_conv,
        jira_key=str(inv["jira_issue_key"] or ""),
        evidence_summary=str(prior_payload.get("evidence_summary") or ""),
        file_id=str(inv["file_id"] or ""),
        problem_summary=str(prior_payload.get("problem_summary") or ""),
        repo=str(prior_payload.get("target_repo") or ""),
        base_branch=str(prior_payload.get("base_branch") or ""),
        resume_phase="implement" if choice == "implement" else "revise_plan",
        plan_doc_url=str(inv["plan_doc_url"] or ""),
        approval_notes=notes_out,
    )
    return (
        f"{result} Reply in the thread in your own words confirming what "
        "happens next (implementation starting, or the plan being revised)."
    )
