"""Coverage tests for threadharbor/tui/app.py — exercises all rendering and action paths."""

from __future__ import annotations

import asyncio
import shutil
import sqlite3
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock, patch

from textual.app import App

from threadharbor import db
from threadharbor.bus import Bus
from threadharbor.config import Config, DEFAULT_CONFIG_PATH, RoleModel
from threadharbor.runtime import Runtime

ENV = {"SLACK_BOT_TOKEN": "xoxb-test-not-real"}


class FakeSlack:
    async def bot_user_id(self) -> str:
        return "U0BOT"

    async def auth_test(self) -> dict:
        return {"user_id": "U0BOT", "team": "test"}

    async def close(self) -> None:
        pass


def _build_runtime(tmp: str) -> Runtime:
    cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
    cfg.state_db = Path(tmp) / "state.sqlite"
    cfg.sessions_db = Path(tmp) / "sessions.sqlite"
    conn = db.connect(cfg.state_db)
    db.init_schema(conn)
    return Runtime(cfg=cfg, conn=conn, bus=Bus(), slack=FakeSlack())


def _seed_data(conn: sqlite3.Connection) -> None:
    now = datetime.now(timezone.utc)
    five_min_ago = (now - timedelta(minutes=5)).isoformat()
    four_min_ago = (now - timedelta(minutes=4)).isoformat()
    three_min_ago = (now - timedelta(minutes=3)).isoformat()
    two_min_ago = (now - timedelta(minutes=2)).isoformat()
    one_min_ago = (now - timedelta(minutes=1)).isoformat()
    now_iso = now.isoformat()

    conn.execute(
        "INSERT INTO conversations (channel_id, root_ts, kind, status, root_text, title, "
        "language, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("C1", "1.0", "support", "active", "help me", "Test Conversation", "en",
         five_min_ago, now_iso),
    )
    conn.execute(
        "INSERT INTO conversations (channel_id, root_ts, kind, status, root_text, title, "
        "language, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("C1", "2.0", "support", "active", "another", None, "en",
         five_min_ago, now_iso),
    )
    conn.execute(
        "INSERT INTO agent_runs (id, channel_id, root_ts, role, model, status, "
        "input_tokens, output_tokens, turns, created_at, started_at, ended_at, error) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (1, "C1", "1.0", "receptionist", "claude-haiku-4-5", "succeeded",
         10000, 1000, 5, five_min_ago, four_min_ago, three_min_ago, None),
    )
    conn.execute(
        "INSERT INTO agent_runs (id, channel_id, root_ts, role, model, status, "
        "input_tokens, output_tokens, turns, created_at, started_at, ended_at, error) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (2, "C1", "1.0", "triage", "claude-opus-4-8", "running",
         50000, 5000, 10, four_min_ago, three_min_ago, None, None),
    )
    conn.execute(
        "INSERT INTO agent_runs (id, channel_id, root_ts, role, model, status, "
        "input_tokens, output_tokens, turns, created_at, started_at, ended_at, error) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (3, "C1", "1.0", "debugging", "claude-fable-5", "failed",
         200000, 10000, 20, three_min_ago, two_min_ago, one_min_ago, "something broke"),
    )
    conn.execute(
        "INSERT INTO agent_runs (id, channel_id, root_ts, role, model, status, "
        "input_tokens, output_tokens, turns, created_at, started_at, ended_at, error) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (4, "C1", "1.0", "support", "claude-opus-4-8", "queued",
         0, 0, 0, one_min_ago, None, None, None),
    )
    conn.execute(
        "INSERT INTO agent_runs (id, channel_id, root_ts, role, model, status, "
        "input_tokens, output_tokens, turns, created_at, started_at, ended_at, error) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (5, "C1", "2.0", "receptionist", "claude-haiku-4-5", "cancelled",
         0, 0, 0, one_min_ago, None, None, None),
    )
    conn.execute(
        "INSERT INTO agent_events (run_id, seq, ts, kind, payload) VALUES (?, ?, ?, ?, ?)",
        (3, 1, now_iso, "user_input", "help me debug this"),
    )
    conn.execute(
        "INSERT INTO agent_events (run_id, seq, ts, kind, payload) VALUES (?, ?, ?, ?, ?)",
        (3, 2, now_iso, "message", "Looking into this now"),
    )
    conn.execute(
        "INSERT INTO agent_events (run_id, seq, ts, kind, payload) VALUES (?, ?, ?, ?, ?)",
        (3, 3, now_iso, "tool_call", "mcp__threadharbor__jira_search({})"),
    )
    conn.execute(
        "INSERT INTO agent_events (run_id, seq, ts, kind, payload) VALUES (?, ?, ?, ?, ?)",
        (3, 4, now_iso, "tool_output", "results from Jira"),
    )
    conn.execute(
        "INSERT INTO agent_events (run_id, seq, ts, kind, payload) VALUES (?, ?, ?, ?, ?)",
        (3, 5, now_iso, "error", "an error occurred"),
    )
    conn.execute(
        "INSERT INTO agent_events (run_id, seq, ts, kind, payload) VALUES (?, ?, ?, ?, ?)",
        (3, 6, now_iso, "reasoning", "thinking about this"),
    )
    conn.execute(
        "INSERT INTO agent_events (run_id, seq, ts, kind, payload) VALUES (?, ?, ?, ?, ?)",
        (3, 7, now_iso, "agent", "sub-agent started"),
    )
    conn.execute(
        "INSERT INTO agent_events (run_id, seq, ts, kind, payload) VALUES (?, ?, ?, ?, ?)",
        (3, 8, now_iso, "status", "investigating"),
    )
    conn.execute(
        "INSERT INTO agent_events (run_id, seq, ts, kind, payload) VALUES (?, ?, ?, ?, ?)",
        (3, 9, now_iso, "triage", "triaging input"),
    )
    conn.execute(
        "INSERT INTO agent_events (run_id, seq, ts, kind, payload) VALUES (?, ?, ?, ?, ?)",
        (3, 10, now_iso, "custom_kind", "custom event"),
    )
    conn.commit()


class AgeHelperTests(unittest.TestCase):
    def test_age_none(self):
        from threadharbor.tui.app import _age
        self.assertEqual(_age(None), "-")
        self.assertEqual(_age(""), "-")

    def test_age_invalid(self):
        from threadharbor.tui.app import _age
        self.assertEqual(_age("not-a-date"), "-")

    def test_age_seconds(self):
        from threadharbor.tui.app import _age
        now = datetime.now(timezone.utc)
        iso = (now - timedelta(seconds=30)).isoformat()
        result = _age(iso)
        self.assertTrue(result.endswith("s"))

    def test_age_minutes(self):
        from threadharbor.tui.app import _age
        now = datetime.now(timezone.utc)
        iso = (now - timedelta(minutes=5, seconds=30)).isoformat()
        result = _age(iso)
        self.assertIn("m", result)
        self.assertIn("s", result)

    def test_age_hours(self):
        from threadharbor.tui.app import _age
        now = datetime.now(timezone.utc)
        iso = (now - timedelta(hours=2, minutes=15)).isoformat()
        result = _age(iso)
        self.assertIn("h", result)
        self.assertIn("m", result)


