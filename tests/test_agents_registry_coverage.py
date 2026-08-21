"""Additional tests for threadharbor/agents/registry.py — cover build_agent model_settings path."""

from __future__ import annotations

import unittest

from threadharbor.agents.registry import build_agent
from threadharbor.config import Config, DEFAULT_CONFIG_PATH, ROLE_SUPPORT
from threadharbor.models import BACKEND_AGENTS_SDK, ModelSpec

ENV = {
    "SLACK_BOT_TOKEN": "xoxb-test-not-real",
    "SUPPORT_ENGINEERING_CHANNEL_ID": "C0ENG",
}


class BuildAgentWithSettingsTests(unittest.TestCase):
    def test_build_agent_with_reasoning_effort(self) -> None:
        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        spec = ModelSpec(BACKEND_AGENTS_SDK, "gpt-5.2", reasoning_effort="medium")
        agent = build_agent(ROLE_SUPPORT, cfg, spec)
        self.assertEqual(agent.name, "threadharbor-support")
        self.assertIsNotNone(agent.model_settings)


if __name__ == "__main__":
    unittest.main()
