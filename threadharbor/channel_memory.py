"""Incrementally maintained digest of recent engineering-channel activity.

Agents working other channels consult this to avoid duplicating work that is
already underway in #ISSUE-core-dev (e.g. an investigation thread opened for a
report that also landed in the help channel). The bot receives every
engineering-channel message live over Socket Mode, so after a one-time
priming scan the memory updates from the intake stream itself — no polling,
and "has anything new arrived?" never needs a Slack call. State (thread
index + watermark) lives in router_state; a rendered digest is also written
to <local_dir>/memory/engineering-activity.md for humans.
"""

from __future__ import annotations

import json
import logging
import re
import time
from typing import Any

from .db import get_state, set_state
from .textutil import JIRA_KEY_RE

logger = logging.getLogger(__name__)

STATE_KEY = "engineering_activity:state"
PRIME_WINDOW_SECONDS = 7 * 24 * 3600
THREAD_RETENTION_SECONDS = 14 * 24 * 3600
DIGEST_MAX_THREADS = 25
DIGEST_MAX_CHARS = 3500
_GIST_CHARS = 110

_MR_REF_RE = re.compile(r"!(\d{1,6})\b|merge_requests/(\d{1,6})")


def _load_state(conn) -> dict[str, Any]:
    raw = get_state(conn, STATE_KEY)
    if not raw:
        return {"last_ts": 0.0, "threads": {}}
    try:
        state = json.loads(raw)
    except ValueError:
        return {"last_ts": 0.0, "threads": {}}
    state.setdefault("last_ts", 0.0)
    state.setdefault("threads", {})
    return state


def _save_state(conn, state: dict[str, Any]) -> None:
    set_state(conn, STATE_KEY, json.dumps(state))


def _extract_refs(text: str) -> tuple[list[str], list[str]]:
    jira = sorted({key.upper() for key in JIRA_KEY_RE.findall(text or "")})
    mrs = sorted({
        f"!{a or b}" for a, b in _MR_REF_RE.findall(text or "")
    })
    return jira, mrs


def _gist(text: str) -> str:
    flat = " ".join((text or "").split())
    flat = re.sub(r"<@[A-Z0-9]+>", "", flat).strip(" -—:")
    return flat[:_GIST_CHARS] + ("…" if len(flat) > _GIST_CHARS else "")


def _apply_message(state: dict[str, Any], *, root_ts: str, ts: str, author: str,
                   text: str, is_root: bool) -> None:
    threads = state["threads"]
    entry = threads.setdefault(root_ts, {
        "author": "", "gist": "", "jira": [], "mrs": [],
        "participants": [], "replies": 0, "last_ts": 0.0,
    })
    if is_root or not entry["gist"]:
        entry["author"] = author or entry["author"]
        entry["gist"] = _gist(text) or entry["gist"]
    else:
        entry["replies"] = int(entry.get("replies", 0)) + 1
    jira, mrs = _extract_refs(text)
    entry["jira"] = sorted(set(entry["jira"]) | set(jira))
    entry["mrs"] = sorted(set(entry["mrs"]) | set(mrs))
    if author and author not in entry["participants"]:
        entry["participants"] = (entry["participants"] + [author])[-8:]
    try:
        ts_value = float(ts)
    except (TypeError, ValueError):
        ts_value = 0.0
    entry["last_ts"] = max(float(entry.get("last_ts", 0.0)), ts_value)
    state["last_ts"] = max(float(state.get("last_ts", 0.0)), ts_value)


def _prune(state: dict[str, Any]) -> None:
    horizon = time.time() - THREAD_RETENTION_SECONDS
    state["threads"] = {
        root: entry for root, entry in state["threads"].items()
        if float(entry.get("last_ts", 0.0)) >= horizon
    }


