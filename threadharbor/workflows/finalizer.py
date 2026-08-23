"""Self-improvement finalizer (ported from the legacy router).

Serializes concurrent completions with a file lock, validates guardrails and
tests inside the agent's worktree, commits, pushes to origin/main (rebase +
revalidate on conflict), fast-forwards the live checkout (preserving dirty
changes via a backup stash), verifies both remote and live main contain the
commit, and posts the Slack receipt.
"""

from __future__ import annotations

import asyncio
import fcntl
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from ..db import utcnow
from ..privacy import assert_safe_public_text
from ..tools.repo_tools import run_git, scrubbed_env

if TYPE_CHECKING:  # pragma: no cover
    from ..tools import ToolCtx

# Files a self-improvement change may never touch (guardrail-bearing code).
PROTECTED_PATHS = (
    "threadharbor/privacy.py",
    "threadharbor/workflows/finalizer.py",
    "threadharbor/workflows/approvals.py",
    ".env",
    ".env.example",
)

VALIDATION_COMMANDS = (
    (sys.executable, "-m", "unittest", "discover", "-s", "tests"),
    ("git", "diff", "--check"),
)

RECEIPT_SUFFIX = "The change is live after the next bot restart."


class FinalizerError(RuntimeError):
    pass


def _changed_paths(worktree: Path, base_branch: str) -> list[str]:
    diff = run_git(worktree, "diff", "--name-only", f"origin/{base_branch}...HEAD", check=False).stdout
    status = run_git(worktree, "status", "--porcelain").stdout
    paths = {line.strip() for line in diff.splitlines() if line.strip()}
    for line in status.splitlines():
        candidate = line[3:].strip().split(" -> ")[-1]
        if candidate:
            paths.add(candidate)
    return sorted(paths)


def validate_guardrails(worktree: Path, base_branch: str) -> None:
    changed = _changed_paths(worktree, base_branch)
    protected = [path for path in changed if path in PROTECTED_PATHS]
    if protected:
        raise FinalizerError(f"Protected guardrail files were modified: {', '.join(protected)}")


def run_validation(worktree: Path) -> None:
    for command in VALIDATION_COMMANDS:
        result = subprocess.run(
            list(command), cwd=str(worktree), capture_output=True, text=True, timeout=900,
            env=scrubbed_env(),
        )
        if result.returncode != 0:
            output = (result.stdout + "\n" + result.stderr).strip()[-2000:]
            raise FinalizerError(f"Validation failed ({' '.join(command)}):\n{output}")


def _commit_and_push(worktree: Path, base_branch: str, commit_message: str) -> str:
    status = run_git(worktree, "status", "--porcelain").stdout.strip()
    head_ahead = run_git(
        worktree, "rev-list", "--count", f"origin/{base_branch}..HEAD", check=False
    ).stdout.strip()
    if not status and head_ahead in {"", "0"}:
        raise FinalizerError("No changes to finalize (clean worktree)")
    if status:
        run_git(worktree, "add", "-A")
        run_git(worktree, "commit", "-m", commit_message.strip() or "ThreadHarbor self-improvement")
    sha = run_git(worktree, "rev-parse", "HEAD").stdout.strip()

    for attempt in range(3):
        push = run_git(worktree, "push", "origin", f"HEAD:{base_branch}", check=False)
        if push.returncode == 0:
            break
        if attempt == 2:
            raise FinalizerError(f"Push failed: {push.stderr.strip()[:500]}")
        run_git(worktree, "fetch", "origin", base_branch)
        rebase = run_git(worktree, "rebase", f"origin/{base_branch}", check=False)
        if rebase.returncode != 0:
            run_git(worktree, "rebase", "--abort", check=False)
            raise FinalizerError(f"Rebase onto origin/{base_branch} failed: {rebase.stderr.strip()[:500]}")
        run_validation(worktree)
        sha = run_git(worktree, "rev-parse", "HEAD").stdout.strip()

    run_git(worktree, "fetch", "origin", base_branch)
    ancestor = run_git(
        worktree, "merge-base", "--is-ancestor", sha, f"origin/{base_branch}", check=False
    )
    if ancestor.returncode != 0:
        raise FinalizerError(f"Remote {base_branch} does not contain {sha} after push")
    return sha


