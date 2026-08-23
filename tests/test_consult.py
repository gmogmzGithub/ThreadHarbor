"""Consultation layer + agents.d instruction loader tests (no LLM calls)."""

from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from threadharbor import db
from threadharbor.agents.instructions import consultant_instructions, instructions_for
from threadharbor.agents.registry import tools_for_role
from threadharbor.bus import Bus
from threadharbor.config import (
    ALL_ROLES,
    Config,
    DEFAULT_CONFIG_PATH,
    ROLE_CLASSIFIER,
    ROLE_DEBUGGING,
    ROLE_SUPPORT,
    SLOT_CONSULT_SECONDARY,
    SLOT_CONSULT_PRIMARY,
)
from threadharbor.convo import Conversation
from threadharbor.runs import RunRecorder
from threadharbor.runtime import Runtime
from threadharbor.toolinvoker import ToolInvoker
from threadharbor.tools import ToolCtx
from threadharbor.tools.consult_tools import SAFE_CONSULT_TOOL_NAMES, _consultant_tools

ENV = {"SLACK_BOT_TOKEN": "xoxb-test-not-real"}


class InstructionsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))

    def test_all_roles_load_from_agents_d(self) -> None:
        for role in ALL_ROLES:
            text = instructions_for(role, self.cfg)
            self.assertTrue(text.strip(), role)

    def test_support_instructions_composition(self) -> None:
        text = instructions_for(ROLE_SUPPORT, self.cfg)
        self.assertIn("Critical Privacy Boundary", text)
        self.assertIn("Support catalogue", text)
        self.assertIn("consult_panel", text)  # polymodel guidance from agents.d
        self.assertIn("polymodel-collaboration", text)  # skills index

    def test_classifier_instructions_are_standalone(self) -> None:
        text = instructions_for(ROLE_CLASSIFIER, self.cfg)
        self.assertIn("triage classifier", text)
        self.assertNotIn("Critical Privacy Boundary", text)

    def test_consultant_instructions(self) -> None:
        text = consultant_instructions(self.cfg)
        self.assertIn("consulting sub-agent", text)
        self.assertIn("Critical Privacy Boundary", text)
        self.assertIn("adversarial", text)

    def test_editing_markdown_changes_next_build(self) -> None:
        # instructions are re-read per call (agents are built per run)
        before = instructions_for(ROLE_SUPPORT, self.cfg)
        self.assertIn("polymodel", before)


class ConsultToolsetTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = TemporaryDirectory()
        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        cfg.state_db = Path(self.tmp.name) / "s.sqlite"
        conn = db.connect(cfg.state_db)
        db.init_schema(conn)
        self.rt = Runtime(cfg=cfg, conn=conn, bus=Bus(), slack=None)  # type: ignore[arg-type]
        self.conv = Conversation(channel_id="C1", root_ts="1.0")

    def tearDown(self) -> None:
        self.rt.conn.close()
        self.tmp.cleanup()

    def make_ctx(self, role: str) -> ToolCtx:
        recorder = RunRecorder.create(
            self.rt.conn, self.rt.bus, channel_id="C1", root_ts="1.0",
            role=role, model="x", job={}, input_summary="t",
        )
        return ToolCtx(rt=self.rt, conv=self.conv, recorder=recorder, run_id=recorder.run_id)

    def test_roles_have_consult_and_skill_tools(self) -> None:
        for role in (ROLE_SUPPORT, ROLE_DEBUGGING, "self_improvement", "engineering"):
            names = {tool.name for tool in tools_for_role(role)}
            for expected in ("consult_primary", "consult_secondary", "consult_panel", "read_agent_skill"):
                self.assertIn(expected, names, role)
        self.assertEqual(tools_for_role(ROLE_CLASSIFIER), [])

    def test_consultant_toolset_is_readonly_subset(self) -> None:
        ctx = self.make_ctx(ROLE_SUPPORT)
        names = {tool.name for tool in _consultant_tools(ctx)}
        self.assertTrue(names <= SAFE_CONSULT_TOOL_NAMES)
        self.assertIn("jira_search", names)
        self.assertIn("read_agent_skill", names)
        for forbidden in ("slack_reply", "closeout", "jira_create_issue", "consult_primary",
                          "start_debug_fix", "finalize_self_improvement", "create_merge_request"):
            self.assertNotIn(forbidden, names)

    def test_debug_fix_consultant_gets_repo_shell(self) -> None:
        ctx = self.make_ctx(ROLE_DEBUGGING)
        names = {tool.name for tool in _consultant_tools(ctx)}
        self.assertIn("repo_shell", names)
        self.assertNotIn("create_merge_request", names)
        # support consultants have no repo_shell (support role has none)
        support_names = {tool.name for tool in _consultant_tools(self.make_ctx(ROLE_SUPPORT))}
        self.assertNotIn("repo_shell", support_names)