class StatusBarTests(unittest.IsolatedAsyncioTestCase):
    async def test_update_status_variants(self):
        from threadharbor.tui.app import Dashboard, ThreadHarborTUI
        with TemporaryDirectory() as tmp:
            rt = _build_runtime(tmp)
            app = ThreadHarborTUI.__new__(ThreadHarborTUI)
            App.__init__(app)
            app.cfg = rt.cfg
            app.backfill_hours = None
            app.rt = rt
            app.manager = None
            app.intake = None
            app.slack_status = "starting"
            app.dashboard = Dashboard()

            with patch("agents.set_tracing_disabled"), \
                 patch("threadharbor.manager.AgentManager") as MockMgr, \
                 patch("threadharbor.manager.IntakeService") as MockIntake, \
                 patch("threadharbor.slack_app.SlackService", side_effect=RuntimeError("no app token")):
                MockMgr.return_value = MagicMock(close=AsyncMock(), intake_paused=False)
                MockIntake.return_value = MagicMock(catch_up=AsyncMock())
                app.manager = MockMgr.return_value
                app.intake = MockIntake.return_value

                async with app.run_test(size=(120, 40)) as pilot:
                    await pilot.pause(0.3)
                    bar = app.screen.status_bar
                    bar.update_status(slack="connected", paused=False, running=1, queued=2)
                    bar.update_status(slack="connecting", paused=True, running=0, queued=0, note="test note")
                    await pilot.pause(0.1)
            rt.conn.close()


