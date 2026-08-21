"""Execution backends: one agent run -> final output + recorded transcript.

Backends:
- agents_sdk: OpenAI Agents SDK Runner (API keys; GPT native, Claude via LiteLLM)
- codex_cli:  Codex CLI `codex exec` (ChatGPT subscription login)
- claude_cli: Claude Code via claude-agent-sdk (claude.ai subscription login)

All backends execute the same guarded FunctionTools; CLI backends do so through
ToolInvoker (in-process for Claude, via the ToolBus socket for Codex).
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(slots=True)
class ExecResult:
    final_text: str
    final_output: object | None = None  # structured output when the backend supports it
    turns: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
