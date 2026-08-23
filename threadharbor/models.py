"""Resolve configured model names for the API execution backend.

Plain names use the Agents SDK directly. Names prefixed with ``litellm/`` are
delegated to the configured LiteLLM provider. The runtime deliberately avoids
bundling local vendor executors so deployments keep model choice in config.
"""

from __future__ import annotations

import functools
from dataclasses import dataclass

from agents import ModelSettings

from .config import RoleModel

BACKEND_AGENTS_SDK = "agents_sdk"


class ModelResolutionError(RuntimeError):
    pass


@dataclass(frozen=True)
class ModelSpec:
    backend: str
    model: str
    reasoning_effort: str | None = None


def parse_model_spec(role_model: RoleModel) -> ModelSpec:
    name = role_model.model.strip()
    if not name:
        raise ModelResolutionError("A model name is required")
    if name.startswith("litellm/") and not name.removeprefix("litellm/").strip():
        raise ModelResolutionError(
            "litellm/ requires a provider and model identifier"
        )
    if name.endswith("-cli") or "-cli/" in name:
        raise ModelResolutionError(
            "Local CLI model backends are not bundled; configure a plain API model "
            "or a litellm/<provider>/<model> identifier"
        )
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
    return not name.startswith("litellm/")


def litellm_name(name: str) -> str | None:
    """Return the LiteLLM model identifier for a config name, or None for OpenAI."""
    if name.startswith("litellm/"):
        return name.removeprefix("litellm/")
    return None


def resolve_model(name: str):
    """Return the value for Agent(model=...): a string for OpenAI, else a Model."""
    target = litellm_name(name)
    if target is None:
        return name
    return _litellm_model(target)


def resolve_model_settings(spec: ModelSpec) -> ModelSettings | None:
    """Return SDK reasoning settings when the configured model supports them."""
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