class TuiDashboardTests(unittest.IsolatedAsyncioTestCase):
    async def test_dashboard_with_data(self) -> None:
        from threadharbor.tui.app import Dashboard, ThreadHarborTUI
        with TemporaryDirectory() as tmp:
            rt = _build_runtime(tmp)
            _seed_data(rt.conn)

            cfg = rt.cfg
            app = ThreadHarborTUI.__new__(ThreadHarborTUI)
            app.__init__ = lambda self, *a, **kw: None
            App.__init__(app)
            app.cfg = cfg
            app.backfill_hours = None
            app.rt = rt
            app.manager = None
            app.intake = None
            app.slack_status = "starting"
            app.dashboard = Dashboard()

            with patch("agents.set_tracing_disabled"), \
                 patch("threadharbor.manager.AgentManager") as MockMgr, \
                 patch("threadharbor.manager.IntakeService") as MockIntake, \
                 patch("threadharbor.slack_app.SlackService", side_effect=RuntimeError("no app token")):
                mock_mgr = MagicMock()
                mock_mgr.close = AsyncMock()
                mock_mgr.intake_paused = False
                MockMgr.return_value = mock_mgr
                mock_intake = MagicMock()
                mock_intake.catch_up = AsyncMock()
                MockIntake.return_value = mock_intake
                app.manager = mock_mgr
                app.intake = mock_intake

                async with app.run_test(size=(120, 40)) as pilot:
                    await pilot.pause(0.3)
                    self.assertIsInstance(app.screen, Dashboard)
                    table = app.screen.table
                    self.assertGreater(table.row_count, 0)
                    app.screen._refresh_ages()
                    app.screen._refresh_status(note="test note")
            rt.conn.close()

    async def test_dashboard_bus_events(self) -> None:
        from threadharbor.tui.app import Dashboard, ThreadHarborTUI
        with TemporaryDirectory() as tmp:
            rt = _build_runtime(tmp)
            _seed_data(rt.conn)

            cfg = rt.cfg
            app = ThreadHarborTUI.__new__(ThreadHarborTUI)
            App.__init__(app)
            app.cfg = cfg
            app.backfill_hours = None
            app.rt = rt
            app.manager = None
            app.intake = None
            app.slack_status = "starting"
            app.dashboard = Dashboard()

            mock_mgr = MagicMock()
            mock_mgr.close = AsyncMock()
            mock_mgr.intake_paused = False
            mock_mgr.cancel_run = MagicMock(return_value=True)
            mock_mgr.retry_run = AsyncMock(return_value="Requeued run 1")
            mock_mgr.pause = MagicMock()
            mock_mgr.resume = MagicMock()

            mock_intake = MagicMock()
            mock_intake.catch_up = AsyncMock(return_value={"threads": 1})

            with patch("agents.set_tracing_disabled"), \
                 patch("threadharbor.manager.AgentManager", return_value=mock_mgr), \
                 patch("threadharbor.manager.IntakeService", return_value=mock_intake), \
                 patch("threadharbor.slack_app.SlackService", side_effect=RuntimeError("no app token")):
                app.manager = mock_mgr
                app.intake = mock_intake

                async with app.run_test(size=(120, 40)) as pilot:
                    await pilot.pause(0.3)
                    dashboard = app.screen
                    dashboard.handle_bus_event({"topic": "run.created", "run_id": 1})
                    dashboard.handle_bus_event({"topic": "run.started", "run_id": 2})
                    dashboard.handle_bus_event({"topic": "run.finished", "run_id": 3})
                    dashboard.handle_bus_event({"topic": "run.event", "run_id": 1})
                    dashboard.handle_bus_event({"topic": "manager.paused"})
                    dashboard.handle_bus_event({"topic": "manager.resumed"})
                    dashboard.handle_bus_event({"topic": "slack.connected"})
                    dashboard.handle_bus_event({"topic": "slack.connecting"})
                    dashboard.handle_bus_event({"topic": "bot.ready"})
                    dashboard.handle_bus_event({"topic": "catchup.done", "counts": {"new": 2}})
                    dashboard.handle_bus_event({
                        "topic": "self_improvement.applied",
                        "commit_sha": "abc123def456"
                    })
                    dashboard.handle_bus_event({"topic": "intake.error"})
                    await pilot.pause(0.1)
            rt.conn.close()

    async def test_dashboard_actions(self) -> None:
        from threadharbor.tui.app import Dashboard, ThreadHarborTUI
        with TemporaryDirectory() as tmp:
            rt = _build_runtime(tmp)
            _seed_data(rt.conn)

            cfg = rt.cfg
            app = ThreadHarborTUI.__new__(ThreadHarborTUI)
            App.__init__(app)
            app.cfg = cfg
            app.backfill_hours = None
            app.rt = rt
            app.manager = None
            app.intake = None
            app.slack_status = "connected"
            app.dashboard = Dashboard()

            mock_mgr = MagicMock()
            mock_mgr.close = AsyncMock()
            mock_mgr.intake_paused = False
            mock_mgr.cancel_run = MagicMock(return_value=True)
            mock_mgr.retry_run = AsyncMock(return_value="Requeued run 1")
            mock_mgr.pause = MagicMock()
            mock_mgr.resume = MagicMock()

            mock_intake = MagicMock()
            mock_intake.catch_up = AsyncMock(return_value={"threads": 1})

            with patch("agents.set_tracing_disabled"), \
                 patch("threadharbor.manager.AgentManager", return_value=mock_mgr), \
                 patch("threadharbor.manager.IntakeService", return_value=mock_intake), \
                 patch("threadharbor.slack_app.SlackService", side_effect=RuntimeError("no app token")):
                app.manager = mock_mgr
                app.intake = mock_intake

                async with app.run_test(size=(120, 40)) as pilot:
                    await pilot.pause(0.3)
                    await pilot.press("down")
                    await pilot.pause(0.1)
                    dashboard = app.screen
                    dashboard.action_cancel_run()
                    await pilot.pause(0.1)
                    dashboard.action_retry_run()
                    await pilot.pause(0.2)
                    dashboard.action_toggle_pause()
                    await pilot.pause(0.1)
                    mock_mgr.intake_paused = True
                    dashboard.action_toggle_pause()
                    await pilot.pause(0.1)
                    dashboard.action_catch_up()
                    await pilot.pause(0.2)
            rt.conn.close()

    async def test_dashboard_cancel_not_running(self) -> None:
        from threadharbor.tui.app import Dashboard, ThreadHarborTUI
        with TemporaryDirectory() as tmp:
            rt = _build_runtime(tmp)
            _seed_data(rt.conn)

            app = ThreadHarborTUI.__new__(ThreadHarborTUI)
            App.__init__(app)
            app.cfg = rt.cfg
            app.backfill_hours = None
            app.rt = rt
            app.manager = None
            app.intake = None
            app.slack_status = "starting"
            app.dashboard = Dashboard()

            mock_mgr = MagicMock()
            mock_mgr.close = AsyncMock()
            mock_mgr.intake_paused = False
            mock_mgr.cancel_run = MagicMock(return_value=False)

            with patch("agents.set_tracing_disabled"), \
                 patch("threadharbor.manager.AgentManager", return_value=mock_mgr), \
                 patch("threadharbor.manager.IntakeService") as MockIntake, \
                 patch("threadharbor.slack_app.SlackService", side_effect=RuntimeError("no app token")):
                MockIntake.return_value = MagicMock(catch_up=AsyncMock())
                app.manager = mock_mgr
                app.intake = MockIntake.return_value

                async with app.run_test(size=(120, 40)) as pilot:
                    await pilot.pause(0.3)
                    await pilot.press("down")
                    await pilot.pause(0.1)
                    app.screen.action_cancel_run()
                    await pilot.pause(0.1)
            rt.conn.close()

    async def test_dashboard_no_selection(self) -> None:
        from threadharbor.tui.app import Dashboard, ThreadHarborTUI
        with TemporaryDirectory() as tmp:
            rt = _build_runtime(tmp)

            app = ThreadHarborTUI.__new__(ThreadHarborTUI)
            App.__init__(app)
            app.cfg = rt.cfg
            app.backfill_hours = None
            app.rt = rt
            app.manager = None
            app.intake = None
            app.slack_status = "starting"
            app.dashboard = Dashboard()

            with patch("agents.set_tracing_disabled"), \
                 patch("threadharbor.manager.AgentManager") as MockMgr, \
                 patch("threadharbor.manager.IntakeService") as MockIntake, \
                 patch("threadharbor.slack_app.SlackService", side_effect=RuntimeError("no app token")):
                MockMgr.return_value = MagicMock(close=AsyncMock(), intake_paused=False)
                MockIntake.return_value = MagicMock(catch_up=AsyncMock())
                app.manager = MockMgr.return_value
                app.intake = MockIntake.return_value

                async with app.run_test(size=(120, 40)) as pilot:
                    await pilot.pause(0.3)
                    dashboard = app.screen
                    self.assertIsNone(dashboard._selected_run_id())
                    dashboard.action_open_run()
                    dashboard.action_cancel_run()
                    dashboard.action_retry_run()
                    await pilot.pause(0.1)
            rt.conn.close()

    async def test_dashboard_null_manager_actions(self) -> None:
        from threadharbor.tui.app import Dashboard, ThreadHarborTUI
        with TemporaryDirectory() as tmp:
            rt = _build_runtime(tmp)
            _seed_data(rt.conn)

            app = ThreadHarborTUI.__new__(ThreadHarborTUI)
            App.__init__(app)
            app.cfg = rt.cfg
            app.backfill_hours = None
            app.rt = rt
            app.manager = None
            app.intake = None
            app.slack_status = "starting"
            app.dashboard = Dashboard()

            with patch("agents.set_tracing_disabled"), \
                 patch("threadharbor.manager.AgentManager") as MockMgr, \
                 patch("threadharbor.manager.IntakeService") as MockIntake, \
                 patch("threadharbor.slack_app.SlackService", side_effect=RuntimeError("no app token")):
                MockMgr.return_value = MagicMock(close=AsyncMock(), intake_paused=False)
                MockIntake.return_value = MagicMock(catch_up=AsyncMock())

                async with app.run_test(size=(120, 40)) as pilot:
                    await pilot.pause(0.3)
                    dashboard = app.screen
                    app.manager = None
                    app.intake = None
                    await pilot.press("down")
                    await pilot.pause(0.1)
                    dashboard.action_cancel_run()
                    dashboard.action_retry_run()
                    dashboard.action_toggle_pause()
                    dashboard.action_catch_up()
                    await pilot.pause(0.1)
            rt.conn.close()


