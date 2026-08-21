"""Tests for the methodology diagram builder."""

from __future__ import annotations

import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path

from threadharbor.diagram import (
    build_svg,
    economics_text,
    gather_economics,
    gather_methodology,
    pretty_model,
    render_png,
    review_stats,
)


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE agent_runs (id INTEGER PRIMARY KEY, channel_id TEXT, root_ts TEXT, "
        "role TEXT, model TEXT, input_tokens INTEGER, output_tokens INTEGER, "
        "created_at TEXT, ended_at TEXT)"
    )
    conn.execute("CREATE TABLE agent_events (run_id INTEGER, kind TEXT, payload TEXT)")
    runs = [
        (100, "C1", "1.0", "debugging", "claude-cli/claude-fable-5",
         2_000_000, 100_000, "2026-07-06T21:00:00+00:00", "2026-07-06T22:00:00+00:00"),
        (101, "C1", "1.0", "planner", "codex-cli/gpt-5.5",
         50_000, 5_000, "2026-07-06T21:10:00+00:00", "2026-07-06T21:20:00+00:00"),
        (102, "C1", "1.0", "plan_review_1", "claude-cli/claude-opus-4-8",
         100_000, 10_000, "2026-07-06T21:20:00+00:00", "2026-07-06T21:30:00+00:00"),
        (103, "C1", "1.0", "plan_review_1", "claude-cli/claude-opus-4-8",
         100_000, 10_000, "2026-07-06T21:30:00+00:00", "2026-07-06T21:40:00+00:00"),
        (104, "C1", "1.0", "code_review_1", "claude-cli/claude-opus-4-8",
         100_000, 10_000, "2026-07-06T21:40:00+00:00", "2026-07-06T21:50:00+00:00"),
        (99, "C1", "1.0", "receptionist", "claude-cli/claude-haiku-4-5",
         10_000, 1_000, "2026-07-06T20:30:00+00:00", "2026-07-06T20:31:00+00:00"),
    ]
    conn.executemany(
        "INSERT INTO agent_runs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", runs
    )
    events = [
        (100, "tool_call", 'mcp__threadharbor__create_merge_request({"title": "ISSUE-1"})'),
        (100, "tool_call", 'mcp__threadharbor__wait_for_pipeline({})'),
        (100, "tool_call", 'mcp__threadharbor__wait_for_pipeline({})'),
        (100, "tool_call", 'mcp__threadharbor__repo_shell({"command": "ls"})'),
    ]
    conn.executemany("INSERT INTO agent_events VALUES (?, ?, ?)", events)
    return conn


class HelpersTests(unittest.TestCase):
    def test_pretty_model(self) -> None:
        self.assertEqual(pretty_model("claude-cli/claude-fable-5"), "Claude Fable 5")
        self.assertEqual(pretty_model("codex-cli/gpt-5.5"), "GPT-5.5")
        self.assertEqual(pretty_model("amp-cli/fable@max"), "Claude Fable 5")  # alias
        self.assertEqual(pretty_model("something-new"), "something-new")

    def test_zero_token_run_never_poisons_costs(self) -> None:
        conn = _conn()
        conn.execute(
            "INSERT INTO agent_runs VALUES (98, 'C1', '1.0', 'engineering', "
            "'weird-cli/unknown-model', 0, 0, '2026-07-06T20:00:00+00:00', "
            "'2026-07-06T20:01:00+00:00')"
        )
        econ = gather_economics(conn, "C1", "1.0")
        self.assertTrue(econ.cost_complete)  # zero tokens cost $0 even unpriced

    def test_review_stats(self) -> None:
        self.assertEqual(review_stats([]), (0, 0))
        self.assertEqual(review_stats(["plan_review_1", "plan_review_1"]), (2, 1))
        self.assertEqual(
            review_stats(["code_review_1", "code_review_2", "code_review_1", "code_review_2"]),
            (2, 2),
        )


class GatherTests(unittest.TestCase):
    def test_gather_counts_and_models(self) -> None:
        data = gather_methodology(_conn(), "C1", "1.0", 100, jira_key="ISSUE-1")
        names = [phase.name for phase in data.phases]
        self.assertEqual(
            names,
            ["Intake & Triage", "Investigate", "Plan", "Plan Review", "Implement",
             "Code Review", "Merge Request + CI", "Publish"],
        )
        by_name = {phase.name: phase for phase in data.phases}
        self.assertIn("Claude Fable 5", by_name["Investigate"].detail)
        self.assertIn("GPT-5.5", by_name["Plan"].detail)
        self.assertEqual(by_name["Plan Review"].loops, 2)
        self.assertEqual(by_name["Code Review"].loops, 1)
        self.assertEqual(by_name["Merge Request + CI"].loops, 2)


