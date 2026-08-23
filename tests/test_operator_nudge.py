"""The operator nudge path: `threadharbor nudge` -> toolbus -> manager -> queued run.

Born 2026-08-03: a direct @ThreadHarbor review ask (run 2368) was misrouted to
"no action" and the thread had NO operator lever short of posting in the
channel as a human. The nudge is that lever — deterministic, role-pinnable,
and delivered on the authenticated steering channel.
"""

from __future__ import annotations

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from threadharbor import db
from threadharbor.bus import Bus
from threadharbor.config import Config, DEFAULT_CONFIG_PATH
from threadharbor.convo import Conversation, get_conversation, insert_conversation
from threadharbor.manager import Job, KNOWN_NUDGE_ROLES
from threadharbor.runtime import Runtime
from threadharbor.toolbus import ToolBus

from .test_manager import ENV, FakeSlack, RecordingManager


class OperatorNudgeManagerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        cfg.state_db = Path(self.tmp.name) / "state.sqlite"
        cfg.sessions_db = Path(self.tmp.name) / "sessions.sqlite"
        self.conn = db.connect(cfg.state_db)
        db.init_schema(self.conn)
        self.bus = ToolBus(Path(self.tmp.name) / "bus.sock")
        self.rt = Runtime(
            cfg=cfg, conn=self.conn, bus=Bus(), slack=FakeSlack(), toolbus=self.bus
        )  # type: ignore[arg-type]
        self.rt.bot_user_id = "U0BOT"
        self.manager = RecordingManager(self.rt)
        insert_conversation(
            self.conn,
            Conversation(
                channel_id="C0ENG", root_ts="200.000", root_text="<@U0BOT> review this",
                user_id="U0REP", current_agent="receptionist",
            ),
        )

    async def asyncTearDown(self) -> None:
        await self.manager.close()
        self.conn.close()
        self.tmp.cleanup()

    async def test_manager_attaches_itself_to_the_toolbus(self) -> None:
        self.assertIs(self.bus.operator, self.manager)

    async def test_nudge_queues_a_followup_with_the_instruction(self) -> None:
        queued: list[Job] = []

        async def fake_enqueue(job: Job):
            queued.append(job)
            return SimpleNamespace(run_id=42)

        with patch.object(self.manager, "_enqueue", side_effect=fake_enqueue):
            result = await self.manager.operator_nudge(
                "C0ENG", "200.000", "Answer the review ask.", role="engineering"
            )
        self.assertIn("Queued run 42", result)
        self.assertEqual(len(queued), 1)
        job = queued[0]
        self.assertEqual(job.kind, "followup")
        self.assertEqual(job.payload["operator_instruction"], "Answer the review ask.")
        self.assertEqual(job.payload["role_override"], "engineering")

    async def test_nudge_rides_the_responder_lane_when_the_lane_is_busy(self) -> None:
        # 2026-08-14: a requested humorous reply would have queued FOURTH —
        # behind a running triage, a queued triage, and a queued debugging
        # build — landing an hour late. Busy lane => responder lane.
        self.conn.execute(
            "INSERT INTO agent_runs (channel_id, root_ts, role, status, job_json, "
            "created_at) VALUES ('C0ENG', '200.000', 'debugging', 'running', "
            "'{\"kind\": \"debugging\", \"payload\": {}}', '2026-08-14T00:00:00+00:00')"
        )
        builder = self.conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        queued: list[Job] = []

        async def fake_enqueue(job: Job):
            queued.append(job)
            return SimpleNamespace(run_id=43)

        with patch.object(self.manager, "_enqueue", side_effect=fake_enqueue):
            result = await self.manager.operator_nudge("C0ENG", "200.000", "reply now")
        self.assertEqual(queued[0].payload["parallel_to_run"], builder)
        self.assertEqual(queued[0].payload["parallel_to_role"], "debugging")
        self.assertIn(f"riding the responder lane beside run {builder}", result)

    async def test_nudge_on_an_idle_lane_stays_on_the_main_lane(self) -> None:
        # Responder-lane runs and consults never count as "busy": a queued
        # nudge (itself parallel) must not chain the next one to it.
        self.conn.execute(
            "INSERT INTO agent_runs (channel_id, root_ts, role, status, job_json, "
            "created_at) VALUES ('C0ENG', '200.000', 'support', 'queued', "
            "'{\"kind\": \"followup\", \"payload\": {\"parallel_to_run\": 7}}', "
            "'2026-08-14T00:00:00+00:00')"
        )
        self.conn.execute(
            "INSERT INTO agent_runs (channel_id, root_ts, role, status, job_json, "
            "created_at) VALUES ('C0ENG', '200.000', 'support', 'succeeded', "
            "'{\"kind\": \"followup\", \"payload\": {}}', '2026-08-14T00:00:00+00:00')"
        )
        queued: list[Job] = []

        async def fake_enqueue(job: Job):
            queued.append(job)
            return SimpleNamespace(run_id=44)

        with patch.object(self.manager, "_enqueue", side_effect=fake_enqueue):
            result = await self.manager.operator_nudge("C0ENG", "200.000", "go")
        self.assertNotIn("parallel_to_run", queued[0].payload)
        self.assertNotIn("responder lane", result)

    async def test_nudge_without_role_uses_the_conversation_default(self) -> None:
        with patch.object(
            self.manager, "_enqueue", AsyncMock(return_value=SimpleNamespace(run_id=7))
        ):
            result = await self.manager.operator_nudge("C0ENG", "200.000", "go")
        self.assertIn("receptionist", result)

    async def test_nudge_rejects_empty_instruction(self) -> None:
        result = await self.manager.operator_nudge("C0ENG", "200.000", "   ")
        self.assertTrue(result.startswith("REJECTED"))

    async def test_nudge_adopts_an_unmapped_thread(self) -> None:
        # 2026-08-06: the example integrations skills-ask thread (ThreadHarbor's own post, no
        # conversation row) could not be nudged at all — REJECTED was the
        # only answer while a user's reply sat dropped. The nudge now
        # verifies the thread on Slack, adopts it, and queues the run.
        self.rt.slack.threads[("C000GENERIC", "900.0")] = [
            {"ts": "900.0", "user": "U0BOT", "text": "which skills help example integrations?"},
            {"ts": "901.0", "user": "U0LEO", "text": "example-runbooks repo"},
        ]
        with patch.object(
            self.manager, "_enqueue", AsyncMock(return_value=SimpleNamespace(run_id=9))
        ):
            result = await self.manager.operator_nudge(
                "C000GENERIC", "900.0", "answer a user"
            )
        self.assertIn("Queued run 9", result)
        conv = get_conversation(self.conn, "C000GENERIC", "900.0")
        self.assertIsNotNone(conv)
        self.assertEqual(conv.kind, "assistant")
        self.assertEqual(conv.current_agent, "assistant")
        self.assertEqual(conv.user_id, "U0BOT")

    async def test_nudge_adopt_kind_follows_the_channel(self) -> None:
        with patch.object(
            self.manager, "_enqueue", AsyncMock(return_value=SimpleNamespace(run_id=1))
        ):
            await self.manager.operator_nudge("C0ENG", "300.0", "go")   # engineering
            await self.manager.operator_nudge("C0NOPE", "2.0", "go")    # untracked
        self.assertEqual(get_conversation(self.conn, "C0ENG", "300.0").kind, "engineering")
        self.assertEqual(get_conversation(self.conn, "C0NOPE", "2.0").kind, "support")

    async def test_nudge_rejects_unreadable_unmapped_thread(self) -> None:
        with patch.object(
            self.rt.slack, "fetch_thread", AsyncMock(side_effect=RuntimeError("down"))
        ):
            result = await self.manager.operator_nudge("C0NOPE", "1.0", "go")
        self.assertTrue(result.startswith("REJECTED"))
        self.assertIn("unreadable", result)

    async def test_nudge_rejects_unknown_role(self) -> None:
        result = await self.manager.operator_nudge("C0ENG", "200.000", "go", role="wizard")
        self.assertTrue(result.startswith("REJECTED"))
        self.assertIn("wizard", result)

    async def test_coding_roles_are_not_nudgeable(self) -> None:
        self.assertNotIn("debugging", KNOWN_NUDGE_ROLES)
        self.assertNotIn("self_improvement", KNOWN_NUDGE_ROLES)

    async def test_role_override_wins_role_resolution(self) -> None:
        job = Job("followup", "C0ENG", "200.000", {"role_override": "engineering"})
        self.assertEqual(self.manager._role_for_job(job), "engineering")


