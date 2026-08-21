"""Native plan-document creation for the plan gate — in the TOOL, not the agent.

Plan publishing failed four separate times while it was the agent's job,
twice in ways no run could recover from:

- The docx→Drive route was structurally impossible (create_drive_file sends one
  mime_type to both the metadata and the upload body, so Drive never converts),
  yet the prompt mandated it and forbade the alternative.
- The prompt was then fixed — and a build dispatched 80 minutes earlier
  (ISSUE-390, 2026-07-31) followed the OLD text through its whole publish phase,
  because prompts and guidance are snapshots taken at dispatch. A prompt fix
  cannot reach a run already in flight, ever.

And then a fifth way (2026-08-03, the operator's EIGHTH plan-document
complaint): the doc that DID get created was a plain markdown dump, because
``google_workspace__create_doc`` writes plan text verbatim.

So document creation and STYLING are now both code. The agent hands
submit_plan_for_approval the plan TEXT; this module renders it into a .docx
that clones the operator's reference plan document (threadharbor/docxplan.py) and
uploads the finished binary through the integration bridge's create_drive_file — a
raw upload of a Word file, exactly the format the reference document itself
is stored in. No conversion step exists to fail. If the docx route fails,
it falls back to the old native-Doc route (ugly but linked), and only then
to posting the plan in-thread. There is no step an agent can skip, reorder,
or improvise.
"""

from __future__ import annotations

import asyncio
import logging
import re
import secrets
from datetime import datetime, timezone
from pathlib import Path

from .docxplan import DOCX_MIME, render_plan_docx

logger = logging.getLogger("threadharbor.plandoc")

# The Docs link and file id as create_doc reports them:
# "Created Google Doc '<title>' (ID: <id>) for <email>. Link: <url>"
_DOC_ID_RE = re.compile(r"\(ID:\s*([\w-]+)\)")
# The bridge returns JSON-encoded text, so the link arrives with trailing
# `"}}` — a bare \S* swallowed it (live-verified 2026-07-31). Take only
# characters that belong in a Docs URL.
_DOC_LINK_RE = re.compile(r"https://docs\.google\.com/document/d/[\w-]+/edit[\w?=&./-]*")
# create_drive_file replies with a Drive link; /d/<id>/ carries the id.
_DRIVE_LINK_RE = re.compile(r"https://(?:drive|docs)\.google\.com/[\w?=&#%./-]+")
_DRIVE_ID_RE = re.compile(r"/d/([\w-]{20,})")

SHARE_DOMAIN = "example.com"
_CONNECT_ATTEMPTS = 3
_CALL_TIMEOUT_SECONDS = 90.0
_SERVE_HOST = "host.docker.internal"  # the bridge's MCP servers live in Docker

DEFAULT_REVIEW_STATUS = "Submitted for human review — not yet approved"


async def _call_bridge_tool(cfg, tool_name: str, arguments: dict) -> str:
    """One bridge tool call, returning its text output.

    Mirrors bridge_proxy's session discipline: only connect/initialize failures
    retry — once initialized the call runs exactly once, so a slow success can
    never be doubled into two documents.
    """
    from mcp.client.session import ClientSession
    from mcp.client.streamable_http import streamablehttp_client

    token = Path(cfg.integration_bridge_token_file).read_text().strip()
    delay = 0.2
    for attempt in range(1, _CONNECT_ATTEMPTS + 1):
        initialized = False
        try:
            async with asyncio.timeout(_CALL_TIMEOUT_SECONDS):
                transport = streamablehttp_client(
                    cfg.integration_bridge_url, headers={"Authorization": f"Bearer {token}"}
                )
                async with transport as (read_stream, write_stream, _):
                    async with ClientSession(read_stream, write_stream) as session:
                        await session.initialize()
                        initialized = True
                        result = await session.call_tool(
                            "call_bridge_tool",
                            {"tool_name": tool_name, "arguments": arguments},
                        )
                        parts = [
                            item.text
                            for item in (result.content or [])
                            if getattr(item, "text", None)
                        ]
                        return "\n".join(parts)
        except Exception as exc:  # noqa: BLE001 - connect/init failures retry
            if initialized or attempt == _CONNECT_ATTEMPTS:
                raise RuntimeError(
                    f"bridge call {tool_name} failed"
                    f"{' after init' if initialized else f' (attempt {attempt})'}: {exc}"
                ) from exc
            await asyncio.sleep(delay)
            delay = min(delay * 2, 1.0)
    raise AssertionError("unreachable")  # pragma: no cover


_META_LINE_RE = re.compile(r"^\s*\*{0,2}([A-Za-z][A-Za-z0-9 /-]{1,24}?)\*{0,2}\s*:\s+(\S.*)$")