class ResurrectedBuildMethodologyTests(unittest.TestCase):
    """The GPT-5.6 build's recap showed 5 phases while its own economics
    listed Planning and Plan Review: the planner/plan-review runs belonged to
    dead predecessor runs with LOWER ids than the final debugging run, and an
    `id > debug_run_id` filter dropped them. Events are also recorded as
    'threadharbor.<name> [status]', which the old mcp__ pattern never matched, so
    Merge Request + CI vanished despite a created MR."""

    def _multi_attempt_conn(self):
        conn = _conn()
        runs = [
            (10, "C2", "2.0", "receptionist", "claude-cli/claude-sonnet-5",
             1_000, 100, "2026-07-10T20:00:00+00:00", "2026-07-10T20:01:00+00:00"),
            (20, "C2", "2.0", "debugging", "codex-cli/gpt-5.6-sol",
             1_000_000, 50_000, "2026-07-10T20:10:00+00:00", "2026-07-10T21:00:00+00:00"),
            (21, "C2", "2.0", "planner", "claude-cli/claude-fable-5",
             10_000, 5_000, "2026-07-10T20:20:00+00:00", "2026-07-10T20:30:00+00:00"),
            (22, "C2", "2.0", "plan_review_1", "codex-cli/gpt-5.6-sol",
             100_000, 10_000, "2026-07-10T20:30:00+00:00", "2026-07-10T20:40:00+00:00"),
            (23, "C2", "2.0", "plan_review_1", "codex-cli/gpt-5.6-sol",
             100_000, 10_000, "2026-07-10T20:40:00+00:00", "2026-07-10T20:50:00+00:00"),
            (24, "C2", "2.0", "plan_review_1", "codex-cli/gpt-5.6-sol",
             100_000, 10_000, "2026-07-10T20:50:00+00:00", "2026-07-10T20:55:00+00:00"),
            (25, "C2", "2.0", "plan_review_1", "codex-cli/gpt-5.6-sol",
             100_000, 10_000, "2026-07-10T20:55:00+00:00", "2026-07-10T21:00:00+00:00"),
            # The resurrected FINAL run: higher id than every sub-run above.
            (60, "C2", "2.0", "debugging", "codex-cli/gpt-5.6-sol",
             2_000_000, 100_000, "2026-07-10T21:10:00+00:00", "2026-07-10T23:00:00+00:00"),
            (61, "C2", "2.0", "code_review_1", "claude-cli/claude-fable-5",
             50_000, 20_000, "2026-07-10T22:00:00+00:00", "2026-07-10T22:20:00+00:00"),
            (62, "C2", "2.0", "code_review_1", "claude-cli/claude-fable-5",
             50_000, 20_000, "2026-07-10T22:20:00+00:00", "2026-07-10T22:40:00+00:00"),
        ]
        conn.executemany("INSERT INTO agent_runs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", runs)
        events = [
            (60, "tool_call", "threadharbor.create_merge_request [completed]"),
            (60, "tool_call", "threadharbor.wait_for_pipeline [completed]"),
            (60, "tool_call", "threadharbor.check_pipeline [completed]"),
            (60, "tool_call", "threadharbor.repo_shell [completed]"),
        ]
        conn.executemany("INSERT INTO agent_events VALUES (?, ?, ?)", events)
        return conn

    def test_prior_attempt_sub_runs_appear_in_flow(self) -> None:
        data = gather_methodology(self._multi_attempt_conn(), "C2", "2.0", 60)
        names = [phase.name for phase in data.phases]
        self.assertEqual(
            names,
            ["Intake & Triage", "Investigate", "Plan", "Plan Review", "Implement",
             "Code Review", "Merge Request + CI", "Publish"],
        )
        by_name = {phase.name: phase for phase in data.phases}
        self.assertEqual(by_name["Plan Review"].loops, 4)
        self.assertEqual(by_name["Code Review"].loops, 2)
        self.assertEqual(by_name["Merge Request + CI"].loops, 2)
        self.assertIn("GPT-5.6 Sol", by_name["Plan Review"].detail)

    def test_no_ticket_build_gets_gist_title(self) -> None:
        conn = self._multi_attempt_conn()
        data = gather_methodology(conn, "C2", "2.0", 60, jira_key="",
                                  fallback_title="GPT-5.6 model family")
        self.assertEqual(data.title, "GPT-5.6 model family")
        self.assertIn("Methodology recap — GPT-5.6 model family", economics_text(data))
        self.assertIn("Fix methodology — GPT-5.6 model family", build_svg(data)[0])
        # A Jira key still wins over the fallback.
        keyed = gather_methodology(conn, "C2", "2.0", 60, jira_key="ISSUE-9",
                                   fallback_title="ignored")
        self.assertEqual(keyed.title, "ISSUE-9")
        # Neither -> the generic label, never an empty title.
        bare = gather_methodology(conn, "C2", "2.0", 60)
        self.assertIn("investigation", economics_text(bare))


