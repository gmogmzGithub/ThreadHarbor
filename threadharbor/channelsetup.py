"""New-channel onboarding: ask the operator BEFORE ThreadHarbor introduces itself.

the maintainer's directive (2026-08-19, #deployments): whenever ThreadHarbor lands in a
channel it has no configuration for, it must NOT jump straight to the hello
message. It first DMs the operator asking, at minimum, who the channel's
owners are — the people allowed to change ThreadHarbor's behavior there, where
"anyone in the channel" is a valid answer meaning the channel stays open —
plus whatever context is worth knowing. Only once the operator answers does
ThreadHarbor register the channel and post its self-introduction.

Registrations are dynamic config: persisted as ``dynchan:<id>`` rows in
router_state (JSON: name/profile/rule_owner_ids) and re-applied into the
loaded Config at every catch-up, so a restart never forgets a channel that
was onboarded at runtime. A toml entry with the same id always wins.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from typing import TYPE_CHECKING

from .config import ROLE_ASSISTANT, ROLE_RECEPTIONIST
from .db import get_state, set_state, utcnow
from .privacy import (
    assert_safe_public_text,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .runtime import Runtime

logger = logging.getLogger("threadharbor.channelsetup")

CHANNEL_INTRO = (
    "\U0001f44b I'm ThreadHarbor — I've been added to help out in this channel. To make "
    "me genuinely useful here, tell me more: what should I know? Reply in this "
    "thread with anything I should reach for when answering questions here — "
    "wiki pages, dashboards, docs, runbooks, repos, tribal knowledge worth "
    "writing down.\n\n"
    "By the way: you can teach me things and I'll remember them. You can also "
    "ask me to change how I behave here, and I'll adjust over time.\n\n"
    "One ground rule: I only ever read — docs, dashboards, code. I never write, "
    "change, or run anything unless someone explicitly gives me permission for "
    "that specific action."
)

SETUP_ASK = (
    ":wave: You just added me to #{name}. Before I introduce myself there, I "
    "need setup from you — reply in this thread:\n\n"
    "1. Who can change how I behave in that channel — the owner(s) whose word "
    "sets my rules and taught knowledge there? Name them, or say *anyone in "
    "the channel* to leave it open.\n"
    "2. Anything I should know going in? What the channel is for, resources I "
    "should lean on, how formal to be.\n\n"
    "I'll hold my introduction in #{name} until you answer. "
    "(channel id {channel_id}; profile defaults to generic)"
)


def dynamic_channel_key(channel_id: str) -> str:
    return f"dynchan:{channel_id}"


def setup_pending_key(channel_id: str) -> str:
    return f"chansetup:{channel_id}"


def save_dynamic_channel(
    conn: sqlite3.Connection,
    *,
    channel_id: str,
    name: str,
    profile: str,
    rule_owner_ids: tuple[str, ...],
) -> None:
    set_state(
        conn,
        dynamic_channel_key(channel_id),
        json.dumps(
            {
                "name": name,
                "profile": profile,
                "rule_owner_ids": list(rule_owner_ids),
                "registered_at": utcnow(),
            }
        ),
    )


def load_dynamic_channels(rt: "Runtime") -> int:
    """Re-apply runtime-onboarded channels into the loaded Config.

    Called at catch-up: config/threadharbor.toml knows nothing about channels that
    were onboarded via the operator-DM flow, so every start replays the
    dynchan rows. Returns how many entries were (re)registered; ids the toml
    now covers are skipped — a checked-in entry always wins.
    """
    from .config import ChannelConfig

    registered = 0
    rows = rt.conn.execute(
        "SELECT key, value FROM router_state WHERE key LIKE 'dynchan:%'"
    ).fetchall()
    for row in rows:
        channel_id = row["key"].split(":", 1)[1]
        try:
            data = json.loads(row["value"] or "{}")
        except json.JSONDecodeError:
            logger.warning("unreadable dynamic-channel row for %s", channel_id)
            continue
        profile = str(data.get("profile") or "generic")
        entry = ChannelConfig(
            id=channel_id,
            name=str(data.get("name") or ""),
            profile=profile,
            # Mirror the toml parser's default: generic channels belong to the
            # assistant. Without this, dynamic generic channels fell to the
            # dataclass default (receptionist) and their threads ran the
            # SUPPORT pipeline — found 2026-08-21 when the deployments
            # observer thread showed current_agent=support.
            first_agent=ROLE_ASSISTANT if profile == "generic" else ROLE_RECEPTIONIST,
            rule_owner_ids=tuple(str(u) for u in data.get("rule_owner_ids") or []),
        )
        if rt.cfg.register_channel(entry):
            registered += 1
            logger.info(
                "dynamic channel #%s (%s) registered (profile=%s, owners=%s)",
                entry.name, channel_id, entry.profile,
                ",".join(entry.rule_owner_ids) or "anyone",
            )
    return registered


async def post_channel_intro(
    rt: "Runtime",
    channel_id: str,
    name: str,
    *,
    rule_owner_ids: tuple[str, ...] = (),
) -> bool:
    """Post the one-time self-introduction; True when it (newly) posted.

    Owner-locked channels get one extra line naming the owners, so the
    "ask me to change how I behave" promise is honest about who confirms.
    """

    if get_state(rt.conn, f"intro:{channel_id}") is not None:
        return False
    intro = CHANNEL_INTRO
    if rule_owner_ids:
        mentions = ", ".join(f"<@{user}>" for user in rule_owner_ids)
        intro += (
            f"\n\nBehavior changes and durable rules here go through {mentions} — "
            "suggest away, and I'll check with them before anything sticks."
        )
    try:
        assert_safe_public_text(intro, surface="channel_intro")
        await rt.slack.post_message(channel_id, intro)
    except Exception:  # noqa: BLE001 - a failed intro must not break the caller
        logger.exception("channel intro failed for #%s (%s)", name, channel_id)
        return False
    set_state(rt.conn, f"intro:{channel_id}", utcnow())
    logger.info("posted self-introduction in #%s (%s)", name, channel_id)
    return True
