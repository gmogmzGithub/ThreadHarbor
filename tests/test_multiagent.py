"""Multi-agent pipeline tests: agent specs, routing, consortium plumbing."""

from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from threadharbor import db
from threadharbor.agentspec import get_agent_spec, load_agent_specs
from threadharbor.agents.registry import tools_for_role
from threadharbor.bus import Bus
from threadharbor.config import (
    Config,
    DEFAULT_CONFIG_PATH,
    ROLE_DEBUGGING,
    ROLE_ENGINEERING,
    ROLE_RECEPTIONIST,
    ROLE_TRIAGE,
)
from threadharbor.convo import get_conversation
from threadharbor.events import Inbound
from threadharbor.manager import IntakeService, Job
from threadharbor.runs import RunRecorder
from threadharbor.runtime import Runtime
from threadharbor.toolinvoker import ToolInvoker
from threadharbor.tools import ToolCtx
from threadharbor.tools.consult_tools import parse_reviewer_spec, parse_verdict

from .test_manager import ALWAYS, FakeSlack, RecordingManager

ENV = {"SLACK_BOT_TOKEN": "xoxb-test-not-real"}


class AgentSpecTests(unittest.TestCase):
    def test_all_agents_have_valid_specs_and_instructions(self) -> None:
        specs = load_agent_specs()
        for name in ("receptionist", "classifier", "triage", "support", "feature_request",
                     "incident", "engineering", "debugging", "self_improvement", "consultant"):
            self.assertIn(name, specs)
            self.assertTrue(specs[name].read_instructions())

    def test_debugging_spec_loops_configured(self) -> None:
        spec = get_agent_spec(ROLE_DEBUGGING)
        self.assertIn("planning", spec.extras)
        self.assertTrue(spec.extras["planning"]["consortium"])
        # Operator policy: both loops capped at 3 (2026-07-21), and the Sol
        # reviewer runs at xhigh (2026-08-20 flip from max; ultra had already
        # been banned — two $500+ builds in a week dominated by ultra
        # plan-review input).
        self.assertEqual(int(spec.extras["planning"]["max_review_rounds"]), 3)
        self.assertIn("@xhigh", spec.extras["planning"]["consortium"][0])
        self.assertNotIn("@ultra", spec.extras["planning"]["consortium"][0])
        self.assertNotIn("@max", spec.extras["planning"]["consortium"][0])
        self.assertIn("code_review", spec.extras)
        self.assertEqual(int(spec.extras["code_review"]["max_review_rounds"]), 3)
        self.assertIn("verification", spec.extras)

    def test_receptionist_routes_limited(self) -> None:
        spec = get_agent_spec(ROLE_RECEPTIONIST)
        self.assertIn("triage", spec.routes)
        self.assertNotIn("debugging", spec.routes)


class VerdictTests(unittest.TestCase):
    def test_parse_verdict(self) -> None:
        self.assertEqual(parse_verdict("findings...\nVERDICT: APPROVED"), "APPROVED")
        self.assertEqual(parse_verdict("stuff\n**VERDICT: ISSUES**\n"), "ISSUES")
        self.assertIsNone(parse_verdict("no verdict line"))
        self.assertIsNone(parse_verdict(""))

    def test_parse_reviewer_spec(self) -> None:
        rm = parse_reviewer_spec("claude-cli/claude-opus-4-8@max")
        self.assertEqual((rm.model, rm.reasoning_effort), ("claude-cli/claude-opus-4-8", "max"))
        rm = parse_reviewer_spec("codex-cli/gpt-5.5")
        self.assertEqual((rm.model, rm.reasoning_effort), ("codex-cli/gpt-5.5", None))


