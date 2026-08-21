"""Agent registry smoke tests: every role builds with tools and instructions."""

from __future__ import annotations

import unittest

from threadharbor.agents.registry import TriageDecision, build_agent, parse_triage_decision, tools_for_role
from threadharbor.config import ALL_ROLES, Config, DEFAULT_CONFIG_PATH, ROLE_CLASSIFIER, ROLE_SUPPORT
from threadharbor.models import BACKEND_AGENTS_SDK, ModelResolutionError, ModelSpec

ENV = {"SLACK_BOT_TOKEN": "xoxb-test-not-real"}
SDK_SPEC = ModelSpec(BACKEND_AGENTS_SDK, "gpt-5.2")


class RegistryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))

    def test_all_roles_build(self) -> None:
        for role in ALL_ROLES:
            agent = build_agent(role, self.cfg, SDK_SPEC)
            self.assertTrue(agent.name.startswith("threadharbor-"))
            self.assertTrue(agent.instructions)

    def test_build_agent_rejects_cli_backends(self) -> None:
        with self.assertRaises(ModelResolutionError):
            build_agent(ROLE_SUPPORT, self.cfg)  # default config is codex-cli

    def test_support_role_has_guarded_tools_and_catalogue(self) -> None:
        agent = build_agent(ROLE_SUPPORT, self.cfg, SDK_SPEC)
        tool_names = {tool.name for tool in agent.tools}
        for expected in {"slack_reply", "closeout", "request_debug_logs", "jira_search", "extract_debug_zip"}:
            self.assertIn(expected, tool_names)
        self.assertIn("Critical Privacy Boundary", agent.instructions)
        self.assertIn("Support catalogue", agent.instructions)
        self.assertEqual(tool_names, {tool.name for tool in tools_for_role(ROLE_SUPPORT)})

    def test_classifier_agent_is_tool_free_with_output_type(self) -> None:
        agent = build_agent(ROLE_CLASSIFIER, self.cfg, SDK_SPEC)
        self.assertEqual(agent.tools, [])
        self.assertIs(agent.output_type, TriageDecision)

    def test_self_improvement_agent_cannot_post_to_slack(self) -> None:
        agent = build_agent("self_improvement", self.cfg, SDK_SPEC)
        tool_names = {tool.name for tool in agent.tools}
        self.assertNotIn("slack_reply", tool_names)
        self.assertIn("finalize_self_improvement", tool_names)
        self.assertIn("repo_shell", tool_names)

    def test_every_conversation_owner_can_route_and_research(self) -> None:
        # Thread ownership is dynamic: a feature ask can become a bug or a fix
        # order, so every role that can own a conversation must be able to
        # re-home it (a boxed-in feature_request run once promised a fix it
        # had no tool to dispatch) and to research before asserting.
        for role in ("receptionist", "triage", "support", "feature_request", "incident", "engineering"):
            tool_names = {tool.name for tool in tools_for_role(role)}
            self.assertIn("route_to_agent", tool_names, role)
        for role in ("triage", "support", "feature_request", "incident", "engineering", "debugging"):
            tool_names = {tool.name for tool in tools_for_role(role)}
            self.assertIn("glean_search", tool_names, role)
            self.assertIn("jot_note", tool_names, role)
            # Every role that can be told "remember this" needs the durable
            # store, not just the note buffer — a rule written only to a note
            # scrolls out within hours and the promise to remember it breaks.
            self.assertIn("record_standing_guidance", tool_names, role)
            self.assertIn("retire_guidance", tool_names, role)
            # glean_chat synthesizes across everything the configured integration identity
            # can read (private docs included) — never agent-reachable.
            self.assertNotIn("glean_chat", tool_names, role)
        receptionist = {tool.name for tool in tools_for_role("receptionist")}
        self.assertNotIn("glean_search", receptionist)


class TriageParseTests(unittest.TestCase):
    def test_plain_json(self) -> None:
        decision = parse_triage_decision(
            '{"decision": "support", "confidence": 0.9, "reason": "needs help"}'
        )
        self.assertEqual(decision.decision, "support")

    def test_fenced_json_with_prose(self) -> None:
        text = 'Here is my decision:\n```json\n{"decision": "ignore", "confidence": 0.8, "reason": "chatter"}\n```\nDone.'
        decision = parse_triage_decision(text)
        self.assertEqual(decision.decision, "ignore")

    def test_embedded_json(self) -> None:
        text = 'I think {"decision": "incident", "confidence": 0.7, "reason": "crash report"} fits.'
        decision = parse_triage_decision(text)
        self.assertEqual(decision.decision, "incident")

    def test_garbage_returns_none(self) -> None:
        self.assertIsNone(parse_triage_decision("no json here"))
        self.assertIsNone(parse_triage_decision(""))
        self.assertIsNone(parse_triage_decision('{"decision": "not_a_decision", "confidence": 1, "reason": "x"}'))


if __name__ == "__main__":
    unittest.main()
