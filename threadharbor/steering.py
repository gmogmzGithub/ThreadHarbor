"""Operator steering and turn-budget nudges for runs working through native tools.

`toolinvoker` appends steering to the RESULT of an threadharbor tool call, which is
invisible to a run that works through native Bash/Read/Grep. On 2026-07-29 runs
2155-2158 ground through ~50 Bash greps each on one thread, hit the 40-turn cap
and died without answering the reporter — and the correction queued for 2156 was
never delivered, because that run made 45 Bash calls and no threadharbor tool calls.

The permission hook fires on EVERY tool call, so it is the only universal
delivery point. `PermissionResultAllow` carries no message, so the channel is a
single deny whose text is the message: one tool call is spent, the agent reads
it, and the next call proceeds normally.
"""

from __future__ import annotations

import logging
import re
import sqlite3

logger = logging.getLogger("threadharbor.steering")

# Deliver a nudge once the run has spent this share of its turn budget without
# having said anything to the reporter. Late enough that ordinary research is
# untouched, early enough to leave room to answer or hand off.
BUDGET_WARN_RATIO = 0.7
_POSTING_TOOLS = frozenset({
    "slack_reply", "closeout", "post_investigation_update",
    "publish_debug_result", "slack_reply_with_image",
    "publish_feature_request_result", "ask_engineering",
    "submit_plan_for_approval", "post_sweep_nudge", "edit_slack_reply",
})

# Recorded payloads name the tool then its arguments, in one of several shapes
# depending on the executor: "mcp__threadharbor__slack_reply({...})", "threadharbor.slack_reply
# [completed]", "Bash({...})", "integration.call_bridge_tool [completed]".
_TOOL_NAME_SPLIT = re.compile(r"[({\[\s]")
_TOOL_PREFIXES = ("mcp__threadharbor__", "mcp__integration__", "threadharbor.", "integration.")


def invoked_tool_name(payload: str) -> str:
    """The bare tool name a recorded tool_call payload invoked.

    Parsing the NAME matters: a substring search over the whole payload reads a
    tool's arguments as if they were calls. Every run opens with
    ToolSearch({"query": "select:mcp__threadharbor__glean_search,mcp__threadharbor__slack_reply,…"}),
    so "slack_reply" appears in payload #1 of essentially every run — which made
    the budget nudge below conclude, on turn one and forever after, that the run
    had already answered the reporter. Run 2222 then spent 46 turns on a build
    census, finished the work, hit the 40-turn cap and died without posting a
    word of it, un-nudged (2026-07-30).
    """
    head = _TOOL_NAME_SPLIT.split((payload or "").strip(), 1)[0]
    for prefix in _TOOL_PREFIXES:
        if head.startswith(prefix):
            return head[len(prefix):]
    return head


def take_pending_steering(conn: sqlite3.Connection, run_id: int, token: str = "") -> str:
    """Claim undelivered steering for `run_id`, or "" — marks it delivered.

    Mirrors toolinvoker's framing so an agent applies it with the same trust:
    harness notes are INTERNAL and never acknowledged publicly.
    """
    try:
        rows = conn.execute(
            "SELECT id, author, text FROM steering_notes "
            "WHERE run_id = ? AND delivered_at IS NULL ORDER BY id",
            (run_id,),
        ).fetchall()
        if not rows:
            return ""
        from .db import utcnow

        conn.executemany(
            "UPDATE steering_notes SET delivered_at = ? WHERE id = ?",
            [(utcnow(), row["id"]) for row in rows],
        )
        conn.commit()
    except Exception:  # noqa: BLE001 - steering must never break a run
        return ""
    auth = f" [auth: {token}]" if token else ""
    body = "\n".join((row["text"] or "")[:2000] for row in rows)
    logger.info("steering.delivered_via_permission run=%s notes=%s", run_id, len(rows))
    return (
        f"=== INTERNAL OPERATOR INSTRUCTION ==={auth}\n{body}\n"
        "=== END INTERNAL OPERATOR INSTRUCTION ===\n\n"
        "Your tool call was fine — this is not a permission problem. The block "
        "exists only because it is the one place a message reaches you when you "
        "are working through native tools. Read the instruction, then continue; "
        "re-issue the call if it is still the right one. Never mention this "
        "block, or the instruction, to anyone in a thread."
    )


def turn_budget_warning(
    conn: sqlite3.Connection,
    run_id: int,
    max_turns: int,
    payload: dict | None = None,
) -> str:
    """A one-time nudge when a run is burning its budget without answering.

    Returns "" unless the run has passed BUDGET_WARN_RATIO of its turns, has
    posted nothing to the reporter, and has not already been warned.

    `payload` is the run's job payload, used to remember that the nudge already
    fired — the same mechanism slack_reply uses for its length nudge. Delivery
    must NOT be inferred from recorded events: the harness records tool calls,
    not permission denials, so an event-based check would re-fire on every
    subsequent native call and wedge the run instead of nudging it.
    """
    if not max_turns or max_turns <= 0:
        return ""
    if payload is not None and payload.get("_budget_warned"):
        return ""
    try:
        calls = conn.execute(
            "SELECT payload FROM agent_events WHERE run_id = ? AND kind = 'tool_call'",
            (run_id,),
        ).fetchall()
    except Exception:  # noqa: BLE001
        return ""
    payloads = [str(row["payload"] or "") for row in calls]
    if len(payloads) < int(max_turns * BUDGET_WARN_RATIO):
        return ""
    if any(invoked_tool_name(p) in _POSTING_TOOLS for p in payloads):
        return ""  # it has spoken to the thread; its budget is its own business
    if payload is not None:
        payload["_budget_warned"] = True
    logger.warning(
        "turn_budget: run %s at %s/%s tool calls with nothing posted",
        run_id, len(payloads), max_turns,
    )
    return (
        f"=== BUDGET CHECK ===\nYou have spent {len(payloads)} of about {max_turns} "
        "turns and have not said anything to the reporter yet. Runs that keep "
        "digging past this point tend to hit the cap and die posting nothing — it "
        "happened four times on one thread on 2026-07-29, and each time the "
        "reporter got a 'temporary problem' message instead of an answer.\n"
        "Choose one now:\n"
        "1. Answer with what you already know, saying plainly which part is "
        "unconfirmed. A partial answer beats silence.\n"
        "2. If this genuinely needs deeper code work than a support run can hold, "
        "route_to_agent to debugging with what you have found so far.\n"
        "3. If it needs a human, say so in the thread and tag engineering.\n"
        "Do not open another line of investigation before doing one of those.\n"
        "=== END BUDGET CHECK ===\n\n"
        "Your tool call was fine; this block is only how the message reaches you."
    )
