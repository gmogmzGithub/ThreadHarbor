"""Debug tools coverage: extraction, listing, reading, ack, start_debugging."""

from __future__ import annotations

import json
import os
import unittest
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock, patch

from agents.tool_context import ToolContext

from threadharbor import db
from threadharbor.bus import Bus
from threadharbor.config import Config, DEFAULT_CONFIG_PATH
from threadharbor.convo import Conversation, insert_conversation
from threadharbor.runs import RunRecorder
from threadharbor.runtime import Runtime
from threadharbor.tools import ToolCtx
from threadharbor.tools.debug_tools import (
    ack_debug_bundle,
    extract_debug_zip,
    extract_jira_debug_zip,
    find_recent_debug_bundles,
    list_debug_files,
    read_debug_file,
    reuse_debug_bundle,
    start_debugging,
)

ENV = {
    "SLACK_BOT_TOKEN": "xoxb-test-not-real",
    "SUPPORT_ENGINEERING_CHANNEL_ID": "C0ENG",
}


class FakeSlack:
    def __init__(self) -> None:
        self.posted: list[dict] = []
        self.reactions: list[dict] = []

    async def post_message(self, channel, text, *, thread_ts=None) -> str:
        self.posted.append({"channel": channel, "text": text, "thread_ts": thread_ts})
        return f"{len(self.posted)}.000000"

    async def add_reaction(self, channel, ts, name) -> None:
        self.reactions.append({"channel": channel, "ts": ts, "name": name})