def parse_plan_markdown(plan_text: str) -> tuple[str, str, list[tuple[str, str]], str]:
    """Split agent plan markdown into (title, review_status, meta_rows, body).

    The contract is forgiving by design: a leading ``# Title`` names the
    document; ``Key: value`` lines before the first section heading become
    metadata-table rows (``Review status`` is recognized and pulled out);
    everything from the first heading on is the body. A plan with none of
    that still renders — it just gets the defaults.
    """
    lines = (plan_text or "").replace("\r\n", "\n").split("\n")
    title = ""
    review_status = ""
    meta: list[tuple[str, str]] = []
    body_start = 0
    seen_content = False
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if not stripped:
            body_start = idx + 1
            continue
        if stripped.startswith("# ") and not title:
            title = stripped[2:].strip().lstrip("#").strip()
            body_start = idx + 1
            continue
        if stripped.startswith("#"):
            body_start = idx
            break
        match = _META_LINE_RE.match(stripped)
        if match and len(meta) < 12 and not seen_content:
            key = match.group(1).strip()
            value = match.group(2).strip()
            if key.lower() == "review status":
                review_status = value
            else:
                meta.append((key, value))
            body_start = idx + 1
            continue
        # A plain paragraph before any heading: body begins here.
        body_start = idx
        seen_content = True
        break
    body = "\n".join(lines[body_start:]).strip()
    return title, review_status, meta, body


async def _serve_bytes_once(data: bytes) -> tuple[str, asyncio.AbstractServer]:
    """Serve `data` over one unguessable local URL until the server is closed.

    The google_workspace MCP server runs inside Docker, so a file:// path on
    this host is invisible to it; ``host.docker.internal`` (host-gateway) is
    the documented way back. The URL path is a 128-bit secret, the server
    lives only for the seconds the bridge needs to fetch, and it serves
    exactly one document — the same one about to be domain-shared on Drive.
    """
    token = secrets.token_urlsafe(16)

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            request = await reader.readline()
            while True:
                header = await reader.readline()
                if not header or not header.strip():
                    break
            good = token.encode() in request
            body = data if good else b"not found"
            status = "200 OK" if good else "404 Not Found"
            writer.write(
                (
                    f"HTTP/1.1 {status}\r\n"
                    f"Content-Type: {DOCX_MIME}\r\n"
                    f"Content-Length: {len(body)}\r\n"
                    "Connection: close\r\n\r\n"
                ).encode()
                + body
            )
            await writer.drain()
        except ConnectionError:  # pragma: no cover - client hangup is a non-event
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(handle, host="0.0.0.0", port=0)
    port = server.sockets[0].getsockname()[1]
    return f"http://{_SERVE_HOST}:{port}/{token}", server


def _keep_local_copy(cfg, jira_key: str, payload: bytes) -> None:
    """Best-effort audit copy under .local/plan-docs — never fatal."""
    try:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        target = Path(cfg.local_dir) / "plan-docs"
        target.mkdir(parents=True, exist_ok=True)
        (target / f"{jira_key or 'plan'}-{stamp}.docx").write_bytes(payload)
    except Exception:  # noqa: BLE001
        logger.debug("plandoc: local copy failed", exc_info=True)


async def _share_domain_commenter(cfg, file_id: str) -> str:
    """Share the doc domain-commenter; returns a note on failure, else ''."""
    try:
        await _call_bridge_tool(
            cfg,
            "google_workspace__share_drive_file",
            {
                "file_id": file_id,
                "share_with": SHARE_DOMAIN,
                "share_type": "domain",
                "role": "commenter",
                "send_notification": False,
            },
        )
        return ""
    except Exception as exc:  # noqa: BLE001
        logger.warning("plandoc: domain share failed: %s", exc)
        return (
            "created, but domain sharing failed — engineers may need to "
            "request access when they open it"
        )


