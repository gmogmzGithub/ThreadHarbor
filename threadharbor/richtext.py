"""Convert ThreadHarbor's outbound mrkdwn subset into Block Kit rich_text blocks.

Native-looking bullets require rich_text_list — the structure the Slack
composer itself emits — because mrkdwn text bullets render as plain glyphs
with no hanging indent. Scope is the token set our voice contract allows:
*bold*, _italic_, ~strike~, `code`, ``` fences, <url|label>, <@U...>,
<#C...|name>, <!subteam^S...|@handle>, :emoji:, and •/◦/-/* bullet lines.

mrkdwn_to_rich_text() returns None whenever the text falls outside that safe
subset, so callers fall back to the plain-mrkdwn path instead of risking a
mis-rendered message.
"""

from __future__ import annotations

import re
from typing import Any

# One definition of "a bullet": slack_bullets (textutil) rewrites these lines
# and mrkdwn_to_rich_text decides whether a rich_text_list is safe for them.
from .textutil import BULLET_LINE_RE as BULLET_RE
ORDERED_RE = re.compile(r"^([ \t\u00a0]*)(\d{1,2})[.)][ \t]+(?=\S)")

_INLINE_RE = re.compile(
    r"(?P<code>`[^`\n]+`)"
    r"|(?P<control><[^<>\n]+>)"
    r"|(?P<bold>(?<![\w*])\*(?=\S)[^*\n]+?(?<=\S)\*(?![\w*]))"
    r"|(?P<italic>(?<![\w_])_(?=\S)[^_\n]+?(?<=\S)_(?![\w_]))"
    r"|(?P<strike>(?<![\w~])~(?=\S)[^~\n]+?(?<=\S)~(?![\w~]))"
    r"|(?P<emoji>:[a-z0-9_+\-]+:)"
)

_USER_RE = re.compile(r"^<@([UW][A-Z0-9]+)>$")
_CHANNEL_RE = re.compile(r"^<#(C[A-Z0-9]+)(?:\|[^>]*)?>$")
_USERGROUP_RE = re.compile(r"^<!subteam\^(S[A-Z0-9]+)(?:\|[^>]*)?>$")
_BROADCAST_RE = re.compile(r"^<!(here|channel|everyone)(?:\|[^>]*)?>$")
_LINK_RE = re.compile(r"^<(https?://[^|>]+)(?:\|([^>]+))?>$")


class _Unsupported(Exception):
    pass