class EconomicsTests(unittest.TestCase):
    def test_totals_costs_and_duration(self) -> None:
        econ = gather_economics(_conn(), "C1", "1.0")
        self.assertEqual(econ.total_input, 2_360_000)
        self.assertEqual(econ.total_output, 136_000)
        # Fable: 2M*$10 + 100k*$50 = $25.00; Opus: 300k*$5 + 30k*$25 = $2.25;
        # Haiku: 10k*$1 + 1k*$5 = $0.015; GPT-5.5: 50k*$5 + 5k*$30 = $0.40.
        self.assertAlmostEqual(econ.total_cost, 25.0 + 2.25 + 0.015 + 0.40, places=4)
        self.assertTrue(econ.cost_complete)
        # 20:30 receptionist start → 22:00 engineering end
        self.assertEqual(econ.duration_seconds, 90 * 60)

    def test_invocation_order_merge_and_overrides(self) -> None:
        econ = gather_economics(_conn(), "C1", "1.0", pricing_overrides={"gpt-5.5": (2.0, 10.0)})
        agent_order = [row.label for row in econ.by_agent]
        # id-ordered scan: receptionist(99) first, then the fix pipeline
        self.assertEqual(
            agent_order,
            ["Receptionist", "Engineering", "Planning", "Plan Review", "Code Review"],
        )
        labels = {row.label: row for row in econ.by_agent}
        self.assertEqual(labels["Plan Review"].runs, 2)
        self.assertEqual(labels["Plan Review"].input_tokens, 200_000)
        self.assertNotIn("Debugging", labels)  # merged into Engineering
        self.assertAlmostEqual(
            labels["Planning"].cost, (50_000 * 2.0 + 5_000 * 10.0) / 1e6, places=6
        )
        model_labels = {row.label for row in econ.by_model}
        self.assertEqual(
            model_labels,
            {"Claude Fable 5", "GPT-5.5", "Claude Opus 4.8", "Claude Haiku 4.5"},
        )

    def test_svg_includes_economics(self) -> None:
        data = gather_methodology(_conn(), "C1", "1.0", 100, jira_key="ISSUE-1")
        data.economics = gather_economics(_conn(), "C1", "1.0")
        svg, _, height = build_svg(data)
        self.assertIn("Economics — full request lifecycle", svg)
        self.assertIn("By agent", svg)
        self.assertIn("By model", svg)
        self.assertIn("End-to-end duration: 1h 30m", svg)
        self.assertEqual(svg.count("n/a"), 1)  # only the footer disclaimer; every cost filled
        bare_height = build_svg(gather_methodology(_conn(), "C1", "1.0", 100))[2]
        self.assertGreater(height, bare_height)

    def test_economics_text_bullets(self) -> None:
        from threadharbor.diagram import economics_text

        data = gather_methodology(_conn(), "C1", "1.0", 100, jira_key="ISSUE-1")
        data.economics = gather_economics(_conn(), "C1", "1.0")
        text = economics_text(data)
        self.assertIn("*Methodology recap — ISSUE-1*", text)
        self.assertIn("• Flow: Intake & Triage → Investigate → Plan → Plan Review (×2)", text)
        self.assertIn("  ◦ Receptionist — 1 run", text)
        self.assertIn("  ◦ Engineering — 1 run · 2.0M in / 100.0k out · $25.00", text)
        self.assertIn("• End-to-end duration: 1h 30m", text)


class SvgTests(unittest.TestCase):
    def test_svg_contains_phases_and_badges(self) -> None:
        data = gather_methodology(_conn(), "C1", "1.0", 100, jira_key="ISSUE-1 <&>")
        svg, width, height = build_svg(data)
        self.assertIn("Fix methodology — ISSUE-1 &lt;&amp;&gt;", svg)  # escaped
        self.assertIn("Plan Review", svg)
        self.assertIn("×2 rounds", svg)
        self.assertGreater(height, 400)
        self.assertEqual(width, 760)

    @unittest.skipUnless(shutil.which("qlmanage"), "qlmanage not available")
    def test_render_png_smoke(self) -> None:
        data = gather_methodology(_conn(), "C1", "1.0", 100, jira_key="ISSUE-1")
        svg, width, height = build_svg(data)
        with tempfile.TemporaryDirectory() as tmp:
            png = render_png(svg, width, height, Path(tmp))
            self.assertTrue(png.is_file())
            self.assertGreater(png.stat().st_size, 5000)


if __name__ == "__main__":
    unittest.main()
