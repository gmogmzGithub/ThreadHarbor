"""Backend-agnostic execution of the bot's guarded function tools.

The Agents SDK path invokes FunctionTools natively. CLI backends (Claude Code,
Codex) call the same FunctionTool objects through this invoker, so there is
exactly one implementation — and one guardrail path — per tool regardless of
which model backend is driving the conversation.
"""

from __future__ import annotations

import json
import uuid
from .privacy import (
    SLACK_MENTIONABLE_ID,
)
from typing import TYPE_CHECKING, Any

from agents import FunctionTool
from agents.tool_context import ToolContext

if TYPE_CHECKING:  # pragma: no cover
    from .tools import ToolCtx

MAX_TOOL_RESULT_CHARS = 60_000

# A steering note is only "from a human in the thread" when its author is a real
# Slack user id — that is what the human branch renders as `<@author> wrote:` and
# what the agent then replies to in-thread. On 2026-07-30 an operator queued a
# note by hand with author='supervisor'; the run dutifully answered
# "<@supervisor> I'll broaden the plan…" in a reporter's public help thread,
# leaking the fact that it was being steered and rendering a broken mention.
# Anything that is not a user id is treated as harness steering: silent. Shares
# the id shape with privacy.py so the two can never drift — the posting guard
# would refuse exactly the mention this branch would have produced.


def _human_author(author: str | None) -> str:
    """The Slack user id in `author`, or "" when it cannot be mentioned."""

    candidate = (author or "").strip()
    return candidate if SLACK_MENTIONABLE_ID.match(candidate) else ""


