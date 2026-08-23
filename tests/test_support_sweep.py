"""Scheduled support sweep: scheduler ticks, digest builder, and sweep tools."""

from __future__ import annotations

import asyncio
import json
import unittest
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from threadharbor import db
from threadharbor.bus import Bus
from threadharbor.config import Config, DEFAULT_CONFIG_PATH, ROLE_SUPPORT_SWEEP, ScheduledTask
from threadharbor.convo import Conversation, get_conversation, insert_conversation
from threadharbor.db import get_state, set_state
from threadharbor.manager import AgentManager, IntakeService, Job
from threadharbor.runs import RunRecorder
from threadharbor.runtime import Runtime
from threadharbor.tools import ToolCtx
from threadharbor.tools.sweep_tools import post_sweep_nudge, post_sweep_summary

from .test_manager import BOT, ENV, FakeSlack, RecordingManager

ET = ZoneInfo("America/New_York")
TASK = ScheduledTask(name="daily-support-sweep", kind="support_sweep",
                     channel_id="C0HELP", hour=2)


def _make_rt(tmp: str):
    cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
    cfg.state_db = Path(tmp) / "state.sqlite"
    cfg.sessions_db = Path(tmp) / "sessions.sqlite"
    cfg.local_dir = Path(tmp)
    cfg.worktrees_dir = Path(tmp) / "worktrees"
    conn = db.connect(cfg.state_db)
    db.init_schema(conn)
    slack = FakeSlack()
    rt = Runtime(cfg=cfg, conn=conn, bus=Bus(), slack=slack)  # type: ignore[arg-type]
    rt.bot_user_id = BOT
    return rt, slack, cfg


class SchedulerTickTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.rt, self.slack, self.cfg = _make_rt(self.tmp.name)
        self.manager = AgentManager(self.rt)
        self.fired: list = []

        async def fake_fire(task):
            self.fired.append(task.name)

        self._fire_patch = patch.object(self.manager, "_fire_scheduled_task",
                                        side_effect=fake_fire)
        self._fire_patch.start()

    async def asyncTearDown(self) -> None:
        self._fire_patch.stop()
        await self.manager.close()
        self.rt.conn.close()
        self.tmp.cleanup()

    async def test_fires_at_time_and_only_once_per_day(self) -> None:
        now = datetime(2026, 7, 22, 2, 3, tzinfo=ET)
        self.assertTrue(await self.manager._scheduled_task_tick(TASK, now))
        self.assertEqual(get_state(self.rt.conn, "sched:daily-support-sweep:last_fired"),
                         "2026-07-22")
        # Same day, later tick: no double fire.
        later = datetime(2026, 7, 22, 9, 0, tzinfo=ET)
        self.assertFalse(await self.manager._scheduled_task_tick(TASK, later))
        self.assertEqual(self.fired, ["daily-support-sweep"])

    async def test_does_not_fire_before_time(self) -> None:
        now = datetime(2026, 7, 22, 1, 59, tzinfo=ET)
        self.assertFalse(await self.manager._scheduled_task_tick(TASK, now))
        self.assertEqual(self.fired, [])

    async def test_missed_run_fires_within_grace_only(self) -> None:
        # Startup at 9:59am: within the 8h grace window -> late fire.
        late = datetime(2026, 7, 22, 9, 59, tzinfo=ET)
        self.assertTrue(await self.manager._scheduled_task_tick(TASK, late))
        # Next day startup at 11am: past grace -> skipped.
        too_late = datetime(2026, 7, 23, 10, 1, tzinfo=ET)
        self.assertFalse(await self.manager._scheduled_task_tick(TASK, too_late))
        self.assertEqual(self.fired, ["daily-support-sweep"])

    async def test_force_flag_fires_and_clears(self) -> None:
        set_state(self.rt.conn, "sched:daily-support-sweep:force", "1")
        now = datetime(2026, 7, 22, 23, 0, tzinfo=ET)  # far from schedule
        self.assertTrue(await self.manager._scheduled_task_tick(TASK, now))
        self.assertEqual(get_state(self.rt.conn, "sched:daily-support-sweep:force"), "0")

    async def test_start_scheduled_tasks_spawns_and_dedupes(self) -> None:
        self.rt.cfg.scheduled_tasks = (TASK,)
        self.manager.start_scheduled_tasks()
        first = self.manager._scheduled_task_loops["daily-support-sweep"]
        self.manager.start_scheduled_tasks()
        self.assertIs(self.manager._scheduled_task_loops["daily-support-sweep"], first)
        first.cancel()


