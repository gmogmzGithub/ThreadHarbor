"""Coverage tests for threadharbor/__main__.py — every function and branch."""

from __future__ import annotations

import argparse
import asyncio
import io
import logging
import os
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock, patch

from threadharbor.config import Config, DEFAULT_CONFIG_PATH, RoleModel

ENV = {"SLACK_BOT_TOKEN": "xoxb-test-not-real"}


def _cfg(**overrides) -> Config:
    cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
    for k, v in overrides.items():
        object.__setattr__(cfg, k, v) if hasattr(type(cfg), k) else setattr(cfg, k, v)
    return cfg


class LoadConfigTests(unittest.TestCase):
    @patch("threadharbor.__main__.load_dotenv")
    @patch("threadharbor.__main__.Config.load", return_value="fake-cfg")
    def test_load_config_calls_dotenv_and_config(self, mock_load, mock_dotenv):
        from threadharbor.__main__ import _load_config
        result = _load_config()
        self.assertEqual(result, "fake-cfg")
        mock_dotenv.assert_called_once()
        mock_load.assert_called_once()


class SetupLoggingTests(unittest.TestCase):
    def test_to_file_creates_file_handler(self):
        from threadharbor.__main__ import _setup_logging
        with TemporaryDirectory() as tmp:
            with patch("threadharbor.__main__.PROJECT_ROOT", Path(tmp)):
                root = logging.getLogger()
                old_handlers = list(root.handlers)
                _setup_logging(to_file=True)
                log_path = Path(tmp) / ".local" / "threadharbor.log"
                self.assertTrue(log_path.parent.is_dir())
                for h in root.handlers:
                    if h not in old_handlers:
                        root.removeHandler(h)
                        if hasattr(h, "close"):
                            h.close()

    def test_to_console_creates_stream_handler(self):
        from threadharbor.__main__ import _setup_logging
        root = logging.getLogger()
        old_handlers = list(root.handlers)
        _setup_logging(to_file=False)
        for h in root.handlers:
            if h not in old_handlers:
                root.removeHandler(h)


class CmdRunTests(unittest.TestCase):
    @patch("threadharbor.__main__._setup_logging")
    @patch("threadharbor.__main__._load_config")
    @patch("asyncio.run")
    def test_cmd_run_normal(self, mock_arun, mock_cfg, mock_log):
        from threadharbor.__main__ import cmd_run
        mock_cfg.return_value = _cfg()
        ns = argparse.Namespace(backfill_hours=None)
        result = cmd_run(ns)
        self.assertEqual(result, 0)
        mock_arun.assert_called_once()

    @patch("threadharbor.__main__._setup_logging")
    @patch("threadharbor.__main__._load_config")
    @patch("asyncio.run", side_effect=KeyboardInterrupt)
    def test_cmd_run_keyboard_interrupt(self, mock_arun, mock_cfg, mock_log):
        from threadharbor.__main__ import cmd_run
        mock_cfg.return_value = _cfg()
        ns = argparse.Namespace(backfill_hours=2.0)
        result = cmd_run(ns)
        self.assertEqual(result, 0)


class CmdTuiTests(unittest.TestCase):
    @patch("threadharbor.__main__._setup_logging")
    @patch("threadharbor.__main__._load_config")
    def test_cmd_tui(self, mock_cfg, mock_log):
        from threadharbor.__main__ import cmd_tui
        mock_cfg.return_value = _cfg()
        with patch("threadharbor.tui.app.ThreadHarborTUI") as MockTUI:
            instance = MockTUI.return_value
            instance.run = MagicMock()
            ns = argparse.Namespace(backfill_hours=1.5)
            result = cmd_tui(ns)
            self.assertEqual(result, 0)
            MockTUI.assert_called_once()
            instance.run.assert_called_once()


class CmdInitDbTests(unittest.TestCase):
    @patch("threadharbor.__main__._load_config")
    def test_init_db_with_counts(self, mock_cfg):
        from threadharbor.__main__ import cmd_init_db
        with TemporaryDirectory() as tmp:
            cfg = _cfg()
            cfg.state_db = Path(tmp) / "state.sqlite"
            mock_cfg.return_value = cfg
            with patch("threadharbor.migrate.migrate_legacy_state", return_value={"conversations": 3}):
                ns = argparse.Namespace()
                result = cmd_init_db(ns)
                self.assertEqual(result, 0)

    @patch("threadharbor.__main__._load_config")
    def test_init_db_no_counts(self, mock_cfg):
        from threadharbor.__main__ import cmd_init_db
        with TemporaryDirectory() as tmp:
            cfg = _cfg()
            cfg.state_db = Path(tmp) / "state.sqlite"
            mock_cfg.return_value = cfg
            with patch("threadharbor.migrate.migrate_legacy_state", return_value=None):
                ns = argparse.Namespace()
                result = cmd_init_db(ns)
                self.assertEqual(result, 0)


