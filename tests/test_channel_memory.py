"""Engineering-channel activity memory: prime once, observe live, digest everywhere."""

from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from threadharbor import channel_memory, db
from threadharbor.bus import Bus
from threadharbor.config import Config, DEFAULT_CONFIG_PATH
from threadharbor.convo import Conversation, insert_conversation
from threadharbor.manager import AgentManager, Job
from threadharbor.runs import RunRecorder
from threadharbor.runtime import Runtime

from .test_manager import ALWAYS, ENV, FakeSlack
from .test_manager_coverage import FakeResult, _make_rt

ENG = "C0ENG"


def _rt(tmp: str) -> Runtime:
    cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
    cfg.state_db = Path(tmp) / "state.sqlite"
    cfg.sessions_db = Path(tmp) / "sessions.sqlite"
    cfg.local_dir = Path(tmp) / "local"
    cfg.local_dir.mkdir(parents=True, exist_ok=True)
    conn = db.connect(cfg.state_db)
    db.init_schema(conn)
    rt = Runtime(cfg=cfg, conn=conn, bus=Bus(), slack=FakeSlack())  # type: ignore[arg-type]
    return rt


class ObserveTests(unittest.TestCase):
    def test_root_reply_refs_and_prune(self) -> None:
        with TemporaryDirectory() as tmp:
            rt = _rt(tmp)
            import time as _time

            root = f"{_time.time() - 60:.6f}"
            reply = f"{_time.time() - 30:.6f}"
            channel_memory.observe(
                rt, channel_id=ENG, ts=root, thread_ts=None, author="U0DION",
                text="Investigation: ISSUE-200 MCP auth resets after updates",
            )
            channel_memory.observe(
                rt, channel_id=ENG, ts=reply, thread_ts=root, author="U0BOT",
                text="MR !121 open, pipeline green — see merge_requests/121",
            )
            state = channel_memory._load_state(rt.conn)
            entry = state["threads"][root]
            self.assertEqual(entry["author"], "U0DION")
            self.assertIn("ISSUE-200", entry["jira"])
            self.assertIn("!121", entry["mrs"])
            self.assertEqual(entry["replies"], 1)
            self.assertEqual(entry["participants"], ["U0DION", "U0BOT"])
            self.assertEqual(state["last_ts"], float(reply))
            digest = channel_memory.current_digest(rt)
            self.assertIn("ISSUE-200", digest)
            self.assertIn(f"thread {root}", digest)
            # Digest file written for humans.
            self.assertTrue((rt.cfg.local_dir / "memory" / "engineering-activity.md").is_file())
            rt.conn.close()

    def test_non_engineering_channel_ignored(self) -> None:
        with TemporaryDirectory() as tmp:
            rt = _rt(tmp)
            channel_memory.observe(
                rt, channel_id="C0HELP", ts="1.0", thread_ts=None, author="U1", text="hi",
            )
            self.assertEqual(channel_memory._load_state(rt.conn)["threads"], {})
            rt.conn.close()

    def test_old_threads_pruned(self) -> None:
        with TemporaryDirectory() as tmp:
            rt = _rt(tmp)
            channel_memory.observe(
                rt, channel_id=ENG, ts="100.0", thread_ts=None, author="U1", text="ancient",
            )
            state = channel_memory._load_state(rt.conn)
            self.assertEqual(state["threads"], {})  # ts=100 is decades past retention
            rt.conn.close()

    def test_digest_empty_and_truncation(self) -> None:
        self.assertIn("no recent", channel_memory.digest({"threads": {}}))
        import time as _time

        now = _time.time()
        big = {
            "threads": {
                f"{now - i}": {
                    "author": "U1", "gist": "x" * 100, "jira": [], "mrs": [],
                    "participants": [], "replies": 0, "last_ts": now - i,
                }
                for i in range(60)
            }
        }
        text = channel_memory.digest(big)
        self.assertLessEqual(len(text), channel_memory.DIGEST_MAX_CHARS + 40)


