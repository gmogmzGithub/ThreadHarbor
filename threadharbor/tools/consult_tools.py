"""Consultation tools: agents hire independent model reviewers mid-run.

Each consultation is its own agent_runs row (visible in the TUI) executed by
the primary or secondary consultation slot from config. Consultants get a
read-only tool subset — Jira search/read, catalogue, agent skills, debug
files, plus repo_shell when the hiring run has a worktree — and can never post
to Slack, write to Jira, or start further consultations (depth is capped at 1).
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import replace
from typing import TYPE_CHECKING

from agents import RunContextWrapper, function_tool

from ..config import SLOT_CONSULT_PRIMARY, SLOT_CONSULT_SECONDARY
from ..models import parse_model_spec
from ..runs import RunRecorder
from . import ToolCtx

if TYPE_CHECKING:  # pragma: no cover
    pass

logger = logging.getLogger("threadharbor.consult")

# Read-only tools a consultant may use (intersected with the hiring role's set).
SAFE_CONSULT_TOOL_NAMES = frozenset(
    {
        "jira_search",
        "jira_get_issue",
        "read_support_reference",
        "list_agent_skills",
        "read_agent_skill",
        "list_debug_files",
        "read_debug_file",
        "get_thread_transcript",
        "repo_shell",
    }
)

MAX_CONSULT_RESULT = 20_000
# Overload-shaped failures retry in place; anything else fails immediately.
_OVERLOAD_MARKERS = ("529", "Overloaded", "at capacity")
_OVERLOAD_RETRY_DELAYS = (45.0, 90.0)


def _consultant_tools(c: ToolCtx) -> list:
    """The hiring role's tools filtered to the read-only consultant subset."""
    from ..agents.registry import tools_for_role

    row = c.rt.conn.execute("SELECT role FROM agent_runs WHERE id = ?", (c.run_id,)).fetchone()
    role = row["role"] if row else "support"
    return [tool for tool in tools_for_role(role) if tool.name in SAFE_CONSULT_TOOL_NAMES]


def _consult_input(c: ToolCtx, task: str, context: str) -> str:
    conv = c.conv
    parts = [
        "You are consulted about a live ThreadHarbor support case.",
        f"Slack thread: {conv.permalink or conv.key} (kind: {conv.kind})",
    ]
    if c.worktree:
        parts.append(f"Git worktree available to repo_shell: {c.worktree}")
    if c.extraction_dir:
        parts.append("An extracted debug bundle is available via list_debug_files/read_debug_file.")
    if context.strip():
        parts.append(f"Context from the hiring agent:\n{context.strip()}")
    parts.append(f"Task:\n{task.strip()}")
    parts.append(
        "Respond with your full analysis as the final message; it is returned "
        "verbatim to the hiring agent."
    )
    return "\n\n".join(parts)


def parse_reviewer_spec(value: str) -> "RoleModel":
    """Parse 'model' or 'model@effort' strings from agent.toml consortium lists."""
    from ..config import RoleModel

    text = value.strip()
    if "@" in text:
        model, _, effort = text.rpartition("@")
        return RoleModel(model=model.strip(), reasoning_effort=effort.strip() or None)
    return RoleModel(model=text)


# A retry with identical content should attach to the in-flight run or return
# the completed result, never fund a duplicate reviewer.
ATTACH_POLL_SECONDS = 10.0



def _consult_task_hash(label: str, task: str, context: str) -> str:
    import hashlib

    return hashlib.sha256(f"{label}\n{task}\n{context}".encode()).hexdigest()[:16]