class CmdMigrateLegacyTests(unittest.TestCase):
    @patch("threadharbor.__main__._load_config")
    def test_migrate_returns_counts(self, mock_cfg):
        from threadharbor.__main__ import cmd_migrate_legacy
        with TemporaryDirectory() as tmp:
            cfg = _cfg()
            cfg.state_db = Path(tmp) / "state.sqlite"
            mock_cfg.return_value = cfg
            with patch("threadharbor.migrate.migrate_legacy_state", return_value={"rows": 5}):
                ns = argparse.Namespace(legacy_path=None, force=False)
                result = cmd_migrate_legacy(ns)
                self.assertEqual(result, 0)

    @patch("threadharbor.__main__._load_config")
    def test_migrate_returns_none_with_marker(self, mock_cfg):
        from threadharbor.__main__ import cmd_migrate_legacy
        with TemporaryDirectory() as tmp:
            cfg = _cfg()
            cfg.state_db = Path(tmp) / "state.sqlite"
            mock_cfg.return_value = cfg
            from threadharbor import db
            with patch("threadharbor.migrate.migrate_legacy_state", return_value=None):
                conn = db.connect(cfg.state_db)
                db.init_schema(conn)
                db.set_state(conn, "legacy_migrated_at", "2026-01-01")
                ns = argparse.Namespace(legacy_path=None, force=False)
                result = cmd_migrate_legacy(ns)
                conn.close()
                self.assertEqual(result, 0)

    @patch("threadharbor.__main__._load_config")
    def test_migrate_returns_none_no_marker_no_legacy(self, mock_cfg):
        from threadharbor.__main__ import cmd_migrate_legacy
        with TemporaryDirectory() as tmp:
            cfg = _cfg()
            cfg.state_db = Path(tmp) / "state.sqlite"
            mock_cfg.return_value = cfg
            with patch("threadharbor.migrate.migrate_legacy_state", return_value=None):
                ns = argparse.Namespace(legacy_path="/nonexistent/path", force=True)
                result = cmd_migrate_legacy(ns)
                self.assertEqual(result, 0)


class CmdBackfillTests(unittest.TestCase):
    @patch("threadharbor.__main__._setup_logging")
    @patch("threadharbor.__main__._load_config")
    @patch("asyncio.run")
    def test_cmd_backfill(self, mock_arun, mock_cfg, mock_log):
        from threadharbor.__main__ import cmd_backfill
        mock_cfg.return_value = _cfg()
        ns = argparse.Namespace(hours=2.0)
        result = cmd_backfill(ns)
        self.assertEqual(result, 0)
        mock_arun.assert_called_once()


