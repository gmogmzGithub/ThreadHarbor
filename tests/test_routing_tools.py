"""Routing tool coverage: route_to_agent edge cases."""

from __future__ import annotations

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock

from agents.tool_context import ToolContext

from threadharbor import db
from threadharbor.bus import Bus
from threadharbor.config import Config, DEFAULT_CONFIG_PATH
from threadharbor.convo import Conversation, insert_conversation
from threadharbor.runs import RunRecorder
from threadharbor.runtime import Runtime
from threadharbor.tools import ToolCtx
from threadharbor.tools.routing_tools import route_to_agent

ENV = {
    "SLACK_BOT_TOKEN": "xoxb-test-not-real",
    "SUPPORT_ENGINEERING_CHANNEL_ID": "C0ENG",
}


class FakeSlack:
    def __init__(self) -> None:
        self.posted: list[dict] = []
        self.reactions: list[dict] = []

    async def post_message(self, channel, text, *, thread_ts=None) -> str:
        self.posted.append({"channel": channel, "text": text, "thread_ts": thread_ts})
        return f"{len(self.posted)}.000000"

    async def add_reaction(self, channel, ts, name) -> None:
        self.reactions.append({"channel": channel, "ts": ts, "name": name})

    async def get_permalink(self, channel, ts) -> str:
        return f"https://slack.com/{channel}/p{ts}"


class RoutingToolTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        cfg.state_db = Path(self.tmp.name) / "state.sqlite"
        cfg.sessions_db = Path(self.tmp.name) / "sessions.sqlite"
        self.conn = db.connect(cfg.state_db)
        db.init_schema(self.conn)
        self.slack = FakeSlack()
        self.rt = Runtime(cfg=cfg, conn=self.conn, bus=Bus(), slack=self.slack)  # type: ignore[arg-type]
        self.conv = insert_conversation(
            self.conn,
            Conversation(channel_id="C0HELP", root_ts="100.000", root_text="help"),
        )

    async def asyncTearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

    def _toolctx(self, role: str = "receptionist") -> ToolCtx:
        recorder = RunRecorder.create(
            self.conn, self.rt.bus, channel_id="C0HELP", root_ts="100.000",
            role=role, model="test", job={}, input_summary="t",
        )
        return ToolCtx(rt=self.rt, conv=self.conv, recorder=recorder, run_id=recorder.run_id)

    async def _invoke(self, ctx: ToolCtx, **kwargs) -> str:
        payload = json.dumps(kwargs)
        wrapper = ToolContext(
            context=ctx, tool_name=route_to_agent.name, tool_call_id="t1", tool_arguments=payload,
        )
        return await route_to_agent.on_invoke_tool(wrapper, payload)

    async def test_no_manager(self) -> None:
        ctx = self._toolctx()
        ctx.rt.manager = None
        result = await self._invoke(ctx, agent="support", briefing="handoff")
        self.assertIn("unavailable", result)

    async def test_unknown_agent(self) -> None:
        ctx = self._toolctx()
        ctx.rt.manager = AsyncMock()
        result = await self._invoke(ctx, agent="no_such_agent", briefing="handoff")
        self.assertIn("Unknown agent", result)

    async def test_self_route_rejected(self) -> None:
        ctx = self._toolctx(role="support")
        ctx.rt.manager = AsyncMock()
        result = await self._invoke(ctx, agent="support", briefing="handoff")
        self.assertIn("already own", result)

    async def test_not_allowed_route(self) -> None:
        from unittest.mock import patch
        from threadharbor.agentspec import AgentSpec

        ctx = self._toolctx(role="receptionist")
        ctx.rt.manager = AsyncMock()
        spec = AgentSpec(
            name="receptionist",
            directory=Path("/fake"),
            routes=("triage",),
        )
        with patch("threadharbor.agentspec.get_agent_spec", return_value=spec):
            result = await self._invoke(ctx, agent="support", briefing="handoff")
        self.assertIn("may only route to", result)

    async def test_get_agent_spec_error_allows_known(self) -> None:
        from unittest.mock import patch

        ctx = self._toolctx(role="unknown_role")
        ctx.rt.manager = AsyncMock()
        ctx.rt.manager.route_conversation = AsyncMock()
        with patch("threadharbor.agentspec.get_agent_spec", side_effect=Exception("not found")):
            result = await self._invoke(ctx, agent="support", briefing="handoff")
        self.assertIn("Routed to support", result)

    async def test_successful_route(self) -> None:
        ctx = self._toolctx(role="receptionist")
        manager = AsyncMock()
        manager.route_conversation = AsyncMock()
        ctx.rt.manager = manager
        result = await self._invoke(ctx, agent="support", briefing="handoff brief")
        self.assertIn("Routed to support", result)
        manager.route_conversation.assert_called_once()


if __name__ == "__main__":
    unittest.main()
