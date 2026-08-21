"""Responder fast lane: mentions get answered WHILE a long build runs.

2026-08-12 (ISSUE-427 thread): the maintainer @mentioned ThreadHarbor mid-build with a
question; the parallel responder was dispatched within seconds — and sat
queued for half an hour behind the debugging run, because job execution was
strictly serial per conversation. The thread showed "Working on a fix..."
while the human's question aged. Responder jobs (payload.parallel_to_run)
now ride their own per-conversation lane, concurrent with the main lane and
serial within themselves.
"""

from __future__ import annotations

import asyncio
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from threadharbor import db
from threadharbor import events as ev
from threadharbor.bus import Bus
from threadharbor.config import Config, DEFAULT_CONFIG_PATH
from threadharbor.convo import Conversation, insert_conversation
from threadharbor.manager import AgentManager, Job
from threadharbor.runtime import Runtime

from .test_manager import BOT, ENV, FakeSlack

HELP = "C000HELP"
ROOT = "100.0"


class BlockingManager(AgentManager):
    """Executes jobs for real queue-wise, but each blocks on a per-kind gate."""

    def __init__(self, rt: Runtime) -> None:
        super().__init__(rt)
        self.started: list[str] = []
        self.gates: dict[str, asyncio.Event] = {}

    def gate(self, kind: str) -> asyncio.Event:
        return self.gates.setdefault(kind, asyncio.Event())

    async def _execute_job(self, job: Job, recorder) -> None:
        recorder.started()
        self.started.append(job.kind)
        await self.gate(job.kind).wait()
        job.payload["_replied_this_run"] = True  # keep the delivery guard quiet
        recorder.finished("succeeded", final_output="stub")


async def _eventually(predicate, timeout: float = 2.0) -> bool:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.01)
    return predicate()


def _mention(ts: str, text: str = "is there a workaround?") -> ev.Inbound:
    return ev.Inbound.from_slack_event({
        "type": "message", "channel": HELP, "ts": ts, "thread_ts": ROOT,
        "user": "U0OWNER", "text": f"<@{BOT}> {text}",
    })


class ResponderLaneTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        cfg.state_db = Path(self.tmp.name) / "state.sqlite"
        cfg.sessions_db = Path(self.tmp.name) / "sessions.sqlite"
        cfg.local_dir = Path(self.tmp.name)
        cfg.worktrees_dir = Path(self.tmp.name) / "worktrees"
        self.conn = db.connect(cfg.state_db)
        db.init_schema(self.conn)
        self.slack = FakeSlack()
        self.rt = Runtime(cfg=cfg, conn=self.conn, bus=Bus(), slack=self.slack)  # type: ignore[arg-type]
        self.rt.bot_user_id = BOT
        self.manager = BlockingManager(self.rt)
        self.conv = insert_conversation(self.conn, Conversation(
            channel_id=HELP, root_ts=ROOT, root_text="sourcegraph dies every 10 min",
            user_id="U0MYAO", kind="support", status="active", current_agent="support",
        ))

    async def asyncTearDown(self) -> None:
        for gate in self.manager.gates.values():
            gate.set()
        # Let released jobs finish recording before the DB goes away — a
        # worker mid-cancellation writing to a closed connection is noise.
        await asyncio.sleep(0.05)
        await self.manager.close()
        self.conn.close()
        self.tmp.cleanup()

    async def _start_build(self) -> None:
        await self.manager._enqueue(Job("debugging", HELP, ROOT, {}))
        self.assertTrue(await _eventually(lambda: "debugging" in self.manager.started))

    async def test_mention_is_answered_while_the_build_still_runs(self) -> None:
        await self._start_build()
        await self.manager.handle_followup(_mention("101.0"), self.conv)
        # The responder must EXECUTE concurrently — not sit queued behind the
        # blocked debugging run (the half-hour "Working on a fix..." silence).
        self.assertTrue(await _eventually(lambda: "followup" in self.manager.started))
        self.assertIn("debugging", self.manager.started)  # build still live
        # The busy build got the FYI steering note, addressed to IT.
        note = self.conn.execute(
            "SELECT run_id, text FROM steering_notes ORDER BY id LIMIT 1"
        ).fetchone()
        self.assertIsNotNone(note)
        self.assertIn("parallel responder run is handling", note["text"])
        builder_run = self.conn.execute(
            "SELECT id FROM agent_runs WHERE role='debugging'").fetchone()["id"]
        self.assertEqual(note["run_id"], builder_run)

    async def test_burst_mentions_coalesce_on_the_responder_lane(self) -> None:
        await self._start_build()
        await self.manager.handle_followup(_mention("101.0"), self.conv)
        self.assertTrue(await _eventually(lambda: "followup" in self.manager.started))
        # Second mention while responder 1 RUNS: dispatches responder 2, which
        # queues on the responder lane (serial within the lane).
        await self.manager.handle_followup(_mention("102.0", "also, memory?"), self.conv)
        self.assertTrue(await _eventually(
            lambda: any(q.qsize() == 1 for k, q in self.manager._queues.items()
                        if k.endswith(":responder"))))
        # Third mention while responder 2 is QUEUED: handed to it as steering,
        # not dispatched as a third run.
        await self.manager.handle_followup(_mention("103.0", "and orbstack?"), self.conv)
        self.assertEqual(self.manager.started.count("followup"), 1)  # only #1 running
        builder_run = self.conn.execute(
            "SELECT id FROM agent_runs WHERE role='debugging'").fetchone()["id"]
        # Mention #3 produced exactly two notes, each by design: the FYI to
        # the busy builder, and the handover to the QUEUED responder.
        handed = self.conn.execute(
            "SELECT COUNT(*) FROM steering_notes WHERE text LIKE '%and orbstack%' "
            "AND run_id != ?", (builder_run,)
        ).fetchone()[0]
        self.assertEqual(handed, 1)
        # Steering for the busy BUILD kept targeting the builder, never a
        # responder (a stop order must bind the build).
        fyi_targets = {row["run_id"] for row in self.conn.execute(
            "SELECT run_id FROM steering_notes WHERE text LIKE '%parallel responder%'")}
        self.assertEqual(fyi_targets, {builder_run})
        # Release: responder 1 finishes, responder 2 then runs on the lane.
        self.manager.gate("followup").set()
        self.assertTrue(await _eventually(
            lambda: self.manager.started.count("followup") == 2))


