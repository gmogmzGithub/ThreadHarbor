"""Claude Code executor: runs a role through the local `claude` login.

Uses the claude-agent-sdk with an in-process MCP server exposing this run's
guarded tools. Built-in Claude Code tools (Bash, file edits, web) are denied
via a can_use_tool gate, so the agent's only capabilities are our tools —
identical guardrails to the Agents SDK path. No Anthropic API key involved.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import anyio

from ..db import get_state, set_state
from ..models import ModelSpec
from ..privacy import (
    bridge_access_violation,
    marketplace_mutation,
    whole_filesystem_scan,
)
from ..runs import RunRecorder
from ..statuses import push_tool_status
from ..runtime import Runtime
from ..toolinvoker import ToolInvoker
from ..tools import ToolCtx
from ..tools.repo_tools import scrubbed_env
from . import ExecResult

logger = logging.getLogger("threadharbor.executors.claude_cli")

_TOOL_PREFIX = "mcp__threadharbor__"

# The integration bridge's meta-tool surface: every app capability is reached through
# these five (find/load skills + resources, find/execute bridge tools).
INTEGRATION_BRIDGE_TOOLS = (
    "find_relevant_skills",
    "load_skills",
    "load_skill_resource",
    "find_relevant_tools",
    "call_bridge_tool",
)


def _session_state_key(session_id: str) -> str:
    return f"cli_session:claude:{session_id}"


def _build_sdk_tools(invoker: ToolInvoker) -> list:
    from claude_agent_sdk import tool as sdk_tool

    tools = []
    for schema in invoker.schemas():
        name = schema["name"]

        def make_handler(tool_name: str):
            async def handler(args: dict[str, Any]) -> dict[str, Any]:
                result = await invoker.invoke(tool_name, args or {})
                return {"content": [{"type": "text", "text": result}]}

            return handler

        decorated = sdk_tool(name, schema["description"], schema["input_schema"])(
            make_handler(name)
        )
        tools.append(decorated)
    return tools


async def _enrich_cli_errors(message_iter, parts: list):
    """Re-raise CLI errors with the last assistant text attached.

    The CLI's error result subtype is often just "success"; the actual
    failure ("API Error: Repeated 529 Overloaded...") lives in the final
    assistant message. Two capacity incidents were undiagnosable from run
    errors alone."""
    try:
        async for message in message_iter:
            yield message
    except Exception as exc:  # noqa: BLE001 - annotate and re-raise
        tail = next((p.strip() for p in reversed(parts) if p.strip()), "")
        # Annotate EVERY opaque CLI failure, not just "error result": a run died
        # with 'Command failed with exit code 1 … Check stderr output for details'
        # while the actual cause ("API Error: Connection closed mid-response") sat
        # in the transcript, unattached and undiagnosable from the run row
        # (run 1982, 2026-07-28).
        if tail:
            raise RuntimeError(f"{exc} — last agent message: {tail[:300]}") from exc
        raise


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
    max_turns: int | None = None,
) -> ExecResult:
    try:
        from claude_agent_sdk import (
            AssistantMessage,
            ClaudeAgentOptions,
            PermissionResultAllow,
            PermissionResultDeny,
            ResultMessage,
            StreamEvent,
            SystemMessage,
            TextBlock,
            ToolUseBlock,
            create_sdk_mcp_server,
            query,
        )
    except ImportError as exc:  # pragma: no cover - depends on install
        raise RuntimeError(
            "claude-agent-sdk is required for claude-cli models: pip install claude-agent-sdk"
        ) from exc

    invoker = ToolInvoker(tools, toolctx)
    server = create_sdk_mcp_server("threadharbor", tools=_build_sdk_tools(invoker))
    allowed = [f"{_TOOL_PREFIX}{name}" for name in invoker.tool_names]
    mcp_servers: dict[str, Any] = {"threadharbor": server}
    # Granted roles additionally get the configured integration bridge (skills + tools
    # under the configured integration identity) as a stdio proxy — the token rides in a
    # FILE named via env, never argv (argv is visible in `ps`).
    integration_env = rt.cfg.integration_bridge_for_role(role)
    if integration_env:
        import sys as _sys

        from ..config import PROJECT_ROOT

        mcp_servers["integration"] = {
            "type": "stdio",
            "command": _sys.executable,
            "args": ["-m", "threadharbor.bridge_proxy"],
            "env": {**integration_env, "PYTHONPATH": str(PROJECT_ROOT)},
        }
        allowed += [f"mcp__integration__{name}" for name in INTEGRATION_BRIDGE_TOOLS]

    async def permit_tool(tool_name: str, tool_input: dict, context: Any):
        # Operator steering reaches threadharbor tool RESULTS through toolinvoker, which
        # a run working in native Bash/Read/Grep never touches. This hook fires
        # on every call, so it is the only universal delivery point; a one-time
        # deny is the only channel, since PermissionResultAllow carries no
        # message. Scoped to native tools so threadharbor calls keep the richer
        # toolinvoker path. (2026-07-29: a correction queued for run 2156 went
        # undelivered through 45 Bash calls while it repeated the archaeology
        # that had just killed run 2155.)
        from ..steering import take_pending_steering, turn_budget_warning

        if not tool_name.startswith("mcp__threadharbor__"):
            token = str((toolctx.job_payload or {}).get("_steering_token") or "")
            pending = take_pending_steering(rt.conn, toolctx.run_id, token)
            if pending:
                return PermissionResultDeny(message=pending)
            budget = turn_budget_warning(
                rt.conn, toolctx.run_id, max_turns or rt.cfg.max_turns,
                toolctx.job_payload,
            )
            if budget:
                return PermissionResultDeny(message=budget)
        # The local integration MCP bridge fronts configured integrations
        # under the configured integration identity,
        # unauthenticated from localhost. Agents get exactly the tools their
        # registry grants — native shell/fetch must not reach the bridge.
        probe = ""
        if tool_name in ("Bash", "BashOutput"):
            probe = str(tool_input.get("command") or "")
        elif tool_name in ("WebFetch", "WebSearch"):
            probe = str(tool_input.get("url") or tool_input.get("query") or "")
        if probe and bridge_access_violation(probe):
            return PermissionResultDeny(
                message=(
                    "Blocked: direct access to the local integration MCP bridge is "
                    "not permitted — it runs under the configured integration "
                    "identity. Use your registered tools instead."
                )
            )
        # Whole-disk sweeps burn the run and rake over the operator's personal
        # files: a support run hunting a Slack screenshot ran `find /`, hung 15
        # minutes and died without answering the reporter (run 1982).
        # The AI Marketplace holds other people's published agents and skills.
        # Reads are unrestricted; a write is a last resort a human authorizes,
        # not something an agent decides mid-run (the maintainer, 2026-07-29).
        write = marketplace_mutation(probe) if probe else None
        if write:
            return PermissionResultDeny(
                message=(
                    f"Blocked: {write}. Reads are unrestricted — GET a record or "
                    "POST /api/solutions/search — but writes change other people's "
                    "published listings and a delete on /api/solutions cannot be "
                    "undone. Diagnose, tell the owner what to change so they can do "
                    "it in the app, and if that guidance has genuinely been tried "
                    "and failed, say so in the thread and ask <@U000OWNER> to "
                    "authorize it. See references/"
                    "marketplace-integration.md before publishing."
                )
            )

        scan = whole_filesystem_scan(probe) if probe else None
        if scan:
            return PermissionResultDeny(
                message=(
                    f"Blocked: {scan}. This is the operator's own machine, and the "
                    "sweep would outlast your run. Attachments and debug bundles "
                    "already arrive WITH their paths in your input — read those "
                    "paths directly, or search a specific directory instead."
                )
            )
        return PermissionResultAllow()

    resume_key = _session_state_key(session_id) if session_id else None
    resume_id = get_state(rt.conn, resume_key) if resume_key else None

    scratch = rt.cfg.local_dir / "scratch" / f"run-{recorder.run_id}"
    scratch.mkdir(parents=True, exist_ok=True)

    async def attempt(resume: str | None) -> ExecResult:
        env = scrubbed_env()
        # Consultation/review tool calls run long (an adversarial plan review
        # can exceed 15 minutes); the CLI must not sever them mid-flight.
        env["MCP_TIMEOUT"] = "60000"
        env["MCP_TOOL_TIMEOUT"] = str(rt.cfg.tool_call_timeout_seconds * 1000)
        # Inject the appropriate ANTHROPIC_API_KEY based on model.
        import os as _os

        if spec.model == "claude-fable-5":
            _key = _os.environ.get("ANTHROPIC_API_KEY_FABLE", "")
        else:
            _key = _os.environ.get("ANTHROPIC_API_KEY", "")
        if _key:
            env["ANTHROPIC_API_KEY"] = _key
        # Live reply streaming: watch the model compose slack_reply(text=...)
        # and mirror the text into Slack behind the rolling privacy gate.
        # Consult sub-runs have no posting tools; roles without slack_reply
        # simply never trigger the tap.
        stream_replies = (
            rt.cfg.reply_streaming_enabled
            and toolctx.conv is not None
            and not getattr(toolctx, "is_consult", False)
        )
        reply_tap = None
        if stream_replies:
            from ..slackstream import ReplyStreamTap

            from ..db import is_group_dm

            reply_tap = ReplyStreamTap(
                rt.slack, toolctx.conv, toolctx.job_payload, _TOOL_PREFIX,
                flat_replies=is_group_dm(rt.conn, toolctx.conv.channel_id),
            )

        options = ClaudeAgentOptions(
            system_prompt=instructions,
            model=spec.model,
            mcp_servers=mcp_servers,
            allowed_tools=allowed,
            can_use_tool=permit_tool,
            setting_sources=[],  # hermetic: ignore local CLAUDE.md / user settings
            max_turns=max_turns or rt.cfg.max_turns,
            cwd=str(toolctx.worktree or scratch),
            env=env,
            resume=resume,
            effort=spec.reasoning_effort or None,  # low|medium|high|xhigh|max
            include_partial_messages=stream_replies,
            # The SDK's 1MB default killed a support run whose thread carried
            # a huge paste: one oversized JSON message from the CLI is fatal
            # to the reader, and the auto-retry dies on the same content.
            max_buffer_size=16 * 1024 * 1024,
        )

        # can_use_tool requires streaming input mode: hold stdin open until the
        # ResultMessage arrives (same pattern as the reference ai-slack-bot).
        finished = anyio.Event()

        async def prompt_stream():
            yield {"type": "user", "message": {"role": "user", "content": input_text}}
            await finished.wait()

        parts: list[str] = []
        result = ExecResult(final_text="")
        new_session_id: str | None = None
        message_iter = query(prompt=prompt_stream(), options=options)
        async for message in _enrich_cli_errors(message_iter, parts):
            if reply_tap is not None and isinstance(message, StreamEvent):
                await reply_tap.on_event(message.event or {})
            elif isinstance(message, SystemMessage):
                if message.subtype == "init":
                    new_session_id = (message.data or {}).get("session_id")
            elif isinstance(message, AssistantMessage):
                for block in message.content:
                    if isinstance(block, TextBlock):
                        parts.append(block.text)
                        recorder.event("message", block.text)
                    elif isinstance(block, ToolUseBlock):
                        recorder.event(
                            "tool_call",
                            f"{block.name}({json.dumps(block.input or {})[:2000]})",
                        )
                        # ThreadHarbor tools push their status from ToolInvoker;
                        # this covers the built-ins (Bash, Edit, ...).
                        if not block.name.startswith(_TOOL_PREFIX):
                            await push_tool_status(toolctx, block.name)
            elif isinstance(message, ResultMessage):
                finished.set()
                usage = message.usage or {}
                result.turns = getattr(message, "num_turns", 0) or 0
                result.input_tokens = int(usage.get("input_tokens", 0) or 0)
                result.output_tokens = int(usage.get("output_tokens", 0) or 0)
                if isinstance(message.result, str) and message.result.strip():
                    result.final_text = message.result
                new_session_id = getattr(message, "session_id", None) or new_session_id
        if not result.final_text:
            result.final_text = "\n".join(part for part in parts if part.strip()).strip()
        if resume_key and new_session_id:
            set_state(rt.conn, resume_key, new_session_id)
        if reply_tap is not None:
            if reply_tap.events_seen == 0:
                # The load-bearing diagnostic: streaming was on, yet the CLI
                # emitted no partial events at all — the failure is upstream
                # of the tap, not in the gate or Slack (2026-08-06).
                logger.info(
                    "reply streaming: CLI emitted no partial events this run "
                    "(model %s, resumed=%s)", spec.model, bool(resume),
                )
            # A composed reply whose tool call never fired (steering denial,
            # turn cap) must not linger as a half-streamed message.
            await reply_tap.abort_orphan()
        return result

    if resume_id:
        try:
            return await attempt(resume_id)
        except Exception as exc:  # noqa: BLE001 - stale sessions fall back to fresh
            logger.warning("claude resume failed (%s); retrying fresh", exc)
            recorder.event("status", "claude session resume failed; starting fresh")
            if resume_key:
                # Flush the dead id or every later call re-pays this failed
                # resume attempt (codex has always done this; claude did not).
                set_state(rt.conn, resume_key, "")
    return await attempt(None)
