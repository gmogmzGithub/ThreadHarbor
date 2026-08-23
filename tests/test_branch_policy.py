"""Per-channel branch policy: base branch override and dual-MR port briefing."""

from __future__ import annotations

import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from threadharbor.config import ChannelConfig, Config, DEFAULT_CONFIG_PATH
from threadharbor.convo import Conversation, insert_conversation
from threadharbor.manager import AgentManager, Job
from threadharbor.runs import RunRecorder
from threadharbor.tools import ToolCtx

from .test_manager import ENV
from .test_manager_coverage import _make_rt

HELP_BIG = "C0HELPBIG"


class BranchPolicyConfigTests(unittest.TestCase):
    def test_policy_resolution(self) -> None:
        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        cfg.channels = list(cfg.channels) + [
            ChannelConfig(
                id=HELP_BIG, name="help-big", triage="agentic",
                product_branch="beta-latest", also_port_to=("pre-beta-tmp",),
            )
        ]
        self.assertEqual(
            cfg.branch_policy_for(HELP_BIG), ("beta-latest", ("pre-beta-tmp",))
        )
        # Channels without overrides inherit the global base and no ports.
        base, ports = cfg.branch_policy_for(next(c.id for c in cfg.channels if c.id))
        self.assertEqual(base, cfg.product_branch)
        self.assertEqual(ports, ())
        self.assertEqual(cfg.branch_policy_for("C0UNKNOWN"), (cfg.product_branch, ()))

    def test_toml_fields_parse(self) -> None:
        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        help_channel = cfg.channel("C000HELP")
        self.assertIsNotNone(help_channel)
        # The public example uses the conventional default branch.
        self.assertEqual(help_channel.product_branch, "main")
        self.assertEqual(help_channel.also_port_to, ())


class PrepareDebuggingBranchPolicyTests(unittest.IsolatedAsyncioTestCase):
    async def test_port_branches_reach_worktree_and_brief(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            cfg.channels = list(cfg.channels) + [
                ChannelConfig(
                    id=HELP_BIG, name="help-big", triage="agentic",
                    product_branch="beta-latest", also_port_to=("pre-beta-tmp",),
                )
            ]
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=HELP_BIG, root_ts="9.0", root_text="oauth loops",
                status="active",
            ))
            rt.conn.execute(
                "INSERT INTO debug_investigations (channel_id, root_ts, file_id, source_path, "
                "jira_issue_key, status, created_at, updated_at) "
                "VALUES (?, ?, 'F9', '', 'ISSUE-9', 'fix_requested', '2026-01-01', '2026-01-01')",
                (HELP_BIG, "9.0"),
            )
            rt.conn.commit()
            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id=HELP_BIG, root_ts="9.0",
                role="debugging", model="stub", job={}, input_summary="t",
            )
            toolctx = ToolCtx(
                rt=rt, conv=conv, recorder=recorder, run_id=recorder.run_id,
                job_payload={"file_id": "F9", "jira_key": "ISSUE-9", "evidence_summary": "loops"},
            )
            job = Job("debugging", HELP_BIG, "9.0",
                      {"file_id": "F9", "jira_key": "ISSUE-9", "evidence_summary": "loops"})
            with patch("threadharbor.manager.prepare_worktree", new_callable=AsyncMock,
                       return_value=Path(tmp) / "wt") as prepare_mock:
                (Path(tmp) / "wt").mkdir()
                input_text = await mgr._prepare_debugging(job, conv, toolctx, recorder)
            # Worktree based on the channel's branch, not the global default.
            self.assertEqual(prepare_mock.await_args.args[1], "beta-latest")
            self.assertEqual(toolctx.repo_branch, "beta-latest")
            self.assertEqual(toolctx.job_payload["port_branches"], ["pre-beta-tmp"])
            self.assertIn("BRANCH POLICY", input_text)
            self.assertIn("ported to: pre-beta-tmp", input_text)
            self.assertIn("beta-latest", input_text)
            await mgr.close()
            rt.conn.close()

    async def test_no_ports_no_policy_block(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id="C0ENG", root_ts="8.0", root_text="fix", status="active",
            ))
            rt.conn.execute(
                "INSERT INTO debug_investigations (channel_id, root_ts, file_id, source_path, "
                "jira_issue_key, status, created_at, updated_at) "
                "VALUES ('C0ENG', '8.0', 'F8', '', 'ISSUE-8', 'fix_requested', '2026-01-01', '2026-01-01')",
            )
            rt.conn.commit()
            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id="C0ENG", root_ts="8.0",
                role="debugging", model="stub", job={}, input_summary="t",
            )
            toolctx = ToolCtx(
                rt=rt, conv=conv, recorder=recorder, run_id=recorder.run_id,
                job_payload={"file_id": "F8", "jira_key": "ISSUE-8", "evidence_summary": "x"},
            )
            job = Job("debugging", "C0ENG", "8.0",
                      {"file_id": "F8", "jira_key": "ISSUE-8", "evidence_summary": "x"})
            with patch("threadharbor.manager.prepare_worktree", new_callable=AsyncMock,
                       return_value=Path(tmp) / "wt8"):
                (Path(tmp) / "wt8").mkdir()
                input_text = await mgr._prepare_debugging(job, conv, toolctx, recorder)
            self.assertNotIn("BRANCH POLICY", input_text)
            self.assertEqual(toolctx.job_payload["port_branches"], [])
            await mgr.close()
            rt.conn.close()


if __name__ == "__main__":
    unittest.main()
