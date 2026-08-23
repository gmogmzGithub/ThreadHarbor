"""Inbound Slack event normalization and routing decisions.

`decide()` is pure given its inputs so routing rules are unit-testable without
Slack or a database: state lookups are injected as callables.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from .config import Config
from .convo import Conversation, KIND_ASSISTANT, KIND_ENGINEERING, KIND_SUPPORT
from .slackio import is_top_level, is_user_message, message_files, message_mentions_user


@dataclass(slots=True)
class Inbound:
    channel_id: str
    ts: str
    thread_ts: str | None
    user_id: str | None
    text: str
    subtype: str | None
    bot_id: str | None
    app_id: str | None
    channel_type: str | None
    event_id: str | None
    files: list[dict] = field(default_factory=list)
    raw: dict = field(default_factory=dict)

    @classmethod
    def from_slack_event(cls, event: dict[str, Any], event_id: str | None = None) -> "Inbound":
        return cls(
            channel_id=str(event.get("channel") or event.get("channel_id") or ""),
            ts=str(event.get("ts") or ""),
            thread_ts=str(event["thread_ts"]) if event.get("thread_ts") else None,
            user_id=event.get("user"),
            text=str(event.get("text") or ""),
            subtype=event.get("subtype"),
            bot_id=event.get("bot_id"),
            app_id=event.get("app_id"),
            channel_type=event.get("channel_type"),
            event_id=event_id,
            files=message_files(event),
            raw=dict(event),
        )

    @property
    def is_reply(self) -> bool:
        return bool(self.thread_ts) and self.thread_ts != self.ts

    @property
    def root_ts(self) -> str:
        return self.thread_ts or self.ts


# --- Routing actions ---------------------------------------------------------


@dataclass(slots=True)
class DMRedirect:
    inbound: Inbound


@dataclass(slots=True)
class StartTriage:
    inbound: Inbound


@dataclass(slots=True)
class StartConversation:
    inbound: Inbound
    kind: str = KIND_SUPPORT
    adopt_thread: bool = False  # True when created from a reply mentioning the bot
    # True when a channel trigger (not a person) started this conversation —
    # the root author is then typically an integration bot and must NOT be
    # adopted as the reporter (no @-mentions at a bot, no reporter identity).
    triggered: bool = False


@dataclass(slots=True)
class Followup:
    inbound: Inbound
    conversation: Conversation


@dataclass(slots=True)
class ApprovalReply:
    inbound: Inbound


@dataclass(slots=True)
class AdoptBotThread:
    """Reply in an unmapped generic-channel thread: adopt IF ThreadHarbor wrote the root.

    Routing is pure and cannot ask Slack who authored the thread root, so
    this action defers that lookup to the async dispatcher. Replies in
    threads ThreadHarbor itself started (for example, skill-request announcements) are
    addressed to ThreadHarbor even without a re-mention — a user's example-runbooks
    suggestion was dropped as "reply in unmapped thread" (2026-08-06).
    """

    inbound: Inbound


@dataclass(slots=True)
class Ignore:
    inbound: Inbound
    reason: str


Action = (
    DMRedirect | StartTriage | StartConversation | Followup | ApprovalReply
    | AdoptBotThread | Ignore
)


def _trigger_match(inbound: Inbound, cfg: Config, bot_user_id: str | None) -> bool:
    """True when a channel trigger auto-dispatches this message.

    Channel triggers ([[channels.triggers]], 2026-08-21) let configured
    channels react to announcement messages without an @mention — the
    #deployments deploy observer is the first user. Deliberately narrow:
    top-level messages only (replies never re-trigger), never ThreadHarbor's own
    messages, bot authors only where the trigger allows them, and only
    ordinary message subtypes (a channel_join or system message can never
    trigger).
    """
    tracked = cfg.channel(inbound.channel_id)
    if tracked is None or not tracked.triggers:
        return False
    if inbound.is_reply or not is_top_level(inbound.raw):
        return False
    if inbound.subtype not in (None, "bot_message", "file_share", "thread_broadcast"):
        return False
    if bot_user_id and inbound.user_id == bot_user_id:
        return False
    bot_authored = bool(inbound.bot_id or inbound.app_id)
    for trigger in tracked.triggers:
        if bot_authored and not trigger.allow_bot_authors:
            continue
        if trigger.author_app_ids and (inbound.app_id or "") not in trigger.author_app_ids:
            continue
        if trigger.matches_text(inbound.text):
            return True
    return False


def decide(
    inbound: Inbound,
    cfg: Config,
    bot_user_id: str | None,
    *,
    get_conversation: Callable[[str, str], Conversation | None],
    has_pending_approval: Callable[[str, str], bool],
    is_group_dm: bool = False,
    group_dm_sponsored: bool = False,
    latest_group_dm_conversation: Callable[[str], Conversation | None] | None = None,
) -> list[Action]:
    """Map one inbound message to routing actions.

    is_group_dm / group_dm_sponsored are resolved by the dispatcher (the
    membership check is an API call, and this function stays pure): a group
    DM (MPIM) is sponsored when one of cfg.group_dm_sponsor_ids() is a
    member.
    """
    # Channel triggers run BEFORE the user-message gate on purpose: the
    # triggering author is typically an integration bot that the global
    # [trust] allowlists rightly exclude everywhere else.
    if _trigger_match(inbound, cfg, bot_user_id):
        return [StartConversation(inbound, kind=KIND_ASSISTANT, adopt_thread=True, triggered=True)]

    if not is_user_message(
        inbound.raw,
        bot_user_id=bot_user_id,
        allowed_app_ids=cfg.allowed_app_ids,
        allowed_bot_ids=cfg.allowed_bot_ids,
    ):
        return [Ignore(inbound, "not a user message")]

    if is_group_dm:
        # Group DMs: ThreadHarbor is an invited participant, never an eavesdropper —
        # it engages only in groups that include a sponsor (the maintainer/the co-maintainer,
        # 2026-08-12), and there it follows the generic-channel etiquette:
        # @mention to engage, conversational follow-ups in adopted threads,
        # stay out of human-to-human chatter.
        if not group_dm_sponsored:
            return [Ignore(inbound, "group DM without a sponsoring member")]
        mentions = message_mentions_user(inbound.raw, bot_user_id, strict=True)
        if inbound.is_reply:
            conversation = get_conversation(inbound.channel_id, inbound.thread_ts or "")
            if conversation is not None:
                return [Followup(inbound, conversation)]
            if mentions:
                return [StartConversation(inbound, kind=KIND_ASSISTANT, adopt_thread=True)]
            return [AdoptBotThread(inbound)]
        if not is_top_level(inbound.raw):
            return [Ignore(inbound, "non-top-level message")]
        if mentions:
            return [StartConversation(inbound, kind=KIND_ASSISTANT)]
        # Group DMs are FLAT (ThreadHarbor replies top-level since 2026-08-13), so a
        # human's next top-level message IS the continuation of the active
        # conversation — route it as a followup and let the quiet-followup
        # etiquette decide whether it warrants an answer.
        if latest_group_dm_conversation is not None:
            latest = latest_group_dm_conversation(inbound.channel_id)
            if latest is not None:
                return [Followup(inbound, latest)]
        return [Ignore(inbound, "group DM chatter without ThreadHarbor mention")]

    # channel_type only rides on live Socket Mode events — messages replayed
    # by the catch-up sweep come from the history API without it, so DM-ness
    # must also be derivable from the channel id ('D…'). Without this, an
    # operator DM sent while ThreadHarbor was down was dropped as "untracked".
    if inbound.channel_type == "im" or cfg.is_dm_channel(inbound.channel_id):
        # Operators (the maintainer, the co-maintainer) can commission builds by DM; the work and
        # its investigation stay private in the DM. Everyone else gets the
        # one-time redirect to the help channel.
        if not cfg.is_operator(inbound.user_id):
            return [DMRedirect(inbound)]
        if inbound.is_reply:
            conversation = get_conversation(inbound.channel_id, inbound.thread_ts or "")
            if conversation is not None:
                return [Followup(inbound, conversation)]
        # A new operator DM (or a reply in an un-adopted DM thread) starts an
        # engineering conversation — building features is engineering work.
        return [StartConversation(inbound, kind=KIND_ENGINEERING, adopt_thread=True)]

    tracked = cfg.channel(inbound.channel_id)
    engineering = cfg.is_engineering_channel(inbound.channel_id)
    if tracked is None and not engineering:
        return [Ignore(inbound, "untracked channel")]

    # Generic-profile channels belong to other teams: ThreadHarbor is a guest there
    # and engages ONLY when someone @mentions it — no triage, no classifier.
    generic = tracked is not None and tracked.profile == "generic"

    # Engineering channel (and generic channels): only a real @mention
    # addresses ThreadHarbor — people talk about it by name all day.
    mentions_bot = message_mentions_user(
        inbound.raw, bot_user_id, strict=engineering or generic
    )

    if inbound.is_reply:
        actions: list[Action] = []
        conversation = get_conversation(inbound.channel_id, inbound.thread_ts or "")
        if conversation is not None:
            actions.append(Followup(inbound, conversation))
        if has_pending_approval(inbound.channel_id, inbound.thread_ts or ""):
            actions.append(ApprovalReply(inbound))
        if actions:
            return actions
        if mentions_bot:
            if generic:
                kind = KIND_ASSISTANT
            else:
                kind = KIND_ENGINEERING if engineering else KIND_SUPPORT
            return [StartConversation(inbound, kind=kind, adopt_thread=True)]
        if generic:
            # No mention, no conversation — but if ThreadHarbor STARTED this thread
            # the reply is for ThreadHarbor (engineers answer the skills-ask posts
            # bare). The dispatcher resolves the root author and adopts or
            # ignores accordingly.
            return [AdoptBotThread(inbound)]
        return [Ignore(inbound, "reply in unmapped thread")]

    if not is_top_level(inbound.raw):
        return [Ignore(inbound, "non-top-level message")]

    if generic:
        if mentions_bot:
            return [StartConversation(inbound, kind=KIND_ASSISTANT)]
        return [Ignore(inbound, "generic channel message without ThreadHarbor mention")]

    if engineering:
        if mentions_bot:
            return [StartConversation(inbound, kind=KIND_ENGINEERING)]
        return [Ignore(inbound, "engineering channel message without ThreadHarbor mention")]

    if mentions_bot:
        return [StartConversation(inbound, kind=KIND_SUPPORT)]
    if tracked is not None and tracked.triage == "always":
        return [StartConversation(inbound, kind=KIND_SUPPORT)]
    return [StartTriage(inbound)]
