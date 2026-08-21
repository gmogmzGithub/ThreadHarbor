"""Codex CLI executor: runs a role through the local ChatGPT login.

Spawns `codex exec --json` with this run's tools injected as a per-run MCP
server (threadharbor.toolbridge -> ToolBus socket -> in-process guarded tools).
Codex's native shell stays sandboxed read-only with a secret-scrubbed
environment; all writes and side effects flow through our tools. No OpenAI
API key involved.
"""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
import sys
from pathlib import Path
from typing import Any

from ..config import PROJECT_ROOT
from ..db import get_state, set_state
from ..models import ModelSpec
from ..runs import RunRecorder
from ..runtime import Runtime
from ..toolinvoker import ToolInvoker
from ..tools import ToolCtx
from ..tools.repo_tools import scrubbed_env
from . import ExecResult

logger = logging.getLogger("threadharbor.executors.codex_cli")

_SAFE_SHELL_ENV = '["PATH","HOME","TMPDIR","TERM","USER","SHELL","LANG","LC_ALL"]'


def _session_state_key(session_id: str) -> str:
    return f"cli_session:codex:{session_id}"


def _toml_str(value: str) -> str:
    return json.dumps(value)  # JSON string escaping is valid TOML for our values


def build_command(
    *,
    binary: str,
    spec: ModelSpec,
    cwd: Path,
    socket_path: str,
    run_token: str,
    resume_id: str | None,
    output_schema_path: Path | None,
    tool_timeout_sec: int = 2700,
    integration_env: dict[str, str] | None = None,
) -> list[str]:
    command = [binary, "exec"]
    if resume_id:
        command += ["resume", resume_id]
    command += [
        "--json",
        "--skip-git-repo-check",
        # Hermetic: ignore the user's personal ~/.codex/config.toml (their MCP
        # servers, profiles, hooks). Auth/login still comes from CODEX_HOME.
        "--ignore-user-config",
        "--model",
        spec.model,
    ]
    if resume_id:
        # `codex exec resume` rejects --sandbox/--cd outright (exit 2,
        # "unexpected argument" — every resume died that way until
        # 2026-08-21, silently degrading review loops to fresh sessions).
        # The sandbox must still bind, so pass it as the config override
        # the resume subcommand does accept; the working directory is
        # anchored by the subprocess cwd, and prompts name the CURRENT
        # paths because a resumed session remembers old ones.
        command += ["-c", 'sandbox_mode="read-only"']
    else:
        command += ["--sandbox", "read-only", "--cd", str(cwd)]
    command += [
        "-c",
        f"mcp_servers.threadharbor.command={_toml_str(sys.executable)}",
        "-c",
        'mcp_servers.threadharbor.args=["-m","threadharbor.toolbridge"]',
        "-c",
        (
            "mcp_servers.threadharbor.env={"
            f"THREADHARBOR_TOOLBUS_SOCKET={_toml_str(socket_path)},"
            f"THREADHARBOR_RUN_TOKEN={_toml_str(run_token)},"
            f"PYTHONPATH={_toml_str(str(PROJECT_ROOT))}"
            "}"
        ),
        "-c",
        # Review/consult tool calls run long; do not sever them mid-flight.
        f"mcp_servers.threadharbor.tool_timeout_sec={tool_timeout_sec}",
        "-c",
        # Headless runs auto-deny tool approvals; our guarded tools are pre-approved.
        'mcp_servers.threadharbor.default_tools_approval_mode="approve"',
        "-c",
        f"shell_environment_policy.include_only={_SAFE_SHELL_ENV}",
    ]
    if integration_env:
        # Second MCP server: the integration host-mcp bridge via the stdio proxy. The
        # bearer token stays in a FILE named via env — argv is visible in `ps`.
        command += [
            "-c",
            f"mcp_servers.integration.command={_toml_str(sys.executable)}",
            "-c",
            'mcp_servers.integration.args=["-m","threadharbor.bridge_proxy"]',
            "-c",
            (
                "mcp_servers.integration.env={"
                f"INTEGRATION_BRIDGE_URL={_toml_str(integration_env['INTEGRATION_BRIDGE_URL'])},"
                f"INTEGRATION_BRIDGE_TOKEN_FILE={_toml_str(integration_env['INTEGRATION_BRIDGE_TOKEN_FILE'])},"
                f"PYTHONPATH={_toml_str(str(PROJECT_ROOT))}"
                "}"
            ),
            "-c",
            f"mcp_servers.integration.tool_timeout_sec={tool_timeout_sec}",
            "-c",
            'mcp_servers.integration.default_tools_approval_mode="approve"',
        ]
    if spec.reasoning_effort:
        command += ["-c", f"model_reasoning_effort={_toml_str(spec.reasoning_effort)}"]
    if output_schema_path is not None:
        command += ["--output-schema", str(output_schema_path)]
    command.append("-")  # prompt from stdin
    return command


