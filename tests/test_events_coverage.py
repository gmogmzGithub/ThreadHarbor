"""Additional tests for threadharbor/events.py — cover non-top-level message ignore path."""

from __future__ import annotations

import unittest

from threadharbor.config import Config, DEFAULT_CONFIG_PATH
from threadharbor.events import Inbound, Ignore, decide


ENV = {
    "SLACK_BOT_TOKEN": "xoxb-test-not-real",
    "SUPPORT_ENGINEERING_CHANNEL_ID": "C0ENG",
}


class NonTopLevelTests(unittest.TestCase):
    def test_non_top_level_non_reply_ignored(self) -> None:
        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        # First BOUND channel: channels[0] may be a pending entry (id="").
        channel_id = next(c.id for c in cfg.channels if c.id)
        inbound = Inbound(
            channel_id=channel_id, ts="1.0", thread_ts=None, user_id="U1",
            text="broadcast", subtype="thread_broadcast", bot_id=None, app_id=None,
            channel_type=None, event_id=None, files=[],
            raw={"type": "message", "channel": channel_id, "ts": "1.0",
                 "thread_ts": "0.5", "user": "U1", "text": "broadcast",
                 "subtype": "thread_broadcast"},
        )
        actions = decide(
            inbound, cfg, "UBOT",
            get_conversation=lambda c, r: None,
            has_pending_approval=lambda c, r: False,
        )
        self.assertEqual(len(actions), 1)
        self.assertIsInstance(actions[0], Ignore)
        self.assertIn("non-top-level", actions[0].reason)


class GroupDMEdgeTests(unittest.TestCase):
    def test_group_dm_thread_broadcast_is_non_top_level(self) -> None:
        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        inbound = Inbound(
            channel_id="G0GROUPDM1", ts="1.0", thread_ts=None, user_id="U1",
            text="broadcast", subtype="thread_broadcast", bot_id=None, app_id=None,
            channel_type="mpim", event_id=None, files=[],
            raw={"type": "message", "channel": "G0GROUPDM1", "ts": "1.0",
                 "thread_ts": "0.5", "user": "U1", "text": "broadcast",
                 "subtype": "thread_broadcast"},
        )
        actions = decide(
            inbound, cfg, "UBOT",
            get_conversation=lambda c, r: None,
            has_pending_approval=lambda c, r: False,
            is_group_dm=True, group_dm_sponsored=True,
        )
        self.assertEqual(len(actions), 1)
        self.assertIsInstance(actions[0], Ignore)
        self.assertIn("non-top-level", actions[0].reason)

    def test_sponsor_ids_fall_back_to_operators_when_unconfigured(self) -> None:
        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        cfg.mpim_sponsor_user_ids = ()
        self.assertEqual(cfg.group_dm_sponsor_ids(), cfg.operator_ids())
        cfg.mpim_sponsor_user_ids = ("U0ONLY",)
        self.assertEqual(cfg.group_dm_sponsor_ids(), frozenset({"U0ONLY"}))


if __name__ == "__main__":
    unittest.main()
