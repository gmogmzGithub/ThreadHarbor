"""Routing: hand a conversation to a different agent (receptionist -> triage, ...)."""

from __future__ import annotations

from agents import RunContextWrapper, function_tool

from . import ToolCtx


@function_tool
async def route_to_agent(ctx: RunContextWrapper[ToolCtx], agent: str, briefing: str) -> str:
    """Hand this conversation to another agent, who replies next.

    After routing, you are done: the target agent owns the thread (including
    future replies). Route once per run at most.

    Args:
        agent: Target agent name. Your allowed targets are listed in your
            instructions (typically: triage, support, feature_request, engineering).
        briefing: Complete handoff brief for the target: who reported, what
            they said, what you inferred, and anything already done.
    """
    c = ctx.context
    manager = c.rt.manager
    if manager is None:
        return "Agent manager unavailable"
    target = agent.strip().lower()
    from ..agentspec import get_agent_spec, load_agent_specs

    my_role_row = c.rt.conn.execute(
        "SELECT role FROM agent_runs WHERE id = ?", (c.run_id,)
    ).fetchone()
    my_role = my_role_row["role"] if my_role_row else ""
    try:
        my_spec = get_agent_spec(my_role)
    except Exception:  # noqa: BLE001 - unknown caller: allow known agents
        my_spec = None
    specs = load_agent_specs()
    allowed = set(my_spec.routes) if my_spec and my_spec.routes else set(specs)
    if target not in specs:
        return f"Unknown agent {target!r}. Available: {', '.join(sorted(specs))}"
    if target == my_role:
        return "You already own this conversation; no need to route to yourself"
    if target not in allowed:
        return f"You may only route to: {', '.join(sorted(allowed))}"
    await manager.route_conversation(c.conv, target, briefing.strip(), routed_from=my_role)
    c.conv = c.refresh_conversation()
    return f"Routed to {target}; they take it from here. Do not post further replies."