def handle_event(recorder: RunRecorder, event: dict[str, Any], state: dict[str, Any]) -> None:
    """Map one codex exec --json event onto the run transcript."""
    event_type = str(event.get("type") or "")
    if event_type == "thread.started":
        thread_id = event.get("thread_id")
        if thread_id:
            state["session_id"] = str(thread_id)
    elif event_type == "turn.completed":
        state["turns"] = state.get("turns", 0) + 1
        usage = event.get("usage") or {}
        state["input_tokens"] = state.get("input_tokens", 0) + int(usage.get("input_tokens", 0) or 0)
        state["output_tokens"] = state.get("output_tokens", 0) + int(
            usage.get("output_tokens", 0) or 0
        )
    elif event_type in {"item.completed", "item.updated"}:
        item = event.get("item") or {}
        item_type = str(item.get("type") or "")
        if event_type != "item.completed":
            return
        if item_type == "agent_message":
            text = str(item.get("text") or "")
            if text:
                state["final_text"] = text
                recorder.event("message", text)
        elif item_type == "reasoning":
            recorder.event("reasoning", str(item.get("text") or "(reasoning)")[:2000])
        elif item_type == "command_execution":
            recorder.event("tool_call", f"shell({str(item.get('command') or '')[:2000]})")
            output = str(item.get("aggregated_output") or "")
            if output:
                recorder.event("tool_output", output[:4000])
        elif item_type == "mcp_tool_call":
            tool = f"{item.get('server', '?')}.{item.get('tool', '?')}"
            recorder.event("tool_call", f"{tool} [{item.get('status', '?')}]")
        elif item_type == "error":
            recorder.event("error", str(item.get("message") or "unknown error"))
    elif event_type == "error":
        recorder.event("error", str(event.get("message") or "unknown error"))


async def run(
    rt: Runtime,
    spec: ModelSpec,
    role: str,
    toolctx: ToolCtx,
    recorder: RunRecorder,
    input_text: str,
    *,
    instructions: str,
    tools: list,
    session_id: str | None,
    output_schema: dict[str, Any] | None = None,
    run_timeout: int | None = None,
) -> ExecResult:
    binary = shutil.which("codex")
    if not binary:
        raise RuntimeError("codex CLI not found on PATH; install it and run `codex login`")
    if rt.toolbus is None:
        raise RuntimeError("ToolBus is not running; codex-cli models need it")

    invoker = ToolInvoker(tools, toolctx)
    token = rt.toolbus.register(invoker)

    run_dir = rt.cfg.local_dir / "scratch" / f"run-{recorder.run_id}"
    run_dir.mkdir(parents=True, exist_ok=True)
    cwd = toolctx.worktree or run_dir

    schema_path: Path | None = None
    if output_schema is not None:
        schema_path = run_dir / "output-schema.json"
        schema_path.write_text(json.dumps(output_schema), encoding="utf-8")

    prompt = f"{instructions}\n\n===== TASK =====\n\n{input_text}"
    resume_key = _session_state_key(session_id) if session_id else None
    resume_id = get_state(rt.conn, resume_key) if resume_key else None

    async def attempt(resume: str | None) -> ExecResult:
        command = build_command(
            binary=binary,
            spec=spec,
            cwd=cwd,
            socket_path=str(rt.toolbus.socket_path),
            run_token=token,
            resume_id=resume,
            output_schema_path=schema_path,
            tool_timeout_sec=rt.cfg.tool_call_timeout_seconds,
            integration_env=rt.cfg.integration_bridge_for_role(role),
        )
        process = await asyncio.create_subprocess_exec(
            *command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(cwd),
            env=scrubbed_env(),
            # codex --json can emit one very long line (e.g. aggregated shell
            # output); the asyncio default 64KB line limit kills the run.
            limit=16 * 1024 * 1024,
        )
        state: dict[str, Any] = {}
        stderr_tail: list[bytes] = []

        async def pump_stderr() -> None:
            assert process.stderr is not None
            async for line in process.stderr:
                stderr_tail.append(line[-2000:])
                if len(stderr_tail) > 40:
                    stderr_tail.pop(0)

        stderr_task = asyncio.create_task(pump_stderr())
        try:
            assert process.stdin is not None and process.stdout is not None
            process.stdin.write(prompt.encode())
            process.stdin.write_eof()
            timeout_s = run_timeout or rt.cfg.cli_run_timeout_seconds
            async with asyncio.timeout(timeout_s):
                async for raw_line in process.stdout:
                    line = raw_line.strip()
                    if not line:
                        continue
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    handle_event(recorder, event, state)
                return_code = await process.wait()
        except (asyncio.TimeoutError, asyncio.CancelledError):
            process.kill()
            raise
        finally:
            stderr_task.cancel()
        if return_code != 0:
            tail = b"".join(stderr_tail[-10:]).decode(errors="replace")[-1500:]
            raise RuntimeError(f"codex exec exited with {return_code}: {tail}")
        if resume_key and state.get("session_id"):
            set_state(rt.conn, resume_key, str(state["session_id"]))
        return ExecResult(
            final_text=str(state.get("final_text") or ""),
            turns=int(state.get("turns", 0)),
            input_tokens=int(state.get("input_tokens", 0)),
            output_tokens=int(state.get("output_tokens", 0)),
        )

    try:
        if resume_id:
            try:
                return await attempt(resume_id)
            except Exception as exc:  # noqa: BLE001 - any stale session falls back fresh
                logger.warning("codex resume failed (%s); retrying fresh", exc)
                recorder.event("status", "codex session resume failed; starting fresh")
                if resume_key:
                    set_state(rt.conn, resume_key, "")
        return await attempt(None)
    finally:
        rt.toolbus.unregister(token)
