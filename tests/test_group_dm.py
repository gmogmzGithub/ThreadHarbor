"""Group DMs (MPIMs): sponsor-gated participation.

2026-08-12: ThreadHarbor was added to a group DM ("Adam Ullrich, Dustin Smith,
ThreadHarbor") and directly @mentioned about Friday scheduling — and sat silent,
because MPIMs weren't a routed surface at all. ThreadHarbor now participates in
group DMs, but only those that include a sponsor (the maintainer/the co-maintainer —
[slack] mpim_sponsor_user_ids), with generic-channel etiquette inside.
"""

from __future__ import annotations

import asyncio
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from threadharbor import db
from threadharbor import events as ev
from threadharbor.bus import Bus
from threadharbor.config import Config, DEFAULT_CONFIG_PATH
from threadharbor.convo import get_conversation
from threadharbor.db import get_state, set_state
from threadharbor.manager import IntakeService
from threadharbor.runtime import Runtime

from .test_manager import BOT, ENV, FakeSlack, RecordingManager

MPIM = "G0GROUPDM1"
SPONSOR = "U000OWNER"  # the maintainer, in threadharbor.toml's mpim_sponsor_user_ids


class GroupDMSlack(FakeSlack):
    def __init__(self) -> None:
        super().__init__()
        self.members: dict[str, list[str]] = {}
        self.member_calls: list[str] = []
        self.members_error = False
        self.mpims: list[dict] = []

    async def conversation_members(self, channel: str) -> list[str]:
        self.member_calls.append(channel)
        if self.members_error:
            raise RuntimeError("members api down")
        return self.members.get(channel, [])

    async def list_group_dm_channels(self) -> list[dict]:
        return list(self.mpims)


def _msg(
    channel: str,
    ts: str,
    text: str,
    *,
    user: str = "U0ADAM",
    channel_type: str | None = None,
    thread_ts: str | None = None,
) -> ev.Inbound:
    event: dict = {"type": "message", "channel": channel, "ts": ts, "text": text, "user": user}
    if channel_type:
        event["channel_type"] = channel_type
    if thread_ts:
        event["thread_ts"] = thread_ts
    return ev.Inbound.from_slack_event(event)


class GroupDMTestCase(unittest.IsolatedAsyncioTestCase):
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
        self.slack = GroupDMSlack()
        self.rt = Runtime(cfg=cfg, conn=self.conn, bus=Bus(), slack=self.slack)  # type: ignore[arg-type]
        self.rt.bot_user_id = BOT
        self.manager = RecordingManager(self.rt)
        self.intake = IntakeService(self.rt, self.manager)
        self.bus_queue = self.rt.bus.subscribe()

    def _ignored_reasons(self) -> list[str]:
        reasons: list[str] = []
        while not self.bus_queue.empty():
            event = self.bus_queue.get_nowait()
            if event.get("topic") == "intake.ignored":
                reasons.append(str(event.get("reason")))
        return reasons

    async def asyncTearDown(self) -> None:
        await self.manager.close()
        self.conn.close()
        self.tmp.cleanup()