def _make_zip(dest: Path, files: dict[str, bytes]) -> Path:
    with zipfile.ZipFile(dest, "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return dest


class DebugToolTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        cfg.state_db = Path(self.tmp.name) / "state.sqlite"
        cfg.sessions_db = Path(self.tmp.name) / "sessions.sqlite"
        cfg.debug_logs_dir = Path(self.tmp.name) / "debug-logs"
        cfg.jira_debug_logs_dir = Path(self.tmp.name) / "jira-debug-logs"
        cfg.debug_logs_dir.mkdir(parents=True)
        cfg.jira_debug_logs_dir.mkdir(parents=True)
        self.conn = db.connect(cfg.state_db)
        db.init_schema(self.conn)
        self.slack = FakeSlack()
        self.rt = Runtime(cfg=cfg, conn=self.conn, bus=Bus(), slack=self.slack)  # type: ignore[arg-type]
        self.conv = insert_conversation(
            self.conn,
            Conversation(channel_id="C0HELP", root_ts="100.000", root_text="bug"),
        )

    async def asyncTearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

    def _toolctx(self, **extra) -> ToolCtx:
        recorder = RunRecorder.create(
            self.conn, self.rt.bus, channel_id="C0HELP", root_ts="100.000",
            role="support", model="test", job={}, input_summary="t",
        )
        return ToolCtx(
            rt=self.rt, conv=self.conv, recorder=recorder,
            run_id=recorder.run_id, **extra,
        )

    async def _invoke(self, tool, ctx, **kwargs) -> str:
        payload = json.dumps(kwargs)
        wrapper = ToolContext(
            context=ctx, tool_name=tool.name, tool_call_id="t1", tool_arguments=payload,
        )
        return await tool.on_invoke_tool(wrapper, payload)

    def _insert_file(self, file_id: str, *, status: str = "downloaded", local_path: str = "") -> None:
        now = db.utcnow()
        self.conn.execute(
            """INSERT INTO support_files (file_id, channel_id, root_ts, message_ts, local_path, download_status, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (file_id, "C0HELP", "100.000", "101.0", local_path, status, now, now),
        )
        self.conn.commit()

    def _insert_intake(self, key: str = "ISSUE-100") -> None:
        now = db.utcnow()
        self.conn.execute(
            """INSERT INTO jira_intake (channel_id, root_ts, jira_issue_key, action, issue_type, created_at, updated_at)
               VALUES (?, ?, ?, 'created', 'Bug', ?, ?)""",
            ("C0HELP", "100.000", key, now, now),
        )
        self.conn.commit()

    def _insert_investigation(
        self, root_ts: str, file_id: str, *, user_id: str | None = None,
        extraction_dir: str | None = None, jira: str | None = None,
        created_at: str | None = None,
    ) -> None:
        now = created_at or db.utcnow()
        if user_id is not None:
            insert_conversation(
                self.conn,
                Conversation(channel_id="C0HELP", root_ts=root_ts, user_id=user_id, user_name=user_id),
            )
        self.conn.execute(
            """INSERT OR REPLACE INTO debug_investigations
               (channel_id, root_ts, file_id, source_path, extraction_dir, jira_issue_key, status, created_at, updated_at)
               VALUES ('C0HELP', ?, ?, '/tmp/x.zip', ?, ?, 'extracted', ?, ?)""",
            (root_ts, file_id, extraction_dir, jira, now, now),
        )
        self.conn.commit()

    # -- find_recent_debug_bundles / reuse_debug_bundle --

    async def test_find_recent_bundles_empty(self) -> None:
        ctx = self._toolctx()
        result = await self._invoke(find_recent_debug_bundles, ctx, hours=24)
        self.assertIn("No debug bundles", result)

    async def test_find_recent_bundles_lists_marks_and_notes(self) -> None:
        from dataclasses import replace

        self.conv = replace(self.conv, user_id="U1")  # current thread's reporter
        real_dir = Path(self.tmp.name) / "extracted-F1"
        real_dir.mkdir()
        self._insert_investigation("200.000", "F1", user_id="U1", extraction_dir=str(real_dir), jira="ISSUE-1")
        self._insert_investigation("201.000", "F2", user_id="U2", extraction_dir="/nonexistent/gone")
        self._insert_investigation("202.000", "F3", user_id="U3", extraction_dir=str(real_dir), created_at="not-a-date")
        ctx = self._toolctx()
        result = await self._invoke(find_recent_debug_bundles, ctx, hours=48)
        self.assertIn("F1", result)
        self.assertIn("(same reporter)", result)          # F1, current reporter
        self.assertIn("no longer extracted on disk", result)  # F2, missing dir
        self.assertIn("unknown age", result)              # F3, unparseable created_at

    async def test_reuse_bundle_not_found(self) -> None:
        ctx = self._toolctx()
        result = await self._invoke(reuse_debug_bundle, ctx, file_id="NOPE")
        self.assertIn("No extracted bundle found", result)

    async def test_reuse_bundle_gone_from_disk(self) -> None:
        self._insert_investigation("300.000", "FG", extraction_dir="/nonexistent/gone")
        ctx = self._toolctx()
        result = await self._invoke(reuse_debug_bundle, ctx, file_id="FG")
        self.assertIn("no longer on disk", result)

    async def test_reuse_bundle_success_sets_extraction_dir(self) -> None:
        real_dir = Path(self.tmp.name) / "extracted-OK"
        real_dir.mkdir()
        self._insert_investigation("301.000", "FOK", extraction_dir=str(real_dir), jira="ISSUE-9")
        ctx = self._toolctx()
        result = await self._invoke(reuse_debug_bundle, ctx, file_id="FOK")
        self.assertIn("Reusing debug bundle", result)
        self.assertEqual(ctx.extraction_dir, real_dir)

    # -- extract_debug_zip --

    async def test_extract_no_jira_intake(self) -> None:
        ctx = self._toolctx()
        result = await self._invoke(extract_debug_zip, ctx, file_id="F1")
        self.assertIn("requires_jira_issue", result)

    async def test_extract_unknown_file(self) -> None:
        ctx = self._toolctx()
        self._insert_intake()
        result = await self._invoke(extract_debug_zip, ctx, file_id="F_UNKNOWN")
        self.assertIn("Unknown file_id", result)

    async def test_extract_not_downloaded(self) -> None:
        ctx = self._toolctx()
        self._insert_intake()
        self._insert_file("F_FAIL", status="failed")
        result = await self._invoke(extract_debug_zip, ctx, file_id="F_FAIL")
        self.assertIn("not downloaded", result)

    async def test_extract_success(self) -> None:
        ctx = self._toolctx()
        self._insert_intake()
        zip_path = Path(self.tmp.name) / "bundle.zip"
        _make_zip(zip_path, {"logs/app.log": b"error at line 42\nstack trace here\n"})
        self._insert_file("F_OK", local_path=str(zip_path))
        result = await self._invoke(extract_debug_zip, ctx, file_id="F_OK")
        self.assertIn("Extracted debug bundle", result)
        self.assertIn("app.log", result)
        self.assertIsNotNone(ctx.extraction_dir)
        # Verify idempotent
        result2 = await self._invoke(extract_debug_zip, ctx, file_id="F_OK")
        self.assertIn("Extracted", result2)

    # -- extract_jira_debug_zip --

    async def test_extract_jira_zip(self) -> None:
        ctx = self._toolctx()
        self._insert_intake("ISSUE-200")
        zip_path = Path(self.tmp.name) / "jira-bundle.zip"
        _make_zip(zip_path, {"config.json": b'{"key":"val"}'})

        async def fake_download(att_id, dest):
            import shutil
            shutil.copy(str(zip_path), str(dest))

        self.rt.jira = MagicMock()
        self.rt.jira.download_attachment = AsyncMock(side_effect=fake_download)
        result = await self._invoke(
            extract_jira_debug_zip, ctx, issue_key="ISSUE-200", attachment_id="att-10",
        )
        self.assertIn("Extracted Jira debug bundle", result)
        self.assertIsNotNone(ctx.extraction_dir)

    async def test_extract_jira_zip_no_intake_creates_one(self) -> None:
        ctx = self._toolctx()
        zip_path = Path(self.tmp.name) / "jira-bundle2.zip"
        _make_zip(zip_path, {"data.txt": b"hello"})

        async def fake_download(att_id, dest):
            import shutil
            shutil.copy(str(zip_path), str(dest))

        self.rt.jira = MagicMock()
        self.rt.jira.download_attachment = AsyncMock(side_effect=fake_download)
        result = await self._invoke(
            extract_jira_debug_zip, ctx, issue_key="ISSUE-300", attachment_id="att-20",
        )
        self.assertIn("Extracted Jira debug bundle", result)
        row = self.conn.execute(
            "SELECT * FROM jira_intake WHERE channel_id = ? AND root_ts = ?",
            ("C0HELP", "100.000"),
        ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["jira_issue_key"], "ISSUE-300")

    # -- ack_debug_bundle --

    async def test_ack_already_acked(self) -> None:
        ctx = self._toolctx()
        now = db.utcnow()
        self.conn.execute(
            """INSERT INTO debug_investigations (channel_id, root_ts, file_id, source_path, ack_slack_ts, status, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, 'extracted', ?, ?)""",
            ("C0HELP", "100.000", "F_ACKED", "/tmp/x.zip", "999.0", now, now),
        )
        self.conn.commit()
        result = await self._invoke(ack_debug_bundle, ctx, file_id="F_ACKED", message="On it, thanks.")
        self.assertIn("already acknowledged", result)

    async def test_ack_with_investigation_row(self) -> None:
        ctx = self._toolctx()
        now = db.utcnow()
        self.conn.execute(
            """INSERT INTO debug_investigations (channel_id, root_ts, file_id, source_path, status, created_at, updated_at)
               VALUES (?, ?, ?, ?, 'extracted', ?, ?)""",
            ("C0HELP", "100.000", "F_NEW", "/tmp/x.zip", now, now),
        )
        self.conn.commit()
        result = await self._invoke(
            ack_debug_bundle, ctx, file_id="F_NEW",
            message="Thanks — I've got your logs and I'm digging in now.",
        )
        self.assertIn("Acknowledged debug bundle", result)
        row = self.conn.execute(
            "SELECT ack_slack_ts FROM debug_investigations WHERE file_id = ?", ("F_NEW",),
        ).fetchone()
        self.assertIsNotNone(row["ack_slack_ts"])

    async def test_ack_without_investigation_row(self) -> None:
        ctx = self._toolctx()
        result = await self._invoke(
            ack_debug_bundle, ctx, file_id="F_NONE", message="Thanks, taking a look now.",
        )
        self.assertIn("Acknowledged debug bundle", result)

    async def test_ack_requires_composed_message(self) -> None:
        ctx = self._toolctx()
        result = await self._invoke(ack_debug_bundle, ctx, file_id="F_NONE", message="   ")
        self.assertIn("message is required", result)

    # -- list_debug_files --

    async def test_list_no_extraction(self) -> None:
        ctx = self._toolctx()
        result = await self._invoke(list_debug_files, ctx)
        self.assertIn("No extracted debug bundle", result)

    async def test_list_success(self) -> None:
        extract_dir = Path(self.tmp.name).resolve() / "extraction"
        extract_dir.mkdir()
        (extract_dir / "logs").mkdir()
        (extract_dir / "logs" / "app.log").write_text("error")
        (extract_dir / "config.json").write_text("{}")
        ctx = self._toolctx(extraction_dir=extract_dir)
        result = await self._invoke(list_debug_files, ctx)
        self.assertIn("config.json", result)
        self.assertIn("logs/app.log", result)

    async def test_list_with_subdir(self) -> None:
        extract_dir = Path(self.tmp.name).resolve() / "extraction2"
        extract_dir.mkdir()
        (extract_dir / "logs").mkdir()
        (extract_dir / "logs" / "main.log").write_text("data")
        ctx = self._toolctx(extraction_dir=extract_dir)
        result = await self._invoke(list_debug_files, ctx, subdir="logs")
        self.assertIn("main.log", result)

    async def test_list_invalid_subdir(self) -> None:
        extract_dir = Path(self.tmp.name).resolve() / "extraction3"
        extract_dir.mkdir()
        ctx = self._toolctx(extraction_dir=extract_dir)
        result = await self._invoke(list_debug_files, ctx, subdir="../../..")
        self.assertIn("Invalid subdir", result)

    async def test_list_nonexistent_subdir(self) -> None:
        extract_dir = Path(self.tmp.name).resolve() / "extraction4"
        extract_dir.mkdir()
        ctx = self._toolctx(extraction_dir=extract_dir)
        result = await self._invoke(list_debug_files, ctx, subdir="nope")
        self.assertIn("Not a directory", result)

    async def test_list_empty_dir(self) -> None:
        extract_dir = Path(self.tmp.name).resolve() / "extraction_empty"
        extract_dir.mkdir()
        ctx = self._toolctx(extraction_dir=extract_dir)
        result = await self._invoke(list_debug_files, ctx)
        self.assertEqual(result, "(empty)")

    async def test_list_truncation(self) -> None:
        extract_dir = Path(self.tmp.name).resolve() / "extraction_big"
        extract_dir.mkdir()
        for i in range(310):
            (extract_dir / f"file_{i:04d}.txt").write_text(f"content {i}")
        ctx = self._toolctx(extraction_dir=extract_dir)
        result = await self._invoke(list_debug_files, ctx)
        self.assertIn("truncated", result)

    async def test_list_resolves_from_db(self) -> None:
        extract_dir = Path(self.tmp.name).resolve() / "db_extraction"
        extract_dir.mkdir()
        (extract_dir / "readme.txt").write_text("hello")
        now = db.utcnow()
        self.conn.execute(
            """INSERT INTO debug_investigations (channel_id, root_ts, file_id, source_path, extraction_dir, status, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, 'extracted', ?, ?)""",
            ("C0HELP", "100.000", "F_DB", "/tmp/x.zip", str(extract_dir), now, now),
        )
        self.conn.commit()
        ctx = self._toolctx()
        result = await self._invoke(list_debug_files, ctx)
        self.assertIn("readme.txt", result)

    # -- read_debug_file --

    async def test_read_no_extraction(self) -> None:
        ctx = self._toolctx()
        result = await self._invoke(read_debug_file, ctx, relative_path="any.txt")
        self.assertIn("No extracted debug bundle", result)

    async def test_read_invalid_path(self) -> None:
        extract_dir = Path(self.tmp.name).resolve() / "read_extract"
        extract_dir.mkdir()
        ctx = self._toolctx(extraction_dir=extract_dir)
        result = await self._invoke(read_debug_file, ctx, relative_path="../../etc/passwd")
        self.assertIn("Invalid path", result)

    async def test_read_nonexistent_file(self) -> None:
        extract_dir = Path(self.tmp.name).resolve() / "read_extract2"
        extract_dir.mkdir()
        ctx = self._toolctx(extraction_dir=extract_dir)
        result = await self._invoke(read_debug_file, ctx, relative_path="missing.txt")
        self.assertIn("Invalid path", result)

    async def test_read_success(self) -> None:
        extract_dir = Path(self.tmp.name).resolve() / "read_extract3"
        extract_dir.mkdir()
        (extract_dir / "app.log").write_text("line1\nline2\nline3\nline4\nline5\n")
        ctx = self._toolctx(extraction_dir=extract_dir)
        result = await self._invoke(read_debug_file, ctx, relative_path="app.log")
        self.assertIn("app.log", result)
        self.assertIn("line1", result)
        self.assertIn("lines 1-5", result)

    async def test_read_with_offset(self) -> None:
        extract_dir = Path(self.tmp.name).resolve() / "read_extract4"
        extract_dir.mkdir()
        lines = "\n".join(f"line{i}" for i in range(1, 11))
        (extract_dir / "big.log").write_text(lines)
        ctx = self._toolctx(extraction_dir=extract_dir)
        result = await self._invoke(
            read_debug_file, ctx, relative_path="big.log", start_line=5, max_lines=3,
        )
        self.assertIn("line5", result)
        self.assertIn("lines 5-7", result)

    async def test_read_os_error(self) -> None:
        extract_dir = Path(self.tmp.name).resolve() / "read_extract_oserr"
        extract_dir.mkdir()
        target = extract_dir / "broken.log"
        target.write_text("data")
        ctx = self._toolctx(extraction_dir=extract_dir)
        with patch.object(Path, "read_bytes", side_effect=OSError("disk error")):
            result = await self._invoke(read_debug_file, ctx, relative_path="broken.log")
        self.assertIn("Could not read", result)
        self.assertIn("disk error", result)

    async def test_read_binary_content(self) -> None:
        extract_dir = Path(self.tmp.name).resolve() / "read_extract5"
        extract_dir.mkdir()
        (extract_dir / "data.bin").write_bytes(b"\x00\x01\x02\x03\xff\xfe")
        ctx = self._toolctx(extraction_dir=extract_dir)
        result = await self._invoke(read_debug_file, ctx, relative_path="data.bin")
        self.assertIn("data.bin", result)

    # -- start_debugging --

    async def test_start_debugging_no_manager(self) -> None:
        ctx = self._toolctx()
        ctx.rt.manager = None
        result = await self._invoke(
            start_debugging, ctx,
            jira_key="ISSUE-100", evidence_summary="App crashes", problem_summary="Crashes on open",
        )
        self.assertIn("unavailable", result)

    async def test_start_debugging_success(self) -> None:
        ctx = self._toolctx()
        manager = AsyncMock()
        manager.request_debugging = AsyncMock(return_value="Debug run queued for ISSUE-100")
        ctx.rt.manager = manager
        result = await self._invoke(
            start_debugging, ctx,
            jira_key="ISSUE-100", evidence_summary="Crash on open",
            problem_summary="App crashes", file_id="F_OK",
        )
        self.assertIn("Debug run queued", result)
        manager.request_debugging.assert_called_once()


if __name__ == "__main__":
    unittest.main()
