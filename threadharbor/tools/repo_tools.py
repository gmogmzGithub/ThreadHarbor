"""Repository tools for coding agents (debugging, self_improvement).

Shell commands run inside a per-run git worktree with secrets scrubbed from the
environment. Merge requests are created via the GitLab REST API using the
GITLAB_PUSH_TOKEN; the token never enters the agent-visible environment.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import subprocess
import time
import urllib.parse
from pathlib import Path

import httpx
from agents import RunContextWrapper, function_tool

from ..convo import update_conversation
from ..db import utcnow
from ..notes import guidance_refresh_note
from ..privacy import (
    assert_safe_public_text,
    bridge_access_violation,
    desktop_app_launch,
    internal_process_jargon,
    marketplace_mutation,
    whole_filesystem_scan,
)
from ..textutil import slack_linkify
from . import ToolCtx

logger = logging.getLogger("threadharbor.repo_tools")

MAX_SHELL_OUTPUT = 30_000
_SECRET_ENV_PATTERN = re.compile(r"(TOKEN|SECRET|KEY|PASSWORD|CREDENTIAL)", re.IGNORECASE)
_URL_PATTERN = re.compile(r"https?://\S+", re.IGNORECASE)


def _with_cap_disclosure(c, text: str) -> str:
    """Append the review-cap disclosure the cap rule requires; harness-enforced
    because an agent skipped the instructed Jira/MR note once (ISSUE-278)."""
    capped = [
        kind for kind in ("plan", "code")
        if c.job_payload.get(f"_consortium_{kind}_capped_unapproved")
    ]
    if not capped:
        return text
    kinds = " and ".join(f"{k} review" for k in capped)
    note = (
        f"Review-process note: {kinds} ended at the round cap WITHOUT consortium "
        "approval; the outstanding objections were treated as acceptance criteria "
        "in the delivered work. Do not read this as an approved review."
    )
    return f"{text}\n\n{note}" if text else note


async def _label_jira_completed(c, jira_key: str) -> str:
    """Best-effort "ThreadHarbor-completed" label at publish time (the maintainer, 2026-07-22):
    the Kanban board shows at a glance which tickets already have a fix (MR
    open, pipeline green) awaiting review. Never fails the publish."""
    label = c.rt.cfg.jira_completed_label
    if not label or not jira_key or jira_key in ("?", ""):
        return ""
    try:
        await c.rt.require_jira().add_label(jira_key, label)
        return f" Labeled {jira_key} {label}."
    except Exception:  # noqa: BLE001 - labeling must never sink a publish
        logger.exception("could not add %s label to %s", label, jira_key)
        return f" (Could not add the {label} label to {jira_key} — add it manually.)"


def scrubbed_env() -> dict[str, str]:
    env = {
        name: value
        for name, value in os.environ.items()
        if not _SECRET_ENV_PATTERN.search(name)
    }
    env.setdefault("HOME", os.path.expanduser("~"))
    env.setdefault("PATH", os.defpath)
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def run_git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        env=scrubbed_env(),
        timeout=300,
    )
    if check and result.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {result.stderr.strip()[:500]}")
    return result


def _project_repo_dir(c) -> Path:
    """Local checkout that resolves the GitLab PROJECT for this run's repo
    operations (merge, pipeline waits). During a build the run's worktree is
    the correct checkout — its git remote points at the right project, foreign
    or product. Absent a worktree, an operator build's recorded target_repo
    resolves it; otherwise the product repo (identical to pre-multi-repo
    behavior — every existing call has no worktree/target and lands here)."""
    worktree = getattr(c, "worktree", None)
    if worktree and Path(worktree).is_dir():
        return Path(worktree)
    target = (c.job_payload or {}).get("target_repo") if hasattr(c, "job_payload") else None
    if target:
        repo_cfg = c.rt.cfg.repository(str(target))
        if repo_cfg is not None:
            return repo_cfg.path
    return c.rt.cfg.product_repo


_PUBLIC_GIT_HOSTS = frozenset({"github.com", "gitlab.com", "bitbucket.org"})


def _is_allowed_git_url(url: str) -> bool:
    """Accept an explicit repository URL on a known public Git host."""
    u = (url or "").strip()
    if u.startswith("https://"):
        parsed = urllib.parse.urlparse(u)
        return bool(parsed.netloc in _PUBLIC_GIT_HOSTS and parsed.path.strip("/"))
    if u.startswith("git@"):
        host, separator, path = u[4:].partition(":")
        return bool(separator and host in _PUBLIC_GIT_HOSTS and path.strip("/"))
    if u.startswith("ssh://git@"):
        parsed = urllib.parse.urlparse(u)
        return bool(parsed.hostname in _PUBLIC_GIT_HOSTS and parsed.path.strip("/"))
    return False


def _safe_clone_dest(path: Path, allowed_root: Path) -> Path:
    """Resolve `path` and confirm it sits under `allowed_root` (default
    ~/threadharbor-workspace). Refuses traversal / absolute escapes so a crafted registry
    path can never clone over arbitrary disk."""
    resolved = Path(path).expanduser().resolve()
    root = Path(allowed_root).expanduser().resolve()
    if resolved != root and root not in resolved.parents:
        raise RuntimeError(
            f"clone destination {resolved} escapes the allowed root {root}"
        )
    return resolved


async def ensure_repo(repo_cfg, *, allowed_root: Path, freshen: bool = True) -> Path:
    """Return a local checkout of repo_cfg, cloning it on first use.

    Product repo (already on disk) is returned as-is — never re-cloned. A
    foreign repo missing from disk is cloned from its corp git URL into its
    configured path (git hooks disabled: a freshly cloned hook must never run
    against the operator's machine). When present and freshen=True, a light
    fetch keeps it current without touching working state."""
    path = Path(repo_cfg.path).expanduser()

    def _work() -> Path:
        if (path / ".git").exists():
            if freshen:
                run_git(path, "fetch", "origin", "--prune", check=False)
            return path
        if repo_cfg.is_product:
            # The product repo is provisioned out-of-band; never auto-clone it.
            raise RuntimeError(f"product repository missing at {path}")
        if not _is_allowed_git_url(repo_cfg.git_url):
            raise RuntimeError(
                f"refusing to clone unsupported git URL for {repo_cfg.name!r}: "
                f"{repo_cfg.git_url!r} (use HTTPS or SSH on a configured public Git host)"
            )
        dest = _safe_clone_dest(path, allowed_root)
        dest.parent.mkdir(parents=True, exist_ok=True)
        # -c core.hooksPath=/dev/null: a cloned repo's hooks never execute.
        result = subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", "clone", "--origin", "origin",
             repo_cfg.git_url, str(dest)],
            capture_output=True, text=True, env=scrubbed_env(), timeout=600,
        )
        if result.returncode != 0:
            raise RuntimeError(
                f"git clone failed for {repo_cfg.name!r}: {result.stderr.strip()[:500]}"
            )
        # Keep hooks disabled for the life of the checkout.
        run_git(dest, "config", "core.hooksPath", "/dev/null", check=False)
        return dest

    return await asyncio.to_thread(_work)


def _discover_skill_dirs(clone: Path) -> list[Path]:
    """Skill directories in a skills repo: each dir containing a SKILL.md,
    preferring a top-level `skills/` subtree, else SKILL.md dirs at the root.
    Both Claude Code and Codex use the identical <name>/SKILL.md layout, so no
    per-CLI transformation is needed for well-formed repos."""
    roots = [clone / "skills", clone]
    for root in roots:
        if not root.is_dir():
            continue
        found = sorted(
            child for child in root.iterdir()
            if child.is_dir() and (child / "SKILL.md").is_file()
        )
        if found:
            return found
    return []


async def install_repo_skills(
    repo_cfg, worktree: Path, *, allowed_root: Path, codex_skills_root: Path,
) -> dict:
    """Expose a repo's configured skills_repos to BOTH coding CLIs for this
    worktree (multi-repo Phase 6). Deterministic symlinks — no repo mutation:
    - Claude Code: <worktree>/.claude/skills/<name> -> clone's skill dir
      (project-local, created before the session starts, vanishes with the
      worktree).
    - Codex: <codex_skills_root>/<name> -> clone's skill dir (Codex is
      global-only); never clobbers a real (non-symlink) entry.
    The skills-repo clone is fetched fresh via ensure_repo. Never raises — a
    skills failure must not sink a build."""
    linked: list[str] = []
    skipped: list[str] = []
    skills_repos = getattr(repo_cfg, "skills_repos", ()) or ()
    for url in skills_repos:
        try:
            name = re.sub(r"\.git$", "", url.rstrip("/").split("/")[-1].split(":")[-1]) or "skills"
            from types import SimpleNamespace

            clone_cfg = SimpleNamespace(
                name=name, git_url=url, is_product=False,
                path=Path(allowed_root) / name,
            )
            clone = await ensure_repo(clone_cfg, allowed_root=allowed_root)
        except Exception:  # noqa: BLE001 - a bad skills repo never fails the build
            logger.exception("could not prepare skills repo %s", url)
            continue

        def _link() -> None:
            claude_dir = Path(worktree) / ".claude" / "skills"
            claude_dir.mkdir(parents=True, exist_ok=True)
            Path(codex_skills_root).mkdir(parents=True, exist_ok=True)
            for skill in _discover_skill_dirs(clone):
                sname = skill.name
                # Claude: our worktree, safe to (re)create our own symlink.
                claude_link = claude_dir / sname
                if claude_link.is_symlink() or claude_link.exists():
                    if claude_link.is_symlink():
                        claude_link.unlink()
                    else:
                        skipped.append(f"claude:{sname} (real entry)")
                        continue
                claude_link.symlink_to(skill)
                # Codex: global — never clobber a real dir; replace our symlink.
                codex_link = Path(codex_skills_root) / sname
                if codex_link.exists() and not codex_link.is_symlink():
                    skipped.append(f"codex:{sname} (real entry)")
                else:
                    if codex_link.is_symlink():
                        codex_link.unlink()
                    codex_link.symlink_to(skill)
                linked.append(sname)

        try:
            await asyncio.to_thread(_link)
        except Exception:  # noqa: BLE001
            logger.exception("could not link skills from %s", url)
    return {"linked": linked, "skipped": skipped}


async def prepare_worktree(repo: Path, base_branch: str, dest: Path, new_branch: str) -> Path:
    """Create a fresh worktree on new_branch starting from origin/base_branch."""

    def _create() -> Path:
        if not (repo / ".git").exists():
            raise RuntimeError(f"Not a git repository: {repo}")
        run_git(repo, "fetch", "origin", base_branch)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            run_git(repo, "worktree", "remove", "--force", str(dest), check=False)
        run_git(repo, "worktree", "add", "-b", new_branch, str(dest), f"origin/{base_branch}")
        return dest

    return await asyncio.to_thread(_create)


async def remove_worktree(repo: Path, dest: Path) -> None:
    def _remove() -> None:
        run_git(repo, "worktree", "remove", "--force", str(dest), check=False)
        run_git(repo, "branch", "-D", dest.name, check=False)

    await asyncio.to_thread(_remove)


@function_tool
async def repo_shell(ctx: RunContextWrapper[ToolCtx], command: str, timeout_seconds: int = 300) -> str:
    """Run a shell command inside your git worktree.

    The working directory is always the worktree root. Use this for reading and
    editing code, searching, running tests, and git status/diff/add/commit.
    Never run `git push` or create MRs directly; use create_merge_request.

    Args:
        command: Shell command (bash).
        timeout_seconds: Kill the command after this many seconds (max 900).
    """
    c = ctx.context
    if c.worktree is None or not c.worktree.is_dir():
        return "No worktree for this run"

    if bridge_access_violation(command):
        return (
            "Blocked: direct access to the local integration MCP bridge is not "
            "permitted — it runs under the operator's configured integration identity. "
            "Use your registered tools instead."
        )

    scan_reason = whole_filesystem_scan(command)
    if scan_reason:
        return (
            f"Blocked: {scan_reason}. This is the operator's own machine and the "
            "sweep would outlast your run. Everything you need arrives with a path: "
            "attachments and debug bundles are listed with their locations in your "
            "input. Search a specific directory instead."
        )

    write_reason = marketplace_mutation(command)
    if write_reason:
        return (
            f"Blocked: {write_reason}. Reads are unrestricted — GET a record, or "
            "POST /api/solutions/search — but writes are a LAST RESORT, not a "
            "debugging step, because they change other people's published agents "
            "and skills and a delete on /api/solutions cannot be undone. Do this "
            "instead: finish diagnosing, tell the user (or the listing's owner) "
            "exactly what needs changing and let them do it in the app, and if the "
            "guidance has genuinely been tried and failed, say so in the thread and "
            "ask <@U000OWNER> to authorize the write. A human runs it, or "
            "explicitly tells you to. See references/"
            "marketplace-integration.md before publishing."
        )
    launch_reason = desktop_app_launch(command)
    if launch_reason:
        return (
            f"Blocked: {launch_reason}. This machine is the operator's own "
            "workstation — launching the app prompts him for keychain access and "
            "can corrupt his live data. Investigate from static evidence instead: "
            "the debug bundle (list_debug_files / read_debug_file), logs, Jira, and "
            "reading the code. If you truly cannot conclude without a runtime "
            "repro, say so in your report and leave it to the humans."
        )

    def _run() -> str:
        try:
            result = subprocess.run(
                ["bash", "-c", command],
                cwd=str(c.worktree),
                capture_output=True,
                text=True,
                timeout=min(max(timeout_seconds, 5), 900),
                env=scrubbed_env(),
            )
        except subprocess.TimeoutExpired:
            return f"Command timed out after {timeout_seconds}s"
        output = (result.stdout or "") + (("\n[stderr]\n" + result.stderr) if result.stderr else "")
        output = output.strip() or "(no output)"
        if len(output) > MAX_SHELL_OUTPUT:
            output = output[:MAX_SHELL_OUTPUT] + "\n… [truncated]"
        return f"exit={result.returncode}\n{output}"

    return await asyncio.to_thread(_run)


def _glab_command(method: str, path: str, data: dict | None = None) -> list[str]:
    command = ["glab", "api", "-X", method, path]
    for key, value in (data or {}).items():
        command += ["-f", f"{key}={value}"]
    return command


_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


_TRANSIENT_NETWORK_RE = re.compile(
    r"no such host|connection refused|i/o timeout|TLS handshake timeout|"
    r"network is unreachable|temporary failure in name resolution",
    re.IGNORECASE,
)

# Mid-request failures: the request may have REACHED the API, so these are
# retried only for idempotent methods (a VPN flap reset an in-flight GET
# mid-read — "read: connection reset by peer" — after the connect-phase
# retries shipped; GitLab later served back-to-back HTTP 500s to the
# release-notes scans, and the same GET path serves builds' pipeline waits).
_TRANSIENT_READ_RE = re.compile(
    r"connection reset by peer|unexpected EOF|read: connection|HTTP 5\d\d",
    re.IGNORECASE,
)


def _is_transient_glab_failure(output: str, idempotent: bool = False) -> bool:
    """True for failures where the request never reached the API, so a retry
    is safe for writes too: glab's OAuth-refresh-race (invalid_grant, empty
    output, or the bare colored "ERROR" banner) and connection-phase network
    failures (this machine's VPN DNS flaps several times a day — "dial tcp:
    lookup … no such host" failed release-notes scans and would fail a
    build's MR call the same way). With idempotent=True (GET/HEAD), mid-read
    resets are retried too. A real API error carries a status/JSON message
    body and still fails fast."""
    text = (output or "")
    if "invalid_grant" in text:
        return True
    if _TRANSIENT_NETWORK_RE.search(text):
        return True
    if idempotent and _TRANSIENT_READ_RE.search(text):
        return True
    stripped = _ANSI_RE.sub("", text).strip()
    return stripped == "" or stripped.upper() == "ERROR"


def _gitlab_api(worktree: Path, token: str | None, method: str, path: str, *, data: dict | None = None, raw: bool = False):
    """GitLab API call: prefers the authenticated `glab` CLI (dev identity),
    falls back to PRIVATE-TOKEN httpx. `path` may use glab's :id placeholder
    (current project) — the fallback resolves it from the git remote."""
    import json as _json

    if shutil.which("glab"):
        command = _glab_command(method, path, data)
        result = subprocess.run(
            command,
            cwd=str(worktree),
            capture_output=True,
            text=True,
            timeout=60,
            env=scrubbed_env(),
        )
        # Transient failures (OAuth refresh race, DNS/connect flaps) never
        # reached the API, so retrying is safe for writes too; GET/HEAD also
        # retry mid-read resets (idempotent). Two retries: the OAuth race
        # clears immediately; a network flap can take a few seconds to settle.
        idempotent = method.upper() in ("GET", "HEAD")
        for delay in (2, 5):
            if result.returncode == 0 or not _is_transient_glab_failure(
                result.stderr or result.stdout, idempotent=idempotent
            ):
                break
            time.sleep(delay)
            result = subprocess.run(
                command,
                cwd=str(worktree),
                capture_output=True,
                text=True,
                timeout=60,
                env=scrubbed_env(),
            )
        if result.returncode != 0:
            raise RuntimeError(f"glab api {path} failed: {(result.stderr or result.stdout)[:400]}")
        if raw:
            return result.stdout
        return _json.loads(result.stdout or "null")

    if not token:
        raise RuntimeError("Neither glab CLI nor GITLAB_PUSH_TOKEN available for GitLab API calls")
    host = _gitlab_host(worktree)
    project = urllib.parse.quote(_gitlab_project_path(worktree), safe="")
    resolved = path.replace(":id", project)
    url = f"https://{host}/api/v4/{resolved.lstrip('/')}"
    response = httpx.request(method, url, headers={"PRIVATE-TOKEN": token}, data=data, timeout=30)
    if response.status_code >= 300:
        raise RuntimeError(f"GitLab API {path}: HTTP {response.status_code} {response.text[:300]}")
    if raw:
        return response.text
    return response.json()


def _gitlab_project_path(repo: Path) -> str:
    result = run_git(repo, "remote", "get-url", "origin")
    url = result.stdout.strip()
    match = re.search(r"[:/]([^:/]+/[^/]+?)(?:\.git)?$", url)
    if not match:
        raise RuntimeError(f"Could not parse GitLab project from remote URL")
    return match.group(1)


def _gitlab_host(repo: Path) -> str:
    result = run_git(repo, "remote", "get-url", "origin")
    url = result.stdout.strip()
    match = re.search(r"@([^:/]+)[:/]", url) or re.search(r"https?://([^/]+)/", url)
    if not match:
        raise RuntimeError("Could not parse GitLab host from remote URL")
    return match.group(1)


@function_tool
async def create_merge_request(
    ctx: RunContextWrapper[ToolCtx], title: str, description: str, target_branch: str = ""
) -> str:
    """Push your worktree branch and open a GitLab merge request.

    Commit your changes first (repo_shell: git add / git commit). Mention the
    Jira key in the title. The result states the ACTUAL target branch — quote
    that when reporting, never an assumed target. Every MR opens as a DRAFT
    (harness-enforced); MR pipelines still run, and a human marks it ready —
    say "draft MR" when reporting it.

    Args:
        title: MR title, e.g. "ISSUE-123: Fix folder selector crash".
        description: MR description (English), including validation notes.
        target_branch: Target branch override. Use when the fix must land on a
            different integration branch than the run's configured base (e.g.
            you rebased onto it). Defaults to the configured base branch.
    """
    c = ctx.context
    if c.worktree is None:
        return "No worktree for this run"

    token = c.rt.cfg.gitlab_token
    if not token and not shutil.which("glab"):
        return "Neither glab CLI nor GITLAB_PUSH_TOKEN is available; cannot create merge requests"
    target = (target_branch or c.repo_branch or "").strip()
    if not target:
        return "No target branch recorded for this run"
    description = _with_cap_disclosure(c, description)
    # All ThreadHarbor-opened MRs are drafts (the maintainer, 2026-07-22): a human marks them
    # ready after review. MR pipelines run on drafts (verified: the product
    # CI's merge_request_event rule has no draft exclusion).
    title = title.strip()
    if not re.match(r"(?i)^(draft:|\[draft\]|\(draft\))", title):
        title = f"Draft: {title}"

    def _push_and_mr() -> str:
        branch = run_git(c.worktree, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        status = run_git(c.worktree, "status", "--porcelain").stdout.strip()
        if status:
            return "Uncommitted changes in worktree; commit before creating an MR"
        run_git(c.worktree, "push", "-u", "origin", f"HEAD:refs/heads/{branch}")
        # A target the branch isn't based on drags unrelated divergence into
        # the MR diff (a 5-file fix once showed as 224 files) — warn loudly.
        run_git(c.worktree, "fetch", "origin", target, check=False)
        ancestry = run_git(
            c.worktree, "merge-base", "--is-ancestor", f"origin/{target}", "HEAD", check=False
        )
        divergence_note = (
            ""
            if ancestry.returncode == 0
            else (
                f" WARNING: origin/{target} is not an ancestor of your branch, so the MR "
                "diff will include unrelated divergence — double-check the target branch."
            )
        )
        try:
            payload = _gitlab_api(
                c.worktree,
                token,
                "POST",
                "projects/:id/merge_requests",
                data={
                    "source_branch": branch,
                    "target_branch": target,
                    "title": title,
                    "description": description.strip(),
                    "remove_source_branch": "true",
                },
            )
        except RuntimeError as exc:
            if "already exists" in str(exc).lower() or "409" in str(exc):
                return "A merge request already exists for this branch"
            return f"GitLab MR creation failed: {exc}"
        url = (payload or {}).get("web_url", "(no url)")
        actual_target = (payload or {}).get("target_branch", target)
        return f"Merge request created: {url} (target branch: {actual_target}).{divergence_note}"

    return await asyncio.to_thread(_push_and_mr)


@function_tool
async def merge_merge_request(
    ctx: RunContextWrapper[ToolCtx], mr_number: int, human_request: str
) -> str:
    """Merge an open product-repo merge request — ONLY on an explicit human ask.

    HARD POLICY: never call this proactively, no matter how ready the MR looks.
    A human must have explicitly asked in this conversation for this specific
    MR to be merged ("merge !121", or an unambiguous "merge it" about one MR
    under discussion). If it is ambiguous which MR they mean, ask first.

    Refuses when the MR is not in a mergeable state and reports why. Merging a
    protected integration branch starts its release pipeline automatically; the
    result includes that pipeline's URL so you can report and follow it.

    Args:
        mr_number: MR number, e.g. 121 for !121.
        human_request: Verbatim quote of the human message that asked for this
            merge. Required — recorded for audit.
    """
    c = ctx.context
    quote = (human_request or "").strip()
    if not quote:
        return (
            "REFUSED: merging requires an explicit human instruction. Pass the human's "
            "verbatim request in human_request, or do not merge."
        )

    token = c.rt.cfg.gitlab_token
    if not token and not shutil.which("glab"):
        return "Neither glab CLI nor GITLAB_PUSH_TOKEN is available; cannot merge"
    repo = _project_repo_dir(c)
    if not repo or not Path(repo).is_dir():
        return "Repository path is not configured; cannot merge"
    c.recorder.event("status", f"merge !{mr_number} authorized by human request: {quote[:300]}")

    def _merge() -> str:
        try:
            mr = _gitlab_api(repo, token, "GET", f"projects/:id/merge_requests/{mr_number}")
        except RuntimeError as exc:
            return f"Could not load MR !{mr_number}: {exc}"
        state = (mr or {}).get("state")
        target = (mr or {}).get("target_branch", "")
        if state == "merged":
            sha = (mr.get("merge_commit_sha") or mr.get("squash_commit_sha") or "")[:9]
            return f"MR !{mr_number} is already merged into {target} (merge commit {sha})."
        if state != "opened":
            return f"REFUSED: MR !{mr_number} is {state}, not open."
        merge_status = (mr or {}).get("detailed_merge_status", "")
        if merge_status == "draft_status":
            # ThreadHarbor opens every MR as a draft; an explicit human merge order
            # implies "mark it ready" — un-draft, then re-check mergeability.
            ready_title = re.sub(
                r"(?i)^\s*(draft:|\[draft\]|\(draft\))\s*", "", mr.get("title") or ""
            ).strip()
            try:
                mr = _gitlab_api(
                    repo, token, "PUT",
                    f"projects/:id/merge_requests/{mr_number}",
                    data={"title": ready_title},
                )
            except RuntimeError as exc:
                return f"Could not mark draft !{mr_number} ready for merge: {exc}"
            merge_status = (mr or {}).get("detailed_merge_status", "")
        if merge_status != "mergeable":
            return (
                f"REFUSED: MR !{mr_number} is not mergeable right now "
                f"(detailed_merge_status: {merge_status}). Resolve that first, or tell the "
                "human what is blocking."
            )
        try:
            merged = _gitlab_api(
                repo, token, "PUT", f"projects/:id/merge_requests/{mr_number}/merge"
            )
        except RuntimeError as exc:
            return f"GitLab merge failed for !{mr_number}: {exc}"
        if (merged or {}).get("state") != "merged":
            return f"GitLab did not merge !{mr_number}: state={merged.get('state')}"
        sha = merged.get("merge_commit_sha") or merged.get("squash_commit_sha") or ""
        result = f"Merged !{mr_number} into {target} (merge commit {sha[:9]})."
        # The protected-branch push pipeline (release/dev build) takes a few
        # seconds to appear; report it so the agent can link and follow it.
        pipeline_note = " Release pipeline not visible yet — check the branch pipelines shortly."
        for _ in range(5):
            time.sleep(4)
            try:
                pipelines = _gitlab_api(
                    repo, token, "GET",
                    f"projects/:id/pipelines?sha={sha}&ref={urllib.parse.quote(target, safe='')}",
                )
            except RuntimeError:
                continue
            if pipelines:
                pipeline = pipelines[0]
                pipeline_note = (
                    f" Release pipeline: {pipeline.get('web_url')} "
                    f"(status: {pipeline.get('status')})."
                )
                break
        return result + pipeline_note

    return await asyncio.to_thread(_merge)


def _pipeline_snapshot(worktree: Path, token: str | None) -> dict:
    branch = run_git(worktree, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    encoded_branch = urllib.parse.quote(branch, safe="")
    try:
        pipelines = _gitlab_api(
            worktree, token, "GET", f"projects/:id/pipelines?ref={encoded_branch}&per_page=1"
        )
    except RuntimeError as exc:
        return {"error": str(exc)[:300]}
    if not pipelines:
        return {"status": "none", "branch": branch}
    pipeline = pipelines[0]
    snapshot = {
        "status": pipeline.get("status"),
        "web_url": pipeline.get("web_url"),
        "branch": branch,
        "failed_jobs": [],
    }
    if pipeline.get("status") in {"failed", "canceled"}:
        try:
            jobs = _gitlab_api(
                worktree, token, "GET",
                f"projects/:id/pipelines/{pipeline['id']}/jobs?scope[]=failed&per_page=10",
            )
        except RuntimeError:
            jobs = []
        for job in jobs:
            entry = {"name": job.get("name"), "stage": job.get("stage")}
            try:
                trace = _gitlab_api(worktree, token, "GET", f"projects/:id/jobs/{job['id']}/trace", raw=True)
                entry["trace_tail"] = trace[-2000:]
            except RuntimeError:
                pass
            snapshot["failed_jobs"].append(entry)
    return snapshot


def _format_pipeline(snapshot: dict) -> str:
    if "error" in snapshot:
        return f"Pipeline query failed: {snapshot['error']}"
    if snapshot.get("status") == "none":
        return f"No pipeline found yet for branch {snapshot.get('branch')}"
    lines = [f"Pipeline status: {snapshot['status']} ({snapshot.get('web_url')})"]
    for job in snapshot.get("failed_jobs", []):
        lines.append(f"\n--- FAILED JOB {job.get('name')} (stage {job.get('stage')}) ---")
        if job.get("trace_tail"):
            lines.append(job["trace_tail"])
    return "\n".join(lines)


@function_tool
async def check_pipeline(ctx: RunContextWrapper[ToolCtx]) -> str:
    """Check the latest GitLab CI pipeline for your branch: status, and for
    failures, the failed job names with trace tails."""
    c = ctx.context
    if c.worktree is None:
        return "No worktree for this run"

    if not c.rt.cfg.gitlab_token and not shutil.which("glab"):
        return "Neither glab CLI nor GITLAB_PUSH_TOKEN is available"
    snapshot = await asyncio.to_thread(_pipeline_snapshot, c.worktree, c.rt.cfg.gitlab_token)
    return _format_pipeline(snapshot)


@function_tool
async def wait_for_pipeline(ctx: RunContextWrapper[ToolCtx], max_minutes: int = 10) -> str:
    """Wait for the branch's GitLab pipeline to finish (polls every 30s).

    Returns the final status, or the latest status if still running after the
    wait; call again to keep waiting.

    Args:
        max_minutes: Maximum minutes to wait in this call (1-13).
    """
    c = ctx.context
    if c.worktree is None:
        return "No worktree for this run"

    if not c.rt.cfg.gitlab_token and not shutil.which("glab"):
        return "Neither glab CLI nor GITLAB_PUSH_TOKEN is available"
    deadline = asyncio.get_running_loop().time() + min(max(max_minutes, 1), 13) * 60
    snapshot: dict = {}
    while True:
        snapshot = await asyncio.to_thread(_pipeline_snapshot, c.worktree, c.rt.cfg.gitlab_token)
        status = snapshot.get("status")
        if status not in {"running", "pending", "created", "waiting_for_resource", "preparing", "none"}:
            break
        if asyncio.get_running_loop().time() >= deadline:
            break
        await asyncio.sleep(30)
    return _format_pipeline(snapshot)


PIPELINE_ACTIVE_STATUSES = {"running", "pending", "created", "waiting_for_resource", "preparing", "scheduled"}


def release_pipeline_snapshot(repo: Path, token: str | None, pipeline_id: int) -> dict:
    """Status snapshot of a product-repo pipeline by id: {status, web_url,
    failed_jobs} or {error}. Shared by the wait tool and the manager's
    harness-owned CI watches."""
    try:
        pipeline = _gitlab_api(repo, token, "GET", f"projects/:id/pipelines/{pipeline_id}")
    except RuntimeError as exc:
        return {"error": str(exc)[:300]}
    snapshot = {
        "status": (pipeline or {}).get("status"),
        "web_url": (pipeline or {}).get("web_url"),
        "failed_jobs": [],
    }
    if snapshot["status"] in {"failed", "canceled"}:
        try:
            jobs = _gitlab_api(
                repo, token, "GET",
                f"projects/:id/pipelines/{pipeline_id}/jobs?scope[]=failed&per_page=10",
            )
        except RuntimeError:
            jobs = []
        snapshot["failed_jobs"] = [
            f"{job.get('name')} (stage {job.get('stage')})" for job in jobs or []
        ]
    if snapshot["status"] == "manual":
        # A gate pipeline can sit at 'manual' forever behind OPTIONAL gates
        # nobody intends to press; job-level detail lets the watch tell "the
        # clicked chain finished" from "still waiting on the click".
        try:
            jobs = _gitlab_api(
                repo, token, "GET",
                f"projects/:id/pipelines/{pipeline_id}/jobs?per_page=100",
            )
        except RuntimeError:
            jobs = None  # unknown — a watch must not read a blip as quiescence
        if jobs is None:
            snapshot["active_jobs"] = None
            snapshot["finished_jobs"] = None
            snapshot["manual_jobs"] = []
        else:
            statuses = [job.get("status") for job in jobs]
            snapshot["active_jobs"] = sum(
                1 for s in statuses if s in {"running", "pending"}
            )
            snapshot["finished_jobs"] = sum(
                1 for s in statuses if s in {"success", "failed", "canceled"}
            )
            snapshot["manual_jobs"] = [
                job.get("name") for job in jobs if job.get("status") == "manual"
            ]
    return snapshot


@function_tool
async def wait_for_release_pipeline(
    ctx: RunContextWrapper[ToolCtx], pipeline_id: int, max_minutes: int = 10
) -> str:
    """Check or briefly follow a product-repo pipeline by id.

    Use for quick status questions. For "see it through to green" asks, use
    watch_release_pipeline instead — it keeps watching after your run ends.

    Returns the final status, or the latest status if still running after the
    wait; report the pipeline URL when you relay the outcome.

    Args:
        pipeline_id: The numeric pipeline id to follow.
        max_minutes: Maximum minutes to wait in this call (1-13).
    """
    c = ctx.context

    if not c.rt.cfg.gitlab_token and not shutil.which("glab"):
        return "Neither glab CLI nor GITLAB_PUSH_TOKEN is available"
    repo = _project_repo_dir(c)
    if not repo or not Path(repo).is_dir():
        return "Repository path is not configured"

    deadline = asyncio.get_running_loop().time() + min(max(max_minutes, 1), 13) * 60
    snapshot: dict = {}
    while True:
        snapshot = await asyncio.to_thread(
            release_pipeline_snapshot, repo, c.rt.cfg.gitlab_token, pipeline_id
        )
        if snapshot.get("status") not in PIPELINE_ACTIVE_STATUSES or "error" in snapshot:
            break
        if asyncio.get_running_loop().time() >= deadline:
            break
        await asyncio.sleep(30)
    if "error" in snapshot:
        return f"Pipeline query failed: {snapshot['error']}"
    failed = "".join(f"\n- failed: {job}" for job in snapshot.get("failed_jobs", []))
    return f"Pipeline #{pipeline_id} status: {snapshot.get('status')} ({snapshot.get('web_url')}){failed}"


@function_tool
async def watch_release_pipeline(
    ctx: RunContextWrapper[ToolCtx], pipeline_id: int, success_note: str, requested_by: str = ""
) -> str:
    """Hand a pipeline to the harness to watch until it finishes — even after
    your run ends, across bot restarts.

    Use this when a human asked you to see a merge/build through ("make sure
    CI is green", "publishes a build", "unblock X"). The harness polls the
    pipeline, keeps the thread's working status alive, and posts the outcome
    in this thread when the pipeline reaches a final state. After registering,
    reply to the human that you'll report back when it finishes, then wrap up.

    Args:
        pipeline_id: The numeric pipeline id to watch.
        success_note: The exact human-facing line to post when it goes green —
            written by you, e.g. "<@U123> the fixed dev build is live; update
            the configured service." Mentions and links allowed.
        requested_by: Mention of the human who asked (e.g. "<@U456>"), tagged
            if the pipeline fails.
    """
    c = ctx.context
    manager = getattr(c.rt, "manager", None)
    if manager is None:
        return "No manager available to own the watch; use wait_for_release_pipeline instead"
    snapshot = await asyncio.to_thread(
        release_pipeline_snapshot, _project_repo_dir(c), c.rt.cfg.gitlab_token, pipeline_id
    )
    if "error" in snapshot:
        return f"Cannot watch pipeline #{pipeline_id}: {snapshot['error']}"
    if snapshot.get("status") not in PIPELINE_ACTIVE_STATUSES:
        failed = "".join(f"\n- failed: {job}" for job in snapshot.get("failed_jobs", []))
        return (
            f"Pipeline #{pipeline_id} already finished: {snapshot.get('status')} "
            f"({snapshot.get('web_url')}){failed} — report this outcome yourself; no watch needed."
        )
    watch_id = await manager.register_ci_watch(
        c.conv, pipeline_id=pipeline_id, success_note=success_note, requested_by=requested_by
    )
    return (
        f"Watch #{watch_id} registered for pipeline #{pipeline_id} "
        f"(currently {snapshot.get('status')}). The harness will post the outcome in this "
        "thread when it finishes. Reply to the human that you'll report back, then wrap up."
    )


@function_tool
async def push_branch_update(ctx: RunContextWrapper[ToolCtx]) -> str:
    """Push your committed fix updates to the MR branch (starts a new pipeline).

    Commit first via repo_shell; this refuses to push with uncommitted changes.
    """
    c = ctx.context
    if c.worktree is None:
        return "No worktree for this run"

    def _push() -> str:
        status = run_git(c.worktree, "status", "--porcelain").stdout.strip()
        if status:
            return "Uncommitted changes in worktree; commit before pushing"
        branch = run_git(c.worktree, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        result = run_git(c.worktree, "push", "origin", f"HEAD:refs/heads/{branch}", check=False)
        if result.returncode != 0:
            stderr = (result.stderr or "").strip()
            if "non-fast-forward" in stderr or "failed to push some refs" in stderr:
                # threadharbor/fix-* MR branches are owned solely by this fix run, so a
                # diverged remote is a stale earlier push from THIS work, never a
                # peer's commit. Force-push the current committed state instead of
                # letting the agent retry the doomed plain push forever — an
                # ISSUE-292 build burned ~2h looping on exactly this (2026-07-24).
                run_git(c.worktree, "push", "--force", "origin", f"HEAD:refs/heads/{branch}")
            else:
                return f"git push failed (not a fast-forward issue): {stderr[:400]}"
        sha = run_git(c.worktree, "rev-parse", "--short", "HEAD").stdout.strip()
        return f"Pushed {sha} to {branch}; a new pipeline should start shortly"

    return await asyncio.to_thread(_push)


@function_tool
async def abandon_fix(ctx: RunContextWrapper[ToolCtx], reason: str) -> str:
    """Mark this investigation intentionally abandoned — no fix will publish.

    Call this when you stop WITHOUT publishing because a human directed it:
    the ticket is a duplicate, the work is unnecessary or superseded, or
    someone ordered a stand-down. Without this marker the harness assumes a
    run that ends unpublished stalled by accident and auto-dispatches a
    successor to finish the fix — directly contradicting the human's order
    (it re-opened work an engineer had just declared a duplicate).

    NOT valid grounds: a reporter saying "resolved"/"working now" after a
    workaround — that confirms the defect exists and cancels nothing (a run
    once abandoned a committed updater fix because the reporter manually
    started Docker). Abandon only for disproven defects or an explicit
    human cancellation of the work itself.

    Args:
        reason: One sentence for the record, e.g. "duplicate of ISSUE-164 per
            ggomez; work stopped on his order".
    """
    c = ctx.context
    body = " ".join((reason or "").split()).strip()
    if not body:
        return "REJECTED: give the one-line reason for the record"
    cursor = c.rt.conn.execute(
        """
        UPDATE debug_investigations SET status = 'abandoned', updated_at = ?
        WHERE channel_id = ? AND root_ts = ? AND status NOT IN ('published', 'abandoned')
        """,
        (utcnow(), c.conv.channel_id, c.conv.root_ts),
    )
    c.rt.conn.commit()
    c.recorder.event("abandon", f"fix abandoned: {body[:300]}")
    logger.info(
        "investigation abandoned run=%s channel=%s root=%s reason=%s",
        c.run_id, c.conv.channel_id, c.conv.root_ts, body,
    )
    if cursor.rowcount == 0:
        return "No live investigation to abandon (already published or abandoned) — recorded the reason anyway."
    return "Investigation marked abandoned; the harness will not redispatch. Finish quietly."


@function_tool
async def publish_debug_result(
    ctx: RunContextWrapper[ToolCtx],
    mr_url: str,
    workaround: str,
    engineering_summary: str,
    engineering_only: bool = False,
    user_message: str = "",
) -> str:
    """Publish the result. Reporter-sourced work gets an update in the user
    thread plus a detailed note in the investigation thread. Engineering-sourced
    work (your conversation IS the investigation thread) gets ONE peer-voiced
    completion — no reporter phrasing, no workaround line; pass workaround=""
    there.

    ALWAYS compose user_message for the reporter-thread update, written for
    that thread's actual audience ("I found a product issue..." boilerplate
    once closed out an engineer's direct MR request as if a bug had been
    fixed for a user):
    - Bug reporter: plain language — what was wrong, what happens next, the
      workaround for now. No MR links, no URLs, no engineering process.
    - Requesting engineer (they asked for the change): what is ready, WITH
      the MR link(s) and target branch(es); never "issue"/"fix"/"workaround"
      framing for work they ordered.
    Status truth in every message: an open MR is "ready for review" — never
    "complete"/"done"/"shipped"; the ticket closes when reviewed AND merged.

    Args:
        mr_url: The merge request URL (recorded; shown to users only when you
            include it in user_message for a requesting engineer).
        workaround: One user-safe sentence, no URLs or MR references — feeds
            the legacy template ONLY when user_message is empty; "" for
            engineering-sourced work where "workaround" has no meaning.
        engineering_summary: TIGHT technical recap, aim under 700 characters:
            root cause (one sentence), the fix (one sentence), validation (one
            line), follow-ups (short bullets). Full detail belongs in your
            Jira comment — engineers click through; do not repeat it here.
        engineering_only: Skip the user-thread update (e.g. engineering-sourced work).
        user_message: The reporter-thread completion, audience-matched as
            above. Aim under 800 characters.
    """
    c = ctx.context
    conn = c.rt.conn
    cfg = c.rt.cfg
    if _URL_PATTERN.search(workaround) or "merge request" in workaround.lower() or "!mr" in workaround.lower():
        return "workaround must be user-safe plain language without URLs or MR references"

    jargon = internal_process_jargon(user_message) or internal_process_jargon(workaround)
    if jargon:
        return (
            f"REJECTED: {jargon!r} is internal machinery and never belongs in a "
            "reporter-facing message. Rewrite user_message/workaround in plain "
            "product language (what they see, what happens next)."
        )
    engineering_summary = engineering_summary.strip()
    if len(engineering_summary) > 700 and not c.job_payload.get("_pub_length_nudged"):
        c.job_payload["_pub_length_nudged"] = True
        return (
            f"REJECTED: engineering_summary is {len(engineering_summary)} characters (aim under 700). "
            "Send: root cause in one sentence; the fix in one sentence; validation in one line; "
            "follow-ups as short bullets. Full detail lives in your Jira comment — link, don't repeat. Resend."
        )
    engineering_summary = _with_cap_disclosure(c, engineering_summary)

    from .investigation_tools import investigation_thread

    thread = investigation_thread(c)
    if thread == (c.conv.channel_id, c.conv.root_ts):
        # Engineering-sourced work: the requester IS engineering and this IS
        # the investigation thread. One peer-voiced completion — never the
        # reporter template ("I found a product issue and sent the integration
        # engineers a fix" was once posted TO the engineer who asked, in the
        # engineering channel), no "Workaround:" boilerplate, and no origin
        # link pointing at the very thread it's posted in.
        jira_row = conn.execute(
            "SELECT jira_issue_key FROM jira_intake WHERE channel_id = ? AND root_ts = ?",
            (c.conv.channel_id, c.conv.root_ts),
        ).fetchone()
        jira_key = (jira_row["jira_issue_key"] if jira_row else None) or c.job_payload.get("jira_key") or "?"
        mr_match = re.search(r"/merge_requests/(\d+)", mr_url)
        mr_label = f"MR !{mr_match.group(1)}" if mr_match else "MR"
        mr_link = f"<{mr_url.strip()}|{mr_label}>" if mr_url.strip().startswith("http") else mr_url.strip()
        # "complete" is earned at merge time, not MR time: an open MR is
        # "ready for review" (a completion once claimed a ticket was done
        # while both its MRs sat unreviewed).
        detail = f"*{jira_key}* — {mr_link} ready for review\n{engineering_summary}"
        detail = slack_linkify(detail)
        assert_safe_public_text(detail, surface="publish_debug_result:detail")
        done_ts = await c.rt.slack.post_message(c.conv.channel_id, detail, thread_ts=c.conv.root_ts)
        c.conv = update_conversation(conn, c.conv, last_threadharbor_reply_ts=done_ts)
        conn.execute(
            """
            UPDATE debug_investigations SET mr_url = ?, user_result_slack_ts = ?,
                   status = 'published', updated_at = ?
            WHERE channel_id = ? AND root_ts = ? AND status != 'published'
            """,
            (mr_url.strip(), done_ts, utcnow(), c.conv.channel_id, c.conv.root_ts),
        )
        conn.commit()
        label_note = await _label_jira_completed(c, jira_key)
        refresh = guidance_refresh_note(conn, jira_key)
        return f"Published the completion to this engineering thread.{label_note}{refresh}"

    if not user_message.strip() and not engineering_only:
        return (
            "Compose user_message for this reporter-facing publish: a completion "
            "written for the thread's actual audience (see the tool description). "
            "Write it yourself for this thread — there is no template to fall back on."
        )

    user_ts: str | None = None
    if not engineering_only:
        composed = " ".join(user_message.split()).strip()
        if len(composed) > 1200:
            return (
                f"REJECTED: user_message is {len(composed)} characters (aim under 800, "
                "hard cap 1200). Say the one thing this audience needs and resend."
            )
        text = slack_linkify(composed)
        assert_safe_public_text(text, surface="publish_debug_result:user")
        user_ts = await c.rt.slack.post_message(c.conv.channel_id, text, thread_ts=c.conv.root_ts)
        c.conv = update_conversation(conn, c.conv, last_threadharbor_reply_ts=user_ts)

    engineering_note = ""
    if cfg.engineering_channel_id:
        jira_row = conn.execute(
            "SELECT jira_issue_key FROM jira_intake WHERE channel_id = ? AND root_ts = ?",
            (c.conv.channel_id, c.conv.root_ts),
        ).fetchone()
        jira_key = (jira_row["jira_issue_key"] if jira_row else None) or c.job_payload.get("jira_key") or "?"
        # Prefer this run's investigation thread; fall back to a fresh alert thread.
        from .investigation_tools import investigation_thread

        thread = investigation_thread(c)
        if thread is not None:
            alert_channel, alert_ts = thread
        else:
            mention = f"{cfg.engineering_mention} " if cfg.engineering_mention else ""
            alert = f"{mention}ThreadHarbor debug result for {jira_key} :thread:"
            assert_safe_public_text(alert, surface="publish_debug_result:alert")
            alert_channel = cfg.engineering_channel_id
            alert_ts = await c.rt.slack.post_message(alert_channel, alert)
        permalink = c.conv.permalink or ""
        mr_match = re.search(r"/merge_requests/(\d+)", mr_url)
        mr_label = f"MR !{mr_match.group(1)}" if mr_match else "MR"
        mr_link = f"<{mr_url.strip()}|{mr_label}>" if mr_url.strip().startswith("http") else mr_url.strip()
        origin_link = f" · <{permalink}|origin thread>" if permalink.startswith("http") else ""
        workaround_line = (
            f"*Workaround:* {workaround.strip()}\n\n" if workaround.strip() else ""
        )
        detail = (
            f"*Result for {jira_key}* — {mr_link}{origin_link}\n"
            f"{workaround_line}"
            f"{engineering_summary}"
        )
        detail = slack_linkify(detail)
        assert_safe_public_text(detail, surface="publish_debug_result:detail")
        await c.rt.slack.post_message(alert_channel, detail, thread_ts=alert_ts)
        engineering_note = " and the investigation thread"
        conn.execute(
            """
            UPDATE debug_investigations SET mr_url = ?, user_result_slack_ts = ?,
                engineering_result_slack_ts = ?, status = 'published', updated_at = ?
            WHERE channel_id = ? AND root_ts = ?
            """,
            (mr_url.strip(), user_ts, alert_ts, utcnow(), c.conv.channel_id, c.conv.root_ts),
        )
        conn.commit()
        label_note = await _label_jira_completed(c, jira_key)
        refresh = guidance_refresh_note(conn, jira_key)
    else:
        fallback_key = c.job_payload.get("jira_key") or ""
        label_note = await _label_jira_completed(c, fallback_key)
        refresh = guidance_refresh_note(conn, fallback_key)
    return f"Published debug result to user thread{engineering_note}{label_note}{refresh}"


@function_tool
async def finalize_self_improvement(
    ctx: RunContextWrapper[ToolCtx], commit_message: str, summary: str
) -> str:
    """Finalize an approved self-improvement: validate guardrails and tests, commit,
    push to main, update the live checkout, and post the Slack receipt.

    Call exactly once, after your changes are complete. Never commit or push manually.

    Args:
        commit_message: Concise commit message for the change.
        summary: One-sentence public-safe summary for the Slack receipt.
    """
    from ..workflows import finalizer

    c = ctx.context
    return await finalizer.finalize(c, commit_message=commit_message, summary=summary)