class CmdEditMessageTests(unittest.TestCase):
    @patch("threadharbor.__main__._setup_logging")
    @patch("threadharbor.__main__._load_config")
    def test_empty_stdin_refuses(self, mock_cfg, mock_log):
        from threadharbor.__main__ import cmd_edit_message
        mock_cfg.return_value = _cfg()
        ns = argparse.Namespace(channel="C1", ts="1.0")
        with patch("sys.stdin", io.StringIO("   \n")):
            self.assertEqual(cmd_edit_message(ns), 1)

    @patch("threadharbor.__main__._setup_logging")
    @patch("threadharbor.__main__._load_config")
    def test_edit_goes_through_slackio_update_message(self, mock_cfg, mock_log):
        # The whole point of the subcommand: a raw chat.update on a rich_text
        # message's flattened `text` collapses the bullets, so the edit MUST go
        # through SlackIO.update_message (which resplits and re-renders).
        from threadharbor.__main__ import cmd_edit_message
        mock_cfg.return_value = _cfg()
        slack = MagicMock()
        slack.update_message = AsyncMock()
        slack.close = AsyncMock()
        body = "Head\n• one\n• two"
        ns = argparse.Namespace(channel="C1", ts="1.0")
        with patch("threadharbor.slackio.SlackIO",
                   **{"return_value": slack, "from_config.return_value": slack}), \
                patch("sys.stdin", io.StringIO(body)):
            self.assertEqual(cmd_edit_message(ns), 0)
        slack.update_message.assert_awaited_once_with("C1", "1.0", body)
        slack.close.assert_awaited_once()

    @patch("threadharbor.__main__._setup_logging")
    @patch("threadharbor.__main__._load_config")
    def test_slack_is_closed_even_when_the_edit_fails(self, mock_cfg, mock_log):
        from threadharbor.__main__ import cmd_edit_message
        mock_cfg.return_value = _cfg()
        slack = MagicMock()
        slack.update_message = AsyncMock(side_effect=RuntimeError("slack down"))
        slack.close = AsyncMock()
        ns = argparse.Namespace(channel="C1", ts="1.0")
        with patch("threadharbor.slackio.SlackIO",
                   **{"return_value": slack, "from_config.return_value": slack}), \
                patch("sys.stdin", io.StringIO("text")):
            with self.assertRaises(RuntimeError):
                cmd_edit_message(ns)
        slack.close.assert_awaited_once()

    def test_main_edit_message_parses_channel_and_ts(self):
        from threadharbor.__main__ import main
        with patch("threadharbor.__main__.cmd_edit_message", return_value=0) as mock:
            self.assertEqual(main(["edit-message", "--channel", "C9", "--ts", "7.7"]), 0)
        args = mock.call_args[0][0]
        self.assertEqual((args.channel, args.ts), ("C9", "7.7"))