async def _attach_to_existing_consult(c: ToolCtx, label: str, task_hash: str, role_model) -> str | None:
    rt = c.rt
    row = rt.conn.execute(
        "SELECT id, status FROM agent_runs WHERE channel_id = ? AND root_ts = ? AND role = ? "
        "AND json_extract(job_json, '$.task_hash') = ? AND status IN ('running', 'succeeded') "
        "ORDER BY id DESC LIMIT 1",
        (c.conv.channel_id, c.conv.root_ts, label, task_hash),
    ).fetchone()
    if row is None:
        return None
    run_id, status = int(row["id"]), str(row["status"])
    if status == "running":
        c.recorder.event("status", f"attached to in-flight {label} run {run_id}")
        deadline = asyncio.get_running_loop().time() + rt.cfg.tool_call_timeout_seconds * 0.85
        while asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(ATTACH_POLL_SECONDS)
            current = rt.conn.execute(
                "SELECT status FROM agent_runs WHERE id = ?", (run_id,)
            ).fetchone()
            status = str(current["status"]) if current else "failed"
            if status != "running":
                break
        if status == "running":
            return (
                f"Consultation ({label}) is still running as run {run_id}. Call this tool "
                "again with the same content to retrieve its result — do not change the "
                "content, or a fresh consultation will start."
            )
    if status != "succeeded":
        return None  # a failed prior attempt shouldn't block a fresh consult
    final = rt.conn.execute(
        "SELECT final_output FROM agent_runs WHERE id = ?", (run_id,)
    ).fetchone()
    text = ((final["final_output"] if final else "") or "").strip()
    if not text:
        return None
    if len(text) > MAX_CONSULT_RESULT:
        text = text[:MAX_CONSULT_RESULT] + "\n… [truncated]"
    return f"[{label} · {role_model.model} · delivered from completed run {run_id}]\n{text}"


async def _run_sub_agent(
    c: ToolCtx,
    label: str,
    role_model,
    task: str,
    context: str,
) -> str:
    from ..agents.instructions import consultant_instructions
    from ..executors import agents_sdk

    if c.is_consult:
        return "Consultants cannot start further consultations (depth limit)."
    if not task.strip():
        return "Consultation task must not be empty."

    rt = c.rt
    task_hash = _consult_task_hash(label, task, context)
    attached = await _attach_to_existing_consult(c, label, task_hash, role_model)
    if attached is not None:
        return attached
    spec = parse_model_spec(role_model)
    recorder = RunRecorder.create(
        rt.conn,
        rt.bus,
        channel_id=c.conv.channel_id,
        root_ts=c.conv.root_ts,
        role=label,
        model=role_model.model,
        job={"kind": "consult", "parent_run_id": c.run_id, "task_hash": task_hash},
        input_summary=task,
    )
    recorder.started()
    sub_ctx = replace(
        c,
        recorder=recorder,
        run_id=recorder.run_id,
        is_consult=True,
        job_payload={"parent_run_id": c.run_id},
    )
    tools = _consultant_tools(c)
    instructions = consultant_instructions(rt.cfg)
    input_text = _consult_input(c, task, context)
    recorder.event("user_input", input_text)

    for attempt, delay in enumerate((0.0, *_OVERLOAD_RETRY_DELAYS)):
        if delay:
            logger.info(
                "consultation %s hit API overload; retrying in %.0fs (retry %d/%d)",
                label,
                delay,
                attempt,
                len(_OVERLOAD_RETRY_DELAYS),
            )
            await asyncio.sleep(delay)
        try:
            result = await agents_sdk.run_custom(
                rt,
                spec,
                label,
                sub_ctx,
                recorder,
                input_text,
                instructions=instructions,
                tools=tools,
            )
            break
        except Exception as exc:  # noqa: BLE001 - consult failures return to the agent
            overloaded = any(marker in str(exc) for marker in _OVERLOAD_MARKERS)
            if overloaded and attempt < len(_OVERLOAD_RETRY_DELAYS):
                continue
            logger.exception("consultation %s failed", label)
            recorder.finished("failed", error=f"{type(exc).__name__}: {exc}")
            return f"Consultation ({label}) failed: {exc}"

    recorder.finished(
        "succeeded",
        final_output=result.final_text,
        turns=result.turns,
        input_tokens=result.input_tokens,
        output_tokens=result.output_tokens,
    )
    text = (result.final_text or "").strip() or "(consultant returned no text)"
    if len(text) > MAX_CONSULT_RESULT:
        text = text[:MAX_CONSULT_RESULT] + "\n… [truncated]"
    return f"[{label} · {role_model.model}]\n{text}"


@function_tool
async def consult_primary(
    ctx: RunContextWrapper[ToolCtx], task: str, context: str = ""
) -> str:
    """Hire the independently configured primary reviewer for this case.

    The reviewer receives read-only tools and returns a complete analysis.
    Use it for planning, second opinions, or adversarial review.
    """
    c = ctx.context
    return await _run_sub_agent(
        c,
        SLOT_CONSULT_PRIMARY,
        c.rt.cfg.model_for(SLOT_CONSULT_PRIMARY),
        task,
        context,
    )


