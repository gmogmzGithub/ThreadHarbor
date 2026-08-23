"""Supervisor CLIs: delete-message, nudge, replan.

These are the operator's repair kit — deterministic, no agent in the loop —
so each command's happy path and each refusal must stay exact.
"""

from __future__ import annotations

import asyncio
import io
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from threadharbor import db
from threadharbor.__main__ import (
    _PLAN_FALLBACK_MARKER,
    cmd_delete_message,
    cmd_nudge,
    cmd_replan,
    main,
)


def _cfg(tmp: str) -> SimpleNamespace:
    local = Path(tmp)
    return SimpleNamespace(
        state_db=local / "state.sqlite",
        local_dir=local,
        slack_bot_token="xoxb-test",
        workspace_url="https://example.slack.com",
        max_file_bytes=1024,
        files_dir=local / "files",
        integration_bridge_url="http://127.0.0.1:1/mcp",
        integration_bridge_token_file="",
    )


class FakeSlackIO:
    instances: list["FakeSlackIO"] = []
    thread: list[dict] = []

    def __init__(self, token, *, workspace_url=None, max_file_bytes=0, files_dir=None):
        self.deleted: list[tuple[str, str]] = []
        self.updated: list[tuple[str, str, str]] = []
        self.posted: list[tuple[str, str, str]] = []
        FakeSlackIO.instances.append(self)

    @classmethod
    def from_config(cls, cfg):
        return cls(
            cfg.slack_bot_token,
            workspace_url=cfg.workspace_url,
            max_file_bytes=cfg.max_file_bytes,
            files_dir=cfg.files_dir,
        )

    async def fetch_thread(self, channel, root_ts):
        return list(FakeSlackIO.thread)

    async def update_message(self, channel, ts, text):
        self.updated.append((channel, ts, text))

    async def delete_message(self, channel, ts):
        self.deleted.append((channel, ts))

    async def post_message(self, channel, text, thread_ts=None):
        self.posted.append((channel, text, thread_ts))
        return "999.000"

    async def close(self):
        return None


class DeleteMessageTests(unittest.TestCase):
    def test_deletes_through_slackio(self) -> None:
        FakeSlackIO.instances.clear()
        with TemporaryDirectory() as tmp:
            with patch("threadharbor.__main__._load_config", return_value=_cfg(tmp)), \
                 patch("threadharbor.__main__._setup_logging"), \
                 patch("threadharbor.slackio.SlackIO", FakeSlackIO):
                code = cmd_delete_message(SimpleNamespace(channel="C1", ts="1.5"))
        self.assertEqual(code, 0)
        self.assertEqual(FakeSlackIO.instances[-1].deleted, [("C1", "1.5")])


class NudgeCliTests(unittest.TestCase):
    def test_empty_stdin_refuses(self) -> None:
        with TemporaryDirectory() as tmp:
            with patch("threadharbor.__main__._load_config", return_value=_cfg(tmp)), \
                 patch("threadharbor.__main__._setup_logging"), \
                 patch("sys.stdin", io.StringIO("   ")):
                code = cmd_nudge(SimpleNamespace(channel="C1", ts="1.0", role=""))
        self.assertEqual(code, 1)

    def test_no_socket_reports_bot_down(self) -> None:
        with TemporaryDirectory() as tmp:
            with patch("threadharbor.__main__._load_config", return_value=_cfg(tmp)), \
                 patch("threadharbor.__main__._setup_logging"), \
                 patch("sys.stdin", io.StringIO("do the thing")):
                code = cmd_nudge(SimpleNamespace(channel="C1", ts="1.0", role=""))
        self.assertEqual(code, 1)

    def test_round_trip_over_the_socket(self) -> None:
        with TemporaryDirectory() as tmp:
            cfg = _cfg(tmp)
            received: list[dict] = []

            async def _run() -> int:
                async def serve(reader, writer):
                    line = await reader.readline()
                    received.append(json.loads(line))
                    writer.write(
                        json.dumps({"ok": True, "result": "Queued run 5 on C1:1.0"}).encode()
                        + b"\n"
                    )
                    await writer.drain()
                    writer.close()

                server = await asyncio.start_unix_server(
                    serve, path=str(cfg.local_dir / "toolbus.sock")
                )
                try:
                    return await asyncio.to_thread(self._invoke, cfg)
                finally:
                    server.close()

            code = asyncio.run(_run())
        self.assertEqual(code, 0)
        self.assertEqual(received[0]["op"], "operator_nudge")
        self.assertEqual(received[0]["instruction"], "answer the review")
        self.assertEqual(received[0]["role"], "engineering")

    @staticmethod
    def _invoke(cfg) -> int:
        with patch("threadharbor.__main__._load_config", return_value=cfg), \
             patch("threadharbor.__main__._setup_logging"), \
             patch("sys.stdin", io.StringIO("answer the review")):
            return cmd_nudge(SimpleNamespace(channel="C1", ts="1.0", role="engineering"))


