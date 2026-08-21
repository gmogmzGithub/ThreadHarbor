"""Read-only inspection of the marketplace Solutions Marketplace.

ThreadHarbor spent 2026-07-29 diagnosing agent-sharing problems it could not actually
look at: whether a listing's `allowed_emails` really contained a colleague,
whether a publish landed, what a bundle references. It had to ask users to run
probes in the app instead. These tools close that gap — and stop at reads.

Writes are deliberately absent. Every listing belongs to someone else; a `PUT`
can overwrite an agent a team depends on and a `DELETE` on the legacy route has
no restore. the maintainer's rule (2026-07-29): mutations are a last resort a human
authorizes, never something an agent decides mid-run. `privacy.marketplace_
mutation` blocks them in both shells; there is no write tool here to route
around that.

Identity probes (2026-08-07): the legacy routes scope visibility by the
`x-remote-user` header — the same header the integration app sends for the signed-in
user. Probing a restricted listing as a specific viewer reproduces exactly
what that person's install attempt sees, which is how the nvaid case was
cracked: an address ON the allowlist still 404'd on the install path while
search matched it. The `viewer_email` argument exists for that diagnosis and
nothing else; it is read-only and must only carry emails of people already in
the support task.
"""

from __future__ import annotations

import json
import logging

import httpx
from agents import RunContextWrapper, function_tool

from . import ToolCtx

logger = logging.getLogger("threadharbor.marketplace")

MAX_RESULTS = 25
_TIMEOUT = httpx.Timeout(20.0)


def _credentials(c: ToolCtx) -> tuple[str, dict[str, str], bool] | str:
    """(base_url, headers, is_service) for the best key, or an explanatory string."""
    cfg = c.rt.cfg
    service_key = cfg.marketplace_service_api_key
    if service_key and service_key == cfg.marketplace_api_key:
        # One value pasted into both .env slots (seen 2026-08-07). The service
        # namespace rejected that value with 401, so it is the legacy
        # credential; routing it at the service URLs would brick every call.
        logger.warning("marketplace service key equals the legacy key; using legacy routes")
        service_key = None
    if service_key:
        # The ThreadHarbor-only namespace: identity-independent, no x-remote-user.
        return cfg.marketplace_base_url, {"X-API-Key": service_key}, True
    if cfg.marketplace_api_key:
        return cfg.marketplace_base_url, {"X-API-Key": cfg.marketplace_api_key}, False
    return (
        "No marketplace key is configured, so I cannot query the service. Set "
        "AI_MARKETPLACE_API_KEY (legacy routes) or AI_MARKETPLACE_SERVICE_API_KEY "
        "(the ThreadHarbor namespace, which must also be provisioned server-side) in the "
        "bot's .env. Say this plainly rather than guessing at listing state, and "
        "fall back to asking the user what their app shows."
    )


async def _get(
    url: str, headers: dict[str, str], params: dict | None = None, *, notfound: str = ""
) -> str | dict:
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            response = await client.get(url, headers=headers, params=params)
    except Exception as exc:  # noqa: BLE001 - network shapes vary; report, never raise
        return f"Marketplace request failed ({exc.__class__.__name__}). Report this, do not retry blind."
    if response.status_code == 503:
        # Two very different 503s share this status: the service middleware's
        # "service API key not configured on server" (JSON, mentions the key)
        # and a plain nginx 503 while the service is down/deploying (HTML).
        # 2026-08-07: a deploy outage was nearly misread as a credential gap.
        if "api key" in response.text.lower():
            return (
                "503 from the marketplace: the configured service service API key is not "
                "configured on the SERVER. That says nothing about the listing — report "
                "a missing credential and escalate to <@U000OWNER>."
            )
        return (
            "503: the marketplace service itself is down or mid-deploy (gateway "
            "error, not a credential or listing problem). Say the marketplace is "
            "temporarily unavailable and try again in a few minutes."
        )
    if response.status_code == 401:
        return "401 unauthorized: our marketplace key is wrong or not accepted. Report it; do not retry."
    if response.status_code == 404:
        return notfound or "404: no such solution in the namespace this key can see."
    if response.status_code >= 400:
        return f"Marketplace returned {response.status_code}: {response.text[:300]}"
    try:
        return response.json()
    except ValueError:
        return f"Marketplace returned non-JSON: {response.text[:300]}"


