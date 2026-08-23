"""New-channel onboarding: DM the operator BEFORE the hello message.

the maintainer (2026-08-19, #deployments): "Whenever I add ThreadHarbor to a new
channel, ThreadHarbor should ping me directly on Slack and ask me any details it
needs — at least who the channel's operators are — before it sends the hello
message. In some channels the answer is: anyone in the channel."
"""

from __future__ import annotations

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from agents.tool_context import ToolContext

from threadharbor import db
from threadharbor.bus import Bus
from threadharbor.channelsetup import (
    dynamic_channel_key,
    load_dynamic_channels,
    setup_pending_key,
)
from threadharbor.config import Config, DEFAULT_CONFIG_PATH, ChannelConfig
from threadharbor.convo import Conversation, get_conversation, insert_conversation
from threadharbor.db import get_state, set_state
from threadharbor.manager import IntakeService
from threadharbor.runs import RunRecorder
from threadharbor.runtime import Runtime
from threadharbor.tools import ToolCtx
from threadharbor.tools.channel_tools import dismiss_channel_setup, register_new_channel

from .test_manager import BOT, ENV, FakeSlack, RecordingManager

NEW = "C0DEPLOYS99"
DM = "D0OWNERDM"
OPERATOR = "U000OWNER"


class SetupSlack(FakeSlack):
    def __init__(self) -> None:
        super().__init__()
        self.infos: dict[str, dict] = {}
        self.member_channels: list[dict] = []
        self.dm_failure = False
        self.info_failure = False

    async def channel_info(self, channel: str) -> dict:
        if self.info_failure:
            raise RuntimeError("info api down")
        return {"channel": self.infos.get(channel, {"id": channel, "name": ""})}

    async def list_member_channels(self) -> list[dict]:
        return list(self.member_channels)

    async def open_dm(self, user_id: str) -> str:
        if self.dm_failure:
            raise RuntimeError("im open failed")
        self.opened_dm_for = user_id
        return DM


class ChannelSetupTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        cfg.state_db = Path(self.tmp.name) / "state.sqlite"
        cfg.sessions_db = Path(self.tmp.name) / "sessions.sqlite"
        cfg.local_dir = Path(self.tmp.name)
        cfg.worktrees_dir = Path(self.tmp.name) / "worktrees"
        self.cfg = cfg
        self.conn = db.connect(cfg.state_db)
        db.init_schema(self.conn)
        self.slack = SetupSlack()
        self.slack.infos[NEW] = {"id": NEW, "name": "deployments"}
        self.rt = Runtime(cfg=cfg, conn=self.conn, bus=Bus(), slack=self.slack)  # type: ignore[arg-type]
        self.rt.bot_user_id = BOT
        self.manager = RecordingManager(self.rt)
        self.intake = IntakeService(self.rt, self.manager)

    async def asyncTearDown(self) -> None:
        await self.manager.close()
        self.conn.close()
        self.tmp.cleanup()

    async def _bot_join(self, channel_id: str = NEW) -> None:
        await self.intake.handle_member_joined({"channel": channel_id, "user": BOT})

    def _dm_posts(self) -> list[dict]:
        return [p for p in self.slack.posted if p["channel"] == DM]


