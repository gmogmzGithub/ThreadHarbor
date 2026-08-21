"""Coverage tests for threadharbor.executors.codex_cli — subprocess driver.

Exercises: run() with fake subprocess (stdout streaming JSON events),
resume failure + fallback, nonzero exit, timeout/cancel, output_schema,
session state persistence, event edge cases (item.updated, reasoning,
error, empty text, no usage).
"""

from __future__ import annotations

import asyncio
import json
import shutil
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock, patch

from threadharbor import db
from threadharbor.agents.registry import tools_for_role
from threadharbor.bus import Bus
from threadharbor.config import Config, DEFAULT_CONFIG_PATH, ROLE_SUPPORT
from threadharbor.convo import Conversation
from threadharbor.executors import ExecResult
from threadharbor.executors.codex_cli import build_command, handle_event, run
from threadharbor.models import BACKEND_CODEX_CLI, ModelSpec
from threadharbor.runs import RunRecorder
from threadharbor.runtime import Runtime
from threadharbor.toolbus import ToolBus
from threadharbor.toolinvoker import ToolInvoker
from threadharbor.tools import ToolCtx

ENV = {"SLACK_BOT_TOKEN": "xoxb-test-not-real"}


def _setup(tmp: str):
    cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
    cfg.state_db = Path(tmp) / "state.sqlite"
    cfg.local_dir = Path(tmp) / "local"
    cfg.local_dir.mkdir()
    cfg.cli_run_timeout_seconds = 10
    # Hermetic: the real config points at the operator's integration bridge token
    # file, which exists on his machine but not in CI — tests must not vary.
    cfg.integration_bridge_token_file = ""
    conn = db.connect(cfg.state_db)
    db.init_schema(conn)
    bus = Bus()
    toolbus = ToolBus(Path(tmp) / "bus.sock")
    rt = Runtime(cfg=cfg, conn=conn, bus=bus, slack=None, toolbus=toolbus)  # type: ignore[arg-type]
    conv = Conversation(channel_id="C1", root_ts="1.0", root_text="hi")
    recorder = RunRecorder.create(
        conn, bus, channel_id="C1", root_ts="1.0", role="support",
        model="codex-cli/gpt-5.2", job={}, input_summary="t",
    )
    toolctx = ToolCtx(rt=rt, conv=conv, recorder=recorder, run_id=recorder.run_id)
    return toolctx, rt, recorder


class _FakeProcess:
    """Simulates asyncio subprocess with scripted stdout and stderr."""

    def __init__(self, stdout_lines: list[bytes], returncode: int = 0, stderr_lines: list[bytes] | None = None):
        self._stdout_lines = stdout_lines
        self._stderr_lines = stderr_lines or []
        self.returncode = returncode

        self.stdin = MagicMock()
        self.stdin.write = MagicMock()
        self.stdin.write_eof = MagicMock()

        self.stdout = self._make_stream(self._stdout_lines)
        self.stderr = self._make_stream(self._stderr_lines)

    @staticmethod
    def _make_stream(lines: list[bytes]):
        async def aiter():
            for line in lines:
                yield line

        stream = MagicMock()
        stream.__aiter__ = lambda self: aiter()
        return stream

    async def wait(self):
        return self.returncode

    def kill(self):
        pass


def _event_line(event: dict) -> bytes:
    return json.dumps(event).encode() + b"\n"


