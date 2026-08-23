"""API execution result shared by ThreadHarbor agent runs."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(slots=True)
class ExecResult:
    final_text: str
    final_output: object | None = None  # structured output when the backend supports it
    turns: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