class RunDetailTests(unittest.IsolatedAsyncioTestCase):
    async def test_run_detail_screen(self) -> None:
        from threadharbor.tui.app import Dashboard, ThreadHarborTUI, RunDetailScreen
        with TemporaryDirectory() as tmp:
            rt = _build_runtime(tmp)
            _seed_data(rt.conn)

            app = ThreadHarborTUI.__new__(ThreadHarborTUI)
            App.__init__(app)
            app.cfg = rt.cfg
            app.backfill_hours = None
            app.rt = rt
            app.manager = None
            app.intake = None
            app.slack_status = "starting"
            app.dashboard = Dashboard()

            mock_mgr = MagicMock()
            mock_mgr.close = AsyncMock()
            mock_mgr.intake_paused = False
            mock_mgr.cancel_run = MagicMock(return_value=True)

            with patch("agents.set_tracing_disabled"), \
                 patch("threadharbor.manager.AgentManager", return_value=mock_mgr), \
                 patch("threadharbor.manager.IntakeService") as MockIntake, \
                 patch("threadharbor.slack_app.SlackService", side_effect=RuntimeError("no app token")):
                MockIntake.return_value = MagicMock(catch_up=AsyncMock())
                app.manager = mock_mgr
                app.intake = MockIntake.return_value

                async with app.run_test(size=(120, 40)) as pilot:
                    await pilot.pause(0.3)
                    app.push_screen(RunDetailScreen(3))
                    await pilot.pause(0.3)
                    self.assertIsInstance(app.screen, RunDetailScreen)
                    rt.bus.publish("run.event", run_id=3, kind="message", payload="new msg")
                    await pilot.pause(0.1)
                    rt.bus.publish("run.finished", run_id=3, status="succeeded")
                    await pilot.pause(0.1)
                    rt.bus.publish("run.event", run_id=999, kind="message", payload="other run")
                    await pilot.pause(0.1)
                    app.screen.action_cancel_run()
                    await pilot.pause(0.1)
                    await pilot.press("escape")
                    await pilot.pause(0.1)
            rt.conn.close()

    async def test_run_detail_cancel_not_running(self) -> None:
        from threadharbor.tui.app import Dashboard, ThreadHarborTUI, RunDetailScreen
        with TemporaryDirectory() as tmp:
            rt = _build_runtime(tmp)
            _seed_data(rt.conn)

            app = ThreadHarborTUI.__new__(ThreadHarborTUI)
            App.__init__(app)
            app.cfg = rt.cfg
            app.backfill_hours = None
            app.rt = rt
            app.manager = None
            app.intake = None
            app.slack_status = "starting"
            app.dashboard = Dashboard()

            mock_mgr = MagicMock()
            mock_mgr.close = AsyncMock()
            mock_mgr.intake_paused = False
            mock_mgr.cancel_run = MagicMock(return_value=False)

            with patch("agents.set_tracing_disabled"), \
                 patch("threadharbor.manager.AgentManager", return_value=mock_mgr), \
                 patch("threadharbor.manager.IntakeService") as MockIntake, \
                 patch("threadharbor.slack_app.SlackService", side_effect=RuntimeError("no app token")):
                MockIntake.return_value = MagicMock(catch_up=AsyncMock())
                app.manager = mock_mgr
                app.intake = MockIntake.return_value

                async with app.run_test(size=(120, 40)) as pilot:
                    await pilot.pause(0.3)
                    app.push_screen(RunDetailScreen(1))
                    await pilot.pause(0.3)
                    app.screen.action_cancel_run()
                    await pilot.pause(0.1)
            rt.conn.close()

    async def test_run_detail_no_manager(self) -> None:
        from threadharbor.tui.app import Dashboard, ThreadHarborTUI, RunDetailScreen
        with TemporaryDirectory() as tmp:
            rt = _build_runtime(tmp)
            _seed_data(rt.conn)

            app = ThreadHarborTUI.__new__(ThreadHarborTUI)
            App.__init__(app)
            app.cfg = rt.cfg
            app.backfill_hours = None
            app.rt = rt
            app.manager = None
            app.intake = None
            app.slack_status = "starting"
            app.dashboard = Dashboard()

            with patch("agents.set_tracing_disabled"), \
                 patch("threadharbor.manager.AgentManager") as MockMgr, \
                 patch("threadharbor.manager.IntakeService") as MockIntake, \
                 patch("threadharbor.slack_app.SlackService", side_effect=RuntimeError("no app token")):
                MockMgr.return_value = MagicMock(close=AsyncMock(), intake_paused=False)
                MockIntake.return_value = MagicMock(catch_up=AsyncMock())

                async with app.run_test(size=(120, 40)) as pilot:
                    await pilot.pause(0.3)
                    app.push_screen(RunDetailScreen(3))
                    await pilot.pause(0.3)
                    app.screen.action_cancel_run()
                    await pilot.pause(0.1)
            rt.conn.close()

    async def test_run_detail_no_title(self) -> None:
        from threadharbor.tui.app import Dashboard, ThreadHarborTUI, RunDetailScreen
        with TemporaryDirectory() as tmp:
            rt = _build_runtime(tmp)
            _seed_data(rt.conn)

            app = ThreadHarborTUI.__new__(ThreadHarborTUI)
            App.__init__(app)
            app.cfg = rt.cfg
            app.backfill_hours = None
            app.rt = rt
            app.manager = None
            app.intake = None
            app.slack_status = "starting"
            app.dashboard = Dashboard()

            with patch("agents.set_tracing_disabled"), \
                 patch("threadharbor.manager.AgentManager") as MockMgr, \
                 patch("threadharbor.manager.IntakeService") as MockIntake, \
                 patch("threadharbor.slack_app.SlackService", side_effect=RuntimeError("no app token")):
                MockMgr.return_value = MagicMock(close=AsyncMock(), intake_paused=False)
                MockIntake.return_value = MagicMock(catch_up=AsyncMock())
                app.manager = MockMgr.return_value
                app.intake = MockIntake.return_value

                async with app.run_test(size=(120, 40)) as pilot:
                    await pilot.pause(0.3)
                    app.push_screen(RunDetailScreen(5))
                    await pilot.pause(0.3)
            rt.conn.close()

    async def test_run_detail_nonexistent_run(self) -> None:
        from threadharbor.tui.app import Dashboard, ThreadHarborTUI, RunDetailScreen
        with TemporaryDirectory() as tmp:
            rt = _build_runtime(tmp)

            app = ThreadHarborTUI.__new__(ThreadHarborTUI)
            App.__init__(app)
            app.cfg = rt.cfg
            app.backfill_hours = None
            app.rt = rt
            app.manager = None
            app.intake = None
            app.slack_status = "starting"
            app.dashboard = Dashboard()

            with patch("agents.set_tracing_disabled"), \
                 patch("threadharbor.manager.AgentManager") as MockMgr, \
                 patch("threadharbor.manager.IntakeService") as MockIntake, \
                 patch("threadharbor.slack_app.SlackService", side_effect=RuntimeError("no app token")):
                MockMgr.return_value = MagicMock(close=AsyncMock(), intake_paused=False)
                MockIntake.return_value = MagicMock(catch_up=AsyncMock())
                app.manager = MockMgr.return_value
                app.intake = MockIntake.return_value

                async with app.run_test(size=(120, 40)) as pilot:
                    await pilot.pause(0.3)
                    app.push_screen(RunDetailScreen(999))
                    await pilot.pause(0.3)
            rt.conn.close()