def _legacy_headers(c: ToolCtx, viewer_email: str) -> dict[str, str]:
    headers = {"X-API-Key": c.rt.cfg.marketplace_api_key or ""}
    if viewer_email:
        headers["x-remote-user"] = viewer_email
    return headers


@function_tool
async def marketplace_get_solution(
    ctx: RunContextWrapper[ToolCtx], solution_id: str, viewer_email: str = ""
) -> str:
    """Read one AI Marketplace listing (agent, skill, or MCP server). READ-ONLY.

    Use it to answer questions you would otherwise guess at: is this published,
    who owns it, what is in `allowed_emails`, when did it last change, does it
    carry a bundle. Never quote another user's email list verbatim into a public
    thread — say whether the affected person is on it.

    RESTRICTED LISTINGS AND `viewer_email`: this GET is the same call the app's
    install flow makes, and the marketplace scopes it per viewer. Without
    viewer_email you get the public view, where a restricted listing is a 404.
    To diagnose an install `solution_not_found · 404`, probe twice: once as the
    listing's OWNER (their email, to read the published allowlist) and once as
    the person whose install fails (their exact sign-in address). A 404 on
    their probe IS their error, reproduced server-side — no client state
    involved. Known server quirk (observed 2026-08-07): allowlist entries on
    non-@example.com domains (e.g. @contractor.example.com) match in search but
    NOT here on the install path, so a listed contractor address can still
    404 — that is a marketplace bug to escalate, not a user mistake. Only probe
    as people already involved in the task.

    Args:
        solution_id: The solution id, e.g. from a Discover URL or a debug log.
        viewer_email: Optional email to view AS (sent as x-remote-user on the
            legacy route). Empty = the public, identity-less view.
    """
    c = ctx.context
    creds = _credentials(c)
    if isinstance(creds, str):
        return creds
    base, headers, is_service = creds
    ident = solution_id.strip()
    if not ident:
        return "REJECTED: solution_id is required"
    viewer = viewer_email.strip()
    if viewer and is_service and not c.rt.cfg.marketplace_api_key:
        return (
            "Viewer probes need the legacy key: the service namespace is "
            "identity-independent, so viewer_email does nothing there. Set "
            "AI_MARKETPLACE_API_KEY in the bot's .env to probe visibility."
        )
    if is_service and not viewer:
        url = f"{base}/api/integrations/product/solutions/{ident}"
        payload = await _get(url, headers)
        if isinstance(payload, str) and payload.startswith("401") and c.rt.cfg.marketplace_api_key:
            # A service key that differs from the legacy key but is not
            # provisioned server-side; the legacy route still works.
            logger.warning("marketplace service key rejected (401); falling back to legacy route")
            is_service = False
            payload = None
    if not is_service or viewer:
        notfound = ""
        if viewer:
            notfound = (
                f"404: the marketplace hides this listing from {viewer} — the same "
                "solution_not_found their install shows. Compare against a probe "
                "as the listing owner before concluding anything about the allowlist."
            )
        payload = await _get(
            f"{base}/api/solutions/{ident}", _legacy_headers(c, viewer), notfound=notfound
        )
    if isinstance(payload, str):
        return payload
    keep = (
        "id", "name", "type", "status", "author", "submitted_by", "created_at",
        "updated_at", "has_bundle", "allowed_emails", "detail_url",
        "current_version_id",
    )
    summary = {k: payload.get(k) for k in keep if k in payload}
    emails = summary.get("allowed_emails") or []
    if isinstance(emails, list):
        summary["allowed_emails_count"] = len(emails)
    if viewer:
        summary["visible_to"] = viewer
    logger.info("marketplace.read id=%s type=%s status=%s viewer=%s",
                summary.get("id"), summary.get("type"), summary.get("status"), viewer or "-")
    return json.dumps(summary, indent=1, default=str)


