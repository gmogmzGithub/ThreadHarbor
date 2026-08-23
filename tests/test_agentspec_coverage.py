"""Additional tests for threadharbor/agentspec.py — cover missing error paths."""

from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from threadharbor.agentspec import (
    AgentSpec,
    AgentSpecError,
    _parse_spec,
    get_agent_spec,
    load_agent_specs,
)


class AgentSpecTests(unittest.TestCase):
    def test_read_instructions_missing_file(self) -> None:
        spec = AgentSpec(name="test", directory=Path("/nonexistent"))
        with self.assertRaises(AgentSpecError) as ctx:
            spec.read_instructions()
        self.assertIn("Missing AGENTS.md", str(ctx.exception))

    def test_read_instructions_empty_file(self) -> None:
        with TemporaryDirectory() as tmp:
            d = Path(tmp) / "agent"
            d.mkdir()
            (d / "AGENTS.md").write_text("", encoding="utf-8")
            spec = AgentSpec(name="test", directory=d)
            with self.assertRaises(AgentSpecError) as ctx:
                spec.read_instructions()
            self.assertIn("Empty AGENTS.md", str(ctx.exception))

    def test_instructions_path_property(self) -> None:
        spec = AgentSpec(name="test", directory=Path("/some/dir"))
        self.assertEqual(spec.instructions_path, Path("/some/dir/AGENTS.md"))

    def test_parse_spec_missing_toml(self) -> None:
        with TemporaryDirectory() as tmp:
            d = Path(tmp) / "agent"
            d.mkdir()
            with self.assertRaises(AgentSpecError) as ctx:
                _parse_spec(d)
            self.assertIn("Missing agent.toml", str(ctx.exception))

    def test_parse_spec_invalid_toml(self) -> None:
        with TemporaryDirectory() as tmp:
            d = Path(tmp) / "agent"
            d.mkdir()
            (d / "agent.toml").write_text("not valid toml {{{", encoding="utf-8")
            with self.assertRaises(AgentSpecError) as ctx:
                _parse_spec(d)
            self.assertIn("Invalid agent.toml", str(ctx.exception))

    def test_load_agent_specs_nonexistent_dir(self) -> None:
        specs = load_agent_specs(Path("/nonexistent/agents"))
        self.assertEqual(specs, {})

    def test_get_agent_spec_unknown(self) -> None:
        with self.assertRaises(AgentSpecError) as ctx:
            get_agent_spec("definitely_not_a_real_agent")
        self.assertIn("Unknown agent", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