class ModelsScreenTests(unittest.IsolatedAsyncioTestCase):
    async def test_models_screen(self) -> None:
        from threadharbor.tui.app import Dashboard, ThreadHarborTUI, ModelsScreen
        with TemporaryDirectory() as tmp:
            rt = _build_runtime(tmp)
            cfg_path = Path(tmp) / "threadharbor.toml"
            shutil.copy(rt.cfg.config_path, cfg_path)
            rt.cfg.config_path = cfg_path

            app = ThreadHarborTUI.__new__(ThreadHarborTUI)
            App.__init__(app)
            app.cfg = rt.cfg
            app.backfill_hours = None
            app.rt = rt
            app.manager = None
            app.intake = None
            app.slack_status = "starting"
            app.dashboard = Dashboard()

            with patch("agents.set_tracing_disabled"), \
                 patch("threadharbor.manager.AgentManager") as MockMgr, \
                 patch("threadharbor.manager.IntakeService") as MockIntake, \
                 patch("threadharbor.slack_app.SlackService", side_effect=RuntimeError("no app token")):
                MockMgr.return_value = MagicMock(close=AsyncMock(), intake_paused=False)
                MockIntake.return_value = MagicMock(catch_up=AsyncMock())
                app.manager = MockMgr.return_value
                app.intake = MockIntake.return_value

                async with app.run_test(size=(120, 40)) as pilot:
                    await pilot.pause(0.3)
                    app.push_screen(ModelsScreen())
                    await pilot.pause(0.3)
                    self.assertIsInstance(app.screen, ModelsScreen)
                    await pilot.press("escape")
                    await pilot.pause(0.1)
            rt.conn.close()

    async def test_models_screen_submit_valid(self) -> None:
        from threadharbor.tui.app import Dashboard, ThreadHarborTUI, ModelsScreen
        with TemporaryDirectory() as tmp:
            rt = _build_runtime(tmp)
            cfg_path = Path(tmp) / "threadharbor.toml"
            shutil.copy(rt.cfg.config_path, cfg_path)
            rt.cfg.config_path = cfg_path

            app = ThreadHarborTUI.__new__(ThreadHarborTUI)
            App.__init__(app)
            app.cfg = rt.cfg
            app.backfill_hours = None
            app.rt = rt
            app.manager = None
            app.intake = None
            app.slack_status = "starting"
            app.dashboard = Dashboard()

            with patch("agents.set_tracing_disabled"), \
                 patch("threadharbor.manager.AgentManager") as MockMgr, \
                 patch("threadharbor.manager.IntakeService") as MockIntake, \
                 patch("threadharbor.slack_app.SlackService", side_effect=RuntimeError("no app token")):
                MockMgr.return_value = MagicMock(close=AsyncMock(), intake_paused=False)
                MockIntake.return_value = MagicMock(catch_up=AsyncMock())
                app.manager = MockMgr.return_value
                app.intake = MockIntake.return_value

                async with app.run_test(size=(120, 40)) as pilot:
                    await pilot.pause(0.3)
                    app.push_screen(ModelsScreen())
                    await pilot.pause(0.3)
                    screen = app.screen
                    screen.table.move_cursor(row=0)
                    screen.input.value = "claude-cli/claude-fable-5 high"
                    screen.on_input_submitted(MagicMock(value="claude-cli/claude-fable-5 high"))
                    await pilot.pause(0.1)
                    screen.on_input_submitted(MagicMock(value="claude-cli/claude-fable-5 -"))
                    await pilot.pause(0.1)
                    screen.on_input_submitted(MagicMock(value=""))
                    await pilot.pause(0.1)
            rt.conn.close()

    async def test_models_screen_no_cursor_row(self) -> None:
        from threadharbor.tui.app import Dashboard, ThreadHarborTUI, ModelsScreen
        with TemporaryDirectory() as tmp:
            rt = _build_runtime(tmp)
            cfg_path = Path(tmp) / "threadharbor.toml"
            shutil.copy(rt.cfg.config_path, cfg_path)
            rt.cfg.config_path = cfg_path

            app = ThreadHarborTUI.__new__(ThreadHarborTUI)
            App.__init__(app)
            app.cfg = rt.cfg
            app.backfill_hours = None
            app.rt = rt
            app.manager = None
            app.intake = None
            app.slack_status = "starting"
            app.dashboard = Dashboard()

            with patch("agents.set_tracing_disabled"), \
                 patch("threadharbor.manager.AgentManager") as MockMgr, \
                 patch("threadharbor.manager.IntakeService") as MockIntake, \
                 patch("threadharbor.slack_app.SlackService", side_effect=RuntimeError("no app token")):
                MockMgr.return_value = MagicMock(close=AsyncMock(), intake_paused=False)
                MockIntake.return_value = MagicMock(catch_up=AsyncMock())
                app.manager = MockMgr.return_value
                app.intake = MockIntake.return_value

                async with app.run_test(size=(120, 40)) as pilot:
                    await pilot.pause(0.3)
                    app.push_screen(ModelsScreen())
                    await pilot.pause(0.3)
                    screen = app.screen
                    original_cursor_row = type(screen.table).cursor_row
                    screen.table.__class__.cursor_row = property(lambda self: None)
                    screen.on_input_submitted(MagicMock(value="claude-cli/claude-fable-5"))
                    await pilot.pause(0.1)
                    screen.table.__class__.cursor_row = original_cursor_row
            rt.conn.close()

    async def test_models_screen_submit_bad_effort(self) -> None:
        from threadharbor.tui.app import Dashboard, ThreadHarborTUI, ModelsScreen
        with TemporaryDirectory() as tmp:
            rt = _build_runtime(tmp)
            cfg_path = Path(tmp) / "threadharbor.toml"
            shutil.copy(rt.cfg.config_path, cfg_path)
            rt.cfg.config_path = cfg_path

            app = ThreadHarborTUI.__new__(ThreadHarborTUI)
            App.__init__(app)
            app.cfg = rt.cfg
            app.backfill_hours = None
            app.rt = rt
            app.manager = None
            app.intake = None
            app.slack_status = "starting"
            app.dashboard = Dashboard()

            with patch("agents.set_tracing_disabled"), \
                 patch("threadharbor.manager.AgentManager") as MockMgr, \
                 patch("threadharbor.manager.IntakeService") as MockIntake, \
                 patch("threadharbor.slack_app.SlackService", side_effect=RuntimeError("no app token")):
                MockMgr.return_value = MagicMock(close=AsyncMock(), intake_paused=False)
                MockIntake.return_value = MagicMock(catch_up=AsyncMock())
                app.manager = MockMgr.return_value
                app.intake = MockIntake.return_value

                async with app.run_test(size=(120, 40)) as pilot:
                    await pilot.pause(0.3)
                    app.push_screen(ModelsScreen())
                    await pilot.pause(0.3)
                    screen = app.screen
                    screen.table.move_cursor(row=0)
                    screen.on_input_submitted(MagicMock(value="model badeffort"))
                    await pilot.pause(0.1)
                    screen.on_input_submitted(MagicMock(value="model high extra"))
                    await pilot.pause(0.1)
            rt.conn.close()

    async def test_models_screen_set_role_model_error(self) -> None:
        from threadharbor.tui.app import Dashboard, ThreadHarborTUI, ModelsScreen
        with TemporaryDirectory() as tmp:
            rt = _build_runtime(tmp)
            cfg_path = Path(tmp) / "threadharbor.toml"
            shutil.copy(rt.cfg.config_path, cfg_path)
            rt.cfg.config_path = cfg_path

            app = ThreadHarborTUI.__new__(ThreadHarborTUI)
            App.__init__(app)
            app.cfg = rt.cfg
            app.backfill_hours = None
            app.rt = rt
            app.manager = None
            app.intake = None
            app.slack_status = "starting"
            app.dashboard = Dashboard()

            with patch("agents.set_tracing_disabled"), \
                 patch("threadharbor.manager.AgentManager") as MockMgr, \
                 patch("threadharbor.manager.IntakeService") as MockIntake, \
                 patch("threadharbor.slack_app.SlackService", side_effect=RuntimeError("no app token")):
                MockMgr.return_value = MagicMock(close=AsyncMock(), intake_paused=False)
                MockIntake.return_value = MagicMock(catch_up=AsyncMock())
                app.manager = MockMgr.return_value
                app.intake = MockIntake.return_value

                async with app.run_test(size=(120, 40)) as pilot:
                    await pilot.pause(0.3)
                    app.push_screen(ModelsScreen())
                    await pilot.pause(0.3)
                    screen = app.screen
                    screen.table.move_cursor(row=0)
                    screen.on_input_submitted(MagicMock(value="bad-cli/xyz"))
                    await pilot.pause(0.1)
            rt.conn.close()