class HandleEventExtraTests(unittest.TestCase):
    """Cover event-handling branches not in test_toolbus.py."""

    def _make_recorder(self, tmp):
        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        cfg.state_db = Path(tmp) / "s.sqlite"
        conn = db.connect(cfg.state_db)
        db.init_schema(conn)
        recorder = RunRecorder.create(
            conn, Bus(), channel_id="C1", root_ts="1.0", role="support",
            model="codex-cli/gpt-5.2", job={}, input_summary="t",
        )
        return recorder, conn

    def test_item_updated_is_skipped(self) -> None:
        with TemporaryDirectory() as tmp:
            recorder, conn = self._make_recorder(tmp)
            state: dict = {}
            handle_event(recorder, {"type": "item.updated", "item": {"type": "agent_message", "text": "skip"}}, state)
            self.assertNotIn("final_text", state)
            conn.close()

    def test_reasoning_item(self) -> None:
        with TemporaryDirectory() as tmp:
            recorder, conn = self._make_recorder(tmp)
            state: dict = {}
            handle_event(recorder, {"type": "item.completed", "item": {"type": "reasoning", "text": "thinking..."}}, state)
            events = conn.execute("SELECT kind FROM agent_events WHERE run_id = ?", (recorder.run_id,)).fetchall()
            self.assertEqual(events[-1]["kind"], "reasoning")
            conn.close()

    def test_reasoning_item_no_text(self) -> None:
        with TemporaryDirectory() as tmp:
            recorder, conn = self._make_recorder(tmp)
            state: dict = {}
            handle_event(recorder, {"type": "item.completed", "item": {"type": "reasoning"}}, state)
            events = conn.execute("SELECT payload FROM agent_events WHERE run_id = ?", (recorder.run_id,)).fetchall()
            self.assertIn("(reasoning)", events[-1]["payload"])
            conn.close()

    def test_error_item(self) -> None:
        with TemporaryDirectory() as tmp:
            recorder, conn = self._make_recorder(tmp)
            state: dict = {}
            handle_event(recorder, {"type": "item.completed", "item": {"type": "error", "message": "oops"}}, state)
            events = conn.execute("SELECT kind FROM agent_events WHERE run_id = ?", (recorder.run_id,)).fetchall()
            self.assertEqual(events[-1]["kind"], "error")
            conn.close()

    def test_error_item_no_message(self) -> None:
        with TemporaryDirectory() as tmp:
            recorder, conn = self._make_recorder(tmp)
            state: dict = {}
            handle_event(recorder, {"type": "item.completed", "item": {"type": "error"}}, state)
            events = conn.execute("SELECT payload FROM agent_events WHERE run_id = ?", (recorder.run_id,)).fetchall()
            self.assertIn("unknown error", events[-1]["payload"])
            conn.close()

    def test_top_level_error_event(self) -> None:
        with TemporaryDirectory() as tmp:
            recorder, conn = self._make_recorder(tmp)
            state: dict = {}
            handle_event(recorder, {"type": "error", "message": "top-level boom"}, state)
            events = conn.execute("SELECT kind, payload FROM agent_events WHERE run_id = ?", (recorder.run_id,)).fetchall()
            self.assertEqual(events[-1]["kind"], "error")
            self.assertIn("top-level boom", events[-1]["payload"])
            conn.close()

    def test_top_level_error_no_message(self) -> None:
        with TemporaryDirectory() as tmp:
            recorder, conn = self._make_recorder(tmp)
            state: dict = {}
            handle_event(recorder, {"type": "error"}, state)
            events = conn.execute("SELECT payload FROM agent_events WHERE run_id = ?", (recorder.run_id,)).fetchall()
            self.assertIn("unknown error", events[-1]["payload"])
            conn.close()

    def test_agent_message_empty_text(self) -> None:
        with TemporaryDirectory() as tmp:
            recorder, conn = self._make_recorder(tmp)
            state: dict = {}
            handle_event(recorder, {"type": "item.completed", "item": {"type": "agent_message", "text": ""}}, state)
            self.assertNotIn("final_text", state)
            conn.close()

    def test_command_execution_no_output(self) -> None:
        with TemporaryDirectory() as tmp:
            recorder, conn = self._make_recorder(tmp)
            state: dict = {}
            handle_event(recorder, {"type": "item.completed", "item": {"type": "command_execution", "command": "ls"}}, state)
            events = conn.execute("SELECT kind FROM agent_events WHERE run_id = ?", (recorder.run_id,)).fetchall()
            kinds = [e["kind"] for e in events]
            self.assertIn("tool_call", kinds)
            self.assertNotIn("tool_output", kinds)
            conn.close()

    def test_turn_completed_accumulates_usage(self) -> None:
        with TemporaryDirectory() as tmp:
            recorder, conn = self._make_recorder(tmp)
            state: dict = {}
            handle_event(recorder, {"type": "turn.completed", "usage": {"input_tokens": 50, "output_tokens": 10}}, state)
            handle_event(recorder, {"type": "turn.completed", "usage": {"input_tokens": 30, "output_tokens": 5}}, state)
            self.assertEqual(state["turns"], 2)
            self.assertEqual(state["input_tokens"], 80)
            self.assertEqual(state["output_tokens"], 15)
            conn.close()

    def test_turn_completed_no_usage(self) -> None:
        with TemporaryDirectory() as tmp:
            recorder, conn = self._make_recorder(tmp)
            state: dict = {}
            handle_event(recorder, {"type": "turn.completed"}, state)
            self.assertEqual(state["turns"], 1)
            self.assertEqual(state.get("input_tokens", 0), 0)
            conn.close()

    def test_thread_started_no_thread_id(self) -> None:
        with TemporaryDirectory() as tmp:
            recorder, conn = self._make_recorder(tmp)
            state: dict = {}
            handle_event(recorder, {"type": "thread.started"}, state)
            self.assertNotIn("session_id", state)
            conn.close()

    def test_empty_event_type(self) -> None:
        with TemporaryDirectory() as tmp:
            recorder, conn = self._make_recorder(tmp)
            state: dict = {}
            handle_event(recorder, {}, state)
            conn.close()

    def test_item_completed_unknown_item_type(self) -> None:
        with TemporaryDirectory() as tmp:
            recorder, conn = self._make_recorder(tmp)
            state: dict = {}
            handle_event(recorder, {"type": "item.completed", "item": {"type": "unknown_type"}}, state)
            conn.close()

    def test_item_completed_no_item(self) -> None:
        with TemporaryDirectory() as tmp:
            recorder, conn = self._make_recorder(tmp)
            state: dict = {}
            handle_event(recorder, {"type": "item.completed"}, state)
            conn.close()