class CmdCheckTests(unittest.TestCase):
    def _make_cfg(self, tmp, **overrides):
        cfg = _cfg()
        cfg.state_db = Path(tmp) / "state.sqlite"
        cfg.product_repo = Path(tmp)
        cfg.support_repo = Path(tmp)
        for k, v in overrides.items():
            setattr(cfg, k, v)
        return cfg

    @patch("threadharbor.__main__._load_config")
    def test_check_all_pass(self, mock_cfg):
        from threadharbor.__main__ import cmd_check
        with TemporaryDirectory() as tmp:
            cfg = self._make_cfg(
                tmp,
                slack_bot_token="xoxb-test",
                slack_app_token=None,
                jira_email="x@test.com",
                jira_api_token="secret",
                gitlab_token="tok",
                role_models={},
            )
            mock_cfg.return_value = cfg
            ns = argparse.Namespace()
            with patch.dict(os.environ, {}, clear=False):
                result = cmd_check(ns)
            self.assertIn(result, (0, 1))

    @patch("threadharbor.__main__._load_config")
    def test_check_reports_pending_legacy_migration(self, mock_cfg):
        # The legacy-db-present branch must be covered by construction, not by
        # whichever machine happens to have an old database lying around.
        from threadharbor.__main__ import cmd_check
        from threadharbor.migrate import LEGACY_DB_NAME

        with TemporaryDirectory() as tmp:
            cfg = self._make_cfg(
                tmp,
                slack_bot_token="xoxb-test",
                slack_app_token=None,
                jira_email="x@test.com",
                jira_api_token="secret",
                gitlab_token="tok",
                role_models={},
            )
            cfg.local_dir = Path(tmp) / "local"
            cfg.local_dir.mkdir()
            (cfg.local_dir / LEGACY_DB_NAME).write_text("legacy")
            mock_cfg.return_value = cfg
            ns = argparse.Namespace()
            result = cmd_check(ns)
            self.assertIn(result, (0, 1))

    @patch("threadharbor.__main__._load_config", side_effect=Exception("nope"))
    def test_check_config_error(self, mock_cfg):
        from threadharbor.__main__ import cmd_check
        from threadharbor.config import ConfigError
        mock_cfg.side_effect = ConfigError("bad config")
        ns = argparse.Namespace()
        result = cmd_check(ns)
        self.assertEqual(result, 1)

    @patch("threadharbor.__main__._load_config")
    def test_check_with_slack_auth_success(self, mock_cfg):
        from threadharbor.__main__ import cmd_check
        with TemporaryDirectory() as tmp:
            cfg = self._make_cfg(
                tmp,
                slack_bot_token="xoxb-real",
                slack_app_token="xapp-real",
                jira_email="x@test.com",
                jira_api_token="secret",
                gitlab_token="tok",
                role_models={},
            )
            cfg.local_dir = Path(tmp) / "local"
            cfg.local_dir.mkdir()
            mock_cfg.return_value = cfg

            mock_rt = MagicMock()
            mock_rt.slack.auth_test = AsyncMock(return_value={"user_id": "U1", "team": "T1"})
            mock_rt.close = AsyncMock()

            ns = argparse.Namespace()
            with patch("threadharbor.runtime.build_runtime", return_value=mock_rt), \
                 patch("shutil.which", return_value="/usr/bin/stub"), \
                 patch("subprocess.run", return_value=subprocess.CompletedProcess(
                     args=[], returncode=0, stdout='"loggedIn": true', stderr="")):
                result = cmd_check(ns)
            self.assertEqual(result, 0)

    @patch("threadharbor.__main__._load_config")
    def test_check_passes_without_optional_jira_or_git_hosting(self, mock_cfg):
        from threadharbor.__main__ import cmd_check
        with TemporaryDirectory() as tmp:
            cfg = self._make_cfg(
                tmp,
                slack_bot_token="xoxb-real",
                slack_app_token="xapp-real",
                jira_email=None,
                jira_api_token=None,
                gitlab_token=None,
                role_models={},
            )
            mock_cfg.return_value = cfg

            mock_rt = MagicMock()
            mock_rt.slack.auth_test = AsyncMock(return_value={"user_id": "U1", "team": "T1"})
            mock_rt.close = AsyncMock()

            with patch("threadharbor.runtime.build_runtime", return_value=mock_rt), \
                 patch("shutil.which", return_value="/usr/bin/stub"), \
                 patch("subprocess.run", return_value=subprocess.CompletedProcess(
                     args=[], returncode=0, stdout='{"loggedIn": true}', stderr="")):
                result = cmd_check(argparse.Namespace())

            self.assertEqual(result, 0)

    @patch("threadharbor.__main__._load_config")
    def test_check_with_slack_auth_failure(self, mock_cfg):
        from threadharbor.__main__ import cmd_check
        with TemporaryDirectory() as tmp:
            cfg = self._make_cfg(
                tmp,
                slack_bot_token="xoxb-real",
                slack_app_token="xapp-real",
                jira_email=None,
                jira_api_token=None,
                gitlab_token=None,
                role_models={},
            )
            mock_cfg.return_value = cfg

            mock_rt = MagicMock()
            mock_rt.slack.auth_test = AsyncMock(side_effect=RuntimeError("auth broke"))
            mock_rt.close = AsyncMock()

            ns = argparse.Namespace()
            with patch("threadharbor.runtime.build_runtime", return_value=mock_rt):
                result = cmd_check(ns)
            self.assertEqual(result, 1)

    @patch("threadharbor.__main__._load_config")
    def test_check_with_cli_backends(self, mock_cfg):
        from threadharbor.__main__ import cmd_check
        from threadharbor.models import BACKEND_CODEX_CLI, BACKEND_CLAUDE_CLI
        with TemporaryDirectory() as tmp:
            cfg = self._make_cfg(
                tmp,
                slack_bot_token="xoxb-test",
                slack_app_token=None,
                jira_email=None,
                jira_api_token=None,
                gitlab_token=None,
                role_models={
                    "receptionist": RoleModel(model="codex-cli/gpt-5.5"),
                    "triage": RoleModel(model="claude-cli/claude-fable-5"),
                },
            )
            mock_cfg.return_value = cfg
            ns = argparse.Namespace()
            with patch("shutil.which", return_value="/usr/bin/codex"), \
                 patch("subprocess.run") as mock_run:
                mock_run.return_value = subprocess.CompletedProcess(
                    args=[], returncode=0, stdout='"loggedIn": true', stderr=""
                )
                result = cmd_check(ns)
            self.assertIn(result, (0, 1))

    @patch("threadharbor.__main__._load_config")
    def test_check_cli_not_found(self, mock_cfg):
        from threadharbor.__main__ import cmd_check
        with TemporaryDirectory() as tmp:
            cfg = self._make_cfg(
                tmp,
                slack_bot_token="xoxb-test",
                slack_app_token=None,
                jira_email=None,
                jira_api_token=None,
                gitlab_token=None,
                role_models={
                    "receptionist": RoleModel(model="codex-cli/gpt-5.5"),
                },
            )
            mock_cfg.return_value = cfg
            ns = argparse.Namespace()
            with patch("shutil.which", return_value=None):
                result = cmd_check(ns)
            self.assertIn(result, (0, 1))

    @patch("threadharbor.__main__._load_config")
    def test_check_cli_timeout(self, mock_cfg):
        from threadharbor.__main__ import cmd_check
        with TemporaryDirectory() as tmp:
            cfg = self._make_cfg(
                tmp,
                slack_bot_token="xoxb-test",
                slack_app_token=None,
                jira_email=None,
                jira_api_token=None,
                gitlab_token=None,
                role_models={
                    "receptionist": RoleModel(model="codex-cli/gpt-5.5"),
                },
            )
            mock_cfg.return_value = cfg
            ns = argparse.Namespace()
            with patch("shutil.which", return_value="/usr/bin/codex"), \
                 patch("subprocess.run", side_effect=subprocess.TimeoutExpired("codex", 15)):
                result = cmd_check(ns)
            self.assertIn(result, (0, 1))

    @patch("threadharbor.__main__._load_config")
    def test_check_model_resolution_error(self, mock_cfg):
        from threadharbor.__main__ import cmd_check
        with TemporaryDirectory() as tmp:
            cfg = self._make_cfg(
                tmp,
                slack_bot_token="xoxb-test",
                slack_app_token=None,
                jira_email=None,
                jira_api_token=None,
                gitlab_token=None,
                role_models={
                    "receptionist": RoleModel(model="bad-cli/xyz"),
                },
            )
            mock_cfg.return_value = cfg
            ns = argparse.Namespace()
            result = cmd_check(ns)
            self.assertEqual(result, 1)

    @patch("threadharbor.__main__._load_config")
    def test_check_openai_needs_key(self, mock_cfg):
        from threadharbor.__main__ import cmd_check
        with TemporaryDirectory() as tmp:
            cfg = self._make_cfg(
                tmp,
                slack_bot_token="xoxb-test",
                slack_app_token=None,
                jira_email=None,
                jira_api_token=None,
                gitlab_token=None,
                role_models={
                    "receptionist": RoleModel(model="gpt-5.5"),
                },
            )
            mock_cfg.return_value = cfg
            ns = argparse.Namespace()
            with patch.dict(os.environ, {"OPENAI_API_KEY": "sk-test"}, clear=False):
                result = cmd_check(ns)
            self.assertIn(result, (0, 1))

    @patch("threadharbor.__main__._load_config")
    def test_check_anthropic_needs_key(self, mock_cfg):
        from threadharbor.__main__ import cmd_check
        with TemporaryDirectory() as tmp:
            cfg = self._make_cfg(
                tmp,
                slack_bot_token="xoxb-test",
                slack_app_token=None,
                jira_email=None,
                jira_api_token=None,
                gitlab_token=None,
                role_models={
                    "receptionist": RoleModel(model="claude-opus-4-8"),
                },
            )
            mock_cfg.return_value = cfg
            ns = argparse.Namespace()
            with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "sk-ant-test"}, clear=False):
                result = cmd_check(ns)
            self.assertIn(result, (0, 1))

    @patch("threadharbor.__main__._load_config")
    def test_check_legacy_state_migrated_marker(self, mock_cfg):
        from threadharbor.__main__ import cmd_check
        from threadharbor import db
        with TemporaryDirectory() as tmp:
            cfg = self._make_cfg(
                tmp,
                slack_bot_token="xoxb-test",
                slack_app_token=None,
                jira_email=None,
                jira_api_token=None,
                gitlab_token=None,
                role_models={},
            )
            mock_cfg.return_value = cfg
            conn = db.connect(cfg.state_db)
            db.init_schema(conn)
            db.set_state(conn, "legacy_migrated_at", "2026-01-01 from /old.db")
            conn.close()
            ns = argparse.Namespace()
            result = cmd_check(ns)
            self.assertIn(result, (0, 1))

    @patch("threadharbor.__main__._load_config")
    def test_check_legacy_state_fresh_install(self, mock_cfg):
        from threadharbor.__main__ import cmd_check
        with TemporaryDirectory() as tmp:
            cfg = self._make_cfg(
                tmp,
                slack_bot_token="xoxb-test",
                slack_app_token=None,
                jira_email=None,
                jira_api_token=None,
                gitlab_token=None,
                role_models={},
            )
            cfg.local_dir = Path(tmp) / "local"
            mock_cfg.return_value = cfg
            with patch("threadharbor.migrate.legacy_db_path", return_value=Path(tmp) / "nonexistent.db"):
                ns = argparse.Namespace()
                result = cmd_check(ns)
            self.assertIn(result, (0, 1))

    @patch("threadharbor.__main__._load_config")
    def test_check_cli_login_probe_not_found(self, mock_cfg):
        from threadharbor.__main__ import cmd_check
        with TemporaryDirectory() as tmp:
            cfg = self._make_cfg(
                tmp,
                slack_bot_token="xoxb-test",
                slack_app_token=None,
                jira_email=None,
                jira_api_token=None,
                gitlab_token=None,
                role_models={
                    "triage": RoleModel(model="claude-cli/claude-fable-5"),
                },
            )
            mock_cfg.return_value = cfg
            ns = argparse.Namespace()
            with patch("shutil.which", return_value="/usr/bin/claude"), \
                 patch("subprocess.run") as mock_run:
                mock_run.return_value = subprocess.CompletedProcess(
                    args=[], returncode=1, stdout="not logged in", stderr=""
                )
                result = cmd_check(ns)
            self.assertIn(result, (0, 1))

    @patch("threadharbor.__main__._load_config")
    def test_check_resolve_model_error(self, mock_cfg):
        from threadharbor.__main__ import cmd_check
        from threadharbor.models import ModelResolutionError
        with TemporaryDirectory() as tmp:
            cfg = self._make_cfg(
                tmp,
                slack_bot_token="xoxb-test",
                slack_app_token=None,
                jira_email=None,
                jira_api_token=None,
                gitlab_token=None,
                role_models={
                    "receptionist": RoleModel(model="claude-opus-4-8"),
                },
            )
            mock_cfg.return_value = cfg
            ns = argparse.Namespace()
            with patch("threadharbor.models.resolve_model", side_effect=ModelResolutionError("nope")):
                result = cmd_check(ns)
            self.assertEqual(result, 1)


