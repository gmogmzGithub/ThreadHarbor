"""Channel owners: only their word steers ThreadHarbor's behavior in locked channels.

a channel owner (2026-08-14) asked whether anyone can steer ThreadHarbor in his channel;
the maintainer locked #general-pending to Zac and stated the doctrine: channels can
designate owners; by default anyone may teach ThreadHarbor, but in a locked channel
non-owner suggestions get an in-thread consent ask tagging the owner(s), and
nothing is recorded until an owner agrees. The jot_note tool enforces the
lock from taught_by; every run's input carries a CHANNEL OWNERS line.
"""

from __future__ import annotations

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from agents.tool_context import ToolContext

from threadharbor import db
from threadharbor.bus import Bus
from threadharbor.config import Config, DEFAULT_CONFIG_PATH
from threadharbor.convo import Conversation, insert_conversation
from threadharbor.manager import AgentManager
from threadharbor.notes import add_note, add_standing_guidance, internal_notes_block
from threadharbor.runs import RunRecorder
from threadharbor.runtime import Runtime
from threadharbor.tools import ToolCtx
from threadharbor.tools.note_tools import jot_note

from .test_notes import ENV

LOCKED = "C000HELP"  # support: owner-locked in threadharbor.toml
OWNER = "U000OWNER"  # the maintainer
OTHER = "U0NOTOWNER"


class OwnerGateTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        self.cfg.state_db = Path(self.tmp.name) / "state.sqlite"
        self.conn = db.connect(self.cfg.state_db)
        db.init_schema(self.conn)
        self.rt = Runtime(cfg=self.cfg, conn=self.conn, bus=Bus(), slack=None)  # type: ignore[arg-type]
        self.conv = insert_conversation(
            self.conn,
            Conversation(
                channel_id=LOCKED, root_ts="100.000", root_text="hi",
                user_id=OTHER, user_name="Some User", user_ldap="suser",
            ),
        )

    async def asyncTearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

    async def _jot(self, **kwargs) -> str:
        recorder = RunRecorder.create(
            self.conn, self.rt.bus, channel_id=self.conv.channel_id,
            root_ts=self.conv.root_ts, role="support", model="test",
            job={}, input_summary="t",
        )
        ctx = ToolCtx(rt=self.rt, conv=self.conv, recorder=recorder, run_id=recorder.run_id)
        payload = json.dumps(kwargs)
        wrapper = ToolContext(
            context=ctx, tool_name=jot_note.name, tool_call_id="t1", tool_arguments=payload,
        )
        return await jot_note.on_invoke_tool(wrapper, payload)

    def _note_count(self) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM agent_notes").fetchone()[0]

    async def test_owner_taught_rule_records(self) -> None:
        result = await self._jot(
            text="always answer in Spanish here", scope="channel_rule", taught_by=OWNER,
        )
        self.assertIn("Recorded durable channel rule", result)

    async def test_mention_wrapped_owner_id_is_accepted(self) -> None:
        result = await self._jot(
            text="link the runbook first", scope="channel_rule", taught_by=f"<@{OWNER}>",
        )
        self.assertIn("Recorded durable channel rule", result)

    async def test_non_owner_rule_is_refused_with_the_consent_flow(self) -> None:
        with self.assertLogs("threadharbor.notes", level="INFO") as captured:
            result = await self._jot(
                text="never suggest restarts here", scope="channel_rule", taught_by=OTHER,
            )
        self.assertIn("REJECTED: this channel is owner-locked", result)
        self.assertIn(f"<@{OWNER}>", result)  # the consent ask names the owners
        self.assertIn("asking for their consent", result)
        self.assertIn("taught_by", result)
        self.assertEqual(self._note_count(), 0)
        self.assertIn("note.owner_gate scope=channel_rule", captured.records[0].getMessage())

    async def test_unattributed_rule_is_refused_in_a_locked_channel(self) -> None:
        result = await self._jot(text="be more casual here", scope="channel_rule")
        self.assertIn("REJECTED: this channel is owner-locked", result)
        self.assertEqual(self._note_count(), 0)

    async def test_non_owner_taught_knowledge_is_refused(self) -> None:
        result = await self._jot(
            text="our deploys happen tuesdays (per a user)", scope="channel", taught_by=OTHER,
        )
        self.assertIn("REJECTED: this channel is owner-locked", result)
        self.assertIn("never launder a user's claim", result)
        self.assertEqual(self._note_count(), 0)

    async def test_self_verified_knowledge_still_lands(self) -> None:
        result = await self._jot(
            text="verified: the beta branch builds publish to cloudsmith", scope="channel",
        )
        self.assertIn("Noted (channel", result)

    async def test_owner_taught_knowledge_lands(self) -> None:
        result = await self._jot(
            text="the team runbook lives at go/integration-runbook", scope="channel", taught_by=OWNER,
        )
        self.assertIn("Noted (channel", result)

    async def test_unlocked_channels_stay_open_to_anyone(self) -> None:
        self.conv = insert_conversation(
            self.conn,
            Conversation(
                channel_id="C0UNLOCKED", root_ts="200.000", root_text="hi",
                user_id=OTHER, user_name="Some User", user_ldap="suser",
            ),
        )
        result = await self._jot(
            text="answer tersely here", scope="channel_rule", taught_by=OTHER,
        )
        self.assertIn("Recorded durable channel rule", result)


class OwnersLineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.conn = db.connect(Path(self.tmp.name) / "state.sqlite")
        db.init_schema(self.conn)

    def tearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

    def test_owners_line_shows_before_any_rule_exists(self) -> None:
        block = internal_notes_block(
            self.conn, "C1", "1.0", rule_owners=("U000CHANNELOWNER",)
        )
        self.assertIn("CHANNEL OWNERS: <@U000CHANNELOWNER>", block)
        self.assertIn("asking for consent", block)

    def test_owners_line_precedes_the_rules_block(self) -> None:
        add_note(self.conn, scope="channel_rule", channel_id="C1", root_ts="1.0",
                 author_role="assistant", text="always link the wiki first")
        block = internal_notes_block(
            self.conn, "C1", "1.0", rule_owners=("U000OWNER", "U000APPROVER")
        )
        self.assertIn("<@U000OWNER>, <@U000APPROVER>", block)
        self.assertLess(
            block.index("CHANNEL OWNERS"), block.index("DURABLE CHANNEL RULES")
        )

    def test_standing_guidance_sits_above_the_owners_line(self) -> None:
        add_standing_guidance(self.conn, text="a settled rule", author_role="support")
        block = internal_notes_block(self.conn, "C1", "1.0", rule_owners=("U000OWNER",))
        self.assertLess(block.index("STANDING GUIDANCE"), block.index("CHANNEL OWNERS"))

    def test_owners_line_plus_notes_keeps_the_separator(self) -> None:
        add_note(self.conn, scope="channel", channel_id="C1", root_ts="1.0",
                 author_role="assistant", text="recent channel fact")
        block = internal_notes_block(self.conn, "C1", "1.0", rule_owners=("U000OWNER",))
        self.assertIn("CHANNEL OWNERS", block)
        self.assertIn("recent channel fact", block)
        self.assertLess(block.index("CHANNEL OWNERS"), block.index("INTERNAL AGENT NOTES"))

    def test_no_owners_means_no_line(self) -> None:
        self.assertEqual(internal_notes_block(self.conn, "C1", "1.0"), "")


class ManagerOwnerLookupTests(unittest.TestCase):
    def test_helper_maps_channels_to_their_owners(self) -> None:
        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        fake_manager = SimpleNamespace(rt=SimpleNamespace(cfg=cfg))
        owners = AgentManager._channel_rule_owners(fake_manager, LOCKED)
        self.assertIn(OWNER, owners)
        self.assertEqual(AgentManager._channel_rule_owners(fake_manager, "C0MYSTERY"), ())


class ConfigOwnersTests(unittest.TestCase):
    def test_owner_assignments_match_the_public_example(self) -> None:
        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        by_name = {channel.name: channel for channel in cfg.channels}
        # One example channel demonstrates a custom owner, while the generic
        # channels remain open until their deployment chooses otherwise.
        self.assertEqual(by_name["general-pending"].rule_owner_ids, ("U000CHANNELOWNER",))
        self.assertEqual(by_name["support-pending"].rule_owner_ids, ())
        self.assertEqual(by_name["deployments"].rule_owner_ids, ())
        self.assertEqual(by_name["example-dev"].rule_owner_ids, ())
        self.assertEqual(by_name["team-dev"].rule_owner_ids, ())
        for name in (
            "support-staging",
            "incident-review",
            "integration-demo",
            "support",
            "integration-users",
        ):
            self.assertEqual(
                by_name[name].rule_owner_ids, ("U000OWNER", "U000APPROVER"),
                f"{name} must use the configured owner pair",
            )


if __name__ == "__main__":
    unittest.main()