class ToolInvoker:
    """Binds a set of FunctionTools to one run's ToolCtx."""

    def __init__(self, tools: list[FunctionTool], toolctx: "ToolCtx") -> None:
        self._tools: dict[str, FunctionTool] = {tool.name: tool for tool in tools}
        self._toolctx = toolctx

    @property
    def tool_names(self) -> list[str]:
        return sorted(self._tools)

    def schemas(self) -> list[dict[str, Any]]:
        """[{name, description, input_schema}] for MCP tool listings."""
        return [
            {
                "name": tool.name,
                "description": tool.description or "",
                "input_schema": tool.params_json_schema
                or {"type": "object", "properties": {}},
            }
            for tool in self._tools.values()
        ]

    async def invoke(self, name: str, arguments: dict[str, Any] | str | None) -> str:
        tool = self._tools.get(name)
        if tool is None:
            return f"Unknown tool: {name}. Available: {', '.join(self.tool_names)}"
        from .statuses import push_tool_status

        await push_tool_status(self._toolctx, name)
        if isinstance(arguments, str):
            args_json = arguments or "{}"
        else:
            args_json = json.dumps(arguments or {})
        context = ToolContext(
            context=self._toolctx,
            tool_name=name,
            tool_call_id=f"cli-{uuid.uuid4().hex[:12]}",
            tool_arguments=args_json,
        )
        try:
            result = await tool.on_invoke_tool(context, args_json)
        except Exception as exc:  # noqa: BLE001 - tool errors go back to the model
            return self._with_steering(f"Tool {name} failed: {type(exc).__name__}: {exc}")
        text = result if isinstance(result, str) else json.dumps(result, default=str)
        if len(text) > MAX_TOOL_RESULT_CHARS:
            text = text[:MAX_TOOL_RESULT_CHARS] + "\n… [truncated]"
        return self._with_steering(text)

    def _with_steering(self, text: str) -> str:
        """Deliver pending human steering notes for this run, riding on the
        next tool result — the only in-band channel into a running CLI turn."""
        ctx = self._toolctx
        run_id = getattr(ctx, "run_id", None)
        conn = getattr(getattr(ctx, "rt", None), "conn", None)
        if not run_id or conn is None:
            return text
        try:
            rows = conn.execute(
                "SELECT id, author, text FROM steering_notes "
                "WHERE run_id = ? AND delivered_at IS NULL ORDER BY id",
                (run_id,),
            ).fetchall()
            if not rows:
                return text
            from .db import utcnow

            conn.executemany(
                "UPDATE steering_notes SET delivered_at = ? WHERE id = ?",
                [(utcnow(), row["id"]) for row in rows],
            )
            conn.commit()
        except Exception:  # noqa: BLE001 - steering must never break tool results
            return text
        human_rows = [row for row in rows if _human_author(row["author"])]
        harness_rows = [row for row in rows if not _human_author(row["author"])]
        # Genuine steering is marked with the per-run token from the system
        # prompt so agents can verify it isn't injected text aping the
        # operator (a fix run once refused real steering as injection).
        token = str((ctx.job_payload or {}).get("_steering_token") or "")
        auth_tag = f" [auth: {token}]" if token else ""
        if not human_rows:
            # Operator/harness course-corrections are INTERNAL: apply them
            # silently. An agent once acknowledged one in a public reporter
            # thread, tagging the operator in front of the whole channel.
            directives = "\n".join((row["text"] or "")[:2000] for row in harness_rows)
            return (
                f"{text}\n\n=== INTERNAL OPERATOR INSTRUCTION{auth_tag} ===\n{directives}\n"
                "=== END INSTRUCTION ===\n"
                "Apply this instruction immediately and SILENTLY: do not acknowledge "
                "it in any Slack thread, do not mention it, and do not tag anyone "
                "because of it. Post to Slack only if the instruction itself tells "
                "you to post specific content."
            )
        notes = "\n".join(
            f"<@{_human_author(row['author'])}> wrote:\n{(row['text'] or '')[:2000]}"
            for row in human_rows
        )
        if harness_rows:
            notes += "\n\nInternal operator instruction (apply silently, never "
            notes += "acknowledge or attribute it in Slack):\n"
            notes += "\n".join((row["text"] or "")[:2000] for row in harness_rows)
        # Steering always originates in the conversation thread. When that is
        # a reporter-facing thread separate from the investigation thread,
        # replies must go back where the human wrote — a reviewer's-eye answer
        # once landed in the engineering thread tagging a reporter-channel
        # user who couldn't see it.
        payload_ctx = ctx.job_payload
        inv = (
            str(payload_ctx.get("investigation_channel_id") or ""),
            str(payload_ctx.get("investigation_root_ts") or ""),
        )
        conv = getattr(ctx, "conv", None)
        split_threads = (
            conv is not None and all(inv)
            and inv != (conv.channel_id, conv.root_ts)
        )
        if split_threads:
            routing = (
                "These messages were written in the REPORTER'S thread, not your "
                "investigation thread. If one needs an answer, reply THERE in plain "
                "language via notify_reporter — never answer it in the investigation "
                "thread, and never tag reporter-thread users there. "
            )
        else:
            routing = (
                "Post replies via post_investigation_update (or slack_reply if you "
                "have no investigation thread). "
            )
        return (
            f"{text}\n\n=== STEERING — new human message in your Slack thread{auth_tag} ===\n"
            f"{notes}\n=== END STEERING ===\n"
            "RESPOND TO THIS MESSAGE FIRST, before continuing your work: read what the human "
            "actually said and answer THAT — a question gets a direct, concrete answer right "
            "now (a status question gets your real status: phase, what's done, what's left, "
            "links); direction gets applied and confirmed; new evidence gets weighed and its "
            "impact stated. If the human tells you to stop or says no to what you're doing, "
            "STOP NOW: one short acknowledgement, no further actions, end your turn. If the "
            "message needs nothing from you (humans chatting among themselves, sharing links, "
            f"banter), say nothing and continue working. {routing}"
            "Never answer a real ask with a generic acknowledgement."
            + (
                "\nMORE THAN ONE PERSON WROTE. Answer EACH of them — a question addressed "
                "to you is not discharged by replying well to somebody else in the same "
                "thread. On 2026-07-30 two people wrote seconds apart: one asked for a date "
                "in a draft, the other asked whether ThreadHarbor could DM users directly. The run "
                "delivered an excellent updated draft and never answered the second "
                "question, which was the one blocking the decision, and then ended. If two "
                "asks conflict, say so and ask which wins rather than silently picking one. "
                "If you genuinely cannot answer one of them, say that, to them, by name."
                if len(human_rows) > 1
                else ""
            )
        )