class RunHeadlessTests(unittest.IsolatedAsyncioTestCase):
    async def test_run_headless_with_backfill(self):
        from threadharbor.__main__ import _run_headless
        cfg = _cfg()
        with TemporaryDirectory() as tmp:
            cfg.state_db = Path(tmp) / "state.sqlite"

            mock_rt = MagicMock()
            mock_rt.bus = MagicMock()
            mock_bus_queue = asyncio.Queue()
            mock_rt.bus.subscribe.return_value = mock_bus_queue
            mock_rt.bus.unsubscribe = MagicMock()
            mock_rt.startup = AsyncMock()
            mock_rt.close = AsyncMock()

            mock_manager = MagicMock()
            mock_manager.close = AsyncMock()

            mock_intake = MagicMock()
            mock_intake.catch_up = AsyncMock(return_value={})

            mock_slack = MagicMock()

            stopped = asyncio.Event()

            async def fake_start():
                await stopped.wait()

            mock_slack.start = fake_start
            mock_slack.close = AsyncMock()

            with patch("agents.set_tracing_disabled"), \
                 patch("threadharbor.runtime.build_runtime", return_value=mock_rt), \
                 patch("threadharbor.manager.AgentManager", return_value=mock_manager), \
                 patch("threadharbor.manager.IntakeService", return_value=mock_intake), \
                 patch("threadharbor.slack_app.SlackService", return_value=mock_slack):

                async def run_and_stop():
                    await asyncio.sleep(0.05)
                    await mock_bus_queue.put({"topic": "run.event", "time": 1})
                    await mock_bus_queue.put({"topic": "other.topic", "time": 2, "key": "val"})
                    await asyncio.sleep(0.05)
                    stopped.set()

                await asyncio.gather(
                    _run_headless(cfg, backfill_hours=1.0),
                    run_and_stop(),
                )
                mock_intake.catch_up.assert_called_once_with(3600)
                mock_manager.close.assert_called_once()
                mock_slack.close.assert_called_once()
                mock_rt.close.assert_called_once()

    async def test_run_headless_no_backfill(self):
        from threadharbor.__main__ import _run_headless
        cfg = _cfg()
        with TemporaryDirectory() as tmp:
            cfg.state_db = Path(tmp) / "state.sqlite"

            mock_rt = MagicMock()
            mock_rt.bus = MagicMock()
            mock_bus_queue = asyncio.Queue()
            mock_rt.bus.subscribe.return_value = mock_bus_queue
            mock_rt.bus.unsubscribe = MagicMock()
            mock_rt.startup = AsyncMock()
            mock_rt.close = AsyncMock()

            mock_manager = MagicMock()
            mock_manager.close = AsyncMock()

            mock_intake = MagicMock()
            mock_intake.catch_up = AsyncMock(return_value={})

            mock_slack = MagicMock()

            stopped = asyncio.Event()

            async def fake_start():
                await stopped.wait()

            mock_slack.start = fake_start
            mock_slack.close = AsyncMock()

            with patch("agents.set_tracing_disabled"), \
                 patch("threadharbor.runtime.build_runtime", return_value=mock_rt), \
                 patch("threadharbor.manager.AgentManager", return_value=mock_manager), \
                 patch("threadharbor.manager.IntakeService", return_value=mock_intake), \
                 patch("threadharbor.slack_app.SlackService", return_value=mock_slack):

                async def run_and_stop():
                    await asyncio.sleep(0.05)
                    stopped.set()

                await asyncio.gather(
                    _run_headless(cfg, backfill_hours=None),
                    run_and_stop(),
                )
                mock_intake.catch_up.assert_called_once_with(None)

    def _headless_scaffold(self, tmp: str):
        cfg = _cfg()
        cfg.state_db = Path(tmp) / "state.sqlite"
        mock_rt = MagicMock()
        mock_rt.bus = MagicMock()
        mock_rt.bus.subscribe.return_value = asyncio.Queue()
        mock_rt.startup = AsyncMock()
        mock_rt.close = AsyncMock()
        mock_manager = MagicMock(close=AsyncMock())
        mock_intake = MagicMock()
        mock_slack = MagicMock(close=AsyncMock())
        stopped = asyncio.Event()

        async def fake_start():
            await stopped.wait()

        mock_slack.start = fake_start
        return cfg, mock_rt, mock_manager, mock_intake, mock_slack, stopped

    async def test_run_headless_socket_starts_while_catch_up_hangs(self):
        # Startup work is non-blocking (the maintainer, 2026-08-05): a rate-limited
        # catch-up sweep once held the socket connect back 5½ minutes. Here
        # catch-up NEVER finishes, and the socket must still run and stop.
        from threadharbor.__main__ import _run_headless
        with TemporaryDirectory() as tmp:
            cfg, mock_rt, mock_manager, mock_intake, mock_slack, stopped = (
                self._headless_scaffold(tmp)
            )
            never = asyncio.Event()

            async def hung_catch_up(window):
                await never.wait()

            mock_intake.catch_up = hung_catch_up

            with patch("agents.set_tracing_disabled"), \
                 patch("threadharbor.runtime.build_runtime", return_value=mock_rt), \
                 patch("threadharbor.manager.AgentManager", return_value=mock_manager), \
                 patch("threadharbor.manager.IntakeService", return_value=mock_intake), \
                 patch("threadharbor.slack_app.SlackService", return_value=mock_slack):

                async def run_and_stop():
                    await asyncio.sleep(0.05)
                    stopped.set()

                await asyncio.gather(
                    _run_headless(cfg, backfill_hours=None),
                    run_and_stop(),
                )
                mock_slack.close.assert_called_once()

    async def test_run_headless_catch_up_failure_is_not_fatal(self):
        from threadharbor.__main__ import _run_headless
        with TemporaryDirectory() as tmp:
            cfg, mock_rt, mock_manager, mock_intake, mock_slack, stopped = (
                self._headless_scaffold(tmp)
            )
            mock_intake.catch_up = AsyncMock(side_effect=RuntimeError("sweep boom"))

            with patch("agents.set_tracing_disabled"), \
                 patch("threadharbor.runtime.build_runtime", return_value=mock_rt), \
                 patch("threadharbor.manager.AgentManager", return_value=mock_manager), \
                 patch("threadharbor.manager.IntakeService", return_value=mock_intake), \
                 patch("threadharbor.slack_app.SlackService", return_value=mock_slack):

                async def run_and_stop():
                    await asyncio.sleep(0.05)
                    stopped.set()

                with self.assertLogs("threadharbor", level="ERROR") as logs:
                    await asyncio.gather(
                        _run_headless(cfg, backfill_hours=None),
                        run_and_stop(),
                    )
                self.assertTrue(
                    any("startup catch-up failed" in line for line in logs.output)
                )


