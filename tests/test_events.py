"""Routing matrix tests for threadharbor.events.decide."""

from __future__ import annotations

import unittest

from threadharbor.config import Config, DEFAULT_CONFIG_PATH
from threadharbor.convo import Conversation
from threadharbor.events import (
    AdoptBotThread,
    ApprovalReply,
    DMRedirect,
    Followup,
    Ignore,
    Inbound,
    StartConversation,
    StartTriage,
    decide,
)

BOT = "U0BOT"
ENV = {
    "SLACK_BOT_TOKEN": "xoxb-test-not-real",
    "SUPPORT_ENGINEERING_CHANNEL_ID": "C0ENG",
}


def cfg() -> Config:
    return Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))


def make(
    channel: str,
    ts: str = "100.0",
    *,
    text: str = "hello",
    user: str = "U0USER",
    thread_ts: str | None = None,
    channel_type: str | None = None,
    subtype: str | None = None,
    bot_id: str | None = None,
    app_id: str | None = None,
) -> Inbound:
    event: dict = {"type": "message", "channel": channel, "ts": ts, "text": text}
    if user:
        event["user"] = user
    if thread_ts:
        event["thread_ts"] = thread_ts
    if channel_type:
        event["channel_type"] = channel_type
    if subtype:
        event["subtype"] = subtype
    if bot_id:
        event["bot_id"] = bot_id
    if app_id:
        event["app_id"] = app_id
    return Inbound.from_slack_event(event)


def run_decide(
    inbound: Inbound,
    *,
    conv: Conversation | None = None,
    pending: bool = False,
    is_group_dm: bool = False,
    group_dm_sponsored: bool = False,
):
    return decide(
        inbound,
        cfg(),
        BOT,
        get_conversation=lambda c, r: conv,
        has_pending_approval=lambda c, r: pending,
        is_group_dm=is_group_dm,
        group_dm_sponsored=group_dm_sponsored,
    )


