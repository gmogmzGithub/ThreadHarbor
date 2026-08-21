"""Shared runtime container wiring config, clients, state, and services."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .bus import Bus
from .config import Config
from .jira_client import JiraClient
from .slackio import SlackIO
from .toolbus import ToolBus

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .manager import AgentManager, IntakeService


@dataclass
class Runtime:
    cfg: Config
    conn: sqlite3.Connection
    bus: Bus
    slack: SlackIO
    jira: JiraClient | None = None
    toolbus: ToolBus | None = None
    manager: "AgentManager | None" = None
    intake: "IntakeService | None" = None
    bot_user_id: str | None = None

    async def startup(self) -> None:
        if self.toolbus is not None:
            await self.toolbus.start()
        self.bot_user_id = await self.slack.bot_user_id()
        self.bus.publish("bot.ready", bot_user_id=self.bot_user_id)

    async def close(self) -> None:
        await self.slack.close()
        if self.jira is not None:
            await self.jira.close()
        if self.toolbus is not None:
            await self.toolbus.close()

    def require_jira(self) -> JiraClient:
        if self.jira is None:
            raise RuntimeError(
                "Jira is not configured. Set JIRA_EMAIL and JIRA_API_TOKEN in .env."
            )
        return self.jira


def build_runtime(cfg: Config) -> Runtime:
    from . import db
    from .migrate import migrate_legacy_state

    cfg.ensure_local_dirs()
    conn = db.connect(cfg.state_db)
    db.init_schema(conn)
    # First boot: carry over the legacy router's persisted state (cursors,
    # conversations, Jira intake, approvals, ...). Idempotent, read-only source.
    migrate_legacy_state(conn, cfg)
    slack = SlackIO.from_config(cfg)
    jira: JiraClient | None = None
    if cfg.jira_email and cfg.jira_api_token:
        jira = JiraClient(cfg.jira_email, cfg.jira_api_token)
    toolbus = ToolBus(cfg.local_dir / "toolbus.sock")
    return Runtime(cfg=cfg, conn=conn, bus=Bus(), slack=slack, jira=jira, toolbus=toolbus)