class ToolsetTests(unittest.TestCase):
    def test_receptionist_toolset_is_minimal(self) -> None:
        names = {tool.name for tool in tools_for_role(ROLE_RECEPTIONIST)}
        self.assertIn("route_to_agent", names)
        self.assertIn("slack_reply", names)
        for forbidden in ("jira_create_issue", "closeout", "start_debugging", "repo_shell"):
            self.assertNotIn(forbidden, names)

    def test_triage_toolset(self) -> None:
        names = {tool.name for tool in tools_for_role(ROLE_TRIAGE)}
        for expected in ("jira_search", "jira_create_issue", "request_debug_logs",
                         "extract_debug_zip", "start_debugging", "route_to_agent", "closeout"):
            self.assertIn(expected, names)

    def test_debugging_toolset(self) -> None:
        names = {tool.name for tool in tools_for_role(ROLE_DEBUGGING)}
        for expected in ("repo_shell", "create_merge_request", "check_pipeline",
                         "wait_for_pipeline", "push_branch_update", "draft_implementation_plan",
                         "consortium_review", "ask_engineering", "notify_reporter",
                         "post_investigation_update", "check_investigation_thread",
                         "publish_debug_result"):
            self.assertIn(expected, names)
        # A working fix agent can also gather/reuse evidence itself, not just
        # whatever triage handed it (any agent along the chain can do sensible
        # support actions when the context calls for it).
        for expected in ("request_debug_logs", "extract_debug_zip",
                         "extract_jira_debug_zip", "ack_debug_bundle",
                         "find_recent_debug_bundles", "reuse_debug_bundle"):
            self.assertIn(expected, names)
        self.assertNotIn("slack_reply", names)  # reporter thread is off limits
        self.assertNotIn("start_debugging", names)  # a build never self-dispatches
        self.assertNotIn("closeout", names)  # not a debugging build's job
        # Plan-approval gate: the build submits its reviewed plan for humans...
        self.assertIn("submit_plan_for_approval", names)
        # ...with the required plan diagram (ported from dusmith's fork)...
        self.assertIn("post_plan_diagram", names)
        # ...but only the engineering agent (reading engineers' replies) resumes.
        self.assertNotIn("resume_approved_build", names)

    def test_engineering_can_resume_approved_builds(self) -> None:
        names = {tool.name for tool in tools_for_role(ROLE_ENGINEERING)}
        self.assertIn("resume_approved_build", names)
        self.assertNotIn("submit_plan_for_approval", names)

    def test_public_roles_have_no_gate_tools(self) -> None:
        for role in ("support", "triage", "incident", "feature_request", "receptionist"):
            names = {tool.name for tool in tools_for_role(role)}
            self.assertNotIn("submit_plan_for_approval", names, role)
            self.assertNotIn("resume_approved_build", names, role)

    def test_engineering_has_full_debug_tools(self) -> None:
        names = {tool.name for tool in tools_for_role(ROLE_ENGINEERING)}
        for expected in ("start_debugging", "request_debug_logs", "extract_debug_zip",
                         "extract_jira_debug_zip", "ack_debug_bundle",
                         "find_recent_debug_bundles", "reuse_debug_bundle",
                         "list_debug_files", "read_debug_file"):
            self.assertIn(expected, names)


class RoutingFlowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        cfg.state_db = Path(self.tmp.name) / "state.sqlite"
        cfg.sessions_db = Path(self.tmp.name) / "sessions.sqlite"
        conn = db.connect(cfg.state_db)
        db.init_schema(conn)
        self.slack = FakeSlack()
        self.rt = Runtime(cfg=cfg, conn=conn, bus=Bus(), slack=self.slack)  # type: ignore[arg-type]
        self.rt.bot_user_id = "U0BOT"
        self.manager = RecordingManager(self.rt)
        self.intake = IntakeService(self.rt, self.manager)

    async def asyncTearDown(self) -> None:
        await self.manager.close()
        self.rt.conn.close()
        self.tmp.cleanup()

    async def drain(self) -> None:
        import asyncio

        for _ in range(50):
            await asyncio.sleep(0.01)
            if not self.manager.running and all(q.empty() for q in self.manager._queues.values()):
                return

    async def test_new_thread_goes_to_receptionist_then_routes(self) -> None:
        inbound = Inbound.from_slack_event(
            {"type": "message", "channel": ALWAYS, "ts": "500.0", "text": "the app is broken", "user": "U1"}
        )
        await self.intake.handle(inbound)
        await self.drain()
        conv = get_conversation(self.rt.conn, ALWAYS, "500.0")
        self.assertEqual(conv.current_agent, "receptionist")

        # Simulate the receptionist routing to triage via the manager API.
        await self.manager.route_conversation(conv, "triage", "user reports breakage", routed_from="receptionist")
        await self.drain()
        conv = get_conversation(self.rt.conn, ALWAYS, "500.0")
        self.assertEqual(conv.current_agent, "triage")
        kinds_roles = [(j.kind, self.manager._role_for_job(j)) for j in self.manager.executed]
        self.assertIn(("initial", "triage"), kinds_roles)
        briefings = [j.payload.get("briefing") for j in self.manager.executed if j.payload.get("briefing")]
        self.assertEqual(briefings, ["user reports breakage"])

        # Followups now go to triage, not receptionist.
        reply = Inbound.from_slack_event(
            {"type": "message", "channel": ALWAYS, "ts": "500.5", "thread_ts": "500.0",
             "text": "here are more details", "user": "U1"}
        )
        await self.intake.handle(reply)
        await self.drain()
        followups = [j for j in self.manager.executed if j.kind == "followup"]
        self.assertTrue(followups)
        self.assertEqual(self.manager._role_for_job(followups[-1]), "triage")

    async def test_app_mention_event_does_not_poison_dedupe(self) -> None:
        # A true @-mention delivers app_mention AND message events for one ts.
        # The app_mention arriving first must not consume the dedupe slot.
        mention = Inbound.from_slack_event(
            {"type": "app_mention", "channel": ALWAYS, "ts": "700.0",
             "text": "<@U0BOT> help", "user": "U1"}
        )
        await self.intake.handle(mention)
        await self.drain()
        self.assertIsNone(get_conversation(self.rt.conn, ALWAYS, "700.0"))
        message = Inbound.from_slack_event(
            {"type": "message", "channel": ALWAYS, "ts": "700.0",
             "text": "<@U0BOT> help", "user": "U1"}
        )
        await self.intake.handle(message)
        await self.drain()
        conv = get_conversation(self.rt.conn, ALWAYS, "700.0")
        self.assertIsNotNone(conv)
        self.assertEqual(conv.current_agent, "receptionist")
        self.assertTrue(self.manager.executed)

    async def test_slack_reply_length_gate(self) -> None:
        inbound = Inbound.from_slack_event(
            {"type": "message", "channel": ALWAYS, "ts": "800.0", "text": "hi", "user": "U1"}
        )
        await self.intake.handle(inbound)
        await self.drain()
        conv = get_conversation(self.rt.conn, ALWAYS, "800.0")
        recorder = RunRecorder.create(
            self.rt.conn, self.rt.bus, channel_id=ALWAYS, root_ts="800.0",
            role="support", model="x", job={}, input_summary="t",
        )
        ctx = ToolCtx(rt=self.rt, conv=conv, recorder=recorder, run_id=recorder.run_id)
        invoker = ToolInvoker(tools_for_role("support"), ctx)
        long_text = "word " * 400  # ~2000 chars
        first = await invoker.invoke("slack_reply", {"text": long_text})
        self.assertIn("REJECTED", first)
        self.assertEqual(len(self.slack.posted), 0)
        # Second oversized attempt passes through (no loops on legit length).
        second = await invoker.invoke("slack_reply", {"text": long_text})
        self.assertIn("Posted reply", second)
        self.assertEqual(len(self.slack.posted), 1)
        short = await invoker.invoke("slack_reply", {"text": "Short answer."})
        self.assertIn("Posted reply", short)

    async def test_route_tool_validates_targets(self) -> None:
        inbound = Inbound.from_slack_event(
            {"type": "message", "channel": ALWAYS, "ts": "600.0", "text": "hello", "user": "U1"}
        )
        await self.intake.handle(inbound)
        await self.drain()
        conv = get_conversation(self.rt.conn, ALWAYS, "600.0")
        recorder = RunRecorder.create(
            self.rt.conn, self.rt.bus, channel_id=ALWAYS, root_ts="600.0",
            role="receptionist", model="x", job={}, input_summary="t",
        )
        ctx = ToolCtx(rt=self.rt, conv=conv, recorder=recorder, run_id=recorder.run_id)
        invoker = ToolInvoker(tools_for_role(ROLE_RECEPTIONIST), ctx)
        result = await invoker.invoke("route_to_agent", {"agent": "debugging", "briefing": "x"})
        self.assertIn("may only route to", result)
        result = await invoker.invoke("route_to_agent", {"agent": "nonexistent", "briefing": "x"})
        self.assertIn("Unknown agent", result)
        result = await invoker.invoke("route_to_agent", {"agent": "support", "briefing": "question about shortcuts"})
        self.assertIn("Routed to support", result)
        conv = get_conversation(self.rt.conn, ALWAYS, "600.0")
        self.assertEqual(conv.current_agent, "support")


if __name__ == "__main__":
    unittest.main()