class ConversationalSteerTests(ResponderLaneTests):
    """A running CONVERSATIONAL run never gets a parallel voice beside it.

    2026-08-17, Joe's thread: a responder apologized for a double post WHILE
    the main-lane run posted the same conclusion again, ten seconds apart.
    Mentions during a conversational run now steer it (actionable, not FYI)
    and queue a SERIALIZED safety-net followup on the main lane.
    """

    async def _start_conversational(self) -> None:
        await self.manager._enqueue(Job("followup", HELP, ROOT, {}))
        self.assertTrue(await _eventually(lambda: "followup" in self.manager.started))

    async def test_mention_during_conversational_run_stays_on_the_main_lane(self) -> None:
        await self._start_conversational()
        await self.manager.handle_followup(_mention("201.0"), self.conv)
        # No responder lane, no parallel payload — the safety-net followup
        # queues on the MAIN lane behind the running reply.
        self.assertFalse(
            any(k.endswith(":responder") for k in self.manager._queues)
        )
        queued = self.manager._queued_run_id(self.conv.key, "followup")
        self.assertIsNotNone(queued)
        row = self.conn.execute(
            "SELECT job_json FROM agent_runs WHERE id = ?", (queued,)
        ).fetchone()
        self.assertNotIn("parallel_to_run", row["job_json"])
        # The running run's steering note is ACTIONABLE — never the FYI
        # "a parallel responder is handling it" framing (nothing is).
        note = self.conn.execute(
            "SELECT text FROM steering_notes ORDER BY id LIMIT 1"
        ).fetchone()
        self.assertIsNotNone(note)
        self.assertNotIn("parallel responder", note["text"])
        self.assertIn("is there a workaround?", note["text"])

    async def test_build_runs_still_get_the_parallel_responder(self) -> None:
        await self._start_build()
        await self.manager.handle_followup(_mention("202.0"), self.conv)
        self.assertTrue(await _eventually(lambda: "followup" in self.manager.started))
        note = self.conn.execute(
            "SELECT text FROM steering_notes ORDER BY id LIMIT 1"
        ).fetchone()
        self.assertIn("parallel responder run is handling", note["text"])


if __name__ == "__main__":
    unittest.main()
