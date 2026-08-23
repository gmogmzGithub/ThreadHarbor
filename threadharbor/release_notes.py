"""Release-notes announcements for published product builds.

When a release-branch (`beta`) pipeline's publish jobs all succeed, the manager's
release-notes loop diffs the build against the previously announced one,
has the release_notes agent write a short bulleted summary, and posts it
top-level to the configured channel. The agent has NO tools — the harness
gathers the data and posts the message, so the writer structurally cannot
tag channels or post anywhere itself.
"""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover
    from .config import Config, ReleaseNotesRule

logger = logging.getLogger("threadharbor.release_notes")

MAX_ANNOUNCEMENT_CHARS = 1500
MAX_COMMITS = 50

# Slack broadcast tokens that must never appear: ~1000 members would be pinged.
_BROADCAST_RE = re.compile(r"<!(?:here|channel|everyone)[|>]|@here\b|@channel\b|@everyone\b")


def build_tag(pipeline_created_at: str, sha: str) -> str:
    """MMDDYYYY-shortsha, exactly as the product CI mints it: the date is cut
    from CI_PIPELINE_CREATED_AT (UTC ISO string) and the sha is the first 8
    hex chars lowercased."""
    year, month, day = pipeline_created_at[0:4], pipeline_created_at[5:7], pipeline_created_at[8:10]
    return f"{month}{day}{year}-{sha[:8].lower()}"


def fetch_recent_pipelines(cfg: "Config", rule: "ReleaseNotesRule") -> list[dict]:
    """Newest-first pipelines for the rule's branch of the product repo."""
    from .tools.repo_tools import _gitlab_api

    pipelines = _gitlab_api(
        cfg.product_repo, cfg.gitlab_token, "GET",
        f"projects/:id/pipelines?ref={rule.branch}&per_page=15",
    )
    return list(pipelines or [])


def required_jobs_green(cfg: "Config", rule: "ReleaseNotesRule", pipeline_id: int) -> bool:
    """True when every publish job the rule requires succeeded in the pipeline."""
    from .tools.repo_tools import _gitlab_api

    jobs = _gitlab_api(
        cfg.product_repo, cfg.gitlab_token, "GET",
        f"projects/:id/pipelines/{pipeline_id}/jobs?per_page=100",
    )
    status_by_name = {job.get("name"): job.get("status") for job in jobs or []}
    return all(status_by_name.get(name) == "success" for name in rule.jobs)


def compare_commit_titles(cfg: "Config", from_sha: str, to_sha: str) -> list[str]:
    """Commit titles between the two released builds, oldest first."""
    from .tools.repo_tools import _gitlab_api

    compare = _gitlab_api(
        cfg.product_repo, cfg.gitlab_token, "GET",
        f"projects/:id/repository/compare?from={from_sha}&to={to_sha}&per_page=100",
    )
    titles = []
    for commit in (compare or {}).get("commits", []):
        title = str(commit.get("title") or "").strip()
        if title:
            titles.append(title)
    return titles[-MAX_COMMITS:]


def compose_input(tag: str, prev_tag: str | None, commit_titles: list[str],
                  label: str = "Beta") -> str:
    if commit_titles:
        commits = "\n".join(f"- {title}" for title in commit_titles)
    else:
        commits = "(no commit list available)"
    baseline = (
        f"Changes since the previously released build `{prev_tag}`:"
        if prev_tag else
        "This is the first build announced from this channel (no previous baseline), "
        "so keep the change list generic and short:"
    )
    return (
        f"A new the configured service {label} build `{tag}` was just published. "
        f"Call it a \"{label} build\" in the headline.\n\n"
        f"{baseline}\n{commits}\n\n"
        "Write the release-notes announcement now, following your instructions. "
        "Reply with ONLY the Slack message text."
    )


def lint_announcement(text: str, tag: str) -> list[str]:
    """Problems that must block posting; empty list = safe to post."""
    problems: list[str] = []
    stripped = text.strip()
    if not stripped:
        problems.append("message is empty")
        return problems
    if _BROADCAST_RE.search(stripped):
        problems.append("contains a channel-broadcast mention (@here/@channel)")
    if f"`{tag}`" not in stripped:
        problems.append(f"must mention the build tag exactly as `{tag}` (with backticks)")
    if len(stripped) > MAX_ANNOUNCEMENT_CHARS:
        problems.append(
            f"too long ({len(stripped)} chars; keep under {MAX_ANNOUNCEMENT_CHARS})"
        )
    if re.search(r"^\s*[-*•◦]\s+\S", stripped, flags=re.MULTILINE):
        problems.append(
            'list items must be numbered ("1. ", "2. ") so readers can refer to '
            'them — never "•", "-", or "*" markers'
        )
    if not re.search(r"^\s*\d{1,2}[.)]\s+\S", stripped, flags=re.MULTILINE):
        problems.append('the changes must be a numbered list ("1. ", "2. ", ...)')
    return problems
