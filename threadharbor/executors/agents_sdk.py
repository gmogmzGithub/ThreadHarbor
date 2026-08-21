"""Agents SDK executor (API-key backends): the original Runner path."""

from __future__ import annotations

import logging
from typing import Any

from agents import ItemHelpers, RunConfig, Runner, SQLiteSession

from ..models import ModelSpec
from ..runs import RunRecorder
from ..runtime import Runtime
from ..tools import ToolCtx
from . import ExecResult

logger = logging.getLogger("threadharbor.executors.agents_sdk")


def record_stream_event(recorder: RunRecorder, event: Any) -> None:
    try:
        if event.type == "run_item_stream_event":
            item = event.item
            if item.type == "message_output_item":
                recorder.event("message", ItemHelpers.text_message_output(item))
            elif item.type == "tool_call_item":
                raw = item.raw_item
                name = getattr(raw, "name", None) or getattr(raw, "type", "tool")
                arguments = getattr(raw, "arguments", "") or ""
                recorder.event("tool_call", f"{name}({arguments})")
            elif item.type == "tool_call_output_item":
                recorder.event("tool_output", str(item.output))
            elif item.type == "reasoning_item":
                recorder.event("reasoning", "(reasoning step)")
        elif event.type == "agent_updated_stream_event":
            recorder.event("agent", f"agent: {event.new_agent.name}")
    except Exception:  # noqa: BLE001 - transcript recording must never kill a run
        logger.exception("failed to record stream event")


async def run(
    rt: Runtime,
    spec: ModelSpec,
    role: str,
    toolctx: ToolCtx,
    recorder: RunRecorder,
    input_text: str,
    *,
    session_id: str,
) -> ExecResult:
    from ..agents.registry import build_agent

    agent = build_agent(role, rt.cfg, spec)
    session = SQLiteSession(session_id, str(rt.cfg.sessions_db))
    run_config = RunConfig(
        workflow_name=f"{role} {toolctx.conv.title or toolctx.conv.key}",
        tracing_disabled=True,
    )
    streamed = Runner.run_streamed(
        agent,
        input_text,
        context=toolctx,
        session=session,
        max_turns=rt.cfg.max_turns,
        run_config=run_config,
    )
    async for event in streamed.stream_events():
        record_stream_event(recorder, event)

    final_output = streamed.final_output
    usage = getattr(getattr(streamed, "context_wrapper", None), "usage", None)
    return ExecResult(
        final_text=str(final_output) if final_output is not None else "",
        final_output=final_output,
        turns=getattr(usage, "requests", 0) or 0,
        input_tokens=getattr(usage, "input_tokens", 0) or 0,
        output_tokens=getattr(usage, "output_tokens", 0) or 0,
    )


async def run_custom(
    rt: Runtime,
    spec: ModelSpec,
    name: str,
    toolctx: ToolCtx,
    recorder: RunRecorder,
    input_text: str,
    *,
    instructions: str,
    tools: list,
) -> ExecResult:
    """One-shot ad-hoc agent (e.g. consultations) on the Agents SDK backend."""
    from agents import Agent

    from ..models import resolve_model, resolve_model_settings

    kwargs: dict = {}
    settings = resolve_model_settings(spec)
    if settings is not None:
        kwargs["model_settings"] = settings
    agent = Agent[ToolCtx](
        name=f"threadharbor-{name.replace('_', '-')}",
        instructions=instructions,
        model=resolve_model(spec.model),
        tools=list(tools),
        **kwargs,
    )
    run_config = RunConfig(workflow_name=f"{name} consult", tracing_disabled=True)
    streamed = Runner.run_streamed(
        agent,
        input_text,
        context=toolctx,
        max_turns=rt.cfg.max_turns,
        run_config=run_config,
    )
    async for event in streamed.stream_events():
        record_stream_event(recorder, event)
    final_output = streamed.final_output
    usage = getattr(getattr(streamed, "context_wrapper", None), "usage", None)
    return ExecResult(
        final_text=str(final_output) if final_output is not None else "",
        final_output=final_output,
        turns=getattr(usage, "requests", 0) or 0,
        input_tokens=getattr(usage, "input_tokens", 0) or 0,
        output_tokens=getattr(usage, "output_tokens", 0) or 0,
    )