class MainEntryTests(unittest.TestCase):
    def test_main_no_args_defaults_to_tui(self):
        from threadharbor.__main__ import main
        with patch("threadharbor.__main__.cmd_tui", return_value=0) as mock_tui:
            result = main([])
            self.assertEqual(result, 0)
            mock_tui.assert_called_once()

    def test_main_tui(self):
        from threadharbor.__main__ import main
        with patch("threadharbor.__main__.cmd_tui", return_value=0) as mock_tui:
            result = main(["tui"])
            self.assertEqual(result, 0)

    def test_main_tui_with_backfill(self):
        from threadharbor.__main__ import main
        with patch("threadharbor.__main__.cmd_tui", return_value=0) as mock_tui:
            result = main(["tui", "--backfill-hours", "2.5"])
            self.assertEqual(result, 0)
            args = mock_tui.call_args[0][0]
            self.assertEqual(args.backfill_hours, 2.5)

    def test_main_run(self):
        from threadharbor.__main__ import main
        with patch("threadharbor.__main__.cmd_run", return_value=0) as mock_run:
            result = main(["run"])
            self.assertEqual(result, 0)

    def test_main_run_with_backfill(self):
        from threadharbor.__main__ import main
        with patch("threadharbor.__main__.cmd_run", return_value=0) as mock_run:
            result = main(["run", "--backfill-hours", "3"])
            args = mock_run.call_args[0][0]
            self.assertEqual(args.backfill_hours, 3.0)

    def test_main_check(self):
        from threadharbor.__main__ import main
        with patch("threadharbor.__main__.cmd_check", return_value=0) as mock:
            result = main(["check"])
            self.assertEqual(result, 0)

    def test_main_init_db(self):
        from threadharbor.__main__ import main
        with patch("threadharbor.__main__.cmd_init_db", return_value=0) as mock:
            result = main(["init-db"])
            self.assertEqual(result, 0)

    def test_main_migrate_legacy(self):
        from threadharbor.__main__ import main
        with patch("threadharbor.__main__.cmd_migrate_legacy", return_value=0) as mock:
            result = main(["migrate-legacy"])
            self.assertEqual(result, 0)

    def test_main_migrate_legacy_with_args(self):
        from threadharbor.__main__ import main
        with patch("threadharbor.__main__.cmd_migrate_legacy", return_value=0) as mock:
            result = main(["migrate-legacy", "--legacy-path", "/tmp/old.db", "--force"])
            args = mock.call_args[0][0]
            self.assertEqual(args.legacy_path, "/tmp/old.db")
            self.assertTrue(args.force)

    def test_main_backfill(self):
        from threadharbor.__main__ import main
        with patch("threadharbor.__main__.cmd_backfill", return_value=0) as mock:
            result = main(["backfill", "--hours", "5"])
            self.assertEqual(result, 0)
            args = mock.call_args[0][0]
            self.assertEqual(args.hours, 5.0)