class EdgeCaseTests(unittest.IsolatedAsyncioTestCase):
    async def test_corrupt_state_and_bad_ts_and_write_failure(self) -> None:
        with TemporaryDirectory() as tmp:
            rt = _rt(tmp)
            from threadharbor.db import set_state

            set_state(rt.conn, channel_memory.STATE_KEY, "{not json")
            self.assertEqual(channel_memory._load_state(rt.conn)["threads"], {})
            import time as _time

            root = f"{_time.time():.6f}"
            channel_memory.observe(
                rt, channel_id=ENG, ts=root, thread_ts=None, author="U1", text="hello ISSUE-1",
            )
            # A reply with an unparseable ts folds in without advancing time.
            channel_memory._apply_message(
                channel_memory._load_state(rt.conn), root_ts=root, ts="not-a-ts",
                author="U2", text="reply", is_root=False,
            )
            # Digest file write failure is swallowed (local_dir path occupied by a file).
            blocker = Path(tmp) / "blocked"
            blocker.write_text("x")
            rt.cfg.local_dir = blocker / "sub"
            channel_memory.observe(
                rt, channel_id=ENG, ts=f"{_time.time():.6f}", thread_ts=None,
                author="U1", text="more",
            )
            rt.conn.close()

    async def test_tool_reads_digest(self) -> None:
        import json as _json

        from agents.tool_context import ToolContext

        from threadharbor.convo import Conversation, insert_conversation
        from threadharbor.runs import RunRecorder
        from threadharbor.tools import ToolCtx
        from threadharbor.tools.slack_tools import read_engineering_activity

        with TemporaryDirectory() as tmp:
            rt = _rt(tmp)
            import time as _time

            channel_memory.observe(
                rt, channel_id=ENG, ts=f"{_time.time():.6f}", thread_ts=None,
                author="U0DION", text="Investigation: ISSUE-201 hang",
            )
            conv = insert_conversation(rt.conn, Conversation(
                channel_id="C0HELP", root_ts="1.0", root_text="hi",
            ))
            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id="C0HELP", root_ts="1.0",
                role="triage", model="t", job={}, input_summary="t",
            )
            ctx = ToolCtx(rt=rt, conv=conv, recorder=recorder, run_id=recorder.run_id)
            wrapper = ToolContext(context=ctx, tool_name=read_engineering_activity.name,
                                  tool_call_id="t1", tool_arguments="{}")
            result = await read_engineering_activity.on_invoke_tool(wrapper, "{}")
            self.assertIn("ISSUE-201", result)
            rt.conn.close()


class UntrackedChannelIntakeTests(unittest.IsolatedAsyncioTestCase):
    async def test_untracked_channel_message_keeps_its_dedupe_slot(self) -> None:
        from threadharbor.events import Inbound
        from threadharbor.manager import IntakeService

        from .test_manager import RecordingManager

        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            manager = RecordingManager(rt)
            intake = IntakeService(rt, manager)
            inbound = Inbound.from_slack_event(
                {"type": "message", "channel": "C0NOTTRACKED", "ts": "5.0",
                 "text": "hi <@U0BOT>", "user": "U1"}
            )
            await intake.handle(inbound)
            # Ignored without consuming the dedupe slot: once the channel is
            # tracked, the bootstrap sweep can still replay this message.
            seen = rt.conn.execute(
                "SELECT COUNT(*) FROM messages_seen WHERE channel_id = 'C0NOTTRACKED'"
            ).fetchone()[0]
            self.assertEqual(seen, 0)
            self.assertEqual(manager.executed, [])
            await manager.close()
            rt.conn.close()