class CodexRunTests(unittest.IsolatedAsyncioTestCase):
    async def test_run_missing_binary_raises(self) -> None:
        with TemporaryDirectory() as tmp:
            toolctx, rt, recorder = _setup(tmp)
            await rt.toolbus.start()
            spec = ModelSpec(BACKEND_CODEX_CLI, "gpt-5.2")
            with patch("threadharbor.executors.codex_cli.shutil.which", return_value=None):
                with self.assertRaises(RuntimeError) as cm:
                    await run(rt, spec, "support", toolctx, recorder, "hi",
                              instructions="inst", tools=[], session_id=None)
                self.assertIn("codex CLI not found", str(cm.exception))
            await rt.toolbus.close()
            rt.conn.close()

    async def test_run_no_toolbus_raises(self) -> None:
        with TemporaryDirectory() as tmp:
            toolctx, rt, recorder = _setup(tmp)
            rt.toolbus = None
            spec = ModelSpec(BACKEND_CODEX_CLI, "gpt-5.2")
            with patch("threadharbor.executors.codex_cli.shutil.which", return_value="/usr/bin/codex"):
                with self.assertRaises(RuntimeError) as cm:
                    await run(rt, spec, "support", toolctx, recorder, "hi",
                              instructions="inst", tools=[], session_id=None)
                self.assertIn("ToolBus", str(cm.exception))
            rt.conn.close()

    async def test_run_happy_path(self) -> None:
        with TemporaryDirectory() as tmp:
            toolctx, rt, recorder = _setup(tmp)
            await rt.toolbus.start()
            spec = ModelSpec(BACKEND_CODEX_CLI, "gpt-5.2")

            stdout_events = [
                _event_line({"type": "thread.started", "thread_id": "t-99"}),
                _event_line({"type": "item.completed", "item": {"type": "agent_message", "text": "Hello"}}),
                _event_line({"type": "turn.completed", "usage": {"input_tokens": 100, "output_tokens": 20}}),
                b"\n",
                b"not json\n",
            ]
            proc = _FakeProcess(stdout_events, returncode=0)

            with patch("threadharbor.executors.codex_cli.shutil.which", return_value="/usr/bin/codex"), \
                 patch("threadharbor.executors.codex_cli.asyncio.create_subprocess_exec", return_value=proc):
                result = await run(
                    rt, spec, "support", toolctx, recorder, "help me",
                    instructions="be helpful", tools=tools_for_role(ROLE_SUPPORT),
                    session_id="s1",
                )

            self.assertEqual(result.final_text, "Hello")
            self.assertEqual(result.turns, 1)
            self.assertEqual(result.input_tokens, 100)
            await rt.toolbus.close()
            rt.conn.close()

    async def test_run_timeout_override_used_for_coding(self) -> None:
        # A codex-backed coding agent (Sol) gets the larger coding wall-clock
        # bound; without an override it uses the conversational timeout.
        import contextlib

        captured: list[int] = []

        @contextlib.asynccontextmanager
        async def fake_timeout(seconds):
            captured.append(seconds)
            yield

        with TemporaryDirectory() as tmp:
            toolctx, rt, recorder = _setup(tmp)  # cfg.cli_run_timeout_seconds = 10
            await rt.toolbus.start()
            spec = ModelSpec(BACKEND_CODEX_CLI, "gpt-5.6-sol", "ultra")
            events = [
                _event_line({"type": "item.completed", "item": {"type": "agent_message", "text": "done"}}),
                _event_line({"type": "turn.completed", "usage": {}}),
            ]
            with patch("threadharbor.executors.codex_cli.shutil.which", return_value="/usr/bin/codex"), \
                 patch("threadharbor.executors.codex_cli.asyncio.timeout", fake_timeout), \
                 patch("threadharbor.executors.codex_cli.asyncio.create_subprocess_exec",
                       return_value=_FakeProcess(events, returncode=0)):
                await run(rt, spec, "debugging", toolctx, recorder, "fix it",
                          instructions="x", tools=tools_for_role(ROLE_SUPPORT),
                          session_id=None, run_timeout=14400)
                await run(rt, spec, "debugging", toolctx, recorder, "fix it",
                          instructions="x", tools=tools_for_role(ROLE_SUPPORT),
                          session_id=None)
            await rt.toolbus.close()
            rt.conn.close()
        self.assertEqual(captured, [14400, 10])  # override, then cfg default

    async def test_run_nonzero_exit_raises(self) -> None:
        with TemporaryDirectory() as tmp:
            toolctx, rt, recorder = _setup(tmp)
            await rt.toolbus.start()
            spec = ModelSpec(BACKEND_CODEX_CLI, "gpt-5.2")

            proc = _FakeProcess([], returncode=1, stderr_lines=[b"something went wrong\n"])

            with patch("threadharbor.executors.codex_cli.shutil.which", return_value="/usr/bin/codex"), \
                 patch("threadharbor.executors.codex_cli.asyncio.create_subprocess_exec", return_value=proc):
                with self.assertRaises(RuntimeError) as cm:
                    await run(
                        rt, spec, "support", toolctx, recorder, "help",
                        instructions="inst", tools=[], session_id=None,
                    )
                self.assertIn("exited with 1", str(cm.exception))
            await rt.toolbus.close()
            rt.conn.close()

    async def test_run_resume_failure_retries_fresh(self) -> None:
        with TemporaryDirectory() as tmp:
            toolctx, rt, recorder = _setup(tmp)
            await rt.toolbus.start()
            spec = ModelSpec(BACKEND_CODEX_CLI, "gpt-5.2")

            db.set_state(rt.conn, "cli_session:codex:s1", "old-sess")

            call_count = 0

            async def fake_exec(*args, **kwargs):
                nonlocal call_count
                call_count += 1
                if call_count == 1:
                    return _FakeProcess([], returncode=1, stderr_lines=[b"resume failed\n"])
                return _FakeProcess(
                    [_event_line({"type": "item.completed", "item": {"type": "agent_message", "text": "ok"}})],
                    returncode=0,
                )

            with patch("threadharbor.executors.codex_cli.shutil.which", return_value="/usr/bin/codex"), \
                 patch("threadharbor.executors.codex_cli.asyncio.create_subprocess_exec", side_effect=fake_exec):
                result = await run(
                    rt, spec, "support", toolctx, recorder, "help",
                    instructions="inst", tools=[], session_id="s1",
                )

            self.assertEqual(result.final_text, "ok")
            self.assertEqual(call_count, 2)
            await rt.toolbus.close()
            rt.conn.close()

    async def test_run_resume_falls_back_on_any_exception(self) -> None:
        # The catch was RuntimeError-only; a non-RuntimeError resume failure
        # (e.g. a transport ValueError) propagated instead of falling back
        # fresh (widened 2026-08-20 for the session-resumed review loops).
        with TemporaryDirectory() as tmp:
            toolctx, rt, recorder = _setup(tmp)
            await rt.toolbus.start()
            spec = ModelSpec(BACKEND_CODEX_CLI, "gpt-5.2")

            db.set_state(rt.conn, "cli_session:codex:s1", "old-sess")

            call_count = 0

            async def fake_exec(*args, **kwargs):
                nonlocal call_count
                call_count += 1
                if call_count == 1:
                    raise ValueError("transport exploded mid-resume")
                return _FakeProcess(
                    [_event_line({"type": "item.completed", "item": {"type": "agent_message", "text": "ok"}})],
                    returncode=0,
                )

            with patch("threadharbor.executors.codex_cli.shutil.which", return_value="/usr/bin/codex"), \
                 patch("threadharbor.executors.codex_cli.asyncio.create_subprocess_exec", side_effect=fake_exec):
                result = await run(
                    rt, spec, "support", toolctx, recorder, "help",
                    instructions="inst", tools=[], session_id="s1",
                )

            self.assertEqual(result.final_text, "ok")
            self.assertEqual(call_count, 2)
            self.assertEqual(db.get_state(rt.conn, "cli_session:codex:s1"), "")
            await rt.toolbus.close()
            rt.conn.close()

    async def test_run_with_output_schema(self) -> None:
        with TemporaryDirectory() as tmp:
            toolctx, rt, recorder = _setup(tmp)
            await rt.toolbus.start()
            spec = ModelSpec(BACKEND_CODEX_CLI, "gpt-5.2")

            proc = _FakeProcess(
                [_event_line({"type": "item.completed", "item": {"type": "agent_message", "text": "structured"}})],
                returncode=0,
            )

            with patch("threadharbor.executors.codex_cli.shutil.which", return_value="/usr/bin/codex"), \
                 patch("threadharbor.executors.codex_cli.asyncio.create_subprocess_exec", return_value=proc):
                result = await run(
                    rt, spec, "support", toolctx, recorder, "help",
                    instructions="inst", tools=[], session_id=None,
                    output_schema={"type": "object", "properties": {"answer": {"type": "string"}}},
                )

            self.assertEqual(result.final_text, "structured")
            schema_file = rt.cfg.local_dir / "scratch" / f"run-{recorder.run_id}" / "output-schema.json"
            self.assertTrue(schema_file.exists())
            await rt.toolbus.close()
            rt.conn.close()

    async def test_run_session_saved(self) -> None:
        with TemporaryDirectory() as tmp:
            toolctx, rt, recorder = _setup(tmp)
            await rt.toolbus.start()
            spec = ModelSpec(BACKEND_CODEX_CLI, "gpt-5.2")

            proc = _FakeProcess(
                [
                    _event_line({"type": "thread.started", "thread_id": "new-sess"}),
                    _event_line({"type": "item.completed", "item": {"type": "agent_message", "text": "done"}}),
                ],
                returncode=0,
            )

            with patch("threadharbor.executors.codex_cli.shutil.which", return_value="/usr/bin/codex"), \
                 patch("threadharbor.executors.codex_cli.asyncio.create_subprocess_exec", return_value=proc):
                result = await run(
                    rt, spec, "support", toolctx, recorder, "help",
                    instructions="inst", tools=[], session_id="s2",
                )

            saved = db.get_state(rt.conn, "cli_session:codex:s2")
            self.assertEqual(saved, "new-sess")
            await rt.toolbus.close()
            rt.conn.close()

    async def test_run_no_session_id(self) -> None:
        with TemporaryDirectory() as tmp:
            toolctx, rt, recorder = _setup(tmp)
            await rt.toolbus.start()
            spec = ModelSpec(BACKEND_CODEX_CLI, "gpt-5.2")

            proc = _FakeProcess(
                [_event_line({"type": "item.completed", "item": {"type": "agent_message", "text": "ok"}})],
                returncode=0,
            )

            with patch("threadharbor.executors.codex_cli.shutil.which", return_value="/usr/bin/codex"), \
                 patch("threadharbor.executors.codex_cli.asyncio.create_subprocess_exec", return_value=proc):
                result = await run(
                    rt, spec, "support", toolctx, recorder, "help",
                    instructions="inst", tools=[], session_id=None,
                )

            self.assertEqual(result.final_text, "ok")
            await rt.toolbus.close()
            rt.conn.close()

    async def test_run_with_worktree(self) -> None:
        with TemporaryDirectory() as tmp:
            toolctx, rt, recorder = _setup(tmp)
            wt = Path(tmp) / "worktree"
            wt.mkdir()
            toolctx.worktree = wt
            await rt.toolbus.start()
            spec = ModelSpec(BACKEND_CODEX_CLI, "gpt-5.2")

            proc = _FakeProcess(
                [_event_line({"type": "item.completed", "item": {"type": "agent_message", "text": "wt-ok"}})],
                returncode=0,
            )

            with patch("threadharbor.executors.codex_cli.shutil.which", return_value="/usr/bin/codex"), \
                 patch("threadharbor.executors.codex_cli.asyncio.create_subprocess_exec", return_value=proc) as mock_exec:
                result = await run(
                    rt, spec, "support", toolctx, recorder, "help",
                    instructions="inst", tools=[], session_id=None,
                )

            exec_kwargs = mock_exec.call_args
            self.assertEqual(exec_kwargs.kwargs.get("cwd"), str(wt))
            await rt.toolbus.close()
            rt.conn.close()

    async def test_run_unregisters_on_exception(self) -> None:
        with TemporaryDirectory() as tmp:
            toolctx, rt, recorder = _setup(tmp)
            await rt.toolbus.start()
            spec = ModelSpec(BACKEND_CODEX_CLI, "gpt-5.2")

            proc = _FakeProcess([], returncode=99, stderr_lines=[b"crash\n"])

            with patch("threadharbor.executors.codex_cli.shutil.which", return_value="/usr/bin/codex"), \
                 patch("threadharbor.executors.codex_cli.asyncio.create_subprocess_exec", return_value=proc):
                with self.assertRaises(RuntimeError):
                    await run(
                        rt, spec, "support", toolctx, recorder, "help",
                        instructions="inst", tools=[], session_id=None,
                    )

            self.assertEqual(len(rt.toolbus._invokers), 0)
            await rt.toolbus.close()
            rt.conn.close()


