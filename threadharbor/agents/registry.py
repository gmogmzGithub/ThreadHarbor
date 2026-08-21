"""Role -> Agent factory and toolsets. Agents are built per run so model config
changes (e.g. edited in the TUI) apply to the next run without a restart."""

from __future__ import annotations

import re
from typing import Literal

from agents import Agent
from pydantic import BaseModel, Field

from ..config import (
    Config,
    ROLE_ASSISTANT,
    ROLE_CLASSIFIER,
    ROLE_DEBUGGING,
    ROLE_ENGINEERING,
    ROLE_FEATURE,
    ROLE_INCIDENT,
    ROLE_RECEPTIONIST,
    ROLE_SELF_IMPROVEMENT,
    ROLE_SUPPORT,
    ROLE_SUPPORT_SWEEP,
    ROLE_TRIAGE,
)
from ..models import (
    BACKEND_AGENTS_SDK,
    ModelResolutionError,
    ModelSpec,
    parse_model_spec,
    resolve_model,
    resolve_model_settings,
)
from ..tools import ToolCtx
from ..tools import channel_tools, consult_tools, debug_tools, dm_tools, glean_tools, investigation_tools, jira_tools, marketplace_tools, note_tools, repo_tools, routing_tools, skill_tools, slack_tools, sweep_tools
from .instructions import instructions_for


class TriageDecision(BaseModel):
    """Structured output of the classifier agent."""

    decision: Literal[
        "ignore", "support", "feature_request", "incident", "engineering",
        "self_improvement", "check_in",
    ]
    confidence: float = Field(ge=0, le=1)
    reason: str
    approval_summary: str | None = None
    approval_plan: str | None = None
    # Filled ONLY for a "check_in" decision: the question to post in the thread,
    # written by the classifier for that specific thread. There is no canned
    # fallback — an empty value means no nudge is posted.
    check_in_message: str | None = None


def parse_triage_decision(text: str | None) -> TriageDecision | None:
    """Parse a triage decision from model text (CLI backends return JSON text)."""
    if not text or not text.strip():
        return None
    candidates: list[str] = []
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    if fenced:
        candidates.append(fenced.group(1))
    candidates.append(text.strip())
    first, last = text.find("{"), text.rfind("}")
    if 0 <= first < last:
        candidates.append(text[first : last + 1])
    for candidate in candidates:
        try:
            return TriageDecision.model_validate_json(candidate)
        except Exception:  # noqa: BLE001 - try the next candidate shape
            continue
    return None


_CONVERSATION_TOOLS = [
    slack_tools.slack_reply,
    slack_tools.set_thread_language,
    slack_tools.edit_slack_reply,
    slack_tools.delete_slack_reply,
    slack_tools.react_to_message,
    slack_tools.slack_reply_with_image,
    slack_tools.request_debug_logs,
    slack_tools.closeout,
    slack_tools.get_thread_transcript,
    slack_tools.get_user_info,
    slack_tools.read_engineering_activity,
    slack_tools.read_slack_thread,
    slack_tools.read_support_reference,
    slack_tools.set_status,
    skill_tools.list_agent_skills,
    skill_tools.read_agent_skill,
    # glean_chat is deliberately absent: it synthesizes across everything the
    # configured integration identity can read (private documents included). Search is
    # clamped to Slack inside the tool.
    glean_tools.glean_search,
    marketplace_tools.marketplace_get_solution,
    marketplace_tools.marketplace_search_solutions,
    note_tools.jot_note,
    note_tools.record_standing_guidance,
    note_tools.retire_guidance,
    consult_tools.consult_codex,
    consult_tools.consult_claude,
    consult_tools.consult_both,
]

_JIRA_TOOLS = [
    jira_tools.jira_search,
    jira_tools.jira_get_issue,
    jira_tools.jira_create_issue,
    jira_tools.jira_add_comment,
    jira_tools.record_jira_intake,
    jira_tools.attach_slack_file_to_jira,
]

