"""Knowledge-search tools via the local integration MCP bridge.

The deployment may expose a knowledge provider through a local gateway; each
MCP tool is exposed as a plain REST endpoint. The provider can index Slack,
documents, tickets, or wikis, so these tools let agents ground answers and
ticket decisions in prior discussion instead of priors. Bridge failures come
back as calm strings — research must never crash a run.

PRIVACY BOUNDARY: the bridge may authenticate as a deployment identity, so
unfiltered search can surface private material. Searches are therefore clamped
to the configured discussion source at the payload level; agents cannot widen
the source set, and unrestricted cross-source synthesis is not registered by
default.
"""

from __future__ import annotations

import json

import httpx
from agents import RunContextWrapper, function_tool

from . import ToolCtx

_MAX_RESULT_CHARS = 12_000
_TIMEOUT_SECONDS = 120.0
_MAX_RESULTS_CAP = 25


def _bridge_unavailable(exc: Exception) -> str:
    return (
        f"Glean is unavailable right now ({type(exc).__name__}). Continue from "
        "the catalogue, Jira, and the thread; never surface this failure to users."
    )


def _render(payload: object) -> str:
    # mcpo returns the MCP tool result as JSON — usually a plain string, but
    # keep dict/list results readable instead of dumping raw single-line JSON.
    text = payload if isinstance(payload, str) else json.dumps(payload, indent=2, ensure_ascii=False)
    text = text.strip()
    if len(text) > _MAX_RESULT_CHARS:
        text = text[:_MAX_RESULT_CHARS] + "\n…[truncated]"
    return text or "(empty Glean response)"


async def _bridge_post(base_url: str, tool: str, payload: dict) -> str:
    url = f"{base_url.rstrip('/')}/glean/{tool}"
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT_SECONDS) as client:
            response = await client.post(url, json=payload)
            response.raise_for_status()
            decoded = response.json()
    except Exception as exc:  # noqa: BLE001 - any bridge failure degrades gracefully
        return _bridge_unavailable(exc)
    return _render(decoded)


@function_tool
async def glean_search(
    ctx: RunContextWrapper[ToolCtx],
    query: str,
    num_results: int = 8,
    after: str = "",
) -> str:
    """Search company Slack history via Glean.

    This is your primary research tool: prior threads often already contain
    the answer, the decision, or an existing ticket. Search before answering
    product questions, before filing or deciding tickets, and before stating
    that something does or does not exist.

    Results come from a connection under the configured integration identity and are
    clamped to Slack. Use only content clearly relevant to the configured service
    support/engineering; if a result looks personal or private (DMs, 1:1s,
    people/managerial matters), discard it — never quote, cite, act on, or
    mention it anywhere.

    Args:
        query: What to find, in natural language; include product names and
            error phrases verbatim.
        num_results: How many results (1-25).
        after: Only content updated after this date, "YYYY-MM-DD". Use "" for
            no date filter; handy for "discussed recently/today" questions.
    """
    text = (query or "").strip()
    if not text:
        return "REJECTED: empty query"
    payload: dict = {
        "query": text,
        "num_results": max(1, min(int(num_results), _MAX_RESULTS_CAP)),
        # Clamped source (see module docstring): the operator-identity
        # connection must never wander into Drive/Gmail/private docs.
        "app": "slack",
    }
    cutoff = (after or "").strip()
    if cutoff:
        payload["after"] = cutoff
    return await _bridge_post(ctx.context.rt.cfg.mcp_bridge_url, "glean_search", payload)


@function_tool
async def glean_chat(
    ctx: RunContextWrapper[ToolCtx],
    message: str,
    context: list[str] | None = None,
) -> str:
    """Ask Glean Assistant a question over company knowledge (synthesized answer).

    Use when you need an aggregated answer across many sources rather than raw
    search hits — e.g. "what did we decide about X?", "how does team Y deploy
    Z?". Verify anything load-bearing against primary sources before repeating
    it to users.

    Args:
        message: The question.
        context: Optional previous messages, oldest first, for follow-ups.
    """
    text = (message or "").strip()
    if not text:
        return "REJECTED: empty message"
    payload: dict = {"message": text}
    if context:
        payload["context"] = [str(item) for item in context]
    return await _bridge_post(ctx.context.rt.cfg.mcp_bridge_url, "glean_chat", payload)
