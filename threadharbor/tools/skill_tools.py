"""Agent-skill tools: list and read the playbooks under skills/agent-skills/."""

from __future__ import annotations

from agents import RunContextWrapper, function_tool

from . import ToolCtx


def _skills_dir(c: ToolCtx):
    from ..agents.instructions import agent_skills_dir

    return agent_skills_dir(c.rt.cfg)


@function_tool
def list_agent_skills(ctx: RunContextWrapper[ToolCtx]) -> str:
    """List the available agent skills (reusable playbooks)."""
    directory = _skills_dir(ctx.context)
    if not directory.is_dir():
        return "(no agent skills installed)"
    names = sorted(path.stem for path in directory.glob("*.md"))
    return "\n".join(names) if names else "(no agent skills installed)"


@function_tool
def read_agent_skill(ctx: RunContextWrapper[ToolCtx], name: str) -> str:
    """Read an agent skill playbook.

    Args:
        name: Skill name from list_agent_skills, e.g. "polymodel-collaboration".
    """
    directory = _skills_dir(ctx.context)
    clean = name.strip().removesuffix(".md")
    candidate = (directory / f"{clean}.md").resolve()
    if not str(candidate).startswith(str(directory.resolve())) or not candidate.is_file():
        available = ", ".join(sorted(path.stem for path in directory.glob("*.md")))
        return f"Unknown skill {name!r}. Available: {available or '(none)'}"
    return candidate.read_text(encoding="utf-8")