def _inline_elements(text: str, style: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    elements: list[dict[str, Any]] = []

    def emit_text(chunk: str) -> None:
        if chunk:
            element: dict[str, Any] = {"type": "text", "text": chunk}
            if style:
                element["style"] = dict(style)
            elements.append(element)

    index = 0
    for match in _INLINE_RE.finditer(text):
        emit_text(text[index:match.start()])
        token = match.group(0)
        if match.lastgroup == "code":
            elements.append({"type": "text", "text": token[1:-1], "style": {"code": True}})
        elif match.lastgroup == "bold":
            elements.extend(_inline_elements(token[1:-1], {**(style or {}), "bold": True}))
        elif match.lastgroup == "italic":
            elements.extend(_inline_elements(token[1:-1], {**(style or {}), "italic": True}))
        elif match.lastgroup == "strike":
            elements.extend(_inline_elements(token[1:-1], {**(style or {}), "strike": True}))
        elif match.lastgroup == "emoji":
            elements.append({"type": "emoji", "name": token[1:-1]})
        else:  # control sequence
            user = _USER_RE.match(token)
            channel = _CHANNEL_RE.match(token)
            group = _USERGROUP_RE.match(token)
            broadcast = _BROADCAST_RE.match(token)
            link = _LINK_RE.match(token)
            if user:
                elements.append({"type": "user", "user_id": user.group(1)})
            elif channel:
                elements.append({"type": "channel", "channel_id": channel.group(1)})
            elif group:
                elements.append({"type": "usergroup", "usergroup_id": group.group(1)})
            elif broadcast:
                elements.append({"type": "broadcast", "range": broadcast.group(1)})
            elif link:
                element = {"type": "link", "url": link.group(1)}
                if link.group(2):
                    element["text"] = link.group(2)
                if style:
                    element["style"] = dict(style)
                elements.append(element)
            else:
                raise _Unsupported(f"control sequence {token!r}")
        index = match.end()
    emit_text(text[index:])
    return elements


def _section(text: str) -> dict[str, Any]:
    return {"type": "rich_text_section", "elements": _inline_elements(text)}


def mrkdwn_to_rich_text(text: str) -> list[dict[str, Any]] | None:
    """One rich_text block mirroring `text`, or None to signal fallback."""
    try:
        elements: list[dict[str, Any]] = []
        paragraph: list[str] = []
        fence: list[str] | None = None
        list_state: tuple[str, int, list[dict[str, Any]]] | None = None  # (style, indent, items)
        gap_pending = False  # blank source line after a list: keep it visible

        def flush_paragraph() -> None:
            nonlocal paragraph, gap_pending
            if paragraph:
                body = "\n".join(paragraph)
                if gap_pending:
                    # Slack renders a list→section boundary with no vertical
                    # space; a leading newline in the section reproduces the
                    # author's blank line. The flag survives empty flushes
                    # (the blank line itself flushes nothing) and is consumed
                    # by the next real paragraph.
                    body = "\n" + body
                elements.append(_section(body))
                paragraph = []
                gap_pending = False

        def flush_list() -> None:
            nonlocal list_state
            if list_state is not None:
                style, indent, items = list_state
                block: dict[str, Any] = {
                    "type": "rich_text_list", "style": style, "elements": items,
                }
                if indent:
                    block["indent"] = indent
                elements.append(block)
                list_state = None

        for line in (text or "").split("\n"):
            stripped = line.strip()
            if fence is not None:
                if stripped.startswith("```"):
                    elements.append({
                        "type": "rich_text_preformatted",
                        "elements": [{"type": "text", "text": "\n".join(fence)}],
                    })
                    fence = None
                else:
                    fence.append(line)
                continue
            if stripped.startswith("```"):
                flush_paragraph()
                flush_list()
                fence = []
                remainder = stripped[3:]
                if remainder:
                    fence.append(remainder)
                continue
            match = BULLET_RE.match(line)
            ordered = None if match else ORDERED_RE.match(line)
            if match:
                flush_paragraph()
                raw_indent = match.group(1)
                marker = match.group(2)
                if "\u00a0" in raw_indent:
                    level = 1 if marker == "◦" else 0  # normalized text: trust marker
                else:
                    level = 1 if (marker == "◦" or len(raw_indent.replace("\t", "  ")) >= 2) else 0
                item = _section(line[match.end():])
                if list_state is not None and list_state[0] == "bullet" and list_state[1] == level:
                    list_state[2].append(item)
                else:
                    flush_list()
                    list_state = ("bullet", level, [item])
                continue
            if ordered:
                # Numbered lines become native ordered lists (Slack renders
                # the numbering) — release notes use these so readers can
                # refer to "item 3".
                flush_paragraph()
                item = _section(line[ordered.end():])
                if list_state is not None and list_state[0] == "ordered":
                    list_state[2].append(item)
                else:
                    flush_list()
                    list_state = ("ordered", 0, [item])
                continue
            if stripped:
                flush_list()
                paragraph.append(line)
            else:
                if list_state is not None or (
                    elements and elements[-1].get("type") == "rich_text_list"
                ):
                    flush_list()
                    gap_pending = True
                flush_paragraph()
        if fence is not None:
            raise _Unsupported("unterminated code fence")
        flush_paragraph()
        flush_list()
        if not elements:
            return None
        return [{"type": "rich_text", "elements": elements}]
    except _Unsupported:
        return None


def has_bullets(text: str) -> bool:
    return any(
        BULLET_RE.match(line) or ORDERED_RE.match(line)
        for line in (text or "").split("\n")
    )


# Flattening turns every newline into ONE space, so a blank line becomes two
# spaces and a closing paragraph after the last list item ends up welded to that
# item. Between two non-space characters a run of 2+ spaces is therefore a lost
# line break, never prose — ThreadHarbor's own voice rules forbid double-spacing.
_FLATTENED_BREAK_RE = re.compile(r"(?<=\S) {2,}(?=\S)")
# Code spans legitimately contain space runs; leave them exactly as written.
_CODE_SPAN_RE = re.compile(r"`[^`\n]*`")


def _restore_flattened_breaks(text: str) -> str:
    """Turn the space runs Slack left where line breaks were back into breaks."""
    parts: list[str] = []
    cursor = 0
    for span in _CODE_SPAN_RE.finditer(text):
        parts.append(_FLATTENED_BREAK_RE.sub("\n", text[cursor : span.start()]))
        parts.append(span.group(0))
        cursor = span.end()
    parts.append(_FLATTENED_BREAK_RE.sub("\n", text[cursor:]))
    return "".join(parts)


def resplit_flattened_bullets(text: str) -> str:
    """Restore line structure to a rich_text message's flattened fallback.

    Slack's `text` field for a block message collapses list items inline
    ("headline    • one    • two    closing" / "1. one  2. two"). Editing
    from that form and re-rendering silently degrades the message to a
    one-line blob (it has happened three times — the third was a supervisor
    editing one word of a reply to zstevens through the raw API, which turned a
    three-bullet answer into a single run-on paragraph). When a text has inline
    item markers but no line-start ones, split them back onto their own lines
    and restore the paragraph breaks between them; already-structured (or
    list-less) text passes through untouched.

    Nested "◦" items split on their marker, not their indent: the flattened
    form's non-breaking-space indent is consumed here, and slack_bullets
    re-derives nesting from the marker on the way back out."""
    if not text or has_bullets(text):
        return text
    if len(re.findall(r"\s+[•◦] ", text)) >= 2:
        return _restore_flattened_breaks(re.sub(r"\s+([•◦]) ", "\n\\1 ", text))
    if len(re.findall(r"\s+\d{1,2}[.)]\s+\S", text)) >= 2:
        return _restore_flattened_breaks(
            re.sub(r"\s+(\d{1,2}[.)])\s+(?=\S)", "\n\\1 ", text)
        )
    return text
