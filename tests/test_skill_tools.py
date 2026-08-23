"""Skill tools coverage: list and read agent skills."""

from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from threadharbor import db
from threadharbor.bus import Bus
from threadharbor.config import Config, DEFAULT_CONFIG_PATH
from threadharbor.convo import Conversation
from threadharbor.runs import RunRecorder
from threadharbor.runtime import Runtime
from threadharbor.tools import ToolCtx
from threadharbor.tools.skill_tools import list_agent_skills, read_agent_skill

ENV = {"SLACK_BOT_TOKEN": "xoxb-test-not-real"}


class SkillToolsMissingDirTests(unittest.IsolatedAsyncioTestCase):
    """Cover the branch where the skills directory does not exist."""

    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        cfg.state_db = Path(self.tmp.name) / "state.sqlite"
        cfg.sessions_db = Path(self.tmp.name) / "sessions.sqlite"
        # Point skills_dir to a non-existent directory
        cfg.skills_dir = Path(self.tmp.name) / "no-such-skills"
        self.conn = db.connect(cfg.state_db)
        db.init_schema(self.conn)
        self.rt = Runtime(cfg=cfg, conn=self.conn, bus=Bus(), slack=None)  # type: ignore[arg-type]
        self.conv = Conversation(channel_id="C1", root_ts="1.0")
        recorder = RunRecorder.create(
            self.conn, self.rt.bus, channel_id="C1", root_ts="1.0",
            role="support", model="test", job={}, input_summary="t",
        )
        self.ctx = ToolCtx(rt=self.rt, conv=self.conv, recorder=recorder, run_id=recorder.run_id)

    async def asyncTearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

    def _invoke_sync(self, tool, ctx, **kwargs):
        import json
        from agents.tool_context import ToolContext

        payload = json.dumps(kwargs)
        wrapper = ToolContext(
            context=ctx, tool_name=tool.name, tool_call_id="t1", tool_arguments=payload,
        )
        return tool.on_invoke_tool(wrapper, payload)

    async def test_list_skills_no_directory(self) -> None:
        result = await self._invoke_sync(list_agent_skills, self.ctx)
        self.assertEqual(result, "(no agent skills installed)")

    async def test_read_skill_no_directory(self) -> None:
        result = await self._invoke_sync(read_agent_skill, self.ctx, name="anything")
        self.assertIn("Unknown skill", result)

    async def test_list_skills_empty_directory(self) -> None:
        # Create the agent-skills directory but leave it empty
        skills_dir = Path(self.tmp.name) / "no-such-skills" / "agent-skills"
        skills_dir.mkdir(parents=True)
        result = await self._invoke_sync(list_agent_skills, self.ctx)
        self.assertEqual(result, "(no agent skills installed)")


if __name__ == "__main__":
    unittest.main()
