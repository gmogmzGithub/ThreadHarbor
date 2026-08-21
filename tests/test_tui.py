"""TUI smoke test: mounts the app with a fake Slack layer and no app token,
verifying the dashboard renders and degrades gracefully without network."""

from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from threadharbor.config import Config, DEFAULT_CONFIG_PATH

ENV = {"SLACK_BOT_TOKEN": "xoxb-test-not-real"}  # no SLACK_APP_TOKEN on purpose


class FakeSlack:
    async def bot_user_id(self) -> str:
        return "U0BOT"

    async def auth_test(self) -> dict:
        return {"user_id": "U0BOT", "team": "test"}

    async def close(self) -> None:
        pass


class TuiSmokeTests(unittest.IsolatedAsyncioTestCase):
    async def test_dashboard_mounts_without_app_token(self) -> None:
        from threadharbor.tui.app import Dashboard, ThreadHarborTUI

        with TemporaryDirectory() as tmp:
            cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
            cfg.state_db = Path(tmp) / "state.sqlite"
            cfg.sessions_db = Path(tmp) / "sessions.sqlite"
            # ThreadHarborTUI calls build_runtime(cfg), which anchors the ToolBus at
            # local_dir/toolbus.sock — leaving this on the repo's real .local
            # deleted the LIVE bot's socket on teardown (2026-07-10 outage).
            cfg.local_dir = Path(tmp) / "local"
            cfg.files_dir = Path(tmp) / "local" / "files"
            cfg.worktrees_dir = Path(tmp) / "local" / "worktrees"
            app = ThreadHarborTUI(cfg)
            await app.rt.slack.close()
            app.rt.slack = FakeSlack()  # type: ignore[assignment]
            async with app.run_test() as pilot:
                await pilot.pause(0.2)
                self.assertIsInstance(app.screen, Dashboard)
                self.assertEqual(app.slack_status, "no app token")
                table = app.screen.table
                self.assertEqual(table.row_count, 0)
            app.rt.conn.close()


if __name__ == "__main__":
    unittest.main()