class DecideTests(unittest.TestCase):
    def setUp(self) -> None:
        self.always_channel = "C000TMP"
        self.agentic_channel = "C000BUG"

    def test_bot_and_subtype_messages_ignored(self) -> None:
        [action] = run_decide(make(self.always_channel, bot_id="B1", user=""))
        self.assertIsInstance(action, Ignore)
        [action] = run_decide(make(self.always_channel, subtype="channel_join"))
        self.assertIsInstance(action, Ignore)
        [action] = run_decide(make(self.always_channel, user=BOT))
        self.assertIsInstance(action, Ignore)

    def test_dm_redirect(self) -> None:
        # A non-operator DM still gets the one-time redirect.
        [action] = run_decide(make("D0DM", channel_type="im", user="U0USER"))
        self.assertIsInstance(action, DMRedirect)

    def test_operator_dm_starts_engineering_conversation(self) -> None:
        # Operators can commission private builds by DM.
        from threadharbor.convo import KIND_ENGINEERING

        op = next(iter(cfg().operator_ids()))
        [action] = run_decide(make("D0OP", channel_type="im", user=op))
        self.assertIsInstance(action, StartConversation)
        self.assertEqual(action.kind, KIND_ENGINEERING)
        self.assertTrue(action.adopt_thread)

    def test_operator_dm_reply_is_followup_on_existing_conversation(self) -> None:
        op = next(iter(cfg().operator_ids()))
        conv = Conversation(channel_id="D0OP", root_ts="9.0", root_text="build x")
        [action] = run_decide(
            make("D0OP", ts="10.0", thread_ts="9.0", channel_type="im", user=op),
            conv=conv,
        )
        self.assertIsInstance(action, Followup)

    def test_operator_dm_reply_without_conversation_starts_one(self) -> None:
        op = next(iter(cfg().operator_ids()))
        [action] = run_decide(
            make("D0OP", ts="10.0", thread_ts="9.0", channel_type="im", user=op),
            conv=None,
        )
        self.assertIsInstance(action, StartConversation)

    def test_swept_dm_without_channel_type_routes_by_channel_id(self) -> None:
        # Catch-up replays come from the history API, which carries no
        # channel_type — DM-ness must fall back to the 'D…' id, or an
        # operator DM sent while ThreadHarbor was down is dropped as untracked.
        from threadharbor.convo import KIND_ENGINEERING

        op = next(iter(cfg().operator_ids()))
        [action] = run_decide(make("D0OP", user=op))
        self.assertIsInstance(action, StartConversation)
        self.assertEqual(action.kind, KIND_ENGINEERING)
        [action] = run_decide(make("D0DM", user="U0USER"))
        self.assertIsInstance(action, DMRedirect)

    def test_untracked_channel_ignored(self) -> None:
        [action] = run_decide(make("C0RANDOM"))
        self.assertIsInstance(action, Ignore)

    def test_always_channel_top_level_starts_support(self) -> None:
        [action] = run_decide(make(self.always_channel))
        self.assertIsInstance(action, StartConversation)
        self.assertEqual(action.kind, "support")
        self.assertFalse(action.adopt_thread)

    def test_agentic_channel_top_level_triages(self) -> None:
        [action] = run_decide(make(self.agentic_channel))
        self.assertIsInstance(action, StartTriage)

    def test_agentic_channel_mention_skips_triage(self) -> None:
        [action] = run_decide(make(self.agentic_channel, text=f"<@{BOT}> help please"))
        self.assertIsInstance(action, StartConversation)
        self.assertEqual(action.kind, "support")

    def test_reply_to_known_conversation_is_followup(self) -> None:
        conv = Conversation(channel_id=self.always_channel, root_ts="50.0")
        [action] = run_decide(
            make(self.always_channel, ts="60.0", thread_ts="50.0"), conv=conv
        )
        self.assertIsInstance(action, Followup)

    def test_reply_with_pending_approval(self) -> None:
        conv = Conversation(channel_id=self.always_channel, root_ts="50.0")
        actions = run_decide(
            make(self.always_channel, ts="60.0", thread_ts="50.0", text="approve"),
            conv=conv,
            pending=True,
        )
        self.assertEqual({type(a) for a in actions}, {Followup, ApprovalReply})

    def test_reply_unmapped_with_mention_adopts_thread(self) -> None:
        [action] = run_decide(
            make(self.always_channel, ts="60.0", thread_ts="50.0", text=f"<@{BOT}> can you look?")
        )
        self.assertIsInstance(action, StartConversation)
        self.assertTrue(action.adopt_thread)

    def test_reply_unmapped_without_mention_ignored(self) -> None:
        [action] = run_decide(make(self.always_channel, ts="60.0", thread_ts="50.0"))
        self.assertIsInstance(action, Ignore)

    def test_engineering_channel_requires_mention(self) -> None:
        [action] = run_decide(make("C0ENG", text="deploy thing"))
        self.assertIsInstance(action, Ignore)
        [action] = run_decide(make("C0ENG", text=f"<@{BOT}> please fix the router"))
        self.assertIsInstance(action, StartConversation)
        self.assertEqual(action.kind, "engineering")

    def test_engineering_channel_name_dropping_is_not_a_mention(self) -> None:
        # "ask ThreadHarbor to do the merge" once adopted a human-to-human thread;
        # only a real <@id> mention may engage in the engineering channel.
        [action] = run_decide(make("C0ENG", text="I might recommend asking ThreadHarbor to do the merge"))
        self.assertIsInstance(action, Ignore)
        [action] = run_decide(
            make("C0ENG", ts="60.0", thread_ts="50.0", text="maybe threadharbor can handle it?")
        )
        self.assertIsInstance(action, Ignore)
        [action] = run_decide(
            make("C0ENG", ts="61.0", thread_ts="50.0", text=f"<@{BOT}> please do the merge")
        )
        self.assertIsInstance(action, StartConversation)
        self.assertTrue(action.adopt_thread)

    def test_help_channels_keep_lenient_name_matching(self) -> None:
        [action] = run_decide(make(self.agentic_channel, text="threadharbor can you help me?"))
        self.assertIsInstance(action, StartConversation)
        self.assertEqual(action.kind, "support")