class SetupAskTests(ChannelSetupTestCase):
    async def test_unknown_channel_join_asks_the_operator_first(self) -> None:
        await self._bot_join()
        asks = self._dm_posts()
        self.assertEqual(len(asks), 1)
        ask = asks[0]["text"]
        self.assertIn("#deployments", ask)
        self.assertIn(NEW, ask)
        self.assertIn("anyone in the channel", ask)
        self.assertIn("hold my introduction", ask)
        self.assertEqual(self.slack.opened_dm_for, OPERATOR)
        # No intro in the new channel — it is held until the answer.
        self.assertEqual([p for p in self.slack.posted if p["channel"] == NEW], [])
        pending = json.loads(get_state(self.conn, setup_pending_key(NEW)))
        self.assertEqual(pending["name"], "deployments")
        self.assertEqual(pending["dm_channel"], DM)
        # The ask is a live conversation: the operator's threaded reply
        # becomes a normal assistant followup.
        conv = get_conversation(self.conn, DM, pending["ask_ts"])
        self.assertIsNotNone(conv)
        self.assertEqual(conv.kind, "assistant")
        self.assertEqual(conv.user_id, OPERATOR)

    async def test_the_ask_fires_once_ever(self) -> None:
        await self._bot_join()
        await self._bot_join()
        self.assertEqual(len(self._dm_posts()), 1)

    async def test_pending_named_channels_bind_without_an_ask(self) -> None:
        self.slack.infos["C0IDASH"] = {"id": "C0IDASH", "name": "support-pending"}
        await self._bot_join("C0IDASH")
        self.assertEqual(self._dm_posts(), [])  # pre-configured: intro flow
        self.assertIsNone(get_state(self.conn, setup_pending_key("C0IDASH")))

    async def test_dm_and_group_dm_surfaces_are_never_setup_targets(self) -> None:
        await self._bot_join("D0SOMEDM")
        set_state(self.conn, "mpim:G0GROUP", "1")
        await self._bot_join("G0GROUP")
        self.slack.infos["C0IMISH"] = {"id": "C0IMISH", "name": "", "is_mpim": True}
        await self._bot_join("C0IMISH")
        # The engineering channel is config-known without a [[channels]] entry.
        await self._bot_join(self.cfg.engineering_channel_id)
        self.assertEqual(self._dm_posts(), [])

    async def test_info_failure_retries_next_time(self) -> None:
        self.slack.info_failure = True
        await self._bot_join()
        self.assertIsNone(get_state(self.conn, setup_pending_key(NEW)))
        self.slack.info_failure = False
        await self._bot_join()
        self.assertEqual(len(self._dm_posts()), 1)

    async def test_dm_failure_retries_next_time(self) -> None:
        self.slack.dm_failure = True
        await self._bot_join()
        self.assertIsNone(get_state(self.conn, setup_pending_key(NEW)))
        self.slack.dm_failure = False
        await self._bot_join()
        self.assertEqual(len(self._dm_posts()), 1)

    async def test_catch_up_discovers_unknown_member_channels(self) -> None:
        self.slack.member_channels = [
            {"id": NEW, "name": "deployments"},
            {"id": next(c.id for c in self.cfg.channels if c.id), "name": "known"},
        ]
        await self.intake.catch_up(window_seconds=60)
        self.assertEqual(len(self._dm_posts()), 1)
        # A second catch-up never re-asks.
        await self.intake.catch_up(window_seconds=60)
        self.assertEqual(len(self._dm_posts()), 1)


class CatchUpResilienceTests(ChannelSetupTestCase):
    async def test_every_setup_stage_failure_is_survivable(self) -> None:
        from unittest.mock import AsyncMock, patch

        self.slack.member_channels = [
            {"id": "C0IDASH2", "name": "support-pending"},  # matches a pending entry
            {"id": NEW, "name": "deployments"},
        ]
        with (
            patch("threadharbor.channelsetup.load_dynamic_channels",
                  side_effect=RuntimeError("registry down")),
            patch.object(self.intake, "_post_channel_intro",
                         new=AsyncMock(side_effect=RuntimeError("intro down"))),
            patch.object(self.intake, "_start_channel_setup",
                         new=AsyncMock(side_effect=RuntimeError("setup down"))),
        ):
            counts = await self.intake.catch_up(window_seconds=60)
        self.assertIsInstance(counts, dict)  # the sweep completed regardless


class DynamicChannelTests(ChannelSetupTestCase):
    async def test_catch_up_replays_dynamic_registrations(self) -> None:
        set_state(self.conn, dynamic_channel_key(NEW), json.dumps({
            "name": "deployments", "profile": "generic",
            "rule_owner_ids": [OPERATOR],
        }))
        self.assertIsNone(self.cfg.channel(NEW))
        await self.intake.catch_up(window_seconds=60)
        entry = self.cfg.channel(NEW)
        self.assertIsNotNone(entry)
        self.assertEqual(entry.rule_owner_ids, (OPERATOR,))
        # Generic dynamic channels belong to the assistant — the dataclass
        # default (receptionist) ran example threads through the SUPPORT pipeline
        # until 2026-08-21.
        self.assertEqual(entry.first_agent, "assistant")
        # And no setup ask for a registered channel.
        self.assertEqual(self._dm_posts(), [])

    async def test_toml_entries_always_win(self) -> None:
        known = next(c for c in self.cfg.channels if c.id)
        set_state(self.conn, dynamic_channel_key(known.id), json.dumps({
            "name": "impostor", "profile": "generic", "rule_owner_ids": [],
        }))
        self.assertEqual(load_dynamic_channels(self.rt), 0)
        self.assertEqual(self.cfg.channel(known.id).name, known.name)

    async def test_unreadable_dynamic_rows_are_skipped(self) -> None:
        set_state(self.conn, dynamic_channel_key("C0BROKEN"), "{not json")
        self.assertEqual(load_dynamic_channels(self.rt), 0)