def digest(state: dict[str, Any]) -> str:
    """Compact newest-first rendering of the thread index."""
    threads = sorted(
        state.get("threads", {}).items(),
        key=lambda item: float(item[1].get("last_ts", 0.0)),
        reverse=True,
    )[:DIGEST_MAX_THREADS]
    if not threads:
        return "(no recent engineering-channel activity on record)"
    lines: list[str] = []
    for root, entry in threads:
        stamp = time.strftime("%b %d %H:%M", time.localtime(float(entry.get("last_ts", 0.0))))
        refs = ", ".join(entry.get("jira", []) + entry.get("mrs", []))
        refs_note = f" [{refs}]" if refs else ""
        replies = int(entry.get("replies", 0))
        activity = f" ({replies} replies)" if replies else ""
        author = entry.get("author") or "unknown"
        lines.append(
            f"- [{stamp}] <@{author}>: {entry.get('gist', '')}{refs_note}{activity} (thread {root})"
        )
    text = "\n".join(lines)
    if len(text) > DIGEST_MAX_CHARS:
        text = text[:DIGEST_MAX_CHARS] + "\n… [older activity truncated]"
    return text


def _write_digest_file(rt, state: dict[str, Any]) -> None:
    try:
        path = rt.cfg.local_dir / "memory"
        path.mkdir(parents=True, exist_ok=True)
        (path / "engineering-activity.md").write_text(
            "# Recent #ISSUE-core-dev activity\n\n"
            f"Watermark: {state.get('last_ts')}\n\n{digest(state)}\n",
            encoding="utf-8",
        )
    except Exception:  # noqa: BLE001 - the file is a courtesy copy
        logger.debug("could not write engineering activity digest file", exc_info=True)


def observe(rt, *, channel_id: str, ts: str, thread_ts: str | None,
            author: str, text: str) -> None:
    """Fold one live engineering-channel message into the memory."""
    if not rt.cfg.is_engineering_channel(channel_id):
        return
    state = _load_state(rt.conn)
    root = thread_ts or ts
    _apply_message(
        state, root_ts=root, ts=ts, author=author, text=text,
        is_root=(root == ts),
    )
    _prune(state)
    _save_state(rt.conn, state)
    _write_digest_file(rt, state)


async def prime(rt) -> int:
    """One-time backfill: last 7 days of engineering-channel threads.

    Returns the number of indexed threads; 0 when already primed or no
    engineering channel is configured."""
    channel = rt.cfg.engineering_channel_id
    if not channel:
        return 0
    state = _load_state(rt.conn)
    if state["threads"] or float(state.get("last_ts", 0.0)) > 0:
        return 0
    oldest = f"{time.time() - PRIME_WINDOW_SECONDS:.6f}"
    try:
        history = await rt.slack.fetch_history(channel, oldest=oldest)
    except Exception:  # noqa: BLE001 - priming is best-effort
        logger.exception("engineering memory priming failed")
        return 0
    for message in history:
        root = str(message.get("thread_ts") or message.get("ts") or "")
        if not root:
            continue
        _apply_message(
            state, root_ts=root, ts=str(message.get("ts")),
            author=str(message.get("user") or message.get("bot_id") or ""),
            text=str(message.get("text") or ""),
            is_root=root == str(message.get("ts")),
        )
        if message.get("reply_count"):
            try:
                replies = await rt.slack.fetch_thread(channel, root)
            except Exception:  # noqa: BLE001
                continue
            for reply in replies[1:]:
                _apply_message(
                    state, root_ts=root, ts=str(reply.get("ts")),
                    author=str(reply.get("user") or reply.get("bot_id") or ""),
                    text=str(reply.get("text") or ""),
                    is_root=False,
                )
    if not state["threads"]:
        state["last_ts"] = time.time()  # primed-but-empty still counts as primed
    _prune(state)
    _save_state(rt.conn, state)
    _write_digest_file(rt, state)
    return len(state["threads"])


def current_digest(rt) -> str:
    return digest(_load_state(rt.conn))
