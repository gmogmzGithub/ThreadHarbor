"""Additional tests for threadharbor/runtime.py — cover missing lines."""

from __future__ import annotations

import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from threadharbor.bus import Bus
from threadharbor.runtime import Runtime


class RuntimeCloseTests(unittest.IsolatedAsyncioTestCase):
    async def test_close_with_jira(self) -> None:
        slack = AsyncMock()
        jira = AsyncMock()
        toolbus = AsyncMock()
        rt = Runtime(
            cfg=MagicMock(), conn=MagicMock(), bus=Bus(), slack=slack,
            jira=jira, toolbus=toolbus,
        )
        await rt.close()
        slack.close.assert_awaited_once()
        jira.close.assert_awaited_once()
        toolbus.close.assert_awaited_once()

    async def test_close_without_jira_or_toolbus(self) -> None:
        slack = AsyncMock()
        rt = Runtime(cfg=MagicMock(), conn=MagicMock(), bus=Bus(), slack=slack)
        await rt.close()
        slack.close.assert_awaited_once()


class BuildRuntimeTests(unittest.TestCase):
    @patch("threadharbor.migrate.migrate_legacy_state")
    @patch("threadharbor.db.connect")
    @patch("threadharbor.db.init_schema")
    def test_build_runtime_creates_toolbus(self, mock_init, mock_connect, mock_migrate) -> None:
        from threadharbor.runtime import build_runtime

        cfg = MagicMock()
        cfg.slack_bot_token = "xoxb-fake"
        cfg.workspace_url = "https://test.slack.com"
        cfg.max_file_bytes = 100
        cfg.files_dir = "/tmp/files"
        cfg.local_dir = MagicMock()
        cfg.local_dir.__truediv__ = MagicMock(return_value="/tmp/toolbus.sock")
        cfg.jira_email = "test@test.com"
        cfg.jira_api_token = "token"
        mock_connect.return_value = MagicMock()

        rt = build_runtime(cfg)
        self.assertIsNotNone(rt.toolbus)
        self.assertIsNotNone(rt.jira)

    @patch("threadharbor.migrate.migrate_legacy_state")
    @patch("threadharbor.db.connect")
    @patch("threadharbor.db.init_schema")
    def test_build_runtime_no_jira(self, mock_init, mock_connect, mock_migrate) -> None:
        from threadharbor.runtime import build_runtime

        cfg = MagicMock()
        cfg.slack_bot_token = "xoxb-fake"
        cfg.workspace_url = "https://test.slack.com"
        cfg.max_file_bytes = 100
        cfg.files_dir = "/tmp/files"
        cfg.local_dir = MagicMock()
        cfg.local_dir.__truediv__ = MagicMock(return_value="/tmp/toolbus.sock")
        cfg.jira_email = ""
        cfg.jira_api_token = ""
        mock_connect.return_value = MagicMock()

        rt = build_runtime(cfg)
        self.assertIsNone(rt.jira)


if __name__ == "__main__":
    unittest.main()
