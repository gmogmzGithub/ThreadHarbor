"""Model resolution: config names -> execution backend + model.

Naming rules (see config/threadharbor.toml):
- "codex-cli/<model>"              -> Codex CLI (ChatGPT login, no API key)
- "claude-cli/<model>"             -> Claude Code CLI (claude.ai login, no API key)
- "gpt-*" or any plain name        -> OpenAI API via Agents SDK (OPENAI_API_KEY)
- "claude*" or "anthropic/<name>"  -> Anthropic API via LiteLLM (ANTHROPIC_API_KEY)
- "litellm/<provider>/<name>"      -> any LiteLLM provider (provider API key)
"""

from __future__ import annotations

import functools
from dataclasses import dataclass

from agents import ModelSettings

from .config import RoleModel

BACKEND_AGENTS_SDK = "agents_sdk"
BACKEND_CODEX_CLI = "codex_cli"
BACKEND_CLAUDE_CLI = "claude_cli"


class ModelResolutionError(RuntimeError):
    pass


@dataclass(frozen=True)
class ModelSpec:
    backend: str  # agents_sdk | codex_cli | claude_cli
    model: str
    reasoning_effort: str | None = None


def parse_model_spec(role_model: RoleModel) -> ModelSpec:
    name = role_model.model.strip()
    if name.startswith("codex-cli/"):
        model = name.removeprefix("codex-cli/").strip()
        if not model:
            raise ModelResolutionError("codex-cli/ requires a model name, e.g. codex-cli/gpt-5.5")
        return ModelSpec(BACKEND_CODEX_CLI, model, role_model.reasoning_effort)
    if name.startswith("claude-cli/"):
        model = name.removeprefix("claude-cli/").strip()
        if not model:
            raise ModelResolutionError(
                "claude-cli/ requires a model name, e.g. claude-cli/claude-sonnet-4-5"
            )
        return ModelSpec(BACKEND_CLAUDE_CLI, model, role_model.reasoning_effort)
    if name.endswith("-cli") or "-cli/" in name:
        raise ModelResolutionError(f"Unknown CLI backend in model name: {name}")
    return ModelSpec(BACKEND_AGENTS_SDK, name, role_model.reasoning_effort)


@functools.lru_cache(maxsize=32)
def _litellm_model(name: str):
    try:
        from agents.extensions.models.litellm_model import LitellmModel
    except ImportError as exc:  # pragma: no cover - depends on install extras
        raise ModelResolutionError(
            f"Model '{name}' requires the LiteLLM extra: pip install 'openai-agents[litellm]'"
        ) from exc
    return LitellmModel(model=name)


def is_openai_model(name: str) -> bool:
    return not (name.startswith("litellm/") or name.startswith("anthropic/") or name.startswith("claude"))


def litellm_name(name: str) -> str | None:
    """Return the LiteLLM model identifier for a config name, or None for OpenAI."""
    if name.startswith("litellm/"):
        return name.removeprefix("litellm/")
    if name.startswith("anthropic/"):
        return name
    if name.startswith("claude"):
        return f"anthropic/{name}"
    return None


def resolve_model(name: str):
    """Return the value for Agent(model=...): a string for OpenAI, else a Model."""
    target = litellm_name(name)
    if target is None:
        return name
    return _litellm_model(target)


def resolve_model_settings(spec: ModelSpec) -> ModelSettings | None:
    """ModelSettings for an agents_sdk spec, or None. Reasoning effort applies to
    OpenAI reasoning models only; CLI backends handle effort themselves."""
    if spec.backend != BACKEND_AGENTS_SDK or not spec.reasoning_effort:
        return None
    if not is_openai_model(spec.model):
        return None
    try:
        from openai.types.shared import Reasoning
    except ImportError as exc:  # pragma: no cover
        raise ModelResolutionError("openai package is required for reasoning settings") from exc
    try:
        reasoning = Reasoning(effort=spec.reasoning_effort)  # type: ignore[arg-type]
    except Exception as exc:
        raise ModelResolutionError(
            f"Invalid reasoning_effort '{spec.reasoning_effort}' for model {spec.model}: {exc}"
        ) from exc
    return ModelSettings(reasoning=reasoning)