@function_tool
async def marketplace_search_solutions(
    ctx: RunContextWrapper[ToolCtx],
    query: str = "",
    solution_type: str = "",
    limit: int = 10,
    viewer_email: str = "",
) -> str:
    """Search AI Marketplace listings by name. READ-ONLY.

    Answers "did their publish actually land", "is there a duplicate holding this
    name", "what has this person published". Results are what the service returns
    for OUR key, which is not necessarily what a given user sees — an
    access-listed record can be invisible to them and visible here.

    With viewer_email, results are that person's view instead (legacy route,
    x-remote-user). Search and the install-path GET do not always agree: a
    contractor-domain allowlist entry matches here but 404s on
    marketplace_get_solution (observed 2026-08-07) — when a user says "I can
    see it in Discover but install fails", that split is the signature. Only
    probe as people already involved in the task.

    Args:
        query: Name text to match; empty lists recent records.
        solution_type: Optional exact filter — "product-agents",
            "skills", or "mcp-servers".
        limit: Max rows to return (capped at 25).
        viewer_email: Optional email to search AS (legacy route only).
    """
    c = ctx.context
    creds = _credentials(c)
    if isinstance(creds, str):
        return creds
    base, headers, is_service = creds
    size = max(1, min(int(limit or 10), MAX_RESULTS))
    viewer = viewer_email.strip()
    if viewer and is_service and not c.rt.cfg.marketplace_api_key:
        return (
            "Viewer probes need the legacy key: the service namespace is "
            "identity-independent, so viewer_email does nothing there. Set "
            "AI_MARKETPLACE_API_KEY in the bot's .env to probe visibility."
        )
    payload: str | dict | None = None
    if is_service and not viewer:
        params: dict = {"page": 1, "pageSize": size}
        if solution_type.strip():
            params["type"] = solution_type.strip()
        payload = await _get(
            f"{base}/api/integrations/product/solutions", headers, params
        )
        if isinstance(payload, str) and payload.startswith("401") and c.rt.cfg.marketplace_api_key:
            logger.warning("marketplace service key rejected (401); falling back to legacy route")
            is_service = False
            payload = None
    if not is_service or viewer:
        # The legacy search is a POST; it is a read, and the shell guard allows it.
        body: dict = {"query": query, "page": 1, "pageSize": size}
        if solution_type.strip():
            body["filters"] = {"type": [solution_type.strip()]}
        try:
            async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
                response = await client.post(
                    f"{base}/api/solutions/search", headers=_legacy_headers(c, viewer), json=body
                )
            payload = response.json() if response.status_code < 400 else (
                f"Marketplace search returned {response.status_code}: {response.text[:300]}"
            )
        except Exception as exc:  # noqa: BLE001
            payload = f"Marketplace search failed ({exc.__class__.__name__})."
    if isinstance(payload, str):
        return payload
    rows = payload.get("results") or payload.get("solutions") or payload.get("items") or []
    if isinstance(rows, dict):
        rows = [rows]
    needle = query.strip().lower()
    trimmed = []
    for row in rows[: size * 4]:
        if needle and needle not in str(row.get("name", "")).lower():
            continue
        trimmed.append({k: row.get(k) for k in
                        ("id", "name", "type", "status", "submitted_by", "updated_at")})
        if len(trimmed) >= size:
            break
    if not trimmed:
        return f"No matching listings (searched {len(rows)} records)."
    logger.info("marketplace.search q=%r type=%r hits=%s viewer=%s",
                query, solution_type, len(trimmed), viewer or "-")
    result: dict = {"count": len(trimmed), "results": trimmed}
    if viewer:
        result["visible_to"] = viewer
    return json.dumps(result, indent=1, default=str)