class GroupDMIntakeTests(GroupDMTestCase):
    async def test_sponsored_mention_becomes_an_assistant_conversation(self) -> None:
        self.slack.members[MPIM] = ["U0ADAM", "U0DUSTIN", SPONSOR]
        await self.intake.handle(
            _msg(MPIM, "100.0", f"<@{BOT}> find us a Friday slot", channel_type="mpim")
        )
        conv = get_conversation(self.conn, MPIM, "100.0")
        self.assertIsNotNone(conv)
        self.assertEqual(conv.kind, "assistant")
        self.assertEqual(conv.current_agent, "assistant")
        deadline = asyncio.get_running_loop().time() + 2.0
        while asyncio.get_running_loop().time() < deadline and not any(
            job.kind == "initial" for job in self.manager.executed
        ):
            await asyncio.sleep(0.01)
        self.assertTrue(any(job.kind == "initial" for job in self.manager.executed))
        # The live sighting registered the channel for history-API replays.
        self.assertEqual(get_state(self.conn, f"mpim:{MPIM}"), "1")

    async def test_replayed_message_without_channel_type_still_routes(self) -> None:
        self.slack.members[MPIM] = [SPONSOR]
        await self.intake.handle(
            _msg(MPIM, "100.0", f"<@{BOT}> hello", channel_type="mpim")
        )
        # A catch-up replay carries no channel_type; the router_state flag and
        # the sponsor cache must carry it through (one members call total).
        # Group DMs are FLAT: this bare top-level message CONTINUES the active
        # conversation (a followup) instead of dying as chatter.
        await self.intake.handle(_msg(MPIM, "101.0", "9am works for me"))
        self.assertEqual(self.slack.member_calls, [MPIM])
        self.assertNotIn("group DM chatter without ThreadHarbor mention", self._ignored_reasons())

    async def test_chatter_with_no_active_conversation_is_ignored(self) -> None:
        self.slack.members[MPIM] = [SPONSOR]
        await self.intake.handle(
            _msg(MPIM, "100.0", "humans talking among themselves", channel_type="mpim")
        )
        self.assertIn("group DM chatter without ThreadHarbor mention", self._ignored_reasons())

    async def test_unsponsored_group_is_ignored_even_when_mentioned(self) -> None:
        self.slack.members[MPIM] = ["U0ADAM", "U0DUSTIN"]
        await self.intake.handle(
            _msg(MPIM, "100.0", f"<@{BOT}> help?", channel_type="mpim")
        )
        self.assertIsNone(get_conversation(self.conn, MPIM, "100.0"))
        self.assertIn("group DM without a sponsoring member", self._ignored_reasons())

    async def test_membership_failure_fails_closed_but_is_not_cached(self) -> None:
        self.slack.members[MPIM] = [SPONSOR]
        self.slack.members_error = True
        await self.intake.handle(
            _msg(MPIM, "100.0", f"<@{BOT}> anyone?", channel_type="mpim")
        )
        self.assertIsNone(get_conversation(self.conn, MPIM, "100.0"))
        # The API recovers: the very next message re-checks and engages.
        self.slack.members_error = False
        await self.intake.handle(
            _msg(MPIM, "101.0", f"<@{BOT}> anyone??", channel_type="mpim")
        )
        self.assertEqual(len(self.slack.member_calls), 2)
        self.assertIsNotNone(get_conversation(self.conn, MPIM, "101.0"))

    async def test_sponsor_cache_expires_and_rechecks(self) -> None:
        self.slack.members[MPIM] = [SPONSOR]
        stale = time.monotonic() - IntakeService.GROUP_DM_SPONSOR_TTL_SECONDS - 1
        self.intake._group_dm_sponsors[MPIM] = (False, stale)
        self.assertTrue(await self.intake._group_dm_sponsored(MPIM))
        self.assertEqual(self.slack.member_calls, [MPIM])

    async def test_live_group_dm_message_advances_an_existing_cursor(self) -> None:
        self.slack.members[MPIM] = [SPONSOR]
        set_state(self.conn, f"cursor:{MPIM}", "50.0")
        await self.intake.handle(
            _msg(MPIM, "100.0", "no mention, just chat", channel_type="mpim")
        )
        self.assertEqual(get_state(self.conn, f"cursor:{MPIM}"), "100.0")

    async def test_group_dm_replies_and_transcripts_are_flat(self) -> None:
        from threadharbor.tools.slack_tools import _reply_target_ts
        from types import SimpleNamespace

        self.slack.members[MPIM] = [SPONSOR]
        await self.intake.handle(
            _msg(MPIM, "100.0", f"<@{BOT}> hello", channel_type="mpim")
        )
        conv = get_conversation(self.conn, MPIM, "100.0")
        ctx = SimpleNamespace(rt=self.rt, conv=conv)
        # Replies post TOP-LEVEL in group DMs; threaded in ordinary channels.
        self.assertIsNone(_reply_target_ts(ctx))
        channel_conv = SimpleNamespace(channel_id="C0REGULAR", root_ts="55.0")
        self.assertEqual(
            _reply_target_ts(SimpleNamespace(rt=self.rt, conv=channel_conv)), "55.0"
        )
        # Transcripts come from flat channel history, chronologically.
        self.slack.history[MPIM] = [
            {"ts": "102.0", "user": "U0DUSTIN", "text": "newest"},
            {"ts": "100.0", "user": "U0ADAM", "text": "oldest"},
            {"ts": "101.0", "user": "U0ADAM", "text": "middle"},
        ]
        messages = await self.manager._conversation_messages(conv)
        self.assertEqual([m["ts"] for m in messages], ["100.0", "101.0", "102.0"])

    async def test_streamer_goes_top_level_when_flat(self) -> None:
        from threadharbor.slackstream import REPLY_STREAMER_KEY, ReplyStreamTap
        from types import SimpleNamespace

        class StreamSlack:
            def __init__(self):
                self.started: list[tuple] = []

            async def start_stream(self, channel, thread_ts, text, *, recipient_user_id=None):
                self.started.append((channel, thread_ts))
                return {"ts": "9.0"}

            async def append_stream(self, channel, ts, text):
                return None

        slack = StreamSlack()
        conv = SimpleNamespace(channel_id=MPIM, root_ts="100.0", user_id="U0ADAM")
        payload: dict = {}
        tap = ReplyStreamTap(slack, conv, payload, "mcp__threadharbor__", flat_replies=True)
        await tap.on_event({
            "type": "content_block_start", "index": 1,
            "content_block": {"type": "tool_use", "name": "mcp__threadharbor__slack_reply"},
        })
        long_text = "Here are three Friday slots that work on all calendars. " * 30
        await tap.on_event({
            "type": "content_block_delta", "index": 1,
            "delta": {"type": "input_json_delta", "partial_json": '{"text": "' + long_text},
        })
        self.assertEqual(slack.started, [(MPIM, None)])
        self.assertIn(REPLY_STREAMER_KEY, payload)

    async def test_catch_up_sweeps_only_sponsored_group_dms(self) -> None:
        self.slack.mpims = [{"id": MPIM}, {"id": "G0OTHER"}]
        self.slack.members[MPIM] = [SPONSOR]
        self.slack.members["G0OTHER"] = ["U0STRANGER"]
        self.slack.history[MPIM] = [
            {"type": "message", "ts": "100.0", "user": "U0ADAM",
             "text": f"<@{BOT}> find us a Friday slot"}
        ]
        self.slack.history["G0OTHER"] = [
            {"type": "message", "ts": "100.0", "user": "U0STRANGER", "text": f"<@{BOT}> hi"}
        ]
        counts = await self.intake.catch_up(window_seconds=10_000_000_000)
        self.assertIn(MPIM, counts)
        self.assertNotIn("G0OTHER", counts)
        self.assertIsNotNone(get_conversation(self.conn, MPIM, "100.0"))
        # Both ids were registered for replay routing regardless of sponsorship.
        self.assertEqual(get_state(self.conn, f"mpim:G0OTHER"), "1")


if __name__ == "__main__":
    unittest.main()
