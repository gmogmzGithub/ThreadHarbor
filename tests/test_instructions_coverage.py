"""Additional tests for threadharbor/agents/instructions.py — cover missing paths."""

from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch, MagicMock

from threadharbor.agents.instructions import (
    InstructionsError,
    _read_base,
    _catalogue_body,
    _read_skill,
    _skills_index,
    _config_block,
    instructions_for,
)
from threadharbor.agentspec import AgentSpec
from threadharbor.agents.registry import _TOOLSETS
from threadharbor.steering import _POSTING_TOOLS as _POSTING_TOOL_NAMES


class ReadBaseTests(unittest.TestCase):
    @patch("threadharbor.agents.instructions.AGENTS_DIR", Path("/nonexistent"))
    def test_missing_base_raises(self) -> None:
        with self.assertRaises(InstructionsError) as ctx:
            _read_base()
        self.assertIn("Missing shared base", str(ctx.exception))


class CatalogueBodyTests(unittest.TestCase):
    def test_missing_catalogue(self) -> None:
        cfg = MagicMock()
        cfg.skills_dir = Path("/nonexistent")
        result = _catalogue_body(cfg)
        self.assertEqual(result, "(support catalogue unavailable)")


class ReadSkillTests(unittest.TestCase):
    def test_missing_skill_raises(self) -> None:
        cfg = MagicMock()
        cfg.skills_dir = Path("/nonexistent")
        with self.assertRaises(InstructionsError) as ctx:
            _read_skill(cfg, "missing_skill")
        self.assertIn("not found", str(ctx.exception))


class SkillsIndexTests(unittest.TestCase):
    def test_empty_skills_dir(self) -> None:
        with TemporaryDirectory() as tmp:
            cfg = MagicMock()
            cfg.skills_dir = Path(tmp)
            (Path(tmp) / "agent-skills").mkdir()
            result = _skills_index(cfg)
            self.assertEqual(result, "")

    def test_skills_index_with_entries(self) -> None:
        with TemporaryDirectory() as tmp:
            skills_dir = Path(tmp) / "agent-skills"
            skills_dir.mkdir()
            (skills_dir / "fix-bugs.md").write_text("# Fix Bugs\nDetails here.", encoding="utf-8")
            (skills_dir / "review-code.md").write_text("# Review Code\nMore info.", encoding="utf-8")
            cfg = MagicMock()
            cfg.skills_dir = Path(tmp)
            result = _skills_index(cfg)
            self.assertIn("fix-bugs:", result)
            self.assertIn("review-code:", result)
            self.assertIn("Agent skills", result)

    def test_skills_index_unreadable_file(self) -> None:
        with TemporaryDirectory() as tmp:
            skills_dir = Path(tmp) / "agent-skills"
            skills_dir.mkdir()
            (skills_dir / "good.md").write_text("# Good Skill\nWorks fine.", encoding="utf-8")
            (skills_dir / "bad.md").write_text("# Bad Skill\nData.", encoding="utf-8")
            cfg = MagicMock()
            cfg.skills_dir = Path(tmp)
            _real_open = Path.open
            def _guarded_open(self_path, *a, **kw):
                if self_path.name == "bad.md":
                    raise PermissionError("simulated permission denied")
                return _real_open(self_path, *a, **kw)
            with patch.object(Path, "open", _guarded_open):
                result = _skills_index(cfg)
            self.assertIn("good:", result)
            self.assertNotIn("bad:", result)


class ConfigBlockTests(unittest.TestCase):
    def test_empty_extras(self) -> None:
        spec = AgentSpec(name="test", directory=Path("/tmp"))
        result = _config_block(spec)
        self.assertEqual(result, "")

    def test_extras_rendered(self) -> None:
        spec = AgentSpec(name="test", directory=Path("/tmp"), extras={"planning": {"enabled": True}})
        result = _config_block(spec)
        self.assertIn("Agent configuration", result)
        self.assertIn("planning", result)


if __name__ == "__main__":
    unittest.main()


class UniversalRulesReachEveryRoleTests(unittest.TestCase):
    """Rules that exist because of a real incident must be in EVERY prompt.

    The managed-folder prohibition originally lived only in the support role's
    file, so triage handled a thread and gave the destructive advice anyway
    (2026-07-30). _base.md is concatenated into every role's instructions, so
    these assertions pin the rules there rather than in one role.
    """

    def test_base_carries_the_incident_rules(self) -> None:
        base = " ".join(_read_base().split())
        for phrase in (
            "workspace data",
            "Never claim to have learned",
            "If someone names a skill, tool, or document and you cannot find it",
            "Never invent a click path through somebody else's application",
        ):
            self.assertIn(phrase, base, msg=phrase)

    def test_every_configured_role_inherits_the_shared_base(self) -> None:
        """No role may opt out — that is how the managed-folder rule got missed.

        The rule lived only in agents.d/support/AGENTS.md, so when triage
        handled the thread instead, it gave the destructive advice anyway.
        """
        from threadharbor.agentspec import load_agent_specs

        specs = load_agent_specs()
        self.assertTrue(specs, "no agent specs configured")
        # classifier decides a label and posts nothing; consultant reviews plans
        # for other agents. Neither ever addresses a person in a thread, so the
        # user-facing rules do not apply to them. Any THIRD opt-out must be
        # argued for here — a role that can post and skips the base is exactly
        # the hole the managed-folder advice came through.
        allowed_to_skip = {"classifier", "consultant"}
        opted_out = {role for role, spec in specs.items() if not spec.include_base}
        self.assertEqual(
            opted_out, allowed_to_skip,
            f"unexpected roles skipping the universal rules: {opted_out - allowed_to_skip}",
        )
        for role in opted_out:
            # Compare NAMES: _TOOLSETS holds FunctionTool objects, so a plain
            # `"slack_reply" not in tools` can never fail and would pin nothing.
            names = {getattr(tool, "name", str(tool)) for tool in _TOOLSETS.get(role, [])}
            self.assertEqual(
                names & _POSTING_TOOL_NAMES, set(),
                f"{role} skips the shared base but can post to a thread",
            )