class FireScheduledTaskTests(unittest.IsolatedAsyncioTestCase):
    async def test_fire_creates_conversation_and_enqueues(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            manager = AgentManager(rt)
            with patch.object(manager, "_enqueue", new_callable=AsyncMock) as enq:
                await manager._fire_scheduled_task(TASK)
                await manager._fire_scheduled_task(TASK)  # same day: conv reused
            self.assertEqual(enq.await_count, 2)
            job = enq.await_args[0][0]
            self.assertEqual(job.kind, "support_sweep")
            self.assertEqual(job.payload["scheduled_task"], "daily-support-sweep")
            conv = get_conversation(rt.conn, "C0HELP", job.root_ts)
            self.assertIsNotNone(conv)
            self.assertEqual(conv.current_agent, ROLE_SUPPORT_SWEEP)
            await manager.close()
            rt.conn.close()


class SweepDigestTests(unittest.IsolatedAsyncioTestCase):
    async def test_digest_facts(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            manager = AgentManager(rt)
            import time as _time
            fresh = _time.time() - 3600
            root = f"{fresh:.6f}"
            conv = insert_conversation(rt.conn, Conversation(
                channel_id="C0HELP", root_ts=root, root_text="my thing broke",
                user_id="U0REP", title="broken thing", permalink="https://x/p1",
            ))
            slack.threads[("C0HELP", root)] = [
                {"ts": root, "user": "U0REP", "text": "my thing broke"},
                {"ts": str(float(root) + 10), "user": BOT,
                 "text": "try restarting OrbStack",
                 "reactions": [{"name": "yes1", "users": ["U0REP"], "count": 1}]},
            ]
            rt.conn.execute(
                "INSERT INTO sweep_nudges (channel_id, root_ts, asked_ts, created_at) "
                "VALUES ('C0HELP', ?, '2026-07-21T06:00:00+00:00', '2026-07-21T06:00:00+00:00')",
                (root,),
            )
            rt.conn.execute(
                "INSERT INTO jira_intake (channel_id, root_ts, jira_issue_key, action, issue_type, created_at, updated_at) "
                "VALUES ('C0HELP', ?, 'ISSUE-999', 'created', 'Bug', '2026-07-21T06:00:00+00:00', '2026-07-21T06:00:00+00:00')",
                (root,),
            )
            rt.conn.commit()
            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id="C0HELP", root_ts="sweep:2026-07-22",
                role=ROLE_SUPPORT_SWEEP, model="stub", job={}, input_summary="t",
            )
            job = Job("support_sweep", "C0HELP", "sweep:2026-07-22",
                      {"sweep_channel_id": "C0HELP"})
            digest = await manager._prepare_support_sweep(job, conv, recorder)
            self.assertIn("broken thing", digest)
            self.assertIn("last message by: THREADHARBOR", digest)
            self.assertIn(":yes1: on ThreadHarbor's", digest)
            self.assertIn("2026-07-21T06:00:00+00:00", digest)  # prior nudge listed
            self.assertIn("ISSUE-999", digest)
            self.assertIn("<@U0REP>", digest)
            await manager.close()
            rt.conn.close()

    async def test_digest_empty_window(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            manager = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id="C0HELP", root_ts="sweep:2026-07-22", root_text="sweep",
            ))
            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id="C0HELP", root_ts="sweep:2026-07-22",
                role=ROLE_SUPPORT_SWEEP, model="stub", job={}, input_summary="t",
            )
            job = Job("support_sweep", "C0HELP", "sweep:2026-07-22", {})
            digest = await manager._prepare_support_sweep(job, conv, recorder)
            self.assertIn("no threads in the window", digest)
            await manager.close()
            rt.conn.close()

    async def test_digest_survives_thread_fetch_failure(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            manager = AgentManager(rt)
            import time as _time
            root = f"{_time.time() - 60:.6f}"
            conv = insert_conversation(rt.conn, Conversation(
                channel_id="C0HELP", root_ts=root, root_text="x", user_id="U0REP",
            ))
            async def boom(channel, root_ts):
                raise RuntimeError("slack down")
            slack.fetch_thread = boom
            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id="C0HELP", root_ts="sweep:x",
                role=ROLE_SUPPORT_SWEEP, model="stub", job={}, input_summary="t",
            )
            job = Job("support_sweep", "C0HELP", "sweep:x", {})
            digest = await manager._prepare_support_sweep(job, conv, recorder)
            self.assertIn("no threads in the window", digest)
            await manager.close()
            rt.conn.close()

    async def test_deleted_thread_is_skipped_without_an_error_log(self) -> None:
        # A thread Slack no longer has is benign: skip it at debug level. Two
        # long-deleted threads used to log a full ERROR + traceback on every
        # nightly sweep, which is the noise that hides real failures.
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            manager = AgentManager(rt)
            import time as _time
            root = f"{_time.time() - 60:.6f}"
            conv = insert_conversation(rt.conn, Conversation(
                channel_id="C0HELP", root_ts=root, root_text="x", user_id="U0REP",
            ))

            async def gone(channel, root_ts):
                raise RuntimeError(
                    "The server responded with: {'ok': False, 'error': 'thread_not_found'}"
                )
            slack.fetch_thread = gone
            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id="C0HELP", root_ts="sweep:x",
                role=ROLE_SUPPORT_SWEEP, model="stub", job={}, input_summary="t",
            )
            job = Job("support_sweep", "C0HELP", "sweep:x", {})
            with self.assertLogs("threadharbor.manager", level="DEBUG") as logs:
                digest = await manager._prepare_support_sweep(job, conv, recorder)
            self.assertIn("no threads in the window", digest)
            joined = "\n".join(logs.output)
            self.assertIn("is gone, skipping", joined)
            self.assertNotIn("ERROR", joined)  # never an incident-level log
            await manager.close()
            rt.conn.close()


class SweepToolTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.rt, self.slack, self.cfg = _make_rt(self.tmp.name)
        self.conv = insert_conversation(self.rt.conn, Conversation(
            channel_id="C0HELP", root_ts="sweep:2026-07-22", root_text="sweep",
        ))

    async def asyncTearDown(self) -> None:
        self.rt.conn.close()
        self.tmp.cleanup()

    def _toolctx(self, payload=None) -> ToolCtx:
        recorder = RunRecorder.create(
            self.rt.conn, self.rt.bus, channel_id="C0HELP", root_ts="sweep:2026-07-22",
            role=ROLE_SUPPORT_SWEEP, model="stub", job={}, input_summary="t",
        )
        return ToolCtx(rt=self.rt, conv=self.conv, recorder=recorder,
                       run_id=recorder.run_id, job_payload=payload or {})

    async def _invoke(self, tool, ctx, **kwargs):
        from agents.tool_context import ToolContext
        payload = json.dumps(kwargs)
        wrapper = ToolContext(context=ctx, tool_name=tool.name,
                              tool_call_id="t1", tool_arguments=payload)
        return await tool.on_invoke_tool(wrapper, payload)

    async def test_nudge_posts_to_target_thread_and_records(self) -> None:
        ctx = self._toolctx()
        result = await self._invoke(post_sweep_nudge, ctx,
                                    root_ts="1784600000.000100",
                                    text="<@U1> still stuck, or all good?")
        self.assertIn("Nudge posted", result)
        post = self.slack.posted[-1]
        self.assertEqual(post["channel"], "C0HELP")
        self.assertEqual(post["thread_ts"], "1784600000.000100")
        row = self.rt.conn.execute("SELECT COUNT(*) n FROM sweep_nudges").fetchone()
        self.assertEqual(row["n"], 1)

    async def test_nudge_refuses_within_cooldown(self) -> None:
        ctx = self._toolctx()
        await self._invoke(post_sweep_nudge, ctx,
                           root_ts="1784600000.000100", text="<@U1> ping")
        posted_before = len(self.slack.posted)
        again = await self._invoke(post_sweep_nudge, ctx,
                                   root_ts="1784600000.000100", text="<@U1> ping2")
        self.assertIn("REJECTED", again)
        self.assertIn("already nudged", again)
        self.assertEqual(len(self.slack.posted), posted_before)

    async def test_nudge_rejects_bad_ts_and_empty_text(self) -> None:
        ctx = self._toolctx()
        bad = await self._invoke(post_sweep_nudge, ctx,
                                 root_ts="sweep:2026-07-22", text="hi")
        self.assertIn("not a Slack thread timestamp", bad)
        empty = await self._invoke(post_sweep_nudge, ctx,
                                   root_ts="1784600000.000100", text="   ")
        self.assertIn("REJECTED: empty nudge", empty)
        self.assertEqual(self.slack.posted, [])

    async def test_summary_prefixes_mention_and_posts_once(self) -> None:
        self.cfg.engineering_channel_id = "C0ENG"
        self.cfg.engineering_mention = "<!subteam^S123>"
        ctx = self._toolctx()
        result = await self._invoke(post_sweep_summary, ctx,
                                    text="1. ISSUE-1 still broken — thread link")
        self.assertIn("Summary posted", result)
        post = self.slack.posted[-1]
        self.assertEqual(post["channel"], "C0ENG")
        self.assertTrue(post["text"].startswith("<!subteam^S123>"))
        again = await self._invoke(post_sweep_summary, ctx, text="dup")
        self.assertIn("already posted", again)
        self.assertEqual(len([p for p in self.slack.posted if p["channel"] == "C0ENG"]), 1)

    async def test_summary_rejects_empty_and_missing_channel(self) -> None:
        self.cfg.engineering_channel_id = "C0ENG"
        ctx = self._toolctx()
        self.assertIn("REJECTED", await self._invoke(post_sweep_summary, ctx, text="  "))
        self.cfg.engineering_channel_id = ""
        self.assertIn("No engineering channel",
                      await self._invoke(post_sweep_summary, ctx, text="x"))