class BuildCommandExtraTests(unittest.TestCase):
    def test_no_reasoning_effort(self) -> None:
        cmd = build_command(
            binary="codex", spec=ModelSpec(BACKEND_CODEX_CLI, "gpt-5.2"),
            cwd=Path("/tmp/wt"), socket_path="/tmp/s", run_token="t",
            resume_id=None, output_schema_path=None,
        )
        joined = " ".join(cmd)
        self.assertNotIn("model_reasoning_effort", joined)

    def test_integration_bridge_flags_when_granted(self) -> None:
        cmd = build_command(
            binary="codex", spec=ModelSpec(BACKEND_CODEX_CLI, "gpt-5.6-sol"),
            cwd=Path("/tmp/wt"), socket_path="/tmp/s", run_token="t",
            resume_id=None, output_schema_path=None,
            integration_env={
                "INTEGRATION_BRIDGE_URL": "http://127.0.0.1:8891/mcp",
                "INTEGRATION_BRIDGE_TOKEN_FILE": "/tokens/integration.token",
            },
        )
        joined = " ".join(cmd)
        self.assertIn("mcp_servers.integration.command=", joined)
        self.assertIn('"-m","threadharbor.bridge_proxy"', joined)
        self.assertIn("INTEGRATION_BRIDGE_URL", joined)
        self.assertIn("/tokens/integration.token", joined)  # the FILE path rides in argv...
        self.assertIn("mcp_servers.integration.tool_timeout_sec", joined)
        # ...but never a bearer value: nothing token-shaped beyond the path.
        self.assertNotIn("Bearer", joined)
        self.assertNotIn("Authorization", joined)

    def test_no_integration_flags_when_denied(self) -> None:
        cmd = build_command(
            binary="codex", spec=ModelSpec(BACKEND_CODEX_CLI, "gpt-5.2"),
            cwd=Path("/tmp/wt"), socket_path="/tmp/s", run_token="t",
            resume_id=None, output_schema_path=None, integration_env=None,
        )
        self.assertNotIn("mcp_servers.integration.command", " ".join(cmd))

    def test_fresh_command_uses_sandbox_and_cd_flags(self) -> None:
        cmd = build_command(
            binary="codex", spec=ModelSpec(BACKEND_CODEX_CLI, "gpt-5.2"),
            cwd=Path("/tmp/wt"), socket_path="/tmp/s", run_token="t",
            resume_id=None, output_schema_path=None,
        )
        self.assertIn("--sandbox", cmd)
        self.assertIn("--cd", cmd)
        self.assertNotIn('sandbox_mode="read-only"', cmd)

    def test_resume_command_has_no_flags_the_subcommand_rejects(self) -> None:
        # `codex exec resume` exits 2 on --sandbox/--cd ("unexpected
        # argument") — every resume died that way until 2026-08-21, silently
        # degrading review loops to fresh sessions. The sandbox rides as the
        # -c override resume accepts; live-verified (probe thread resumed
        # across cwds, memory intact).
        cmd = build_command(
            binary="codex", spec=ModelSpec(BACKEND_CODEX_CLI, "gpt-5.6-sol"),
            cwd=Path("/tmp/wt"), socket_path="/tmp/s", run_token="t",
            resume_id="01a02307-bb43-7af3-857d-45ec1fa672e3",
            output_schema_path=None,
        )
        self.assertEqual(cmd[1:4], ["exec", "resume", "01a02307-bb43-7af3-857d-45ec1fa672e3"])
        self.assertNotIn("--sandbox", cmd)
        self.assertNotIn("--cd", cmd)
        self.assertIn('sandbox_mode="read-only"', cmd)
        # The sandbox override is a -c config pair, positioned after -c.
        self.assertEqual(cmd[cmd.index('sandbox_mode="read-only"') - 1], "-c")