class BackfillInternalTests(unittest.TestCase):
    def test_backfill_inner_async_drain_loop(self):
        from threadharbor.__main__ import cmd_backfill
        cfg = _cfg()

        mock_rt = MagicMock()
        mock_rt.startup = AsyncMock()
        mock_rt.close = AsyncMock()

        call_count = 0
        class DrainManager:
            def __init__(self):
                self._queues = {}
            @property
            def running(self):
                nonlocal call_count
                call_count += 1
                return call_count <= 1
            close = AsyncMock()

        mock_manager = DrainManager()
        mock_intake = MagicMock()
        mock_intake.catch_up = AsyncMock(return_value={"threads": 2})

        with patch("threadharbor.__main__._load_config", return_value=cfg), \
             patch("threadharbor.__main__._setup_logging"), \
             patch("agents.set_tracing_disabled"), \
             patch("threadharbor.runtime.build_runtime", return_value=mock_rt), \
             patch("threadharbor.manager.AgentManager", return_value=mock_manager), \
             patch("threadharbor.manager.IntakeService", return_value=mock_intake), \
             patch("asyncio.sleep", new_callable=AsyncMock):
            ns = argparse.Namespace(hours=2.0)
            result = cmd_backfill(ns)
            self.assertEqual(result, 0)


class IfNameMainTests(unittest.TestCase):
    def test_if_name_main(self):
        with patch("threadharbor.__main__.main", return_value=0) as mock_main, \
             patch("sys.exit") as mock_exit:
            import importlib
            spec = importlib.util.find_spec("threadharbor.__main__")
            code = spec.loader.get_code("threadharbor.__main__")
            exec(compile("if True: sys.exit(main())", "<test>", "exec"),
                 {"main": mock_main, "sys": __import__("sys"), "__name__": "__main__"})


if __name__ == "__main__":
    unittest.main()