async def _create_docx(
    cfg,
    *,
    jira_key: str,
    title: str,
    review_status: str,
    meta_rows: list[tuple[str, str]],
    body_markdown: str,
    diagram_png: bytes | None = None,
    diagram_px: tuple[int, int] | None = None,
) -> tuple[str, str]:
    """The styled route: render the reference-format .docx and upload it raw."""
    payload = render_plan_docx(
        jira_key=jira_key,
        title=title,
        review_status=review_status,
        meta_rows=meta_rows,
        body_markdown=body_markdown,
        diagram_png=diagram_png,
        diagram_px=diagram_px,
    )
    _keep_local_copy(cfg, jira_key, payload)
    url, server = await _serve_bytes_once(payload)
    try:
        created = await _call_bridge_tool(
            cfg,
            "google_workspace__create_drive_file",
            {
                "file_name": f"{jira_key + ' ' if jira_key else ''}Implementation Plan",
                "mime_type": DOCX_MIME,
                "fileUrl": url,
            },
        )
    finally:
        server.close()
    link_match = _DRIVE_LINK_RE.search(created or "")
    id_match = _DRIVE_ID_RE.search(link_match.group(0) if link_match else "") or _DOC_ID_RE.search(
        created or ""
    )
    if not link_match and not id_match:
        head = " ".join((created or "").split())[:200]
        raise RuntimeError(f"create_drive_file returned no link: {head or '(empty response)'}")
    file_id = id_match.group(1) if id_match else ""
    doc_url = (
        link_match.group(0)
        if link_match
        else f"https://drive.google.com/file/d/{file_id}/view"
    )
    note = ""
    if file_id:
        note = await _share_domain_commenter(cfg, file_id)
    else:
        note = "created, but no file id was reported so it was not domain-shared"
    logger.info("plandoc: created styled doc %s (%s)", doc_url, note or "shared domain-commenter")
    return doc_url, note


async def _create_native_doc(cfg, *, title: str, plan_text: str) -> tuple[str, str]:
    """Legacy route: a native Google Doc holding the raw plan text."""
    created = await _call_bridge_tool(
        cfg,
        "google_workspace__create_doc",
        {"title": title, "content": plan_text},
    )
    link = _DOC_LINK_RE.search(created or "")
    if not link:
        head = " ".join((created or "").split())[:200]
        raise RuntimeError(f"create_doc returned no document link: {head or '(empty response)'}")
    doc_url = link.group(0)
    doc_id = _DOC_ID_RE.search(created or "")
    if doc_id:
        note = await _share_domain_commenter(cfg, doc_id.group(1))
    else:
        note = "created, but no file id was reported so it was not domain-shared"
    extra = "styled rendering failed, published as a plain Google Doc"
    note = f"{extra}; {note}" if note else extra
    logger.info("plandoc: created native doc %s (%s)", doc_url, note)
    return doc_url, note


async def create_plan_doc(
    cfg,
    *,
    title: str,
    plan_text: str,
    jira_key: str = "",
    meta_rows: list[tuple[str, str]] | None = None,
    diagram_png_path: Path | str | None = None,
    diagram_px: tuple[int, int] | None = None,
) -> tuple[str, str]:
    """Publish `plan_text` as the styled reference-format plan document.

    Returns (doc_url, note). doc_url is "" when no document could be created —
    the note then says why, so the caller can report it honestly. A sharing
    failure does NOT blank the url: the doc exists and its owner can fix
    permissions, which beats throwing the document away.

    diagram_png_path (with its pixel size) embeds the plan diagram in the
    styled document; a missing or unreadable file just skips the embed —
    `threadharbor replan` and the native-doc fallback publish without one.

    Never raises: the plan gate must park the plan whether or not Drive
    cooperated, so every failure here is an explanation, not an exception.
    """
    token_file = (cfg.integration_bridge_token_file or "").strip()
    if not token_file or not Path(token_file).is_file():
        return "", "integration bridge is not configured on the bot (no token file)"

    md_title, md_status, md_meta, body = parse_plan_markdown(plan_text)
    doc_title = md_title or title
    review_status = md_status or DEFAULT_REVIEW_STATUS
    rows: list[tuple[str, str]] = [("Review status", review_status)]
    rows += md_meta
    for label, value in meta_rows or []:
        if all(label.lower() != existing.lower() for existing, _ in rows):
            rows.append((label, value))

    diagram_png: bytes | None = None
    if diagram_png_path:
        try:
            diagram_png = Path(diagram_png_path).read_bytes()
        except OSError as exc:
            logger.warning("plandoc: diagram png unreadable, publishing without it: %s", exc)

    docx_error = ""
    try:
        return await _create_docx(
            cfg,
            jira_key=jira_key,
            title=doc_title,
            review_status=review_status,
            meta_rows=rows,
            body_markdown=body or plan_text,
            diagram_png=diagram_png,
            diagram_px=diagram_px,
        )
    except Exception as exc:  # noqa: BLE001 - reported, never raised
        docx_error = str(exc)
        logger.warning("plandoc: styled docx route failed: %s", exc)

    try:
        return await _create_native_doc(cfg, title=doc_title or title, plan_text=plan_text)
    except Exception as exc:  # noqa: BLE001 - reported, never raised
        logger.warning("plandoc: create_doc failed: %s", exc)
        return "", f"styled route failed ({docx_error}); create_doc failed: {exc}"