class OperatorNudgeBusTests(unittest.IsolatedAsyncioTestCase):
    async def test_operator_op_without_manager_reports_not_attached(self) -> None:
        with TemporaryDirectory() as tmp:
            bus = ToolBus(Path(tmp) / "bus.sock")
            response = await bus._handle(
                json.dumps({"op": "operator_nudge", "channel_id": "C1", "root_ts": "1.0",
                            "instruction": "x"}).encode()
            )
            self.assertFalse(response["ok"])
            self.assertIn("not attached", response["error"])

    async def test_operator_op_routes_to_the_manager(self) -> None:
        with TemporaryDirectory() as tmp:
            bus = ToolBus(Path(tmp) / "bus.sock")
            calls: list[tuple] = []

            class FakeOperator:
                async def operator_nudge(self, channel_id, root_ts, instruction, role=""):
                    calls.append((channel_id, root_ts, instruction, role))
                    return "Queued run 9 on C1:1.0 (engineering)"

            bus.operator = FakeOperator()
            response = await bus._handle(
                json.dumps({"op": "operator_nudge", "channel_id": "C1", "root_ts": "1.0",
                            "instruction": "do it", "role": "engineering"}).encode()
            )
            self.assertTrue(response["ok"])
            self.assertIn("Queued run 9", response["result"])
            self.assertEqual(calls, [("C1", "1.0", "do it", "engineering")])

    async def test_operator_op_rejection_is_not_ok(self) -> None:
        with TemporaryDirectory() as tmp:
            bus = ToolBus(Path(tmp) / "bus.sock")

            class RefusingOperator:
                async def operator_nudge(self, channel_id, root_ts, instruction, role=""):
                    return "REJECTED: no conversation"

            bus.operator = RefusingOperator()
            response = await bus._handle(
                json.dumps({"op": "operator_nudge", "channel_id": "C1", "root_ts": "1.0",
                            "instruction": "x"}).encode()
            )
            self.assertFalse(response["ok"])

    async def test_run_ops_still_flow_after_the_dispatcher_split(self) -> None:
        with TemporaryDirectory() as tmp:
            bus = ToolBus(Path(tmp) / "bus.sock")
            bad = await bus._handle(b"not json")
            self.assertFalse(bad["ok"])
            unknown = await bus._handle(json.dumps({"op": "list", "token": "zzz"}).encode())
            self.assertFalse(unknown["ok"])
            self.assertIn("token", unknown["error"])


if __name__ == "__main__":
    unittest.main()