class GenericChannelTests(unittest.TestCase):
    """Generic-profile channels (other teams): mention-only, assistant kind.

    2026-08-05: the maintainer's example integrations/example integrations teams get ThreadHarbor's generic abilities — ThreadHarbor
    is a guest there, so day-to-day human chatter is never triaged and only a
    direct @mention engages it.
    """

    generic = "C000GENERIC"  # example-dev, profile = "generic" in threadharbor.toml

    def test_top_level_mention_starts_an_assistant_conversation(self) -> None:
        [action] = run_decide(make(self.generic, text=f"<@{BOT}> what does this stack trace mean?"))
        self.assertIsInstance(action, StartConversation)
        self.assertEqual(action.kind, "assistant")

    def test_top_level_chatter_is_ignored(self) -> None:
        [action] = run_decide(make(self.generic, text="morning folks, standup in 5"))
        self.assertIsInstance(action, Ignore)
        self.assertIn("without ThreadHarbor mention", action.reason)

    def test_name_without_mention_is_ignored_strictly(self) -> None:
        # Lenient name matching is for the help channels; here people talk
        # ABOUT threadharbor all day and only <@bot> engages it.
        [action] = run_decide(make(self.generic, text="maybe threadharbor could do this?"))
        self.assertIsInstance(action, Ignore)

    def test_reply_mention_in_unmapped_thread_adopts_as_assistant(self) -> None:
        [action] = run_decide(
            make(self.generic, ts="101.0", thread_ts="100.0", text=f"<@{BOT}> thoughts?")
        )
        self.assertIsInstance(action, StartConversation)
        self.assertEqual(action.kind, "assistant")
        self.assertTrue(action.adopt_thread)

    def test_reply_in_owned_thread_still_wakes_the_conversation(self) -> None:
        conv = Conversation(channel_id=self.generic, root_ts="100.0", root_text="x")
        [action] = run_decide(
            make(self.generic, ts="101.0", thread_ts="100.0", text="more context"),
            conv=conv,
        )
        self.assertIsInstance(action, Followup)

    def test_bare_reply_in_unmapped_thread_defers_to_root_author_check(self) -> None:
        # Replies in threads ThreadHarbor STARTED (the skills-ask announcements) are
        # for ThreadHarbor even without a mention; routing is pure and cannot ask
        # Slack who wrote the root, so it hands the decision to the async
        # dispatcher (a user's dropped example-runbooks reply, 2026-08-06).
        [action] = run_decide(
            make(self.generic, ts="101.0", thread_ts="100.0",
                 text="example-runbooks repo has been the team's effort")
        )
        self.assertIsInstance(action, AdoptBotThread)


class GroupDMTests(unittest.TestCase):
    """Group DMs (MPIMs): sponsor-gated, generic-channel etiquette.

    2026-08-12: ThreadHarbor added to "Adam Ullrich, Dustin Smith, ThreadHarbor" and
    @mentioned about Friday scheduling — MPIMs weren't a surface at all.
    ThreadHarbor participates only in groups that include a sponsor (the maintainer/the co-maintainer).
    """

    mpim = "G0GROUPDM"

    def test_unsponsored_group_is_ignored_even_with_a_mention(self) -> None:
        [action] = run_decide(
            make(self.mpim, text=f"<@{BOT}> help us plan"),
            is_group_dm=True, group_dm_sponsored=False,
        )
        self.assertIsInstance(action, Ignore)
        self.assertIn("sponsoring member", action.reason)

    def test_sponsored_mention_starts_an_assistant_conversation(self) -> None:
        [action] = run_decide(
            make(self.mpim, text=f"<@{BOT}> can you find a Friday slot for all of us?"),
            is_group_dm=True, group_dm_sponsored=True,
        )
        self.assertIsInstance(action, StartConversation)
        self.assertEqual(action.kind, "assistant")

    def test_sponsored_chatter_without_mention_stays_untouched(self) -> None:
        [action] = run_decide(
            make(self.mpim, text="I think we can keep going as is for now"),
            is_group_dm=True, group_dm_sponsored=True,
        )
        self.assertIsInstance(action, Ignore)
        self.assertIn("without ThreadHarbor mention", action.reason)

    def test_sponsored_reply_in_owned_thread_is_a_followup(self) -> None:
        conv = Conversation(channel_id=self.mpim, root_ts="100.0", root_text="x")
        [action] = run_decide(
            make(self.mpim, ts="101.0", thread_ts="100.0", text="and Thursday?"),
            conv=conv, is_group_dm=True, group_dm_sponsored=True,
        )
        self.assertIsInstance(action, Followup)

    def test_sponsored_reply_mention_in_unmapped_thread_adopts(self) -> None:
        [action] = run_decide(
            make(self.mpim, ts="101.0", thread_ts="100.0", text=f"<@{BOT}> thoughts?"),
            is_group_dm=True, group_dm_sponsored=True,
        )
        self.assertIsInstance(action, StartConversation)
        self.assertEqual(action.kind, "assistant")
        self.assertTrue(action.adopt_thread)

    def test_sponsored_bare_reply_defers_to_root_author_check(self) -> None:
        [action] = run_decide(
            make(self.mpim, ts="101.0", thread_ts="100.0", text="Friday 2pm works"),
            is_group_dm=True, group_dm_sponsored=True,
        )
        self.assertIsInstance(action, AdoptBotThread)


DEPLOY_CHANNEL = "C000DEPLOY"  # deployments, [[channels.triggers]] in toml
DEPLOY_TEXT = "example-publisher-daemon has been deployed to prod."


