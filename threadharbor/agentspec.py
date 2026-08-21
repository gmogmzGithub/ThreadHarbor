"""Filesystem agent definitions.

Each agent kind lives in agents.d/<name>/ with:

    agent.toml   metadata: model, reasoning effort, skills to fold into the
                 prompt, prompt-composition flags, and agent-specific config
                 tables (e.g. the debugging agent's planning/code_review/
                 verification settings)
    AGENTS.md    the agent's instructions, loaded into the system prompt for
                 every model backend (Claude or GPT alike)

Specs are re-read on every access (files are small), so edits take effect on
the next agent run without a restart — same contract as the markdown itself.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import PROJECT_ROOT, RoleModel

AGENTS_DIR = PROJECT_ROOT / "agents.d"


class AgentSpecError(RuntimeError):
    pass


@dataclass(frozen=True)
class AgentSpec:
    name: str
    directory: Path
    description: str = ""
    model: RoleModel | None = None
    skills: tuple[str, ...] = ()
    include_base: bool = True
    include_privacy: bool = True
    include_catalogue: bool = False
    routes: tuple[str, ...] = ()  # agents this one may route_to_agent to
    extras: dict[str, Any] = field(default_factory=dict, hash=False)

    @property
    def instructions_path(self) -> Path:
        return self.directory / "AGENTS.md"

    def read_instructions(self) -> str:
        try:
            text = self.instructions_path.read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise AgentSpecError(f"Missing AGENTS.md for agent {self.name!r}: {self.instructions_path}") from exc
        if not text:
            raise AgentSpecError(f"Empty AGENTS.md for agent {self.name!r}")
        return text


def _parse_spec(directory: Path) -> AgentSpec:
    toml_path = directory / "agent.toml"
    try:
        with toml_path.open("rb") as handle:
            raw = tomllib.load(handle)
    except OSError as exc:
        raise AgentSpecError(f"Missing agent.toml in {directory}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise AgentSpecError(f"Invalid agent.toml in {directory}: {exc}") from exc

    agent = raw.get("agent", {})
    name = str(agent.get("name") or directory.name).strip()
    model_name = str(agent.get("model", "")).strip()
    effort = str(agent.get("reasoning_effort", "")).strip() or None
    model = RoleModel(model=model_name, reasoning_effort=effort) if model_name else None
    extras = {key: value for key, value in raw.items() if key != "agent"}
    return AgentSpec(
        name=name,
        directory=directory,
        description=str(agent.get("description", "")).strip(),
        model=model,
        skills=tuple(str(s).strip() for s in agent.get("skills", []) if str(s).strip()),
        include_base=bool(agent.get("include_base", True)),
        include_privacy=bool(agent.get("include_privacy", True)),
        include_catalogue=bool(agent.get("include_catalogue", False)),
        routes=tuple(str(r).strip() for r in agent.get("routes", []) if str(r).strip()),
        extras=extras,
    )


def load_agent_specs(agents_dir: Path | None = None) -> dict[str, AgentSpec]:
    directory = Path(agents_dir or AGENTS_DIR)
    specs: dict[str, AgentSpec] = {}
    if not directory.is_dir():
        return specs
    for child in sorted(directory.iterdir()):
        if child.is_dir() and (child / "agent.toml").is_file():
            spec = _parse_spec(child)
            specs[spec.name] = spec
    return specs


def get_agent_spec(name: str, agents_dir: Path | None = None) -> AgentSpec:
    specs = load_agent_specs(agents_dir)
    if name not in specs:
        raise AgentSpecError(
            f"Unknown agent {name!r}. Available: {', '.join(sorted(specs)) or '(none)'}"
        )
    return specs[name]