class ObserveFailureIsSwallowedTests(unittest.IsolatedAsyncioTestCase):
    async def test_intake_survives_observe_crash(self) -> None:
        from threadharbor.events import Inbound
        from threadharbor.manager import IntakeService

        from .test_manager import RecordingManager

        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            manager = RecordingManager(rt)
            intake = IntakeService(rt, manager)
            inbound = Inbound.from_slack_event(
                {"type": "message", "channel": ENG, "ts": "9.0", "text": "hi", "user": "U1"}
            )
            with patch("threadharbor.channel_memory.observe", side_effect=RuntimeError("memory broke")):
                await intake.handle(inbound)  # must not raise
            await manager.close()
            rt.conn.close()


class PrimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_prime_indexes_history_and_replies(self) -> None:
        with TemporaryDirectory() as tmp:
            rt = _rt(tmp)
            import time as _time

            now = _time.time()

            async def fake_history(channel, *, oldest=None, limit=200):
                return [
                    {"ts": f"{now - 100:.6f}", "user": "U0DION",
                     "text": "Investigation: ISSUE-201 chats hang", "reply_count": 2},
                    {"ts": f"{now - 50:.6f}", "user": "U0OLE", "text": "merge !124 please"},
                ]

            async def fake_thread(channel, root_ts):
                return [
                    {"ts": root_ts, "user": "U0DION", "text": "root"},
                    {"ts": f"{now - 90:.6f}", "user": "U0BOT", "text": "plan approved ISSUE-201"},
                    {"ts": f"{now - 80:.6f}", "user": "U0JOE", "text": "thanks"},
                ]

            rt.slack.fetch_history = fake_history  # type: ignore[attr-defined]
            rt.slack.fetch_thread = fake_thread  # type: ignore[attr-defined]
            primed = await channel_memory.prime(rt)
            self.assertEqual(primed, 2)
            state = channel_memory._load_state(rt.conn)
            roots = list(state["threads"])
            self.assertEqual(len(roots), 2)
            deep = state["threads"][f"{now - 100:.6f}"]
            self.assertEqual(deep["replies"], 2)
            self.assertIn("ISSUE-201", deep["jira"])
            # Second prime is a no-op once state exists.
            self.assertEqual(await channel_memory.prime(rt), 0)
            rt.conn.close()

    async def test_prime_reply_fetch_error_and_empty_channel(self) -> None:
        with TemporaryDirectory() as tmp:
            rt = _rt(tmp)
            import time as _time

            now = _time.time()

            async def history_with_broken_thread(channel, *, oldest=None, limit=200):
                return [{"ts": f"{now - 10:.6f}", "user": "U1", "text": "root", "reply_count": 3}]

            async def broken_thread(channel, root_ts):
                raise RuntimeError("thread gone")

            rt.slack.fetch_history = history_with_broken_thread  # type: ignore[attr-defined]
            rt.slack.fetch_thread = broken_thread  # type: ignore[attr-defined]
            self.assertEqual(await channel_memory.prime(rt), 1)  # root still indexed
            rt.conn.close()
        with TemporaryDirectory() as tmp:
            rt = _rt(tmp)

            async def empty_history(channel, *, oldest=None, limit=200):
                return []

            rt.slack.fetch_history = empty_history  # type: ignore[attr-defined]
            self.assertEqual(await channel_memory.prime(rt), 0)
            # Primed-but-empty still stamps the watermark so priming won't rerun.
            state = channel_memory._load_state(rt.conn)
            self.assertGreater(float(state["last_ts"]), 0)
            self.assertEqual(await channel_memory.prime(rt), 0)
            rt.conn.close()

    async def test_prime_skips_rootless_messages(self) -> None:
        with TemporaryDirectory() as tmp:
            rt = _rt(tmp)
            import time as _time

            async def history(channel, *, oldest=None, limit=200):
                return [
                    {"text": "no ts at all"},
                    {"ts": f"{_time.time():.6f}", "user": "U1", "text": "real"},
                ]

            rt.slack.fetch_history = history  # type: ignore[attr-defined]
            self.assertEqual(await channel_memory.prime(rt), 1)
            rt.conn.close()

    async def test_catchup_priming_logs_thread_count(self) -> None:
        from threadharbor.manager import IntakeService

        from .test_manager import RecordingManager

        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            rt.cfg.bootstrap_window_seconds = 0
            import time as _time

            now = _time.time()

            async def history(channel, *, oldest=None, limit=200):
                if channel == ENG:
                    return [{"ts": f"{now - 5:.6f}", "user": "U0DION", "text": "ISSUE-1 investigation"}]
                return []

            slack.fetch_history = history  # type: ignore[method-assign]
            manager = RecordingManager(rt)
            intake = IntakeService(rt, manager)
            with self.assertLogs("threadharbor.manager", level="INFO") as logs:
                await intake.catch_up()
            self.assertTrue(any("primed engineering activity memory" in line for line in logs.output))
            await manager.close()
            rt.conn.close()

    async def test_prime_without_channel_or_on_error(self) -> None:
        with TemporaryDirectory() as tmp:
            rt = _rt(tmp)
            rt.cfg.engineering_channel_id = ""
            self.assertEqual(await channel_memory.prime(rt), 0)
            rt.cfg.engineering_channel_id = ENG

            async def boom(channel, *, oldest=None, limit=200):
                raise RuntimeError("slack down")

            rt.slack.fetch_history = boom  # type: ignore[attr-defined]
            self.assertEqual(await channel_memory.prime(rt), 0)
            rt.conn.close()