class _AsyncLineStream:
    """Fake async iterable over lines that yields to the event loop between items."""

    def __init__(self, lines: list[bytes], *, delay: float = 0.0):
        self._lines = lines
        self._delay = delay

    async def __aiter__(self):
        for line in self._lines:
            await asyncio.sleep(self._delay)
            yield line


class _BlockingStdout:
    """Fake stdout that blocks forever (never yields) to trigger timeout."""

    async def __aiter__(self):
        await asyncio.Event().wait()
        yield b""  # unreachable but needed to be an async generator


class _FakeProcessWithStreams:
    """Process with real async-iterable streams for pump_stderr coverage."""

    def __init__(
        self,
        stdout_stream,
        stderr_stream,
        returncode: int = 0,
    ):
        self.stdout = stdout_stream
        self.stderr = stderr_stream
        self.returncode = returncode
        self.stdin = MagicMock()
        self.stdin.write = MagicMock()
        self.stdin.write_eof = MagicMock()
        self._killed = False

    async def wait(self):
        return self.returncode

    def kill(self):
        self._killed = True


class _SlowStdoutStream:
    """stdout that yields lines slowly, giving stderr time to be fully consumed."""

    def __init__(self, lines: list[bytes], stderr_done: asyncio.Event):
        self._lines = lines
        self._stderr_done = stderr_done

    async def __aiter__(self):
        await self._stderr_done.wait()
        for line in self._lines:
            yield line