def cfg_with_trigger(**trigger_kwargs) -> Config:
    """The real config plus one synthetic trigger channel to vary knobs."""
    from threadharbor.config import ChannelConfig, ChannelTrigger

    c = cfg()
    c.channels = list(c.channels) + [ChannelConfig(
        id="C0TRIGGY", name="triggy", profile="generic",
        triggers=(ChannelTrigger(pattern=r"has been deployed to prod\.",
                                 **trigger_kwargs),),
    )]
    return c


class ChannelTriggerTests(unittest.TestCase):
    """[[channels.triggers]] auto-dispatch (2026-08-21): the GitLab deploy
    announcements in #deployments start the observer without a mention."""

    def test_bot_deploy_announcement_triggers_assistant(self) -> None:
        inbound = make(DEPLOY_CHANNEL, text=DEPLOY_TEXT, user="", bot_id="B0GL", app_id="A0GL")
        [action] = run_decide(inbound)
        self.assertIsInstance(action, StartConversation)
        self.assertEqual(action.kind, "assistant")
        self.assertTrue(action.adopt_thread)
        self.assertTrue(action.triggered)

    def test_human_deploy_announcement_also_triggers(self) -> None:
        [action] = run_decide(make(DEPLOY_CHANNEL, text=DEPLOY_TEXT))
        self.assertIsInstance(action, StartConversation)
        self.assertTrue(action.triggered)

    def test_reply_with_the_phrase_never_retriggers(self) -> None:
        inbound = make(DEPLOY_CHANNEL, ts="101.0", thread_ts="100.0",
                       text=DEPLOY_TEXT, user="", bot_id="B0GL")
        [action] = run_decide(inbound)
        self.assertIsInstance(action, Ignore)
        self.assertEqual(action.reason, "not a user message")

    def test_threadharbors_own_message_never_triggers(self) -> None:
        [action] = run_decide(make(DEPLOY_CHANNEL, text=DEPLOY_TEXT, user=BOT))
        self.assertIsInstance(action, Ignore)

    def test_non_matching_bot_message_stays_ignored(self) -> None:
        inbound = make(DEPLOY_CHANNEL, text="pipeline pending", user="", bot_id="B0GL")
        [action] = run_decide(inbound)
        self.assertIsInstance(action, Ignore)
        self.assertEqual(action.reason, "not a user message")

    def test_plain_human_chatter_stays_mention_gated(self) -> None:
        [action] = run_decide(make(DEPLOY_CHANNEL, text="anyone seen the dashboard?"))
        self.assertIsInstance(action, Ignore)
        self.assertEqual(action.reason, "generic channel message without ThreadHarbor mention")

    def test_system_subtype_never_triggers(self) -> None:
        inbound = make(DEPLOY_CHANNEL, text=DEPLOY_TEXT, subtype="channel_join")
        [action] = run_decide(inbound)
        self.assertIsInstance(action, Ignore)

    def test_bot_author_disallowed_by_trigger_config(self) -> None:
        c = cfg_with_trigger(allow_bot_authors=False)
        inbound = make("C0TRIGGY", text=DEPLOY_TEXT, user="", bot_id="B0GL")
        [action] = decide(
            inbound, c, BOT,
            get_conversation=lambda ch, r: None,
            has_pending_approval=lambda ch, r: False,
        )
        self.assertIsInstance(action, Ignore)
        # A human saying the same words still qualifies.
        [action] = decide(
            make("C0TRIGGY", text=DEPLOY_TEXT), c, BOT,
            get_conversation=lambda ch, r: None,
            has_pending_approval=lambda ch, r: False,
        )
        self.assertIsInstance(action, StartConversation)

    def test_app_id_pin_rejects_other_apps(self) -> None:
        c = cfg_with_trigger(author_app_ids=("A0GOOD",))
        bad = make("C0TRIGGY", text=DEPLOY_TEXT, user="", bot_id="B0GL", app_id="A0EVIL")
        [action] = decide(
            bad, c, BOT,
            get_conversation=lambda ch, r: None,
            has_pending_approval=lambda ch, r: False,
        )
        self.assertIsInstance(action, Ignore)
        good = make("C0TRIGGY", text=DEPLOY_TEXT, user="", bot_id="B0GL", app_id="A0GOOD")
        [action] = decide(
            good, c, BOT,
            get_conversation=lambda ch, r: None,
            has_pending_approval=lambda ch, r: False,
        )
        self.assertIsInstance(action, StartConversation)


if __name__ == "__main__":
    unittest.main()