@function_tool
async def consult_secondary(
    ctx: RunContextWrapper[ToolCtx], task: str, context: str = ""
) -> str:
    """Hire the independently configured secondary reviewer for this case."""
    c = ctx.context
    return await _run_sub_agent(
        c,
        SLOT_CONSULT_SECONDARY,
        c.rt.cfg.model_for(SLOT_CONSULT_SECONDARY),
        task,
        context,
    )


@function_tool
async def consult_panel(
    ctx: RunContextWrapper[ToolCtx], task: str, context: str = ""
) -> str:
    """Run both configured reviewers in parallel with the same complete brief."""
    c = ctx.context
    primary_result, secondary_result = await asyncio.gather(
        _run_sub_agent(
            c,
            SLOT_CONSULT_PRIMARY,
            c.rt.cfg.model_for(SLOT_CONSULT_PRIMARY),
            task,
            context,
        ),
        _run_sub_agent(
            c,
            SLOT_CONSULT_SECONDARY,
            c.rt.cfg.model_for(SLOT_CONSULT_SECONDARY),
            task,
            context,
        ),
    )
    return f"{primary_result}\n\n{'=' * 40}\n\n{secondary_result}"

# --- Debugging-agent consortium tools ----------------------------------------

VERDICT_APPROVED = "VERDICT: APPROVED"
VERDICT_ISSUES = "VERDICT: ISSUES"

_KIND_TO_EXTRAS = {"plan": "planning", "code": "code_review"}


def parse_verdict(text: str) -> str | None:
    for line in reversed((text or "").strip().splitlines()):
        clean = line.strip().strip("*_` ").upper()
        if clean.startswith("VERDICT:"):
            if "APPROVED" in clean:
                return "APPROVED"
            if "ISSUES" in clean:
                return "ISSUES"
    return None


def _debugging_extras(c: ToolCtx) -> dict:
    from ..agentspec import load_agent_specs
    from ..config import ROLE_DEBUGGING

    spec = load_agent_specs().get(ROLE_DEBUGGING)
    return dict(spec.extras) if spec else {}


@function_tool
async def draft_implementation_plan(ctx: RunContextWrapper[ToolCtx], brief: str) -> str:
    """Have the configured planner model draft an implementation plan.

    The planner sees your worktree (read-only) and the debug bundle. Refine the
    returned plan with your own knowledge before submitting it for review.

    Args:
        brief: Complete planning brief: symptoms, evidence, root-cause
            hypothesis, constraints, and what the plan must cover.
    """
    c = ctx.context
    planning = _debugging_extras(c).get("planning", {})
    planner = str(planning.get("planner", "")).strip()
    if not planner:
        return "No planner configured in agents.d/debugging/agent.toml [planning].planner"
    role_model = parse_reviewer_spec(planner)
    task = (
        "Draft a concrete implementation plan for the following bug fix. Include: "
        "root cause analysis, exact files/functions to change, the approach, "
        "validation steps (specific tests/commands), and risks. "
        "HARD LENGTH BOUND (operator directive, 2026-08-06): the plan must "
        "read in TWO PAGES — roughly 600-900 words. Link to evidence instead "
        "of restating it, keep steps to 2-4 tight sentences, omit anything "
        "boilerplate. Only a genuinely complex change (multi-repo migration, "
        "breaking rework) may run longer, and then open by saying why.\n\n" + brief
    )
    return await _run_sub_agent(
        c, "planner", role_model, task, "",
    )