class DigestInjectionTests(unittest.IsolatedAsyncioTestCase):
    async def test_non_engineering_followup_gets_digest(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            import time as _time

            channel_memory.observe(
                rt, channel_id=ENG, ts=f"{_time.time():.6f}", thread_ts=None,
                author="U0DION", text="Investigation: ISSUE-201 chats hang — fix in flight",
            )
            insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="1.0", root_text="my chats hang too",
                status="active", current_agent="support",
            ))
            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="1.0",
                role="support", model="stub", job={"kind": "followup"}, input_summary="t",
            )
            captured: dict = {}

            async def backend(job, role, conv, toolctx, recorder, input_text, session_suffix):
                captured["input"] = input_text
                return FakeResult()

            with patch.object(mgr, "_execute_backend", side_effect=backend):
                await mgr._execute_job(
                    Job("followup", ALWAYS, "1.0",
                        {"reply_ts": "2.0", "reply_user": "U1", "reply_text": "still broken"}),
                    recorder,
                )
            self.assertIn("Recent #ISSUE-core-dev (engineering) activity", captured["input"])
            self.assertIn("ISSUE-201", captured["input"])
            await mgr.close()
            rt.conn.close()

    async def test_engineering_channel_runs_skip_injection(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            import time as _time

            channel_memory.observe(
                rt, channel_id=ENG, ts=f"{_time.time():.6f}", thread_ts=None,
                author="U0DION", text="Investigation: ISSUE-201",
            )
            insert_conversation(rt.conn, Conversation(
                channel_id=ENG, root_ts="1.0", root_text="engineering ask",
                status="active", current_agent="engineering",
            ))
            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ENG, root_ts="1.0",
                role="engineering", model="stub", job={"kind": "followup"}, input_summary="t",
            )
            captured: dict = {}

            async def backend(job, role, conv, toolctx, recorder, input_text, session_suffix):
                captured["input"] = input_text
                return FakeResult()

            with patch.object(mgr, "_execute_backend", side_effect=backend):
                await mgr._execute_job(
                    Job("followup", ENG, "1.0",
                        {"reply_ts": "2.0", "reply_user": "U1", "reply_text": "go"}),
                    recorder,
                )
            self.assertNotIn("Recent #ISSUE-core-dev", captured["input"])
            await mgr.close()
            rt.conn.close()


if __name__ == "__main__":
    unittest.main()