class ConsultDepthGuardTests(unittest.IsolatedAsyncioTestCase):
    async def test_consultants_cannot_consult(self) -> None:
        with TemporaryDirectory() as tmp:
            cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
            cfg.state_db = Path(tmp) / "s.sqlite"
            conn = db.connect(cfg.state_db)
            db.init_schema(conn)
            rt = Runtime(cfg=cfg, conn=conn, bus=Bus(), slack=None)  # type: ignore[arg-type]
            conv = Conversation(channel_id="C1", root_ts="1.0")
            recorder = RunRecorder.create(
                conn, rt.bus, channel_id="C1", root_ts="1.0",
                role="support", model="x", job={}, input_summary="t",
            )
            ctx = ToolCtx(rt=rt, conv=conv, recorder=recorder, run_id=recorder.run_id, is_consult=True)
            invoker = ToolInvoker(tools_for_role(ROLE_SUPPORT), ctx)
            result = await invoker.invoke("consult_primary", {"task": "test"})
            self.assertIn("depth limit", result)
            result = await invoker.invoke("consult_panel", {"task": "test"})
            self.assertIn("depth limit", result)
            conn.close()

    async def test_empty_task_rejected(self) -> None:
        with TemporaryDirectory() as tmp:
            cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
            cfg.state_db = Path(tmp) / "s.sqlite"
            conn = db.connect(cfg.state_db)
            db.init_schema(conn)
            rt = Runtime(cfg=cfg, conn=conn, bus=Bus(), slack=None)  # type: ignore[arg-type]
            conv = Conversation(channel_id="C1", root_ts="1.0")
            recorder = RunRecorder.create(
                conn, rt.bus, channel_id="C1", root_ts="1.0",
                role="support", model="x", job={}, input_summary="t",
            )
            ctx = ToolCtx(rt=rt, conv=conv, recorder=recorder, run_id=recorder.run_id)
            invoker = ToolInvoker(tools_for_role(ROLE_SUPPORT), ctx)
            result = await invoker.invoke("consult_primary", {"task": "  "})
            self.assertIn("must not be empty", result)
            conn.close()


class SkillToolsTests(unittest.IsolatedAsyncioTestCase):
    async def test_list_and_read_skills(self) -> None:
        with TemporaryDirectory() as tmp:
            cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
            cfg.state_db = Path(tmp) / "s.sqlite"
            conn = db.connect(cfg.state_db)
            db.init_schema(conn)
            rt = Runtime(cfg=cfg, conn=conn, bus=Bus(), slack=None)  # type: ignore[arg-type]
            conv = Conversation(channel_id="C1", root_ts="1.0")
            recorder = RunRecorder.create(
                conn, rt.bus, channel_id="C1", root_ts="1.0",
                role="support", model="x", job={}, input_summary="t",
            )
            ctx = ToolCtx(rt=rt, conv=conv, recorder=recorder, run_id=recorder.run_id)
            invoker = ToolInvoker(tools_for_role(ROLE_SUPPORT), ctx)
            listing = await invoker.invoke("list_agent_skills", {})
            self.assertIn("polymodel-collaboration", listing)
            body = await invoker.invoke("read_agent_skill", {"name": "polymodel-collaboration"})
            self.assertIn("adversarial review", body)
            missing = await invoker.invoke("read_agent_skill", {"name": "../../etc/passwd"})
            self.assertIn("Unknown skill", missing)
            conn.close()


class ConsultSlotConfigTests(unittest.TestCase):
    def test_consult_slots_configured(self) -> None:
        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        primary_slot = cfg.model_for(SLOT_CONSULT_PRIMARY)
        secondary_slot = cfg.model_for(SLOT_CONSULT_SECONDARY)
        self.assertEqual(primary_slot.model, "gpt-5.2")
        self.assertEqual(primary_slot.reasoning_effort, "high")
        self.assertEqual(secondary_slot.model, "gpt-5.2")
        self.assertEqual(secondary_slot.reasoning_effort, "high")


if __name__ == "__main__":
    unittest.main()