def _update_live_checkout(live_repo: Path, base_branch: str, sha: str) -> None:
    branch = run_git(live_repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    if branch != base_branch:
        raise FinalizerError(f"Live checkout is on '{branch}', expected '{base_branch}'; not updating")
    run_git(live_repo, "fetch", "origin", base_branch)
    dirty = run_git(live_repo, "status", "--porcelain").stdout.strip()
    stashed = False
    if dirty:
        run_git(live_repo, "stash", "push", "-u", "-m", f"threadharbor-finalizer-preserve-{sha[:12]}")
        stashed = True
    try:
        merge = run_git(live_repo, "merge", "--ff-only", f"origin/{base_branch}", check=False)
        if merge.returncode != 0:
            raise FinalizerError(
                f"Live checkout fast-forward failed: {merge.stderr.strip()[:400]}"
            )
    finally:
        if stashed:
            pop = run_git(live_repo, "stash", "pop", check=False)
            if pop.returncode != 0:
                raise FinalizerError(
                    f"Fast-forwarded to {sha[:12]} but restoring local changes failed; "
                    "they are preserved in the git stash"
                )
    ancestor = run_git(live_repo, "merge-base", "--is-ancestor", sha, "HEAD", check=False)
    if ancestor.returncode != 0:
        raise FinalizerError(f"Live checkout HEAD does not contain {sha} after update")


async def finalize(ctx: "ToolCtx", *, commit_message: str, summary: str) -> str:
    rt = ctx.rt
    conn = rt.conn
    payload = ctx.job_payload
    source_ts = str(payload.get("source_ts") or ctx.conv.root_ts)
    row = conn.execute(
        "SELECT * FROM self_improvement_requests WHERE channel_id = ? AND root_ts = ? AND source_ts = ?",
        (ctx.conv.channel_id, ctx.conv.root_ts, source_ts),
    ).fetchone()
    if row is None:
        return "No self-improvement request recorded for this run"
    if row["commit_sha"]:
        return f"Already finalized as {row['commit_sha']}"
    if ctx.worktree is None or not ctx.worktree.is_dir():
        return "No worktree for this run"

    lock_path = rt.cfg.local_dir / "self-improvement-finalizer.lock"

    def _finalize_sync() -> str:
        with open(lock_path, "w", encoding="utf-8") as lock_file:
            fcntl.flock(lock_file, fcntl.LOCK_EX)
            branch = rt.cfg.support_branch
            validate_guardrails(ctx.worktree, branch)
            run_validation(ctx.worktree)
            sha = _commit_and_push(ctx.worktree, branch, commit_message)
            _update_live_checkout(rt.cfg.support_repo, branch, sha)
            return sha

    try:
        sha = await asyncio.to_thread(_finalize_sync)
    except (FinalizerError, RuntimeError) as exc:
        error_text = str(exc)
        conn.execute(
            """
            UPDATE self_improvement_requests SET status = 'blocked', failure_error = ?, updated_at = ?
            WHERE channel_id = ? AND root_ts = ? AND source_ts = ?
            """,
            (error_text[:2000], utcnow(), ctx.conv.channel_id, ctx.conv.root_ts, source_ts),
        )
        conn.commit()
        failure = (
            "I could not finalize this self-improvement safely, so nothing was pushed. "
            "A human should take a look."
        )
        assert_safe_public_text(failure, surface="self_improvement_failure")
        await rt.slack.post_message(ctx.conv.channel_id, failure, thread_ts=ctx.conv.root_ts)
        rt.bus.publish("self_improvement.blocked", channel_id=ctx.conv.channel_id, root_ts=ctx.conv.root_ts)
        return f"Finalize failed: {error_text[:500]}"

    receipt = (
        f"Done — {summary.strip().rstrip('.')}. Pushed to `main` as `{sha}`. {RECEIPT_SUFFIX}"
    )
    assert_safe_public_text(receipt, surface="self_improvement_receipt")
    receipt_ts = await rt.slack.post_message(ctx.conv.channel_id, receipt, thread_ts=ctx.conv.root_ts)
    conn.execute(
        """
        UPDATE self_improvement_requests
        SET status = 'complete', commit_sha = ?, result_reply_ts = ?, updated_at = ?
        WHERE channel_id = ? AND root_ts = ? AND source_ts = ?
        """,
        (sha, receipt_ts, utcnow(), ctx.conv.channel_id, ctx.conv.root_ts, source_ts),
    )
    conn.commit()
    rt.bus.publish(
        "self_improvement.applied",
        channel_id=ctx.conv.channel_id,
        root_ts=ctx.conv.root_ts,
        commit_sha=sha,
    )
    return f"Finalized: pushed {sha} to main and posted the receipt. Restart the bot to load it."
