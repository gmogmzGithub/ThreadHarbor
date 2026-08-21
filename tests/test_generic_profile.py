"""The generic channel profile: other teams get ThreadHarbor without the integration layer.

2026-08-05, the maintainer: "Those teams should have access to all generic abilities
and nothing customized for the configured service." The assistant role carries the
generic toolset, its instructions skip the integration catalogue, and its run inputs
drop the integration standing-guidance store.
"""

from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from threadharbor import db
from threadharbor.agents.instructions import instructions_for
from threadharbor.agents.registry import tools_for_role
from threadharbor.config import ROLE_ASSISTANT, Config, DEFAULT_CONFIG_PATH
from threadharbor.notes import add_standing_guidance, internal_notes_block

ENV = {
    "SLACK_BOT_TOKEN": "xoxb-test-not-real",
    "SUPPORT_ENGINEERING_CHANNEL_ID": "C0ENG",
}


def _cfg() -> Config:
    return Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))


class ChannelProfileTests(unittest.TestCase):
    def test_generic_channels_load_with_assistant_first_agent(self) -> None:
        cfg = _cfg()
        for channel_id in ("C000GENERIC", "C000TEAM"):
            channel = cfg.channel(channel_id)
            self.assertIsNotNone(channel)
            self.assertEqual(channel.profile, "generic")
            self.assertEqual(channel.first_agent, ROLE_ASSISTANT)
            self.assertTrue(cfg.is_generic_channel(channel_id))

    def test_integration_channels_default_to_integration_profile(self) -> None:
        cfg = _cfg()
        help_channel = cfg.channel("C000HELP")
        self.assertEqual(help_channel.profile, "integration")
        self.assertFalse(cfg.is_generic_channel("C000HELP"))
        self.assertFalse(cfg.is_generic_channel("C0NOPE"))

    def test_assistant_model_falls_through_to_default(self) -> None:
        self.assertEqual(_cfg().model_for(ROLE_ASSISTANT).model, "codex-cli/gpt-5")


class AssistantToolsetTests(unittest.TestCase):
    def test_generic_toolset_has_no_integration_tools(self) -> None:
        names = {tool.name for tool in tools_for_role(ROLE_ASSISTANT)}
        for present in ("slack_reply", "glean_search", "consult_both", "jira_search",
                        "jot_note", "read_agent_skill", "closeout"):
            self.assertIn(present, names)
        for banned in ("read_support_reference", "request_debug_logs", "start_debugging",
                       "extract_debug_zip", "jira_create_issue", "record_jira_intake",
                       "record_standing_guidance", "retire_guidance", "route_to_agent",
                       "dm_user", "marketplace_search_solutions", "repo_shell",
                       "submit_plan_for_approval", "slack_reply_with_image"):
            self.assertNotIn(banned, names)

    def test_assistant_instructions_skip_the_catalogue(self) -> None:
        instructions = instructions_for(ROLE_ASSISTANT, _cfg())
        self.assertNotIn("# Support catalogue", instructions)
        self.assertIn("another team's channel", instructions)
        # The privacy boundary is code-injected for every role, assistant included.
        self.assertIn("privacy", instructions.lower())


class ChannelSkillsTests(unittest.TestCase):
    def test_channel_skills_load_from_config(self) -> None:
        cfg = _cfg()
        # The example channel has one curated public runbook repository.
        example = cfg.channel("C000GENERIC").skills
        self.assertEqual(len(example), 1)
        self.assertIn("example-runbooks", example[0])
        self.assertEqual(cfg.channel("C000TEAM").skills, ())


class ChannelProfileInjectionTests(unittest.IsolatedAsyncioTestCase):
    async def test_generic_runs_carry_the_channel_profile_block(self) -> None:
        import asyncio as _asyncio
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import AsyncMock, patch

        from threadharbor import db
        from threadharbor.bus import Bus
        from threadharbor.convo import Conversation, insert_conversation
        from threadharbor.executors import ExecResult
        from threadharbor.manager import AgentManager, Job
        from threadharbor.runs import RunRecorder
        from threadharbor.runtime import Runtime

        from .test_manager import FakeSlack

        with TemporaryDirectory() as tmp:
            cfg = _cfg()
            cfg.state_db = Path(tmp) / "state.sqlite"
            cfg.sessions_db = Path(tmp) / "sessions.sqlite"
            conn = db.connect(cfg.state_db)
            db.init_schema(conn)
            rt = Runtime(cfg=cfg, conn=conn, bus=Bus(), slack=FakeSlack())  # type: ignore[arg-type]
            rt.bot_user_id = "U0BOT"
            manager = AgentManager(rt)
            # ChannelConfig is frozen; poke the curated list in for the test.
            object.__setattr__(
                cfg.channel("C000GENERIC"), "skills", ("example-runbooks", "dfr-oncall")
            )
            insert_conversation(conn, Conversation(
                channel_id="C000GENERIC", root_ts="900.0", root_text="q",
                current_agent="assistant", kind="assistant",
            ))
            recorder = RunRecorder.create(
                conn, rt.bus, channel_id="C000GENERIC", root_ts="900.0",
                role="assistant", model="claude-cli/x", job={}, input_summary="t",
            )
            backend = AsyncMock(return_value=ExecResult(final_text="ok", turns=1))
            try:
                with patch.object(manager, "_execute_backend", backend):
                    await manager._execute_job(
                        Job("followup", "C000GENERIC", "900.0", {}), recorder
                    )
                sent_input = backend.call_args.args[5]
                self.assertIn("CHANNEL PROFILE — #example-dev", sent_input)
                self.assertIn("example-runbooks, dfr-oncall", sent_input)
                self.assertIn("find_relevant_skills", sent_input)
            finally:
                await manager.close()
                conn.close()


class StandingGuidanceScopeTests(unittest.TestCase):
    def test_generic_runs_drop_the_standing_block(self) -> None:
        with TemporaryDirectory() as tmp:
            conn = db.connect(Path(tmp) / "state.sqlite")
            db.init_schema(conn)
            add_standing_guidance(conn, text="integration rule: never trash the managed folder",
                                  author_role="supervisor")
            with_standing = internal_notes_block(conn, "C1", "1.0")
            without = internal_notes_block(conn, "C1", "1.0", include_standing=False)
            conn.close()
        self.assertIn("STANDING GUIDANCE", with_standing)
        self.assertIn("managed folder", with_standing)
        self.assertNotIn("STANDING GUIDANCE", without)
        self.assertNotIn("managed folder", without)


if __name__ == "__main__":
    unittest.main()