def _seed_investigation(tmp: str, *, plan_doc_url: str = "") -> None:
    conn = db.connect(Path(tmp) / "state.sqlite")
    db.init_schema(conn)
    conn.execute(
        "INSERT INTO debug_investigations (channel_id, root_ts, file_id, source_path, "
        "status, created_at, updated_at, investigation_channel_id, investigation_root_ts, "
        "jira_issue_key, plan_doc_url) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("C0HELP", "10.0", "F1", "/tmp/x.zip", "plan_approval_pending",
         "2026-08-03T00:00:00+00:00", "2026-08-03T00:00:00+00:00",
         "C0ENG", "20.0", "ISSUE-397", plan_doc_url),
    )
    conn.execute(
        "INSERT INTO conversations (channel_id, root_ts, kind, status, root_text, "
        "permalink, created_at, updated_at) VALUES (?, ?, 'support', 'active', 'bug', "
        "'https://example.slack.com/archives/C0HELP/p10', ?, ?)",
        ("C0HELP", "10.0", "2026-08-03T00:00:00+00:00", "2026-08-03T00:00:00+00:00"),
    )
    conn.commit()
    conn.close()


class ReplanTests(unittest.TestCase):
    def _run(self, tmp: str, jira: str = "ISSUE-397") -> int:
        with patch("threadharbor.__main__._load_config", return_value=_cfg(tmp)), \
             patch("threadharbor.__main__._setup_logging"), \
             patch("threadharbor.slackio.SlackIO", FakeSlackIO):
            return cmd_replan(SimpleNamespace(jira=jira))

    def test_unknown_jira_refuses(self) -> None:
        with TemporaryDirectory() as tmp:
            conn = db.connect(Path(tmp) / "state.sqlite")
            db.init_schema(conn)
            conn.close()
            self.assertEqual(self._run(tmp), 1)

    def test_no_recoverable_plan_refuses(self) -> None:
        with TemporaryDirectory() as tmp:
            _seed_investigation(tmp)
            FakeSlackIO.thread = [
                {"ts": "20.1", "bot_id": "B1", "text": "just a status message"}
            ]
            self.assertEqual(self._run(tmp), 1)

    def test_wall_recovery_rebuilds_updates_ask_and_deletes_walls(self) -> None:
        with TemporaryDirectory() as tmp:
            _seed_investigation(tmp)
            FakeSlackIO.instances.clear()
            FakeSlackIO.thread = [
                {"ts": "20.1", "bot_id": "B1",
                 "text": "*Approved plan:*\n# Fix\nReview status: Approved\n## Executive summary\nGood."},
                {"ts": "20.2", "bot_id": "B1", "text": "*Plan (2):*\nMore of the plan."},
                {"ts": "20.3", "bot_id": "B1",
                 "text": f"<@U0LEAD> review this\n\n{_PLAN_FALLBACK_MARKER}"},
                {"ts": "20.4", "user": "U0ENG", "text": "looking"},
            ]
            captured: dict = {}

            async def fake_create(cfg, *, title, plan_text, jira_key="", meta_rows=None):
                captured.update(title=title, plan_text=plan_text, jira_key=jira_key,
                                meta_rows=meta_rows)
                return "https://docs.google.com/document/d/NEWDOC/edit", ""

            with patch("threadharbor.plandoc.create_plan_doc", side_effect=fake_create):
                code = self._run(tmp)
            self.assertEqual(code, 0)
            self.assertIn("# Fix", captured["plan_text"])
            self.assertIn("More of the plan.", captured["plan_text"])
            self.assertEqual(captured["jira_key"], "ISSUE-397")
            labels = [label for label, _ in captured["meta_rows"]]
            self.assertIn("Jira", labels)
            self.assertIn("Investigation", labels)
            self.assertIn("Engineering thread", labels)
            slack = FakeSlackIO.instances[-1]
            self.assertEqual([ts for _, ts in slack.deleted], ["20.1", "20.2"])
            self.assertEqual(len(slack.updated), 1)
            self.assertIn("NEWDOC", slack.updated[0][2])
            self.assertNotIn(_PLAN_FALLBACK_MARKER, slack.updated[0][2])
            conn = db.connect(Path(tmp) / "state.sqlite")
            row = conn.execute("SELECT plan_doc_url FROM debug_investigations").fetchone()
            conn.close()
            self.assertIn("NEWDOC", row["plan_doc_url"])

    def test_old_doc_recovery_swaps_the_link(self) -> None:
        with TemporaryDirectory() as tmp:
            old = "https://docs.google.com/document/d/1OLDDOCIDONTWANTX9999/edit"
            _seed_investigation(tmp, plan_doc_url=old)
            FakeSlackIO.instances.clear()
            FakeSlackIO.thread = [
                {"ts": "20.5", "bot_id": "B1", "text": f"review ask — Plan document: {old}"},
            ]

            async def fake_bridge(cfg, tool_name, arguments):
                assert tool_name == "google_workspace__export_doc_as_markdown"
                return json.dumps({
                    "result": {"result": (
                        '# Markdown Export: "ISSUE-397 plan"\nDocument ID: X\n\n---\n'
                        "# Old plan\n## Executive summary\nBody."
                    )}
                })

            captured: dict = {}

            async def fake_create(cfg, **kwargs):
                captured.update(kwargs)
                return "https://docs.google.com/document/d/NEWDOC2/edit", "note"

            with patch("threadharbor.plandoc._call_bridge_tool", side_effect=fake_bridge), \
                 patch("threadharbor.plandoc.create_plan_doc", side_effect=fake_create):
                code = self._run(tmp)
            self.assertEqual(code, 0)
            # The JSON envelope and export header must be stripped: only the
            # document body reaches the renderer.
            self.assertTrue(captured["plan_text"].startswith("# Old plan"))
            self.assertNotIn("Markdown Export", captured["plan_text"])
            slack = FakeSlackIO.instances[-1]
            self.assertEqual(len(slack.updated), 1)
            self.assertIn("NEWDOC2", slack.updated[0][2])
            self.assertEqual(slack.deleted, [])

    def test_unwrapped_export_text_still_recovers(self) -> None:
        # A bridge that answers with raw text instead of the JSON envelope
        # must not break recovery — the body still follows the `---` rule.
        with TemporaryDirectory() as tmp:
            old = "https://docs.google.com/document/d/1OLDDOCIDONTWANTX9999/edit"
            _seed_investigation(tmp, plan_doc_url=old)
            FakeSlackIO.instances.clear()
            FakeSlackIO.thread = [
                {"ts": "20.5", "bot_id": "B1", "text": f"ask — Plan document: {old}"},
            ]
            captured: dict = {}

            async def fake_bridge(cfg, tool_name, arguments):
                return "header stuff\n---\n# Raw plan\nBody."

            async def fake_create(cfg, **kwargs):
                captured.update(kwargs)
                return "https://docs.google.com/document/d/N4/edit", ""

            with patch("threadharbor.plandoc._call_bridge_tool", side_effect=fake_bridge), \
                 patch("threadharbor.plandoc.create_plan_doc", side_effect=fake_create):
                self.assertEqual(self._run(tmp), 0)
            self.assertTrue(captured["plan_text"].startswith("# Raw plan"))

    def test_doc_failure_reports_and_leaves_thread_alone(self) -> None:
        with TemporaryDirectory() as tmp:
            _seed_investigation(tmp)
            FakeSlackIO.instances.clear()
            FakeSlackIO.thread = [
                {"ts": "20.1", "bot_id": "B1", "text": "*Approved plan:*\nplan text"},
            ]
            with patch(
                "threadharbor.plandoc.create_plan_doc",
                AsyncMock(return_value=("", "everything is down")),
            ):
                code = self._run(tmp)
            self.assertEqual(code, 1)
            self.assertEqual(FakeSlackIO.instances[-1].deleted, [])

    def test_no_ask_message_posts_a_fresh_note(self) -> None:
        with TemporaryDirectory() as tmp:
            _seed_investigation(tmp)
            FakeSlackIO.instances.clear()
            FakeSlackIO.thread = [
                {"ts": "20.1", "bot_id": "B1", "text": "*Approved plan:*\nplan text"},
            ]
            with patch(
                "threadharbor.plandoc.create_plan_doc",
                AsyncMock(return_value=("https://docs.google.com/document/d/N3/edit", "")),
            ):
                code = self._run(tmp)
            self.assertEqual(code, 0)
            slack = FakeSlackIO.instances[-1]
            self.assertEqual(len(slack.posted), 1)
            self.assertIn("N3", slack.posted[0][1])


class ParserRegistrationTests(unittest.TestCase):
    def test_new_subcommands_dispatch(self) -> None:
        for argv, name in (
            (["delete-message", "--channel", "C1", "--ts", "1.0"], "cmd_delete_message"),
            (["nudge", "--channel", "C1", "--ts", "1.0", "--role", "support"], "cmd_nudge"),
            (["replan", "--jira", "ISSUE-397"], "cmd_replan"),
        ):
            with patch(f"threadharbor.__main__.{name}", return_value=0) as handler:
                self.assertEqual(main(argv), 0)
            handler.assert_called_once()
            args = handler.call_args.args[0]
            if name == "cmd_nudge":
                self.assertEqual(args.role, "support")
            if name == "cmd_replan":
                self.assertEqual(args.jira, "ISSUE-397")


if __name__ == "__main__":
    unittest.main()
