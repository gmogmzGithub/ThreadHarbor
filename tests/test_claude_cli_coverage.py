"""Coverage tests for threadharbor.executors.claude_cli — Claude Agent SDK driver.

All claude_agent_sdk objects are mocked via sys.modules injection.
Tests exercise: _build_sdk_tools, _session_state_key, run() happy path,
fable model API key injection, resume failure + fallback, session state
persistence, and all message-type branches.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from threadharbor import db
from threadharbor.agents.registry import tools_for_role
from threadharbor.bus import Bus
from threadharbor.config import Config, DEFAULT_CONFIG_PATH, ROLE_SUPPORT
from threadharbor.convo import Conversation
from threadharbor.executors import ExecResult
from threadharbor.executors.claude_cli import _session_state_key
from threadharbor.models import BACKEND_CLAUDE_CLI, ModelSpec
from threadharbor.runs import RunRecorder
from threadharbor.runtime import Runtime
from threadharbor.toolinvoker import ToolInvoker
from threadharbor.tools import ToolCtx

ENV = {"SLACK_BOT_TOKEN": "xoxb-test-not-real"}


def _setup(tmp: str):
    cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
    cfg.state_db = Path(tmp) / "state.sqlite"
    cfg.local_dir = Path(tmp) / "local"
    cfg.local_dir.mkdir()
    cfg.max_turns = 5
    # Hermetic: the real config points at the operator's integration bridge token
    # file, which exists on his machine but not in CI — tests must not vary.
    cfg.integration_bridge_token_file = ""
    conn = db.connect(cfg.state_db)
    db.init_schema(conn)
    bus = Bus()
    rt = Runtime(cfg=cfg, conn=conn, bus=bus, slack=None)  # type: ignore[arg-type]
    conv = Conversation(channel_id="C1", root_ts="1.0", root_text="hi")
    recorder = RunRecorder.create(
        conn, bus, channel_id="C1", root_ts="1.0", role="support",
        model="claude-cli/claude-sonnet-4-5", job={}, input_summary="t",
    )
    toolctx = ToolCtx(rt=rt, conv=conv, recorder=recorder, run_id=recorder.run_id)
    return toolctx, rt, recorder


class SessionStateKeyTests(unittest.TestCase):
    def test_session_state_key(self) -> None:
        self.assertEqual(_session_state_key("abc"), "cli_session:claude:abc")


class BuildSdkToolsTests(unittest.IsolatedAsyncioTestCase):
    async def test_sdk_tool_handler_invokes_tool(self) -> None:
        with TemporaryDirectory() as tmp:
            toolctx, rt, recorder = _setup(tmp)
            invoker = ToolInvoker(tools_for_role(ROLE_SUPPORT), toolctx)

            handlers: dict[str, object] = {}

            def fake_sdk_tool(name, desc, schema):
                def decorator(fn):
                    handlers[name] = fn
                    return fn
                return decorator

            mock_sdk = MagicMock()
            mock_sdk.tool = fake_sdk_tool

            with patch.dict(sys.modules, {"claude_agent_sdk": mock_sdk}):
                import importlib
                import threadharbor.executors.claude_cli as mod
                importlib.reload(mod)
                mod._build_sdk_tools(invoker)

            self.assertIn("read_support_reference", handlers)
            handler = handlers["read_support_reference"]
            result = await handler({"name": "issue-catalogue.md"})
            self.assertIn("content", result)
            self.assertEqual(result["content"][0]["type"], "text")
            self.assertTrue(len(result["content"][0]["text"]) > 50)

            result_none = await handler(None)
            self.assertIn("content", result_none)
            rt.conn.close()


# Stub types for claude_agent_sdk
class _SystemMessage:
    def __init__(self, subtype, data=None):
        self.subtype = subtype
        self.data = data

class _TextBlock:
    def __init__(self, text):
        self.text = text

class _ToolUseBlock:
    def __init__(self, name, input=None):
        self.name = name
        self.input = input

class _AssistantMessage:
    def __init__(self, content):
        self.content = content

class _ResultMessage:
    def __init__(self, result=None, usage=None, num_turns=0, session_id=None):
        self.result = result
        self.usage = usage
        self.num_turns = num_turns
        self.session_id = session_id

class _StreamEvent:
    def __init__(self, event):
        self.event = event


def _make_sdk_module(messages):
    """Create a fake claude_agent_sdk module that yields the given messages.

    The real query() reads from prompt_stream concurrently while yielding
    messages. prompt_stream waits on an anyio.Event set by ResultMessage
    processing. Our fake drains the prompt in a background task to avoid
    deadlock.
    """

    async def fake_query(prompt, options):
        async def drain():
            async for _ in prompt:
                pass

        task = asyncio.ensure_future(drain())
        for msg in messages:
            yield msg
        await asyncio.sleep(0)
        try:
            await asyncio.wait_for(task, timeout=2.0)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            task.cancel()

    sdk = SimpleNamespace(
        AssistantMessage=_AssistantMessage,
        ClaudeAgentOptions=lambda **kwargs: SimpleNamespace(**kwargs),
        PermissionResultAllow=lambda: ("allow", ""),
        PermissionResultDeny=lambda message="": ("deny", message),
        ResultMessage=_ResultMessage,
        StreamEvent=_StreamEvent,
        SystemMessage=_SystemMessage,
        TextBlock=_TextBlock,
        ToolUseBlock=_ToolUseBlock,
        create_sdk_mcp_server=lambda name, tools: MagicMock(),
        query=fake_query,
        tool=lambda name, desc, schema: (lambda fn: fn),
    )
    return sdk


class ClaudeCliRunTests(unittest.IsolatedAsyncioTestCase):
    async def _run_with_sdk(self, tmp, spec, messages, session_id=None, max_turns=None,
                            extra_env=None, role="support", integration_token_file=None,
                            integration_roles=None):
        toolctx, rt, recorder = _setup(tmp)
        if integration_token_file is not None:
            rt.cfg.integration_bridge_token_file = integration_token_file
        if integration_roles is not None:
            rt.cfg.integration_bridge_roles = tuple(integration_roles)
        sdk = _make_sdk_module(messages)

        env_patch = {"ANTHROPIC_API_KEY": "sk-test"}
        if extra_env:
            env_patch.update(extra_env)

        options_capture = {}
        orig_opts = sdk.ClaudeAgentOptions

        def capture_opts(**kwargs):
            options_capture.update(kwargs)
            return orig_opts(**kwargs)

        sdk.ClaudeAgentOptions = capture_opts

        with patch.dict(sys.modules, {"claude_agent_sdk": sdk}), \
             patch.dict(os.environ, env_patch):
            import importlib
            import threadharbor.executors.claude_cli as mod
            importlib.reload(mod)
            kwargs = dict(
                instructions="be helpful",
                tools=tools_for_role(ROLE_SUPPORT),
                session_id=session_id,
            )
            if max_turns is not None:
                kwargs["max_turns"] = max_turns
            result = await mod.run(
                rt, spec, role, toolctx, recorder, "help me",
                **kwargs,
            )

        return result, rt, options_capture

    async def test_integration_bridge_server_added_for_granted_role(self) -> None:
        with TemporaryDirectory() as tmp:
            token = Path(tmp) / "integration.token"
            token.write_text("sekret")
            messages = [_ResultMessage(result="done", usage={}, num_turns=1)]
            _, rt, opts = await self._run_with_sdk(
                tmp, ModelSpec(BACKEND_CLAUDE_CLI, "claude-sonnet-4-5"), messages,
                role="debugging", integration_token_file=str(token),
                integration_roles=("debugging",),
            )
            servers = opts["mcp_servers"]
            self.assertIn("integration", servers)
            self.assertEqual(servers["integration"]["type"], "stdio")
            self.assertEqual(servers["integration"]["args"], ["-m", "threadharbor.bridge_proxy"])
            self.assertEqual(servers["integration"]["env"]["INTEGRATION_BRIDGE_TOKEN_FILE"], str(token))
            # The token VALUE never appears anywhere in the session config.
            self.assertNotIn("sekret", str(servers))
            for name in ("find_relevant_skills", "load_skills", "load_skill_resource",
                         "find_relevant_tools", "call_bridge_tool"):
                self.assertIn(f"mcp__integration__{name}", opts["allowed_tools"])
            rt.conn.close()

    async def test_integration_bridge_absent_for_public_role(self) -> None:
        with TemporaryDirectory() as tmp:
            token = Path(tmp) / "integration.token"
            token.write_text("sekret")
            messages = [_ResultMessage(result="done", usage={}, num_turns=1)]
            _, rt, opts = await self._run_with_sdk(
                tmp, ModelSpec(BACKEND_CLAUDE_CLI, "claude-sonnet-4-5"), messages,
                role="support", integration_token_file=str(token),
            )
            self.assertNotIn("integration", opts["mcp_servers"])
            self.assertFalse(
                [t for t in opts["allowed_tools"] if t.startswith("mcp__integration__")]
            )
            rt.conn.close()

    async def test_run_happy_path(self) -> None:
        with TemporaryDirectory() as tmp:
            messages = [
                _SystemMessage("init", {"session_id": "sess-new"}),
                _AssistantMessage([_TextBlock("Hello"), _TextBlock("world")]),
                _AssistantMessage([_ToolUseBlock("mcp__threadharbor__jira_search", {"jql": "test"})]),
                _AssistantMessage([_ToolUseBlock("Bash", {})]),
                _ResultMessage(
                    result="Final answer",
                    usage={"input_tokens": 200, "output_tokens": 50},
                    num_turns=3,
                    session_id="sess-new",
                ),
            ]
            result, rt, _ = await self._run_with_sdk(
                tmp, ModelSpec(BACKEND_CLAUDE_CLI, "claude-sonnet-4-5"),
                messages, session_id="s1",
            )
            self.assertEqual(result.final_text, "Final answer")
            self.assertEqual(result.turns, 3)
            self.assertEqual(result.input_tokens, 200)
            saved = db.get_state(rt.conn, "cli_session:claude:s1")
            self.assertEqual(saved, "sess-new")
            rt.conn.close()

    async def test_run_fable_model_uses_fable_key(self) -> None:
        with TemporaryDirectory() as tmp:
            messages = [_ResultMessage(result="done", usage={}, num_turns=1)]
            result, rt, opts = await self._run_with_sdk(
                tmp, ModelSpec(BACKEND_CLAUDE_CLI, "claude-fable-5"),
                messages,
                extra_env={"ANTHROPIC_API_KEY_FABLE": "sk-fable-key"},
            )
            self.assertEqual(opts["env"]["ANTHROPIC_API_KEY"], "sk-fable-key")
            # The SDK's 1MB default buffer killed a run mid-thread; every CLI
            # session runs with the raised ceiling.
            self.assertEqual(opts["max_buffer_size"], 16 * 1024 * 1024)
            # The bridge guard: native shell/fetch can never reach the local
            # integration MCP bridge (it acts as the operator's configured integration identity).
            permit = opts["can_use_tool"]
            verdict, msg = await permit("Bash", {"command": "curl 127.0.0.1:8765/glean/glean_chat"}, None)
            self.assertEqual(verdict, "deny")
            self.assertIn("configured integration identity", msg)
            self.assertEqual((await permit("Bash", {"command": "npm test"}, None))[0], "allow")
            self.assertEqual((await permit("WebFetch", {"url": "http://localhost:8766/x"}, None))[0], "deny")
            self.assertEqual((await permit("Read", {"file_path": "/x"}, None))[0], "allow")
            rt.conn.close()

    async def test_run_non_fable_uses_normal_key(self) -> None:
        with TemporaryDirectory() as tmp:
            messages = [_ResultMessage(result="done", usage={})]
            result, rt, opts = await self._run_with_sdk(
                tmp, ModelSpec(BACKEND_CLAUDE_CLI, "claude-sonnet-4-5"),
                messages,
            )
            self.assertEqual(opts["env"]["ANTHROPIC_API_KEY"], "sk-test")
            rt.conn.close()

    async def test_run_no_api_key(self) -> None:
        with TemporaryDirectory() as tmp:
            toolctx, rt, recorder = _setup(tmp)
            messages = [_ResultMessage(result="done", usage={})]
            sdk = _make_sdk_module(messages)

            env_capture = {}
            orig_opts = sdk.ClaudeAgentOptions
            def capture_opts(**kwargs):
                env_capture.update(kwargs.get("env", {}))
                return orig_opts(**kwargs)
            sdk.ClaudeAgentOptions = capture_opts

            clean_env = {k: v for k, v in os.environ.items()
                         if k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_API_KEY_FABLE")}

            with patch.dict(sys.modules, {"claude_agent_sdk": sdk}), \
                 patch.dict(os.environ, clean_env, clear=True):
                import importlib
                import threadharbor.executors.claude_cli as mod
                importlib.reload(mod)
                await mod.run(
                    rt, ModelSpec(BACKEND_CLAUDE_CLI, "claude-sonnet-4-5"),
                    "support", toolctx, recorder, "hi",
                    instructions="inst", tools=[], session_id=None,
                )

            self.assertNotIn("ANTHROPIC_API_KEY", env_capture)
            rt.conn.close()

    async def test_run_empty_result_uses_parts(self) -> None:
        with TemporaryDirectory() as tmp:
            messages = [
                _AssistantMessage([_TextBlock("part1")]),
                _AssistantMessage([_TextBlock("part2")]),
                _ResultMessage(result="", usage={}),
            ]
            result, rt, _ = await self._run_with_sdk(
                tmp, ModelSpec(BACKEND_CLAUDE_CLI, "claude-sonnet-4-5"), messages,
            )
            self.assertEqual(result.final_text, "part1\npart2")
            rt.conn.close()

    async def test_run_whitespace_result_uses_parts(self) -> None:
        with TemporaryDirectory() as tmp:
            messages = [
                _AssistantMessage([_TextBlock("only part")]),
                _ResultMessage(result="   ", usage={}),
            ]
            result, rt, _ = await self._run_with_sdk(
                tmp, ModelSpec(BACKEND_CLAUDE_CLI, "claude-sonnet-4-5"), messages,
            )
            self.assertEqual(result.final_text, "only part")
            rt.conn.close()

    async def test_run_no_session_id(self) -> None:
        with TemporaryDirectory() as tmp:
            messages = [_ResultMessage(result="no sess", usage={})]
            result, rt, _ = await self._run_with_sdk(
                tmp, ModelSpec(BACKEND_CLAUDE_CLI, "claude-sonnet-4-5"),
                messages, session_id=None,
            )
            self.assertEqual(result.final_text, "no sess")
            rt.conn.close()

    async def test_run_with_max_turns(self) -> None:
        with TemporaryDirectory() as tmp:
            messages = [_ResultMessage(result="done", usage={})]
            result, rt, opts = await self._run_with_sdk(
                tmp, ModelSpec(BACKEND_CLAUDE_CLI, "claude-sonnet-4-5"),
                messages, max_turns=10,
            )
            self.assertEqual(opts["max_turns"], 10)
            rt.conn.close()

    async def test_run_default_max_turns(self) -> None:
        with TemporaryDirectory() as tmp:
            messages = [_ResultMessage(result="done", usage={})]
            result, rt, opts = await self._run_with_sdk(
                tmp, ModelSpec(BACKEND_CLAUDE_CLI, "claude-sonnet-4-5"),
                messages, max_turns=None,
            )
            self.assertEqual(opts["max_turns"], 5)
            rt.conn.close()

    async def test_run_with_reasoning_effort(self) -> None:
        with TemporaryDirectory() as tmp:
            messages = [_ResultMessage(result="done", usage={})]
            result, rt, opts = await self._run_with_sdk(
                tmp, ModelSpec(BACKEND_CLAUDE_CLI, "claude-sonnet-4-5", "high"),
                messages,
            )
            self.assertEqual(opts["effort"], "high")
            rt.conn.close()

    async def test_run_no_reasoning_effort(self) -> None:
        with TemporaryDirectory() as tmp:
            messages = [_ResultMessage(result="done", usage={})]
            result, rt, opts = await self._run_with_sdk(
                tmp, ModelSpec(BACKEND_CLAUDE_CLI, "claude-sonnet-4-5"),
                messages,
            )
            self.assertIsNone(opts.get("effort"))
            rt.conn.close()

    async def test_run_with_worktree(self) -> None:
        with TemporaryDirectory() as tmp:
            toolctx, rt, recorder = _setup(tmp)
            wt = Path(tmp) / "wt"
            wt.mkdir()
            toolctx.worktree = wt
            messages = [_ResultMessage(result="done", usage={})]
            sdk = _make_sdk_module(messages)

            opts_capture = {}
            orig = sdk.ClaudeAgentOptions
            def capture(**kw):
                opts_capture.update(kw)
                return orig(**kw)
            sdk.ClaudeAgentOptions = capture

            with patch.dict(sys.modules, {"claude_agent_sdk": sdk}), \
                 patch.dict(os.environ, {"ANTHROPIC_API_KEY": "sk-t"}):
                import importlib
                import threadharbor.executors.claude_cli as mod
                importlib.reload(mod)
                await mod.run(
                    rt, ModelSpec(BACKEND_CLAUDE_CLI, "claude-sonnet-4-5"),
                    "support", toolctx, recorder, "hi",
                    instructions="inst", tools=[], session_id=None,
                )
            self.assertEqual(opts_capture["cwd"], str(wt))
            rt.conn.close()

    async def test_run_resume_failure_retries_fresh(self) -> None:
        with TemporaryDirectory() as tmp:
            toolctx, rt, recorder = _setup(tmp)
            db.set_state(rt.conn, "cli_session:claude:s1", "old-sess")

            call_count = 0

            async def failing_then_ok(prompt, options):
                nonlocal call_count
                call_count += 1
                drain_task = asyncio.ensure_future(_drain(prompt))
                if call_count == 1:
                    drain_task.cancel()
                    raise ConnectionError("stale session")
                yield _ResultMessage(result="recovered", usage={"input_tokens": 10, "output_tokens": 5}, num_turns=1)
                await asyncio.sleep(0)
                try:
                    await asyncio.wait_for(drain_task, timeout=2.0)
                except (asyncio.TimeoutError, asyncio.CancelledError):
                    pass

            async def _drain(prompt):
                async for _ in prompt:
                    pass

            sdk = _make_sdk_module([])
            sdk.query = failing_then_ok

            with patch.dict(sys.modules, {"claude_agent_sdk": sdk}), \
                 patch.dict(os.environ, {"ANTHROPIC_API_KEY": "sk-t"}):
                import importlib
                import threadharbor.executors.claude_cli as mod
                importlib.reload(mod)
                result = await mod.run(
                    rt, ModelSpec(BACKEND_CLAUDE_CLI, "claude-sonnet-4-5"),
                    "support", toolctx, recorder, "hi",
                    instructions="inst", tools=[], session_id="s1",
                )

            self.assertEqual(result.final_text, "recovered")
            self.assertEqual(call_count, 2)
            # The dead session id is flushed (2026-08-20): without this, every
            # later call re-paid the failed resume attempt.
            self.assertEqual(db.get_state(rt.conn, "cli_session:claude:s1"), "")
            rt.conn.close()

    async def test_run_usage_none(self) -> None:
        with TemporaryDirectory() as tmp:
            messages = [_ResultMessage(result="done", usage=None, num_turns=0)]
            result, rt, _ = await self._run_with_sdk(
                tmp, ModelSpec(BACKEND_CLAUDE_CLI, "claude-sonnet-4-5"), messages,
            )
            self.assertEqual(result.input_tokens, 0)
            self.assertEqual(result.output_tokens, 0)
            rt.conn.close()

    async def test_run_system_init_no_session_id(self) -> None:
        with TemporaryDirectory() as tmp:
            messages = [
                _SystemMessage("init", {}),
                _SystemMessage("other"),
                _ResultMessage(result="ok", usage={}),
            ]
            result, rt, _ = await self._run_with_sdk(
                tmp, ModelSpec(BACKEND_CLAUDE_CLI, "claude-sonnet-4-5"), messages,
            )
            self.assertEqual(result.final_text, "ok")
            rt.conn.close()

    async def test_run_tool_use_threadharbor_prefix_no_push(self) -> None:
        with TemporaryDirectory() as tmp:
            messages = [
                _AssistantMessage([_ToolUseBlock("mcp__threadharbor__slack_reply", {"text": "hi"})]),
                _ResultMessage(result="ok", usage={}),
            ]
            result, rt, _ = await self._run_with_sdk(
                tmp, ModelSpec(BACKEND_CLAUDE_CLI, "claude-sonnet-4-5"), messages,
            )
            self.assertEqual(result.final_text, "ok")
            rt.conn.close()

    async def test_run_builtin_tool_pushes_status(self) -> None:
        with TemporaryDirectory() as tmp:
            messages = [
                _AssistantMessage([_ToolUseBlock("Bash", {})]),
                _ResultMessage(result="ok", usage={}),
            ]
            result, rt, _ = await self._run_with_sdk(
                tmp, ModelSpec(BACKEND_CLAUDE_CLI, "claude-sonnet-4-5"), messages,
            )
            self.assertEqual(result.final_text, "ok")
            rt.conn.close()

    async def test_permit_tool_callback(self) -> None:
        """Exercise the permit_tool closure defined inside run()."""
        with TemporaryDirectory() as tmp:
            toolctx, rt, recorder = _setup(tmp)

            captured_permit = None

            async def query_that_calls_permit(prompt, options):
                nonlocal captured_permit
                captured_permit = options.can_use_tool
                drain = asyncio.ensure_future(_drain_prompt(prompt))
                yield _ResultMessage(result="done", usage={}, num_turns=1)
                await asyncio.sleep(0)
                try:
                    await asyncio.wait_for(drain, timeout=2.0)
                except (asyncio.TimeoutError, asyncio.CancelledError):
                    pass

            async def _drain_prompt(prompt):
                async for _ in prompt:
                    pass

            sdk = _make_sdk_module([])
            sdk.query = query_that_calls_permit

            with patch.dict(sys.modules, {"claude_agent_sdk": sdk}), \
                 patch.dict(os.environ, {"ANTHROPIC_API_KEY": "sk-t"}):
                import importlib
                import threadharbor.executors.claude_cli as mod
                importlib.reload(mod)
                await mod.run(
                    rt, ModelSpec(BACKEND_CLAUDE_CLI, "claude-sonnet-4-5"),
                    "support", toolctx, recorder, "hi",
                    instructions="inst", tools=[], session_id=None,
                )

            self.assertIsNotNone(captured_permit)
            result = await captured_permit("some_tool", {}, None)
            self.assertTrue(result)
            # Bridge access stays denied...
            denied = await captured_permit(
                "Bash", {"command": "curl http://127.0.0.1:8891/mcp"}, None
            )
            self.assertEqual(denied[0], "deny")
            self.assertIn("integration MCP bridge", denied[1])
            # ...and so is a whole-machine sweep (run 1982 hung 15 min on one).
            scanned = await captured_permit(
                "Bash", {"command": 'find / -iname "*screenshot*"'}, None
            )
            self.assertEqual(scanned[0], "deny")
            self.assertIn("entire machine", scanned[1])
            self.assertIn("paths in your input", scanned[1])
            # A scoped search is still permitted.
            ok = await captured_permit("Bash", {"command": "find . -name '*.py'"}, None)
            self.assertEqual(ok[0], "allow")
            # Operator steering reaches a NATIVE tool call through a one-time
            # deny: the only channel, since Allow carries no message and
            # toolinvoker never sees Bash.
            rt.conn.execute(
                "INSERT INTO steering_notes (run_id, author, text, created_at) "
                "VALUES (?, '', ?, ?)",
                (toolctx.run_id, "Stop digging and answer the reporter.",
                 __import__("threadharbor.db", fromlist=["utcnow"]).utcnow()),
            )
            rt.conn.commit()
            steered = await captured_permit("Bash", {"command": "grep -rn foo ."}, None)
            self.assertEqual(steered[0], "deny")
            self.assertIn("INTERNAL OPERATOR INSTRUCTION", steered[1])
            self.assertIn("Stop digging", steered[1])
            # claimed once — the very next call is allowed through
            again = await captured_permit("Bash", {"command": "grep -rn foo ."}, None)
            self.assertEqual(again[0], "allow")
            # ...and the budget nudge lands the same way once the run has
            # burned most of its turns with nothing posted to the reporter.
            from threadharbor.db import utcnow as _now
            for seq in range(40):
                rt.conn.execute(
                    "INSERT INTO agent_events (run_id, seq, ts, kind, payload) "
                    "VALUES (?, ?, ?, 'tool_call', 'Bash({...})')",
                    (toolctx.run_id, 500 + seq, _now()),
                )
            rt.conn.commit()
            nudged = await captured_permit("Bash", {"command": "grep -rn bar ."}, None)
            self.assertEqual(nudged[0], "deny")
            self.assertIn("BUDGET CHECK", nudged[1])
            self.assertIn("route_to_agent to debugging", nudged[1])
            # Marketplace WRITES are denied — they change other people's
            # published listings and a legacy delete cannot be undone.
            wrote = await captured_permit(
                "Bash",
                {"command": 'curl -X DELETE '
                            '"https://example.invalid/api/solutions/abc"'},
                None,
            )
            self.assertEqual(wrote[0], "deny")
            self.assertIn("modify a published listing", wrote[1])
            self.assertIn("marketplace-integration.md", wrote[1])
            # ...while marketplace READS, including the POST-based search, pass.
            for read_cmd in (
                'curl -s "https://example.invalid/api/solutions/abc"',
                'curl -s -X POST '
                '"https://example.invalid/api/solutions/search" '
                "-d '{\"query\":\"\"}'",
            ):
                allowed = await captured_permit("Bash", {"command": read_cmd}, None)
                self.assertEqual(allowed[0], "allow", msg=read_cmd)
            rt.conn.close()

    async def test_run_tool_use_with_input(self) -> None:
        with TemporaryDirectory() as tmp:
            messages = [
                _AssistantMessage([_ToolUseBlock("mcp__threadharbor__jira_search", {"jql": "x"})]),
                _AssistantMessage([_ToolUseBlock("mcp__threadharbor__jira_search")]),
                _ResultMessage(result="ok", usage={}),
            ]
            result, rt, _ = await self._run_with_sdk(
                tmp, ModelSpec(BACKEND_CLAUDE_CLI, "claude-sonnet-4-5"), messages,
            )
            self.assertEqual(result.final_text, "ok")
            rt.conn.close()

    async def test_run_result_session_id_from_result(self) -> None:
        with TemporaryDirectory() as tmp:
            messages = [
                _ResultMessage(result="done", usage={}, session_id="from-result"),
            ]
            result, rt, _ = await self._run_with_sdk(
                tmp, ModelSpec(BACKEND_CLAUDE_CLI, "claude-sonnet-4-5"),
                messages, session_id="s2",
            )
            saved = db.get_state(rt.conn, "cli_session:claude:s2")
            self.assertEqual(saved, "from-result")
            rt.conn.close()


if __name__ == "__main__":
    unittest.main()


class EnrichCliErrorsTests(unittest.IsolatedAsyncioTestCase):
    async def test_error_result_gains_last_agent_text(self) -> None:
        # "error result: success" told us nothing twice; the 529 detail was
        # in the final assistant message.
        from threadharbor.executors.claude_cli import _enrich_cli_errors

        async def failing_iter():
            yield "msg"
            raise RuntimeError("Claude Code returned an error result: success")

        parts = ["API Error: Repeated 529 Overloaded errors."]
        collected = []
        with self.assertRaises(RuntimeError) as ctx:
            async for m in _enrich_cli_errors(failing_iter(), parts):
                collected.append(m)
        self.assertEqual(collected, ["msg"])
        self.assertIn("529 Overloaded", str(ctx.exception))

    async def test_opaque_errors_also_gain_last_agent_text(self) -> None:
        # Broadened 2026-07-28: a run died with "Command failed with exit code 1
        # … Check stderr output for details" while the real cause ("API Error:
        # Connection closed mid-response") sat unattached in the transcript, so
        # the run row was undiagnosable. Any failure with a tail gets annotated.
        from threadharbor.executors.claude_cli import _enrich_cli_errors

        async def failing_iter():
            raise Exception("Command failed with exit code 1: Check stderr output")
            yield  # pragma: no cover

        with self.assertRaises(RuntimeError) as ctx:
            async for _ in _enrich_cli_errors(
                failing_iter(), ["API Error: Connection closed mid-response."]
            ):
                pass
        self.assertIn("Connection closed mid-response", str(ctx.exception))

    async def test_error_result_without_agent_text_passes_through(self) -> None:
        from threadharbor.executors.claude_cli import _enrich_cli_errors

        async def failing_iter():
            raise RuntimeError("Claude Code returned an error result: success")
            yield  # pragma: no cover

        with self.assertRaises(RuntimeError) as ctx:
            async for _ in _enrich_cli_errors(failing_iter(), []):
                pass
        self.assertNotIn("last agent message", str(ctx.exception))


class ReplyStreamingTapTests(unittest.IsolatedAsyncioTestCase):
    """The executor mirrors slack_reply composition into Slack when enabled."""

    async def _run_streaming(self, tmp, *, enabled, messages):
        from .test_slackstream import FakeStreamSlack

        toolctx, rt, recorder = _setup(tmp)
        rt.cfg.reply_streaming_enabled = enabled
        rt.slack = FakeStreamSlack()
        sdk = _make_sdk_module(messages)
        options_capture = {}
        orig_opts = sdk.ClaudeAgentOptions

        def capture_opts(**kwargs):
            options_capture.update(kwargs)
            return orig_opts(**kwargs)

        sdk.ClaudeAgentOptions = capture_opts
        with patch.dict(sys.modules, {"claude_agent_sdk": sdk}), \
             patch.dict(os.environ, {"ANTHROPIC_API_KEY": "sk-test"}):
            import importlib
            import threadharbor.executors.claude_cli as mod
            importlib.reload(mod)
            await mod.run(
                rt, ModelSpec(BACKEND_CLAUDE_CLI, "claude-sonnet-4-5"), "support",
                toolctx, recorder, "help me",
                instructions="be helpful", tools=tools_for_role(ROLE_SUPPORT),
                session_id=None,
            )
        return rt, toolctx, options_capture

    async def test_stream_events_drive_the_streamer_and_orphans_abort(self) -> None:
        import threadharbor.slackstream as slackstream

        slackstream._UNSUPPORTED_CHANNELS.clear()
        long_text = "Streaming this reply into Slack as composed. " * 30
        messages = [
            _StreamEvent({"type": "content_block_start", "index": 0,
                          "content_block": {"type": "tool_use",
                                            "name": "mcp__threadharbor__slack_reply"}}),
            _StreamEvent({"type": "content_block_delta", "index": 0,
                          "delta": {"type": "input_json_delta",
                                    "partial_json": '{"text": "' + long_text}}),
            _StreamEvent({"type": "content_block_stop", "index": 0}),
            _ResultMessage(result="done", usage={}, num_turns=1),
        ]
        with TemporaryDirectory() as tmp:
            rt, toolctx, opts = await self._run_streaming(tmp, enabled=True, messages=messages)
        self.assertTrue(opts["include_partial_messages"])
        # The composed draft streamed…
        self.assertEqual(len(rt.slack.started), 1)
        # …and, with no real tool call ever firing, was withdrawn at run end.
        self.assertEqual(rt.slack.deleted, [("C1", "555.000")])
        self.assertNotIn("_reply_streamer", toolctx.job_payload)

    async def test_flag_off_disables_partial_messages(self) -> None:
        messages = [_ResultMessage(result="done", usage={}, num_turns=1)]
        with TemporaryDirectory() as tmp:
            rt, toolctx, opts = await self._run_streaming(tmp, enabled=False, messages=messages)
        self.assertFalse(opts["include_partial_messages"])
        self.assertEqual(rt.slack.started, [])

    async def test_zero_partial_events_logs_the_diagnostic(self) -> None:
        # Streaming on but the CLI emits no StreamEvent at all: the run must
        # say so out loud — this exact silence made "streaming doesn't work"
        # undiagnosable from the log (2026-08-06).
        messages = [_ResultMessage(result="done", usage={}, num_turns=1)]
        with TemporaryDirectory() as tmp:
            with self.assertLogs("threadharbor.executors.claude_cli", level="INFO") as logs:
                await self._run_streaming(tmp, enabled=True, messages=messages)
        self.assertTrue(any("no partial events" in line for line in logs.output))