class CoverageEdgeTests(unittest.IsolatedAsyncioTestCase):
    async def test_role_for_job_maps_sweep(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            manager = AgentManager(rt)
            job = Job("support_sweep", "C0HELP", "sweep:x", {})
            self.assertEqual(manager._role_for_job(job), ROLE_SUPPORT_SWEEP)
            await manager.close()
            rt.conn.close()

    async def test_execute_job_builds_sweep_input(self) -> None:
        with TemporaryDirectory() as tmp:
            from types import SimpleNamespace

            rt, slack, cfg = _make_rt(tmp)
            manager = AgentManager(rt)  # REAL _execute_job path
            insert_conversation(rt.conn, Conversation(
                channel_id="C0HELP", root_ts="sweep:2026-07-22", root_text="sweep",
                current_agent=ROLE_SUPPORT_SWEEP,
            ))
            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id="C0HELP", root_ts="sweep:2026-07-22",
                role=ROLE_SUPPORT_SWEEP, model="stub", job={}, input_summary="t",
            )
            job = Job("support_sweep", "C0HELP", "sweep:2026-07-22", {})
            fake_result = SimpleNamespace(final_text="done", final_output="done",
                                          turns=1, input_tokens=1, output_tokens=1)
            with patch.object(manager, "_execute_backend",
                              new=AsyncMock(return_value=fake_result)) as backend:
                await manager._execute_job(job, recorder)
            self.assertEqual(backend.await_count, 1)
            input_text = backend.await_args[0][5]
            self.assertIn("Scheduled support sweep", input_text)
            conv = get_conversation(rt.conn, "C0HELP", "sweep:2026-07-22")
            self.assertEqual(conv.status, "closed")
            await manager.close()
            rt.conn.close()

    async def test_digest_skips_empty_thread(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            manager = AgentManager(rt)
            import time as _time
            root = f"{_time.time() - 60:.6f}"
            conv = insert_conversation(rt.conn, Conversation(
                channel_id="C0HELP", root_ts=root, root_text="x",
            ))
            slack.threads[("C0HELP", root)] = []
            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id="C0HELP", root_ts="sweep:x",
                role=ROLE_SUPPORT_SWEEP, model="stub", job={}, input_summary="t",
            )
            job = Job("support_sweep", "C0HELP", "sweep:x", {})
            digest = await manager._prepare_support_sweep(job, conv, recorder)
            self.assertIn("no threads in the window", digest)
            await manager.close()
            rt.conn.close()

    async def test_disabled_task_not_started(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            manager = AgentManager(rt)
            cfg.scheduled_tasks = (ScheduledTask(
                name="off", kind="support_sweep", channel_id="C0HELP",
                hour=2, enabled=False,
            ),)
            manager.start_scheduled_tasks()
            self.assertNotIn("off", manager._scheduled_task_loops)
            await manager.close()
            rt.conn.close()

    async def test_loop_reraises_cancellation(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            manager = AgentManager(rt)
            with patch.object(manager, "_scheduled_task_tick",
                              new=AsyncMock(side_effect=asyncio.CancelledError)):
                task = asyncio.create_task(manager._scheduled_task_loop(TASK))
                with self.assertRaises(asyncio.CancelledError):
                    await task
            await manager.close()
            rt.conn.close()

    async def test_loop_survives_tick_exception(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            manager = AgentManager(rt)
            with patch.object(manager, "_scheduled_task_tick",
                              new=AsyncMock(side_effect=[ValueError("boom"),
                                                         asyncio.CancelledError()])), \
                 patch("asyncio.sleep", new=AsyncMock()) as slept:
                task = asyncio.create_task(manager._scheduled_task_loop(TASK))
                with self.assertRaises(asyncio.CancelledError):
                    await task
            # The failed tick was logged and slept over, not fatal.
            self.assertGreaterEqual(slept.await_count, 1)
            await manager.close()
            rt.conn.close()

    def test_config_tolerates_single_table_form(self) -> None:
        import tempfile
        with tempfile.NamedTemporaryFile("w", suffix=".toml", delete=False) as f:
            base = open(DEFAULT_CONFIG_PATH).read()
            # strip the array entry to avoid duplicates, then add a table form
            base = base.split("[[scheduled_tasks]]")[0]
            f.write(base + '\n[scheduled_tasks]\nname = "solo"\nkind = "support_sweep"\nchannel_id = "C1"\nhour = 2\n')
            path = f.name
        env = dict(ENV)
        env.pop("THREADHARBOR_DISABLE_SCHEDULED_TASKS")
        cfg = Config.load(path, env=env)
        self.assertEqual(cfg.scheduled_tasks[0].name, "solo")


class RoleWiringTests(unittest.TestCase):
    def test_role_for_job_and_toolset(self) -> None:
        from threadharbor.agents.registry import tools_for_role
        names = [t.name for t in tools_for_role(ROLE_SUPPORT_SWEEP)]
        self.assertIn("post_sweep_nudge", names)
        # Conversation-bound posting tools would hit Slack with the
        # synthetic sweep root_ts; the sweep role must not carry them.
        self.assertNotIn("slack_reply", names)
        self.assertNotIn("closeout", names)
        self.assertIn("post_sweep_summary", names)
        self.assertIn("jira_get_issue", names)

    def test_config_rejects_incomplete_task(self) -> None:
        import tempfile, textwrap
        from threadharbor.config import ConfigError
        with tempfile.NamedTemporaryFile("w", suffix=".toml", delete=False) as f:
            base = open(DEFAULT_CONFIG_PATH).read()
            f.write(base + '\n[[scheduled_tasks]]\nname = "x"\n')
            path = f.name
        env = dict(ENV)
        env.pop("THREADHARBOR_DISABLE_SCHEDULED_TASKS")
        with self.assertRaises(ConfigError):
            Config.load(path, env=env)
