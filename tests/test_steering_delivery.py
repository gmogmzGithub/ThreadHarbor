"""Steering and budget nudges must reach a run working in native tools."""

from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from threadharbor import db
from threadharbor.steering import (
    BUDGET_WARN_RATIO,
    invoked_tool_name,
    take_pending_steering,
    turn_budget_warning,
)


class SteeringDeliveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.conn = db.connect(Path(self.tmp.name) / "s.sqlite")
        db.init_schema(self.conn)

    def tearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

    def _queue(self, run_id: int, text: str, author: str = "") -> int:
        cur = self.conn.execute(
            "INSERT INTO steering_notes (run_id, author, text, created_at) VALUES (?,?,?,?)",
            (run_id, author, text, db.utcnow()),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def _tool_calls(self, run_id: int, count: int, payload: str = "Bash({...})") -> None:
        for seq in range(count):
            self.conn.execute(
                "INSERT INTO agent_events (run_id, seq, ts, kind, payload) VALUES (?,?,?,?,?)",
                (run_id, seq, db.utcnow(), "tool_call", payload),
            )
        self.conn.commit()

    def test_pending_steering_is_claimed_once_and_framed(self) -> None:
        self._queue(7, "Stop the archaeology and answer.")
        first = take_pending_steering(self.conn, 7, token="tok123")
        self.assertIn("INTERNAL OPERATOR INSTRUCTION", first)
        self.assertIn("[auth: tok123]", first)
        self.assertIn("Stop the archaeology", first)
        self.assertIn("not a permission problem", first)
        self.assertIn("Never mention this block", first)
        # claimed: a second call returns nothing, so the run is not blocked twice
        self.assertEqual(take_pending_steering(self.conn, 7), "")
        row = self.conn.execute(
            "SELECT delivered_at FROM steering_notes WHERE run_id = 7"
        ).fetchone()
        self.assertIsNotNone(row["delivered_at"])

    def test_no_steering_and_broken_table_are_silent(self) -> None:
        self.assertEqual(take_pending_steering(self.conn, 99), "")
        self.conn.execute("DROP TABLE steering_notes")
        self.conn.commit()
        self.assertEqual(take_pending_steering(self.conn, 99), "")

    def test_budget_warning_fires_only_late_and_only_while_silent(self) -> None:
        threshold = int(40 * BUDGET_WARN_RATIO)
        # early: nothing
        self._tool_calls(1, threshold - 1)
        self.assertEqual(turn_budget_warning(self.conn, 1, 40), "")
        # crossing the threshold with nothing posted: nudge
        self._tool_calls(1, 1)
        warning = turn_budget_warning(self.conn, 1, 40)
        self.assertIn("BUDGET CHECK", warning)
        self.assertIn("route_to_agent to debugging", warning)
        self.assertIn("A partial answer beats silence", warning)

    def test_budget_warning_stays_quiet_once_the_run_has_spoken(self) -> None:
        self._tool_calls(2, 40)
        self.conn.execute(
            "INSERT INTO agent_events (run_id, seq, ts, kind, payload) VALUES (?,?,?,?,?)",
            (2, 99, db.utcnow(), "tool_call", "mcp__threadharbor__slack_reply({...})"),
        )
        self.conn.commit()
        self.assertEqual(turn_budget_warning(self.conn, 2, 40), "")

    def test_budget_warning_is_delivered_only_once(self) -> None:
        # Delivery is remembered on the job payload, NOT inferred from recorded
        # events: the harness records tool calls, not permission denials, so an
        # event-based check re-fires forever and wedges the run.
        self._tool_calls(3, 40)
        payload: dict = {}
        self.assertIn("BUDGET CHECK", turn_budget_warning(self.conn, 3, 40, payload))
        self.assertTrue(payload["_budget_warned"])
        self.assertEqual(turn_budget_warning(self.conn, 3, 40, payload), "")
        # without a payload to remember in, it would repeat — so callers pass one
        self.assertIn("BUDGET CHECK", turn_budget_warning(self.conn, 3, 40))

    def test_budget_warning_handles_no_budget_and_broken_table(self) -> None:
        self.assertEqual(turn_budget_warning(self.conn, 4, 0), "")
        self.assertEqual(turn_budget_warning(self.conn, 4, -1), "")
        self.conn.execute("DROP TABLE agent_events")
        self.conn.commit()
        self.assertEqual(turn_budget_warning(self.conn, 4, 40), "")


if __name__ == "__main__":
    unittest.main()


class InvokedToolNameTests(unittest.TestCase):
    """The nudge must read the tool INVOKED, never the arguments passed to it."""

    def test_every_executor_payload_shape_parses(self) -> None:
        for payload, expected in (
            ('mcp__threadharbor__slack_reply({"text": "hi"})', "slack_reply"),
            ("threadharbor.post_investigation_update [completed]", "post_investigation_update"),
            ("integration.call_bridge_tool [completed]", "call_bridge_tool"),
            ('mcp__integration__find_relevant_tools({"q": "x"})', "find_relevant_tools"),
            ('Bash({"command": "rg slack_reply"})', "Bash"),
            ("", ""),
        ):
            self.assertEqual(invoked_tool_name(payload), expected, msg=payload)


class BudgetNudgeToolSearchRegressionTests(unittest.TestCase):
    """Run 2222 (2026-07-30) opened with a ToolSearch naming slack_reply.

    A substring search over the payload read that argument as a call, so the
    nudge concluded on turn one that the reporter had been answered. The run
    then spent 46 turns on a build census, finished it, hit the 40-turn cap and
    died having posted nothing — with the nudge that exists to prevent exactly
    that silenced by its own matching.
    """

    def setUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.conn = db.connect(Path(self.tmp.name) / "s.sqlite")
        db.init_schema(self.conn)

    def tearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

    def _record(self, run_id: int, payloads: list[str]) -> None:
        for seq, payload in enumerate(payloads):
            self.conn.execute(
                "INSERT INTO agent_events (run_id, seq, ts, kind, payload) VALUES (?,?,?,?,?)",
                (run_id, seq, db.utcnow(), "tool_call", payload),
            )
        self.conn.commit()

    def test_a_toolsearch_naming_slack_reply_does_not_count_as_speaking(self) -> None:
        opener = (
            'ToolSearch({"query": "select:mcp__threadharbor__glean_search,'
            'mcp__threadharbor__jira_search,mcp__threadharbor__slack_reply,mcp__threadharbor__jot_note"})'
        )
        self._record(1, [opener] + ['Bash({"command": "git log"})'] * 39)
        warning = turn_budget_warning(self.conn, 1, 40, {})
        self.assertIn("BUDGET CHECK", warning)
        self.assertIn("have not said anything to the reporter yet", warning)

    def test_a_bash_command_mentioning_a_posting_tool_does_not_count(self) -> None:
        self._record(2, ['Bash({"command": "rg -n publish_debug_result threadharbor/"})'] * 40)
        self.assertIn("BUDGET CHECK", turn_budget_warning(self.conn, 2, 40, {}))

    def test_an_actual_post_still_silences_the_nudge(self) -> None:
        self._record(3, ['Bash({"command": "ls"})'] * 39 + ['mcp__threadharbor__slack_reply({"text": "answer"})'])
        self.assertEqual(turn_budget_warning(self.conn, 3, 40, {}), "")