_DEBUG_TOOLS = [
    debug_tools.extract_debug_zip,
    debug_tools.extract_jira_debug_zip,
    debug_tools.ack_debug_bundle,
    debug_tools.find_recent_debug_bundles,
    debug_tools.reuse_debug_bundle,
    debug_tools.list_debug_files,
    debug_tools.read_debug_file,
    debug_tools.start_debugging,
]

_TOOLSETS: dict[str, list] = {
    ROLE_RECEPTIONIST: [
        slack_tools.slack_reply,
        slack_tools.react_to_message,
        slack_tools.get_thread_transcript,
        slack_tools.get_user_info,
        routing_tools.route_to_agent,
        skill_tools.list_agent_skills,
        skill_tools.read_agent_skill,
    ],
    ROLE_CLASSIFIER: [],
    ROLE_TRIAGE: [
        *_CONVERSATION_TOOLS,
        *_JIRA_TOOLS,
        *_DEBUG_TOOLS,
        routing_tools.route_to_agent,
    ],
    ROLE_SUPPORT: [*_CONVERSATION_TOOLS, *_JIRA_TOOLS, *_DEBUG_TOOLS, routing_tools.route_to_agent],
    # The sweep conversation's root_ts is synthetic (sweep:<date>), so every
    # conversation-bound outbound tool (slack_reply & co.) would hit Slack
    # with an invalid thread_ts — the sweep gets read/reference tools plus
    # its own posting tools, which target real threads explicitly.
    ROLE_SUPPORT_SWEEP: [
        slack_tools.read_slack_thread,
        slack_tools.get_user_info,
        slack_tools.read_support_reference,
        slack_tools.read_engineering_activity,
        skill_tools.list_agent_skills,
        skill_tools.read_agent_skill,
        glean_tools.glean_search,
        note_tools.jot_note,
        note_tools.record_standing_guidance,
        note_tools.retire_guidance,
        jira_tools.jira_search,
        jira_tools.jira_get_issue,
        sweep_tools.post_sweep_nudge,
        sweep_tools.post_sweep_summary,
    ],
    ROLE_FEATURE: [
        *_CONVERSATION_TOOLS,
        *_JIRA_TOOLS,
        jira_tools.publish_feature_request_result,
        # Threads evolve (a feature ask can turn out to be a bug or a direct
        # fix order); every conversation owner must be able to re-home the
        # thread — a boxed-in role once promised a fix it could not dispatch.
        routing_tools.route_to_agent,
    ],
    ROLE_INCIDENT: [*_CONVERSATION_TOOLS, *_JIRA_TOOLS, *_DEBUG_TOOLS, routing_tools.route_to_agent],
    ROLE_ENGINEERING: [
        *_CONVERSATION_TOOLS,
        *_JIRA_TOOLS,
        *_DEBUG_TOOLS,
        repo_tools.merge_merge_request,
        repo_tools.wait_for_release_pipeline,
        repo_tools.watch_release_pipeline,
        # Engineers authorize parked implementation plans by replying in the
        # investigation thread; the engineering agent interprets the reply and
        # resumes (or revises/drops) the build.
        investigation_tools.resume_approved_build,
        # Unsolicited DMs: engineering ONLY. Public-facing roles handle text
        # written by strangers, so a prompt-injected support run must not be
        # able to message the company. Every send names its authorizer.
        dm_tools.dm_user,
        # Opening a team-wide engineering thread is engineering's job, and
        # having no such tool is what pushed a run to post through the integration
        # bridge under the configured integration identity.
        slack_tools.post_engineering_thread,
        routing_tools.route_to_agent,
    ],
    ROLE_DEBUGGING: [
        slack_tools.set_status,
        slack_tools.set_thread_language,
        slack_tools.request_debug_logs,
        glean_tools.glean_search,
        note_tools.jot_note,
        note_tools.record_standing_guidance,
        note_tools.retire_guidance,
        repo_tools.repo_shell,
        repo_tools.create_merge_request,
        repo_tools.merge_merge_request,
        repo_tools.wait_for_release_pipeline,
        repo_tools.watch_release_pipeline,
        repo_tools.check_pipeline,
        repo_tools.wait_for_pipeline,
        repo_tools.push_branch_update,
        repo_tools.publish_debug_result,
        repo_tools.abandon_fix,
        debug_tools.list_debug_files,
        debug_tools.read_debug_file,
        debug_tools.extract_debug_zip,
        debug_tools.extract_jira_debug_zip,
        debug_tools.ack_debug_bundle,
        debug_tools.find_recent_debug_bundles,
        debug_tools.reuse_debug_bundle,
        jira_tools.jira_get_issue,
        jira_tools.jira_add_comment,
        investigation_tools.post_investigation_update,
        investigation_tools.post_methodology_report,
        investigation_tools.check_investigation_thread,
        investigation_tools.ask_engineering,
        investigation_tools.notify_reporter,
        investigation_tools.submit_plan_for_approval,
        # Plan-diagram requirement (ported from dusmith's otto fork,
        # 2026-08-21): every plan submitted for approval includes an
        # architecture/flow diagram; the submit gate rejects without one.
        investigation_tools.post_plan_diagram,
        skill_tools.list_agent_skills,
        skill_tools.read_agent_skill,
        consult_tools.consult_codex,
        consult_tools.consult_claude,
        consult_tools.consult_both,
        consult_tools.draft_implementation_plan,
        consult_tools.consortium_review,
    ],
    ROLE_SELF_IMPROVEMENT: [
        slack_tools.set_status,
        repo_tools.repo_shell,
        repo_tools.finalize_self_improvement,
        slack_tools.get_thread_transcript,
        skill_tools.list_agent_skills,
        skill_tools.read_agent_skill,
        consult_tools.consult_codex,
        consult_tools.consult_claude,
        consult_tools.consult_both,
    ],
    # Generic-profile channels: every
    # generally useful ability, nothing integration. Deliberately absent: the support
    # catalogue/reference, debug bundles, the product repo and fix pipeline,
    # Jira intake/creation (integration conventions), integration routing, DMs, marketplace,
    # and the standing-guidance store (integration operations knowledge — reads are
    # filtered out of these runs' inputs, so writes are withheld too).
    ROLE_ASSISTANT: [
        channel_tools.register_new_channel,
        channel_tools.dismiss_channel_setup,
        slack_tools.slack_reply,
        slack_tools.set_thread_language,
        slack_tools.edit_slack_reply,
        slack_tools.delete_slack_reply,
        slack_tools.react_to_message,
        slack_tools.closeout,
        slack_tools.get_thread_transcript,
        slack_tools.get_user_info,
        slack_tools.read_slack_thread,
        slack_tools.set_status,
        skill_tools.list_agent_skills,
        skill_tools.read_agent_skill,
        glean_tools.glean_search,
        note_tools.jot_note,
        jira_tools.jira_search,
        jira_tools.jira_get_issue,
        consult_tools.consult_codex,
        consult_tools.consult_claude,
        consult_tools.consult_both,
    ],
}


def tools_for_role(role: str) -> list:
    return list(_TOOLSETS.get(role, []))


def build_agent(role: str, cfg: Config, spec: ModelSpec | None = None) -> Agent[ToolCtx]:
    """Build an Agents SDK agent (agents_sdk backend only; CLI backends use
    executors that consume instructions_for + tools_for_role directly)."""
    spec = spec or parse_model_spec(cfg.model_for(role))
    if spec.backend != BACKEND_AGENTS_SDK:
        raise ModelResolutionError(
            f"build_agent only supports agents_sdk models, got {spec.backend} for role {role}"
        )
    kwargs: dict = {}
    settings = resolve_model_settings(spec)
    if settings is not None:
        kwargs["model_settings"] = settings
    if role == ROLE_CLASSIFIER:
        kwargs["output_type"] = TriageDecision
    return Agent[ToolCtx](
        name=f"threadharbor-{role.replace('_', '-')}",
        instructions=instructions_for(role, cfg),
        model=resolve_model(spec.model),
        tools=tools_for_role(role),
        **kwargs,
    )