class StartBotTests(unittest.IsolatedAsyncioTestCase):
    async def test_start_bot_auth_failure(self) -> None:
        from threadharbor.tui.app import Dashboard, ThreadHarborTUI
        with TemporaryDirectory() as tmp:
            rt = _build_runtime(tmp)
            old_slack = rt.slack

            class FailSlack:
                async def bot_user_id(self):
                    raise RuntimeError("auth broken")
                async def auth_test(self):
                    raise RuntimeError("auth broken")
                async def close(self):
                    pass

            rt.slack = FailSlack()

            app = ThreadHarborTUI.__new__(ThreadHarborTUI)
            App.__init__(app)
            app.cfg = rt.cfg
            app.backfill_hours = None
            app.rt = rt
            app.manager = None
            app.intake = None
            app.slack_status = "starting"
            app.dashboard = Dashboard()

            with patch("agents.set_tracing_disabled"), \
                 patch("threadharbor.manager.AgentManager") as MockMgr, \
                 patch("threadharbor.manager.IntakeService") as MockIntake:
                MockMgr.return_value = MagicMock(close=AsyncMock(), intake_paused=False)
                MockIntake.return_value = MagicMock(catch_up=AsyncMock())
                app.manager = MockMgr.return_value
                app.intake = MockIntake.return_value

                async with app.run_test(size=(120, 40)) as pilot:
                    await pilot.pause(0.5)
                    self.assertEqual(app.slack_status, "auth failed")
            rt.conn.close()

    async def test_start_bot_catchup_failure(self) -> None:
        from threadharbor.tui.app import Dashboard, ThreadHarborTUI
        with TemporaryDirectory() as tmp:
            rt = _build_runtime(tmp)

            app = ThreadHarborTUI.__new__(ThreadHarborTUI)
            App.__init__(app)
            app.cfg = rt.cfg
            app.backfill_hours = 1.0
            app.rt = rt
            app.manager = None
            app.intake = None
            app.slack_status = "starting"
            app.dashboard = Dashboard()

            mock_intake = MagicMock()
            mock_intake.catch_up = AsyncMock(side_effect=RuntimeError("catch-up broke"))

            class MockSlackService:
                def __init__(self, rt):
                    pass
                async def start(self):
                    raise asyncio.CancelledError
                async def close(self):
                    pass

            with patch("agents.set_tracing_disabled"), \
                 patch("threadharbor.manager.AgentManager") as MockMgr, \
                 patch("threadharbor.manager.IntakeService", return_value=mock_intake), \
                 patch("threadharbor.slack_app.SlackService", MockSlackService):
                MockMgr.return_value = MagicMock(close=AsyncMock(), intake_paused=False)
                app.manager = MockMgr.return_value
                app.intake = mock_intake

                async with app.run_test(size=(120, 40)) as pilot:
                    await pilot.pause(0.5)
                    self.assertIn(app.slack_status, ("connected", "starting"))
            rt.conn.close()

    async def test_start_bot_slack_error(self) -> None:
        from threadharbor.tui.app import Dashboard, ThreadHarborTUI
        with TemporaryDirectory() as tmp:
            rt = _build_runtime(tmp)

            app = ThreadHarborTUI.__new__(ThreadHarborTUI)
            App.__init__(app)
            app.cfg = rt.cfg
            app.backfill_hours = None
            app.rt = rt
            app.manager = None
            app.intake = None
            app.slack_status = "starting"
            app.dashboard = Dashboard()

            mock_intake = MagicMock()
            mock_intake.catch_up = AsyncMock(return_value={})

            class ErrorSlackService:
                def __init__(self, rt):
                    pass
                async def start(self):
                    raise ConnectionError("socket died")
                async def close(self):
                    pass

            with patch("agents.set_tracing_disabled"), \
                 patch("threadharbor.manager.AgentManager") as MockMgr, \
                 patch("threadharbor.manager.IntakeService", return_value=mock_intake), \
                 patch("threadharbor.slack_app.SlackService", ErrorSlackService):
                MockMgr.return_value = MagicMock(close=AsyncMock(), intake_paused=False)
                app.manager = MockMgr.return_value
                app.intake = mock_intake

                async with app.run_test(size=(120, 40)) as pilot:
                    await pilot.pause(0.5)
                    self.assertEqual(app.slack_status, "disconnected")
            rt.conn.close()


