"""System-prompt assembly from filesystem agent definitions.

Each agent kind is a directory under agents.d/ containing agent.toml (metadata,
model, skills, prompt flags, agent-specific config) and AGENTS.md (the
instructions body). The harness composes the system prompt identically for
every model backend (Claude or GPT):

    agents.d/_base.md            (unless include_base = false)
    critical privacy boundary    (code-injected; unless include_privacy = false)
    agents.d/<name>/AGENTS.md
    folded skills                (agent.toml `skills`, from skills/agent-skills/)
    support catalogue            (if include_catalogue = true)
    agent configuration block    (agent.toml extra tables, e.g. planning loops)
    agent skills index           (on-demand via read_agent_skill)

Everything is re-read per run: edit markdown or TOML and the next run uses it.
"""

from __future__ import annotations

import json
from pathlib import Path

from ..agentspec import AGENTS_DIR, AgentSpec, get_agent_spec
from ..config import Config, ROLE_CONSULTANT
from ..privacy import critical_privacy_boundary

AGENT_SKILLS_DIR_NAME = "agent-skills"


class InstructionsError(RuntimeError):
    pass


def _read_base() -> str:
    path = AGENTS_DIR / "_base.md"
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise InstructionsError(f"Missing shared base prompt: {path}") from exc


def _catalogue_body(cfg: Config) -> str:
    path = cfg.skills_dir / "support-catalogue" / "SKILL.md"
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return "(support catalogue unavailable)"


def agent_skills_dir(cfg: Config) -> Path:
    return cfg.skills_dir / AGENT_SKILLS_DIR_NAME


def _read_skill(cfg: Config, name: str) -> str:
    path = agent_skills_dir(cfg) / f"{name}.md"
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise InstructionsError(
            f"Agent skill {name!r} referenced in agent.toml not found at {path}"
        ) from exc


def _skills_index(cfg: Config) -> str:
    directory = agent_skills_dir(cfg)
    entries: list[str] = []
    if directory.is_dir():
        for path in sorted(directory.glob("*.md")):
            try:
                with path.open(encoding="utf-8") as handle:
                    first_line = handle.readline().strip().lstrip("# ")
            except OSError:
                continue
            entries.append(f"- {path.stem}: {first_line}")
    if not entries:
        return ""
    return (
        "# Agent skills\n\nReusable playbooks, readable on demand with "
        "read_agent_skill(name):\n" + "\n".join(entries)
    )


def _config_block(spec: AgentSpec) -> str:
    if not spec.extras:
        return ""
    rendered = json.dumps(spec.extras, indent=2, default=str)
    return (
        "# Agent configuration\n\nOperational settings from your agent.toml "
        "(the tools that reference these enforce them):\n```json\n" + rendered + "\n```"
    )


def instructions_for(role: str, cfg: Config) -> str:
    spec = get_agent_spec(role)
    parts: list[str] = []
    if spec.include_base:
        parts.append(_read_base())
    if spec.include_privacy:
        parts.append(critical_privacy_boundary())
    parts.append(spec.read_instructions())
    for skill_name in spec.skills:
        parts.append(f"# Skill: {skill_name}\n\n{_read_skill(cfg, skill_name)}")
    if spec.include_catalogue:
        parts.append("# Support catalogue\n\n" + _catalogue_body(cfg))
    config_block = _config_block(spec)
    if config_block:
        parts.append(config_block)
    if spec.include_base:  # standalone agents (classifier) skip the index too
        skills = _skills_index(cfg)
        if skills:
            parts.append(skills)
    return "\n\n".join(part.strip() for part in parts if part.strip())


def consultant_instructions(cfg: Config) -> str:
    return instructions_for(ROLE_CONSULTANT, cfg)