class RegisterToolTests(ChannelSetupTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        await self._bot_join()  # creates the pending setup + DM conversation
        pending = json.loads(get_state(self.conn, setup_pending_key(NEW)))
        self.conv = get_conversation(self.conn, DM, pending["ask_ts"])

    async def _invoke(self, tool, **kwargs) -> str:
        recorder = RunRecorder.create(
            self.conn, self.rt.bus, channel_id=DM, root_ts=self.conv.root_ts,
            role="assistant", model="test", job={}, input_summary="t",
        )
        ctx = ToolCtx(rt=self.rt, conv=self.conv, recorder=recorder, run_id=recorder.run_id)
        payload = json.dumps(kwargs)
        wrapper = ToolContext(
            context=ctx, tool_name=tool.name, tool_call_id="t1", tool_arguments=payload,
        )
        return await tool.on_invoke_tool(wrapper, payload)

    async def test_register_with_owners_locks_and_introduces(self) -> None:
        result = await self._invoke(
            register_new_channel, channel_id=NEW,
            rule_owner_ids="<@U000CHANNELOWNER> and <@U000OWNER>",
            context_notes="Deploy announcements for example integrations; lean on the deploy runbook.",
        )
        self.assertIn("Registered #deployments", result)
        self.assertIn("owner-locked", result)
        entry = self.cfg.channel(NEW)
        self.assertEqual(entry.rule_owner_ids, ("U000CHANNELOWNER", "U000OWNER"))
        self.assertEqual(entry.profile, "generic")
        intro = [p for p in self.slack.posted if p["channel"] == NEW]
        self.assertEqual(len(intro), 1)
        self.assertIn("I'm ThreadHarbor", intro[0]["text"])
        self.assertIn("<@U000CHANNELOWNER>", intro[0]["text"])  # owners named
        self.assertIsNone(get_state(self.conn, setup_pending_key(NEW)))
        saved = json.loads(get_state(self.conn, dynamic_channel_key(NEW)))
        self.assertEqual(saved["rule_owner_ids"], ["U000CHANNELOWNER", "U000OWNER"])
        note = self.conn.execute(
            "SELECT scope, channel_id, text FROM agent_notes"
        ).fetchone()
        self.assertEqual(note["scope"], "channel")
        self.assertEqual(note["channel_id"], NEW)
        self.assertIn("deploy runbook", note["text"])

    async def test_register_anyone_stays_open(self) -> None:
        result = await self._invoke(
            register_new_channel, channel_id=NEW, rule_owner_ids="anyone in the channel",
        )
        self.assertIn("open — anyone in the channel", result)
        self.assertEqual(self.cfg.channel(NEW).rule_owner_ids, ())
        intro = [p for p in self.slack.posted if p["channel"] == NEW][0]["text"]
        self.assertNotIn("go through", intro)  # no owner line when open

    async def test_register_rejects_unparseable_owners(self) -> None:
        result = await self._invoke(
            register_new_channel, channel_id=NEW, rule_owner_ids="bob from infra",
        )
        self.assertIn("REJECTED: could not read", result)
        self.assertIsNone(self.cfg.channel(NEW))

    async def test_register_rejects_without_a_pending_setup(self) -> None:
        result = await self._invoke(
            register_new_channel, channel_id="C0NEVERASKED", rule_owner_ids="anyone",
        )
        self.assertIn("REJECTED: no pending setup", result)

    async def test_register_bad_profile_falls_back_to_generic(self) -> None:
        await self._invoke(
            register_new_channel, channel_id=NEW, rule_owner_ids="anyone",
            profile="supersecret",
        )
        self.assertEqual(self.cfg.channel(NEW).profile, "generic")

    async def test_dismiss_ends_the_setup_quietly(self) -> None:
        result = await self._invoke(
            dismiss_channel_setup, channel_id=NEW, reason="added by accident",
        )
        self.assertIn("Dismissed", result)
        self.assertIsNone(self.cfg.channel(NEW))
        self.assertEqual([p for p in self.slack.posted if p["channel"] == NEW], [])
        pending = json.loads(get_state(self.conn, setup_pending_key(NEW)))
        self.assertTrue(pending["dismissed"])
        # Dismissed setups reject late registration and never re-ask.
        result2 = await self._invoke(
            register_new_channel, channel_id=NEW, rule_owner_ids="anyone",
        )
        self.assertIn("already dismissed", result2)
        posts_before = len(self._dm_posts())
        await self._bot_join()
        self.assertEqual(len(self._dm_posts()), posts_before)

    async def test_dismiss_without_pending_rejects(self) -> None:
        result = await self._invoke(
            dismiss_channel_setup, channel_id="C0NOPE", reason="whatever",
        )
        self.assertIn("REJECTED", result)


if __name__ == "__main__":
    unittest.main()
