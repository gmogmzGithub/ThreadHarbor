"""Coverage tests for threadharbor/diagram.py — fills the remaining gaps."""

from __future__ import annotations

import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from threadharbor.diagram import (
    EconRow,
    Economics,
    Methodology,
    Phase,
    _cost,
    _fmt_cost,
    _fmt_duration,
    _fmt_tokens,
    _normalize_model,
    build_svg,
    display_role,
    economics_text,
    gather_economics,
    pretty_model,
    render_png,
)


class DisplayRoleTests(unittest.TestCase):
    def test_plan_review_prefix(self):
        self.assertEqual(display_role("plan_review_1"), "Plan Review")
        self.assertEqual(display_role("plan_review_2"), "Plan Review")

    def test_code_review_prefix(self):
        self.assertEqual(display_role("code_review_1"), "Code Review")

    def test_fallback_title_case(self):
        self.assertEqual(display_role("some_custom_role"), "Some Custom Role")


class NormalizeModelTests(unittest.TestCase):
    def test_empty_model(self):
        self.assertEqual(pretty_model(""), "unknown model")

    def test_alias(self):
        self.assertEqual(_normalize_model("fable@max"), "claude-fable-5")
        self.assertEqual(_normalize_model("fable"), "claude-fable-5")

    def test_sonnet_5_display_name(self):
        # "claude-sonnet-5" once rendered raw beside "Claude Fable 5" in a
        # posted methodology recap.
        self.assertEqual(pretty_model("claude-cli/claude-sonnet-5"), "Claude Sonnet 5")

    def test_gpt_5_6_sol_display_name(self):
        # The consortium coder; must render cleanly, not as a raw slug.
        self.assertEqual(pretty_model("codex-cli/gpt-5.6-sol"), "GPT-5.6 Sol")

    def test_unknown_claude_id_prettified(self):
        self.assertEqual(pretty_model("claude-nova-6-2"), "Claude Nova 6.2")
        self.assertEqual(pretty_model("claude-cli/claude-sky-7"), "Claude Sky 7")

    def test_unknown_non_claude_passthrough(self):
        self.assertEqual(pretty_model("grok-4"), "grok-4")


class FmtTokensTests(unittest.TestCase):
    def test_millions(self):
        self.assertEqual(_fmt_tokens(2_500_000), "2.5M")

    def test_thousands(self):
        self.assertEqual(_fmt_tokens(1_500), "1.5k")

    def test_small(self):
        self.assertEqual(_fmt_tokens(42), "42")


class FmtCostTests(unittest.TestCase):
    def test_none(self):
        self.assertEqual(_fmt_cost(None), "n/a")

    def test_incomplete(self):
        self.assertEqual(_fmt_cost(1.5, complete=False), "$1.50+")

    def test_complete(self):
        self.assertEqual(_fmt_cost(1.5, complete=True), "$1.50")


class FmtDurationTests(unittest.TestCase):
    def test_none(self):
        self.assertEqual(_fmt_duration(None), "unknown")

    def test_seconds_only(self):
        self.assertEqual(_fmt_duration(45), "45s")

    def test_minutes_and_seconds(self):
        self.assertEqual(_fmt_duration(125), "2m 05s")

    def test_hours_and_minutes(self):
        self.assertEqual(_fmt_duration(3665), "1h 01m")


class CostTests(unittest.TestCase):
    def test_zero_tokens(self):
        self.assertEqual(_cost("unknown", 0, 0, {}), 0.0)

    def test_unknown_model_nonzero(self):
        self.assertIsNone(_cost("unknown-model", 100, 100, {}))


class GatherEconomicsEdgeCases(unittest.TestCase):
    def test_malformed_dates(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute(
            "CREATE TABLE agent_runs (id INTEGER PRIMARY KEY, channel_id TEXT, root_ts TEXT, "
            "role TEXT, model TEXT, input_tokens INTEGER, output_tokens INTEGER, "
            "created_at TEXT, ended_at TEXT)"
        )
        conn.execute(
            "INSERT INTO agent_runs VALUES (1, 'C1', '1.0', 'triage', 'claude-fable-5', "
            "100, 50, 'not-a-date', 'also-bad')"
        )
        econ = gather_economics(conn, "C1", "1.0")
        self.assertIsNone(econ.duration_seconds)

    def test_cost_accumulation_with_none(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute(
            "CREATE TABLE agent_runs (id INTEGER PRIMARY KEY, channel_id TEXT, root_ts TEXT, "
            "role TEXT, model TEXT, input_tokens INTEGER, output_tokens INTEGER, "
            "created_at TEXT, ended_at TEXT)"
        )
        conn.execute(
            "INSERT INTO agent_runs VALUES (1, 'C1', '1.0', 'triage', 'unknown-model', "
            "100, 50, '2026-07-06T21:00:00+00:00', '2026-07-06T22:00:00+00:00')"
        )
        econ = gather_economics(conn, "C1", "1.0")
        self.assertFalse(econ.cost_complete)


class EconomicsTextEdgeCases(unittest.TestCase):
    def test_no_economics(self):
        m = Methodology(jira_key="ISSUE-99")
        m.phases = [Phase("Test", "detail")]
        text = economics_text(m)
        self.assertIn("ISSUE-99", text)
        self.assertNotIn("By agent", text)

    def test_empty_jira_key(self):
        m = Methodology(jira_key="")
        m.phases = [Phase("Test", "detail")]
        text = economics_text(m)
        self.assertIn("investigation", text)


class RenderPngTests(unittest.TestCase):
    def test_cairosvg_import_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            svg_text = '<svg xmlns="http://www.w3.org/2000/svg" width="100" height="100"><rect width="100" height="100" fill="red"/></svg>'
            fake_cairo = MagicMock()
            with patch.dict("sys.modules", {"cairosvg": fake_cairo}):
                result = render_png(svg_text, 100, 100, Path(tmp))
                fake_cairo.svg2png.assert_called_once()

    def test_cairosvg_missing_qlmanage_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            svg_text = '<svg xmlns="http://www.w3.org/2000/svg" width="100" height="100"><rect width="100" height="100" fill="red"/></svg>'
            produced = Path(tmp) / "methodology.svg.png"

            def fake_run(args, **kw):
                if "qlmanage" in args:
                    produced.write_bytes(b"\x89PNG fake")
                    return subprocess.CompletedProcess(args, 0)
                return subprocess.CompletedProcess(args, 0)

            with patch("builtins.__import__", side_effect=lambda name, *a, **kw:
                        (_ for _ in ()).throw(ImportError("no cairosvg")) if name == "cairosvg"
                        else __import__(name, *a, **kw)), \
                 patch("subprocess.run", side_effect=fake_run):
                result = render_png(svg_text, 100, 100, Path(tmp))
                self.assertTrue(result.exists())

    def test_qlmanage_failure_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            svg_text = '<svg xmlns="http://www.w3.org/2000/svg" width="100" height="100"/>'

            def fake_run(args, **kw):
                return subprocess.CompletedProcess(args, 1)

            with patch("builtins.__import__", side_effect=lambda name, *a, **kw:
                        (_ for _ in ()).throw(ImportError("no cairosvg")) if name == "cairosvg"
                        else __import__(name, *a, **kw)), \
                 patch("subprocess.run", side_effect=fake_run):
                with self.assertRaises(RuntimeError):
                    render_png(svg_text, 100, 100, Path(tmp))


if __name__ == "__main__":
    unittest.main()