class _SignalingStderrStream:
    """stderr that sets an event after all lines are consumed."""

    def __init__(self, lines: list[bytes], done: asyncio.Event):
        self._lines = lines
        self._done = done

    async def __aiter__(self):
        for line in self._lines:
            await asyncio.sleep(0)
            yield line
        self._done.set()


class PumpStderrTests(unittest.IsolatedAsyncioTestCase):
    async def test_pump_stderr_reads_lines(self) -> None:
        """Cover the pump_stderr inner function (lines 199-201)."""
        with TemporaryDirectory() as tmp:
            toolctx, rt, recorder = _setup(tmp)
            await rt.toolbus.start()
            spec = ModelSpec(BACKEND_CODEX_CLI, "gpt-5.2")

            stderr_done = asyncio.Event()
            stderr_lines = [f"stderr line {i}\n".encode() for i in range(5)]
            stdout_lines = [_event_line({"type": "item.completed", "item": {"type": "agent_message", "text": "ok"}})]

            proc = _FakeProcessWithStreams(
                stdout_stream=_SlowStdoutStream(stdout_lines, stderr_done),
                stderr_stream=_SignalingStderrStream(stderr_lines, stderr_done),
                returncode=0,
            )

            with patch("threadharbor.executors.codex_cli.shutil.which", return_value="/usr/bin/codex"), \
                 patch("threadharbor.executors.codex_cli.asyncio.create_subprocess_exec", return_value=proc):
                result = await run(
                    rt, spec, "support", toolctx, recorder, "help",
                    instructions="inst", tools=[], session_id=None,
                )

            self.assertEqual(result.final_text, "ok")
            await rt.toolbus.close()
            rt.conn.close()

    async def test_pump_stderr_overflow_pops(self) -> None:
        """Cover the len > 40 pop path (lines 202-203)."""
        with TemporaryDirectory() as tmp:
            toolctx, rt, recorder = _setup(tmp)
            await rt.toolbus.start()
            spec = ModelSpec(BACKEND_CODEX_CLI, "gpt-5.2")

            stderr_done = asyncio.Event()
            stderr_lines = [f"line {i}\n".encode() for i in range(50)]
            stdout_lines = [_event_line({"type": "item.completed", "item": {"type": "agent_message", "text": "ok"}})]

            proc = _FakeProcessWithStreams(
                stdout_stream=_SlowStdoutStream(stdout_lines, stderr_done),
                stderr_stream=_SignalingStderrStream(stderr_lines, stderr_done),
                returncode=0,
            )

            with patch("threadharbor.executors.codex_cli.shutil.which", return_value="/usr/bin/codex"), \
                 patch("threadharbor.executors.codex_cli.asyncio.create_subprocess_exec", return_value=proc):
                result = await run(
                    rt, spec, "support", toolctx, recorder, "help",
                    instructions="inst", tools=[], session_id=None,
                )

            self.assertEqual(result.final_text, "ok")
            await rt.toolbus.close()
            rt.conn.close()

    async def test_timeout_kills_process(self) -> None:
        """Cover the TimeoutError handler (lines 221-223)."""
        with TemporaryDirectory() as tmp:
            toolctx, rt, recorder = _setup(tmp)
            rt.cfg.cli_run_timeout_seconds = 0.1
            await rt.toolbus.start()
            spec = ModelSpec(BACKEND_CODEX_CLI, "gpt-5.2")

            proc = _FakeProcessWithStreams(
                stdout_stream=_BlockingStdout(),
                stderr_stream=_AsyncLineStream([]),
                returncode=0,
            )

            with patch("threadharbor.executors.codex_cli.shutil.which", return_value="/usr/bin/codex"), \
                 patch("threadharbor.executors.codex_cli.asyncio.create_subprocess_exec", return_value=proc):
                with self.assertRaises(TimeoutError):
                    await run(
                        rt, spec, "support", toolctx, recorder, "help",
                        instructions="inst", tools=[], session_id=None,
                    )

            self.assertTrue(proc._killed)
            await rt.toolbus.close()
            rt.conn.close()


if __name__ == "__main__":
    unittest.main()