class SetRoleModelTests(unittest.IsolatedAsyncioTestCase):
    async def test_set_role_model_cli_backend(self) -> None:
        from threadharbor.tui.app import Dashboard, ThreadHarborTUI
        with TemporaryDirectory() as tmp:
            rt = _build_runtime(tmp)
            cfg_path = Path(tmp) / "threadharbor.toml"
            shutil.copy(rt.cfg.config_path, cfg_path)
            rt.cfg.config_path = cfg_path

            app = ThreadHarborTUI.__new__(ThreadHarborTUI)
            App.__init__(app)
            app.cfg = rt.cfg
            app.backfill_hours = None
            app.rt = rt
            app.manager = None
            app.intake = None
            app.slack_status = "starting"
            app.dashboard = Dashboard()

            with patch("agents.set_tracing_disabled"), \
                 patch("threadharbor.manager.AgentManager") as MockMgr, \
                 patch("threadharbor.manager.IntakeService") as MockIntake, \
                 patch("threadharbor.slack_app.SlackService", side_effect=RuntimeError("no app token")):
                MockMgr.return_value = MagicMock(close=AsyncMock(), intake_paused=False)
                MockIntake.return_value = MagicMock(catch_up=AsyncMock())
                app.manager = MockMgr.return_value
                app.intake = MockIntake.return_value

                async with app.run_test(size=(120, 40)) as pilot:
                    await pilot.pause(0.3)
                    app.set_role_model("receptionist", "claude-cli/claude-fable-5", "high")
                    await pilot.pause(0.1)
                    self.assertEqual(app.cfg.role_models["receptionist"].model, "claude-cli/claude-fable-5")
                    app.set_role_model("receptionist", "claude-cli/claude-fable-5")
                    await pilot.pause(0.1)
            rt.conn.close()

    async def test_set_role_model_api_backend(self) -> None:
        from threadharbor.tui.app import Dashboard, ThreadHarborTUI
        with TemporaryDirectory() as tmp:
            rt = _build_runtime(tmp)
            cfg_path = Path(tmp) / "threadharbor.toml"
            shutil.copy(rt.cfg.config_path, cfg_path)
            rt.cfg.config_path = cfg_path

            app = ThreadHarborTUI.__new__(ThreadHarborTUI)
            App.__init__(app)
            app.cfg = rt.cfg
            app.backfill_hours = None
            app.rt = rt
            app.manager = None
            app.intake = None
            app.slack_status = "starting"
            app.dashboard = Dashboard()

            with patch("agents.set_tracing_disabled"), \
                 patch("threadharbor.manager.AgentManager") as MockMgr, \
                 patch("threadharbor.manager.IntakeService") as MockIntake, \
                 patch("threadharbor.slack_app.SlackService", side_effect=RuntimeError("no app token")):
                MockMgr.return_value = MagicMock(close=AsyncMock(), intake_paused=False)
                MockIntake.return_value = MagicMock(catch_up=AsyncMock())
                app.manager = MockMgr.return_value
                app.intake = MockIntake.return_value

                async with app.run_test(size=(120, 40)) as pilot:
                    await pilot.pause(0.3)
                    app.set_role_model("receptionist", "gpt-5.5", "high")
                    await pilot.pause(0.1)
                    self.assertEqual(app.cfg.role_models["receptionist"].model, "gpt-5.5")
            rt.conn.close()


class SelectedRunIdEdgeCases(unittest.IsolatedAsyncioTestCase):
    async def test_selected_run_id_value_error(self) -> None:
        from threadharbor.tui.app import Dashboard, ThreadHarborTUI
        with TemporaryDirectory() as tmp:
            rt = _build_runtime(tmp)
            _seed_data(rt.conn)

            app = ThreadHarborTUI.__new__(ThreadHarborTUI)
            App.__init__(app)
            app.cfg = rt.cfg
            app.backfill_hours = None
            app.rt = rt
            app.manager = None
            app.intake = None
            app.slack_status = "starting"
            app.dashboard = Dashboard()

            with patch("agents.set_tracing_disabled"), \
                 patch("threadharbor.manager.AgentManager") as MockMgr, \
                 patch("threadharbor.manager.IntakeService") as MockIntake, \
                 patch("threadharbor.slack_app.SlackService", side_effect=RuntimeError("no app token")):
                mock_mgr = MagicMock(close=AsyncMock(), intake_paused=False)
                MockMgr.return_value = mock_mgr
                MockIntake.return_value = MagicMock(catch_up=AsyncMock())
                app.manager = mock_mgr
                app.intake = MockIntake.return_value

                async with app.run_test(size=(120, 40)) as pilot:
                    await pilot.pause(0.3)
                    dashboard = app.screen
                    dashboard.table.add_row("not-a-number", "role", "model", "title", "status", "0", "-", "-", key="bad")
                    dashboard.table.move_cursor(row=dashboard.table.row_count - 1)
                    await pilot.pause(0.1)
                    result = dashboard._selected_run_id()
                    self.assertIsNone(result)
            rt.conn.close()