@function_tool
async def consortium_review(
    ctx: RunContextWrapper[ToolCtx], kind: str, content: str, context: str = ""
) -> str:
    """Submit a plan or code change to the configured adversarial review consortium.

    All configured reviewers run in parallel and return findings plus a strict
    verdict. The loop limit from agent.toml is enforced here: revise and
    resubmit until CONSORTIUM APPROVED or the round limit is reached.

    Args:
        kind: "plan" or "code".
        content: The full plan text, or for code the commit log + full diff.
        context: The evidence brief (plan review) or approved plan (code review).
    """
    c = ctx.context
    kind_clean = kind.strip().lower()
    if kind_clean not in _KIND_TO_EXTRAS:
        return 'kind must be "plan" or "code"'
    section = _debugging_extras(c).get(_KIND_TO_EXTRAS[kind_clean], {})
    reviewers = [str(r).strip() for r in section.get("consortium", []) if str(r).strip()]
    if not reviewers:
        return f"No consortium configured for {kind_clean} review in agents.d/debugging/agent.toml"
    max_rounds = int(section.get("max_review_rounds", 3))
    round_key = f"_consortium_rounds_{kind_clean}"
    current_round = int(c.job_payload.get(round_key, 0)) + 1
    if current_round > max_rounds:
        return (
            f"ROUND LIMIT REACHED ({max_rounds}). Proceed with your best version and "
            "document the unresolved objections in the Jira comment and MR description."
        )
    c.job_payload[round_key] = current_round
    # Persist the counter: job_payload is in-memory only, so a run that dies
    # and is resurrected (its job rebuilt from agent_runs.job_json) restarted
    # the loop at round 1 — the 2026-07-10 build got 4 Sol@ultra plan reviews
    # against a cap of 3 that way. Best-effort; the in-memory cap still holds.
    try:
        row = c.rt.conn.execute(
            "SELECT job_json FROM agent_runs WHERE id = ?", (c.run_id,)
        ).fetchone()
        job = json.loads(row["job_json"]) if row and row["job_json"] else {}
        job.setdefault("payload", {})[round_key] = current_round
        c.rt.conn.execute(
            "UPDATE agent_runs SET job_json = ? WHERE id = ?",
            (json.dumps(job), c.run_id),
        )
        c.rt.conn.commit()
    except Exception:  # noqa: BLE001 - persistence must not break the review
        logger.exception("could not persist consortium round counter")

    noun = "implementation plan" if kind_clean == "plan" else "code change"
    # Later rounds review the REVISION, not the world: sequential full
    # re-reviews once stretched a fix past three hours while a human waited.
    delta_note = ""
    if current_round > 1:
        delta_note = (
            f"\n\nROUND {current_round} DISCIPLINE: this is a revision of a version this "
            "consortium already reviewed. Verify the prior findings were addressed and "
            "check only for new problems the revision itself introduces. Do not "
            "re-litigate accepted scope or restate resolved findings; raise new MINOR "
            "items only if they are one-line fixes. Humans are waiting on this loop — "
            "be decisive."
        )
    # A plan reviewer once faulted the worktree for "not containing the
    # implementation" during PLAN review — implementation hadn't started.
    phase_note = (
        "\n\nPHASE: you are reviewing a PLAN. Implementation has NOT started, so "
        "the worktree shows pre-implementation state; use it to check the plan's "
        "claims about current code, never to demand the planned changes already "
        "exist. Judge whether the plan, once implemented, is correct and complete."
        if kind_clean == "plan"
        else ""
    )
    # Filesystem handoff lane: the artifact under review lands on disk so every
    # reviewer reads the current version from one authoritative path and writes
    # its full review beside it. The scratch directory sits outside worktrees,
    # so worktree pruning cannot remove an active review artifact.
    artifact_dir = c.rt.cfg.local_dir / "scratch" / f"run-{c.run_id}"
    artifact_path = None
    try:
        artifact_dir.mkdir(parents=True, exist_ok=True)
        artifact_path = artifact_dir / f"{kind_clean}_under_review.md"
        artifact_path.write_text(content, encoding="utf-8")
    except OSError:
        artifact_path = None
        logger.exception("could not write %s review artifact", kind_clean)

    tasks = []
    for index, reviewer in enumerate(reviewers, start=1):
        role_model = parse_reviewer_spec(reviewer)
        slot = f"{kind_clean}_review_{index}"
        file_note = ""
        if artifact_path is not None:
            review_file = artifact_dir / f"{slot}_round{current_round}_review.md"
            file_note = (
                f"\n\nFILES: the authoritative current {noun} is on disk at "
                f"{artifact_path} — re-read it from there rather than trusting "
                "any path you remember from an earlier round. If your "
                "environment permits file writes, also write your complete "
                "review (findings + verdict) to "
                f"{review_file} before your final message — but a read-only "
                "sandbox is normal here, so never stall on it: the inline "
                "findings and verdict line are what counts, return them as "
                "usual either way."
            )
        task = (
            f"You are reviewer {index} of {len(reviewers)} in an adversarial {noun} "
            f"review consortium (round {current_round} of {max_rounds}).\n\n"
            f"Attack this {noun}: wrong root cause, regressions, missed edge cases, "
            "simpler alternatives, missing validation. For code, read the actual "
            "worktree via repo_shell (git log, git diff) and cite files/lines. Rank "
            "findings by severity (BLOCKER/MAJOR/MINOR). Be thorough but decisive: "
            "one pass, then your verdict."
            f"{phase_note}"
            f"{delta_note}"
            f"{file_note}\n\n"
            f"===== {noun.upper()} UNDER REVIEW =====\n{content}\n\n"
            f"End your final message with exactly one line: '{VERDICT_APPROVED}' "
            f"(zero blockers and zero majors) or '{VERDICT_ISSUES}'."
        )
        tasks.append(
            _run_sub_agent(c, slot, role_model, task, context)
        )
    results = await asyncio.gather(*tasks)

    if artifact_path is not None:
        for index in range(1, len(reviewers) + 1):
            review_file = (
                artifact_dir / f"{kind_clean}_review_{index}_round{current_round}_review.md"
            )
            logger.info(
                "consortium %s round %d reviewer %d review file %s",
                kind_clean, current_round, index,
                "written" if review_file.is_file() else "not written (inline verdict used)",
            )

    verdicts = [parse_verdict(result) for result in results]
    approved = bool(verdicts) and all(verdict == "APPROVED" for verdict in verdicts)
    if approved:
        if kind_clean == "plan":
            # Human gate (the maintainer, 2026-07-25): a reviewed plan is NEVER
            # implemented in the same run. It goes to engineers as a Google
            # Doc and the build parks until one of them authorizes it.
            header = (
                f"CONSORTIUM APPROVED (round {current_round}/{max_rounds}) — no blocking "
                "issues. Do NOT implement in this run: call submit_plan_for_approval with "
                "the FULL plan as plan_text plus your composed review ask, then end your "
                "run. The tool publishes the Google Doc itself — do not create any "
                "document. Implementation happens in a fresh run once an engineer "
                "authorizes it."
            )
        else:
            header = f"CONSORTIUM APPROVED (round {current_round}/{max_rounds}) — no blocking issues. Proceed."
        c.job_payload.pop(f"_consortium_{kind_clean}_capped_unapproved", None)
    elif current_round >= max_rounds:
        # The disclosure downstream is harness-enforced off this flag: an
        # agent skipped the instructed Jira/MR note once (ISSUE-278).
        c.job_payload[f"_consortium_{kind_clean}_capped_unapproved"] = True
        # An operator once had to steer this exact rule in mid-run; make the
        # cap semantics standing so proceeding unapproved is never silent.
        if kind_clean == "plan":
            header = (
                f"CONSORTIUM FOUND ISSUES AT THE ROUND CAP ({current_round}/{max_rounds}) — "
                "do NOT implement. Call submit_plan_for_approval with the FULL plan as "
                "plan_text, the outstanding objections listed INSIDE it, and your review "
                "ask, then end your run — the tool publishes the document, and the human "
                "reviewers decide whether it proceeds despite the objections. Never "
                "present capped-out work as approved."
            )
        else:
            header = (
                f"CONSORTIUM FOUND ISSUES AT THE ROUND CAP ({current_round}/{max_rounds}) — "
                "you may proceed WITHOUT approval, but the outstanding objections below are "
                "now acceptance criteria: address each substantive one in the work itself, "
                "and state plainly in your MR description and Jira comment that review ended "
                "at the round cap without approval and how each objection was resolved (or "
                "why it does not apply). Never present capped-out work as approved."
            )
    else:
        header = f"CONSORTIUM FOUND ISSUES (round {current_round}/{max_rounds}) — revise and resubmit."
    body = "\n\n".join(
        f"--- Reviewer {index} verdict: {verdict or 'UNCLEAR'} ---\n{result}"
        for index, (result, verdict) in enumerate(zip(results, verdicts), start=1)
    )
    return f"{header}\n\n{body}"