class DashboardOpenRunAndModelsTests(unittest.IsolatedAsyncioTestCase):
    async def test_action_open_run_with_selection(self) -> None:
        from threadharbor.tui.app import Dashboard, ThreadHarborTUI, RunDetailScreen
        with TemporaryDirectory() as tmp:
            rt = _build_runtime(tmp)
            _seed_data(rt.conn)

            app = ThreadHarborTUI.__new__(ThreadHarborTUI)
            App.__init__(app)
            app.cfg = rt.cfg
            app.backfill_hours = None
            app.rt = rt
            app.manager = None
            app.intake = None
            app.slack_status = "starting"
            app.dashboard = Dashboard()

            with patch("agents.set_tracing_disabled"), \
                 patch("threadharbor.manager.AgentManager") as MockMgr, \
                 patch("threadharbor.manager.IntakeService") as MockIntake, \
                 patch("threadharbor.slack_app.SlackService", side_effect=RuntimeError("no app token")):
                mock_mgr = MagicMock(close=AsyncMock(), intake_paused=False, cancel_run=MagicMock(return_value=True))
                MockMgr.return_value = mock_mgr
                MockIntake.return_value = MagicMock(catch_up=AsyncMock())
                app.manager = mock_mgr
                app.intake = MockIntake.return_value

                async with app.run_test(size=(120, 40)) as pilot:
                    await pilot.pause(0.3)
                    await pilot.press("down")
                    await pilot.pause(0.1)
                    app.screen.action_open_run()
                    await pilot.pause(0.3)
                    self.assertIsInstance(app.screen, RunDetailScreen)
                    await pilot.press("escape")
                    await pilot.pause(0.1)
            rt.conn.close()

    async def test_action_models_opens_screen(self) -> None:
        from threadharbor.tui.app import Dashboard, ThreadHarborTUI, ModelsScreen
        with TemporaryDirectory() as tmp:
            rt = _build_runtime(tmp)
            cfg_path = Path(tmp) / "threadharbor.toml"
            shutil.copy(rt.cfg.config_path, cfg_path)
            rt.cfg.config_path = cfg_path

            app = ThreadHarborTUI.__new__(ThreadHarborTUI)
            App.__init__(app)
            app.cfg = rt.cfg
            app.backfill_hours = None
            app.rt = rt
            app.manager = None
            app.intake = None
            app.slack_status = "starting"
            app.dashboard = Dashboard()

            with patch("agents.set_tracing_disabled"), \
                 patch("threadharbor.manager.AgentManager") as MockMgr, \
                 patch("threadharbor.manager.IntakeService") as MockIntake, \
                 patch("threadharbor.slack_app.SlackService", side_effect=RuntimeError("no app token")):
                MockMgr.return_value = MagicMock(close=AsyncMock(), intake_paused=False)
                MockIntake.return_value = MagicMock(catch_up=AsyncMock())
                app.manager = MockMgr.return_value
                app.intake = MockIntake.return_value

                async with app.run_test(size=(120, 40)) as pilot:
                    await pilot.pause(0.3)
                    app.screen.action_models()
                    await pilot.pause(0.3)
                    self.assertIsInstance(app.screen, ModelsScreen)
                    await pilot.press("escape")
                    await pilot.pause(0.1)
            rt.conn.close()

    async def test_upsert_new_run_scrolls(self) -> None:
        from threadharbor.tui.app import Dashboard, ThreadHarborTUI
        with TemporaryDirectory() as tmp:
            rt = _build_runtime(tmp)
            _seed_data(rt.conn)
            now = datetime.now(timezone.utc).isoformat()
            rt.conn.execute(
                "INSERT INTO agent_runs (id, channel_id, root_ts, role, model, status, "
                "input_tokens, output_tokens, turns, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (100, "C1", "1.0", "triage", "claude-opus-4-8", "queued", 0, 0, 0, now),
            )
            rt.conn.commit()

            app = ThreadHarborTUI.__new__(ThreadHarborTUI)
            App.__init__(app)
            app.cfg = rt.cfg
            app.backfill_hours = None
            app.rt = rt
            app.manager = None
            app.intake = None
            app.slack_status = "starting"
            app.dashboard = Dashboard()

            with patch("agents.set_tracing_disabled"), \
                 patch("threadharbor.manager.AgentManager") as MockMgr, \
                 patch("threadharbor.manager.IntakeService") as MockIntake, \
                 patch("threadharbor.slack_app.SlackService", side_effect=RuntimeError("no app token")):
                mock_mgr = MagicMock(close=AsyncMock(), intake_paused=False)
                MockMgr.return_value = mock_mgr
                MockIntake.return_value = MagicMock(catch_up=AsyncMock())
                app.manager = mock_mgr
                app.intake = MockIntake.return_value

                async with app.run_test(size=(120, 40)) as pilot:
                    await pilot.pause(0.3)
                    rt.conn.execute(
                        "INSERT INTO agent_runs (id, channel_id, root_ts, role, model, status, "
                        "input_tokens, output_tokens, turns, created_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (200, "C1", "1.0", "support", "gpt-5.5", "queued", 0, 0, 0, now),
                    )
                    rt.conn.commit()
                    app.screen.handle_bus_event({"topic": "run.created", "run_id": 200})
                    await pilot.pause(0.1)
            rt.conn.close()


class PumpBusTests(unittest.IsolatedAsyncioTestCase):
    async def test_pump_bus_on_run_detail_screen(self) -> None:
        from threadharbor.tui.app import Dashboard, ThreadHarborTUI, RunDetailScreen
        with TemporaryDirectory() as tmp:
            rt = _build_runtime(tmp)
            _seed_data(rt.conn)

            app = ThreadHarborTUI.__new__(ThreadHarborTUI)
            App.__init__(app)
            app.cfg = rt.cfg
            app.backfill_hours = None
            app.rt = rt
            app.manager = None
            app.intake = None
            app.slack_status = "starting"
            app.dashboard = Dashboard()

            with patch("agents.set_tracing_disabled"), \
                 patch("threadharbor.manager.AgentManager") as MockMgr, \
                 patch("threadharbor.manager.IntakeService") as MockIntake, \
                 patch("threadharbor.slack_app.SlackService", side_effect=RuntimeError("no app token")):
                mock_mgr = MagicMock(close=AsyncMock(), intake_paused=False, cancel_run=MagicMock(return_value=False))
                MockMgr.return_value = mock_mgr
                MockIntake.return_value = MagicMock(catch_up=AsyncMock())
                app.manager = mock_mgr
                app.intake = MockIntake.return_value

                async with app.run_test(size=(120, 40)) as pilot:
                    await pilot.pause(0.3)
                    app.push_screen(RunDetailScreen(3))
                    await pilot.pause(0.3)
                    rt.bus.publish("slack.connected")
                    await pilot.pause(0.1)
                    rt.bus.publish("run.created", run_id=1)
                    await pilot.pause(0.1)
            rt.conn.close()


class OnUnmountTests(unittest.IsolatedAsyncioTestCase):
    async def test_on_unmount_no_manager(self) -> None:
        from threadharbor.tui.app import Dashboard, ThreadHarborTUI
        with TemporaryDirectory() as tmp:
            rt = _build_runtime(tmp)

            app = ThreadHarborTUI.__new__(ThreadHarborTUI)
            App.__init__(app)
            app.cfg = rt.cfg
            app.backfill_hours = None
            app.rt = rt
            app.manager = None
            app.intake = None
            app.slack_status = "starting"
            app.dashboard = Dashboard()

            with patch("agents.set_tracing_disabled"), \
                 patch("threadharbor.manager.AgentManager") as MockMgr, \
                 patch("threadharbor.manager.IntakeService") as MockIntake, \
                 patch("threadharbor.slack_app.SlackService", side_effect=RuntimeError("no app token")):
                MockMgr.return_value = MagicMock(close=AsyncMock(), intake_paused=False)
                MockIntake.return_value = MagicMock(catch_up=AsyncMock())

                async with app.run_test(size=(120, 40)) as pilot:
                    await pilot.pause(0.3)
            rt.conn.close()


if __name__ == "__main__":
    unittest.main()
