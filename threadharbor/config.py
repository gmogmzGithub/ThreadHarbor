"""Configuration loading.

Non-secret configuration defaults to config/threadharbor.toml and can be
selected with THREADHARBOR_CONFIG. Secrets come from the environment (loaded
from .env by the CLI entrypoint). `Config.load()` merges both into one
immutable-ish object handed around the app.
"""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config" / "threadharbor.toml"

# Agent roles. Each has a directory under agents.d/ (agent.toml + AGENTS.md).
ROLE_RECEPTIONIST = "receptionist"
ROLE_CLASSIFIER = "classifier"  # silent message classifier for agentic channels
ROLE_TRIAGE = "triage"  # interactive: Jira intake, debug logs, escalation, routing
ROLE_SUPPORT = "support"
ROLE_FEATURE = "feature_request"
ROLE_INCIDENT = "incident"
ROLE_ENGINEERING = "engineering"
ROLE_DEBUGGING = "debugging"
ROLE_SELF_IMPROVEMENT = "self_improvement"
ROLE_SUPPORT_SWEEP = "support_sweep"  # scheduled daily follow-up + eng summary
ROLE_CONSULTANT = "consultant"
# Generic-profile channels (non-integration teams): one generalist agent, engaged by
# @mention only, with the generic toolset and none of the integration customization.
ROLE_ASSISTANT = "assistant"

ALL_ROLES = (
    ROLE_RECEPTIONIST,
    ROLE_CLASSIFIER,
    ROLE_TRIAGE,
    ROLE_SUPPORT,
    ROLE_FEATURE,
    ROLE_INCIDENT,
    ROLE_ENGINEERING,
    ROLE_DEBUGGING,
    ROLE_SELF_IMPROVEMENT,
    ROLE_ASSISTANT,
)

# Model slots for consultation sub-agents (consult_codex / consult_claude tools).
SLOT_CONSULT_CODEX = "consult_codex"
SLOT_CONSULT_CLAUDE = "consult_claude"


class ConfigError(RuntimeError):
    pass


@dataclass(frozen=True)
class ChannelTrigger:
    """Auto-dispatch rule for one channel: a top-level message matching
    `pattern` starts a conversation without an @mention — the mechanism that
    lets the #deployments observer react to GitLab deploy announcements
    (2026-08-21). Bot-authored messages qualify only when `allow_bot_authors`
    (ThreadHarbor's own messages never do), and `author_app_ids`, when set, pins the
    trigger to specific Slack apps."""

    pattern: str
    allow_bot_authors: bool = True
    author_app_ids: tuple[str, ...] = ()

    def matches_text(self, text: str) -> bool:
        try:
            return bool(re.search(self.pattern, text or ""))
        except re.error:
            return False


@dataclass(frozen=True)
class ChannelConfig:
    id: str
    name: str
    triage: str = "always"  # "always" | "agentic"
    # "integration" (default): the full integration support pipeline. "generic": the channel
    # belongs to another team — ThreadHarbor engages ONLY on @mention, as the
    # generalist assistant role, with no integration catalogue, debug flows, Jira
    # intake, or standing guidance.
    profile: str = "integration"  # "integration" | "generic"
    first_agent: str = ROLE_RECEPTIONIST  # agent that receives new top-level threads
    # Curated skill names for this channel (integration-bridge skill ids or agent
    # skills). Injected into the channel's runs as the CHANNEL PROFILE so the
    # agent loads the right playbooks whenever a relevant question comes up.
    skills: tuple[str, ...] = ()
    # Branch policy for fixes originating in this channel: base branch for the
    # fix worktree/MR (empty = the global product_branch), plus branches that
    # must each receive a ported second MR.
    product_branch: str = ""
    also_port_to: tuple[str, ...] = ()
    # When set, ThreadHarbor greets each newly joined member with this message,
    # posted top-level in the channel. "{user}" expands to their mention.
    greet_new_members: str = ""
    # Channel owners (Slack user ids). Empty (default): anyone in the channel
    # may teach ThreadHarbor facts and behavior rules. Non-empty: ONLY these people
    # can change how ThreadHarbor behaves here — durable rules and taught channel
    # knowledge require an owner's word; suggestions from anyone else get a
    # consent ask tagging the owner(s). (a channel owner's ask, 2026-08-14.)
    rule_owner_ids: tuple[str, ...] = ()
    # Auto-dispatch triggers ([[channels.triggers]]): top-level messages
    # matching a trigger start a conversation without an @mention.
    triggers: tuple[ChannelTrigger, ...] = ()


@dataclass(frozen=True)
class RepositoryConfig:
    """One repository ThreadHarbor may work in (multi-repo support, 2026-07-23).

    The registry is STATIC config — ThreadHarbor can never add entries at runtime
    (reviewers flagged auto-registration as an LLM-controlled privilege
    escalation). `path` is where the repo is cloned (default ~/threadharbor-workspace/<name>);
    a missing path is cloned on first use from `git_url`. `skills_repos` are
    Git-hosted skills repositories whose skills are made available to coding
    agents in this repo, adapted for both Claude and Codex CLI layouts.
    """

    name: str
    git_url: str
    default_branch: str = "main"
    path: Path = field(default_factory=lambda: Path("/"))
    web_url: str = ""
    skills_repos: tuple[str, ...] = ()
    # Support/Incident conversations are hard-locked to the product repo; only
    # the product entry carries is_product=True. Foreign repos accept
    # operator-commissioned builds only.
    is_product: bool = False


@dataclass(frozen=True)
class RoleModel:
    model: str
    reasoning_effort: str | None = None


@dataclass(frozen=True)
class ReleaseNotesRule:
    """One release-notes announcer: when every job in `jobs` succeeds on a
    `branch` pipeline of the product repo, announce the build in `channel_id`."""

    branch: str
    jobs: tuple[str, ...]
    channel_id: str
    poll_seconds: int = 180
    enabled: bool = True
    label: str = "Beta"  # what readers call these builds (one channel: "Beta")


@dataclass(frozen=True)
class ScheduledTask:
    """One recurring harness job: fire `kind` daily at hour:minute in `tz`."""

    name: str
    kind: str
    channel_id: str
    hour: int
    minute: int = 0
    tz: str = "America/New_York"
    grace_hours: int = 8  # fire late on startup if a run was missed within this window
    enabled: bool = True


@dataclass
class Config:
    # Slack
    slack_bot_token: str
    slack_app_token: str | None
    workspace_url: str
    help_channel_id: str
    help_channel_name: str
    # Reactions ThreadHarbor auto-echoes (+1) when added to its own messages.
    auto_echo_reactions: tuple[str, ...]
    # Reaction echo has two paths: the real-time reaction_added event (needs an
    # app-config subscription the bot's tokens can't set) and this reconciler,
    # which polls recent threads via reactions:read and echoes what the event
    # path missed. The reconciler makes the feature work even when the event is
    # not subscribed. Disabled alongside scheduled tasks so tests don't arm it.
    # Live-stream replies into Slack (chat.startStream) as agents compose
    # them, behind the rolling privacy gate in threadharbor/slackstream.py.
    reply_streaming_enabled: bool
    reaction_reconcile_enabled: bool
    reaction_reconcile_interval_seconds: float
    reaction_reconcile_window_seconds: float
    reaction_reconcile_max_threads: int
    # Sleep between per-thread reads so a busy window's scan is spread across
    # the interval instead of bursting — otherwise the reconciler can drain the
    # shared conversations.replies rate-limit bucket and delay live support
    # replies. max_threads x pace stays under the interval and the Tier-3 budget.
    reaction_reconcile_pace_seconds: float
    # Long-running-run watchdog. Nothing watched run DURATION: a fix build once
    # burned ~2h looping on a rejected git push and no signal reached the
    # operator, because the run-lifecycle monitor only fires on created and
    # finished. This alerts the engineering channel once per run that is still
    # running past the threshold. The default sits well above a healthy
    # consortium build (the slowest real one measured 3.7h) so an alert means
    # genuinely abnormal rather than merely slow. Disabled alongside scheduled
    # tasks so tests never arm it.
    run_watchdog_enabled: bool
    run_watchdog_interval_seconds: float
    run_watchdog_alert_after_seconds: float
    # Sleep-gap watchdog: after the process was frozen (machine sleep,
    # hibernate, lid close), Socket Mode replays nothing — re-sweep missed
    # messages automatically instead of waiting for a manual restart.
    sleep_gap_watchdog_enabled: bool
    channels: list[ChannelConfig]
    engineering_channel_id: str | None
    engineering_mention: str | None

    # Models
    default_model: RoleModel
    role_models: dict[str, RoleModel]

    # Approvals
    approver_user_id: str
    approver_mention: str
    approver_ldaps: tuple[str, ...]

    # Repos for coding agents
    product_repo: Path
    product_branch: str
    product_web_url: str
    support_repo: Path
    support_branch: str

    # Jira / GitLab
    jira_email: str | None
    jira_api_token: str | None
    gitlab_token: str | None
    # marketplace Solutions Marketplace. Two distinct credentials, both optional:
    # the general key works the legacy /api/solutions routes (admin-style, needs
    # x-remote-user); the service key works the ThreadHarbor-only
    # /api/integrations/product/solutions namespace and must be
    # provisioned server-side first. ThreadHarbor uses either for READS ONLY — writes
    # are blocked by privacy.marketplace_mutation.
    marketplace_base_url: str
    marketplace_api_key: str | None
    marketplace_service_api_key: str | None
    # Epic parent auto-set on ThreadHarbor-created Bug tickets (empty = feature off).
    jira_support_epic: str
    # Label added to the ticket when a build publishes (MR + green pipeline).
    jira_completed_label: str

    # Limits
    max_file_bytes: int
    max_turns: int
    coding_max_turns: int
    bootstrap_window_seconds: int
    file_reply_visibility_timeout_seconds: int
    cli_run_timeout_seconds: int
    # Coding jobs (debugging/self_improvement) on the codex backend orchestrate
    # a whole plan→review→implement→review→MR pipeline in one run, far longer
    # than the conversational cli_run_timeout. claude-cli coding is bounded by
    # coding_max_turns instead (no wall clock); codex has no turn cap, so it
    # needs this larger wall-clock bound.
    coding_cli_run_timeout_seconds: int
    tool_call_timeout_seconds: int

    # Trust
    allowed_app_ids: frozenset[str]
    allowed_bot_ids: frozenset[str]

    # Local knowledge-search bridge used by the optional research adapter.
    mcp_bridge_url: str = "http://127.0.0.1:8765"

    # Optional streamable-HTTP MCP bridge: the deployment's skill
    # discovery + tool execution surface (find_relevant_skills, load_skills,
    # load_skill_resource, find_relevant_tools, call_bridge_tool), running
    # under the configured integration identity. Exposed to selected agent sessions as a
    # second MCP server ("integration") via threadharbor.bridge_proxy. Public-facing
    # roles process arbitrary user text, so an injection must never reach identity-bearing tools.
    # Disabled unless token_file is set and exists.
    integration_bridge_url: str = "http://127.0.0.1:8891/mcp"
    integration_bridge_token_file: str = ""
    integration_bridge_roles: tuple[str, ...] = ()

    # Release-notes drafts: any of these may approve/reject/request edits
    # (falls back to approver_user_id when unset).
    release_approver_ids: tuple[str, ...] = ()

    # Group DMs (MPIMs): ThreadHarbor participates only when one of these users is a
    # member ([slack] mpim_sponsor_user_ids; empty = the operator set).
    mpim_sponsor_user_ids: tuple[str, ...] = ()

    # Release-notes announcers ([[release_notes]] entries in threadharbor.toml)
    release_notes: tuple[ReleaseNotesRule, ...] = ()
    scheduled_tasks: tuple[ScheduledTask, ...] = ()
    # Multi-repo registry ([[repositories]] entries). The product repo is
    # synthesized as the first entry from [repos], so this is always non-empty.
    repositories: tuple[RepositoryConfig, ...] = ()

    # Optional pricing overrides/extensions for the methodology report
    # ([model_pricing] in threadharbor.toml: model = [input_usd_per_mtok, output_usd_per_mtok])
    model_pricing: dict[str, tuple[float, float]] = field(default_factory=dict)

    # Paths
    config_path: Path = DEFAULT_CONFIG_PATH
    local_dir: Path = PROJECT_ROOT / ".local"
    assets_dir: Path = PROJECT_ROOT / "assets"
    skills_dir: Path = PROJECT_ROOT / "skills"
    state_db: Path = field(default_factory=lambda: PROJECT_ROOT / ".local" / "threadharbor.sqlite")
    sessions_db: Path = field(default_factory=lambda: PROJECT_ROOT / ".local" / "threadharbor-sessions.sqlite")
    files_dir: Path = field(default_factory=lambda: PROJECT_ROOT / ".local" / "slack-files")
    debug_logs_dir: Path = field(default_factory=lambda: PROJECT_ROOT / ".local" / "debug-logs")
    jira_debug_logs_dir: Path = field(default_factory=lambda: PROJECT_ROOT / ".local" / "jira-debug-logs")
    worktrees_dir: Path = field(default_factory=lambda: PROJECT_ROOT / ".local" / "worktrees")

    @classmethod
    def load(
        cls,
        config_path: Path | None = None,
        env: dict[str, str] | None = None,
    ) -> "Config":
        env = dict(os.environ if env is None else env)
        selected_path = config_path
        if selected_path is None:
            selected_path = env.get("THREADHARBOR_CONFIG", "").strip() or DEFAULT_CONFIG_PATH
        path = Path(selected_path).expanduser()
        if config_path is None and not path.is_absolute():
            path = PROJECT_ROOT / path
        if not path.is_file():
            raise ConfigError(f"Missing config file: {path}")
        with path.open("rb") as handle:
            raw = tomllib.load(handle)

        slack = raw.get("slack", {})
        bot_token = env.get("SLACK_BOT_TOKEN", "").strip()
        if not bot_token:
            raise ConfigError("SLACK_BOT_TOKEN is required (set it in .env)")
        app_token = env.get("SLACK_APP_TOKEN", "").strip() or None

        channels = [
            ChannelConfig(
                id=str(item.get("id", "")).strip(),
                name=str(item.get("name", "")).strip(),
                triage=str(item.get("triage", "always")).strip(),
                profile=str(item.get("profile", "integration")).strip() or "integration",
                first_agent=str(
                    item.get(
                        "first_agent",
                        ROLE_ASSISTANT
                        if str(item.get("profile", "integration")).strip() == "generic"
                        else ROLE_RECEPTIONIST,
                    )
                ).strip(),
                product_branch=str(item.get("product_branch", "")).strip(),
                also_port_to=tuple(
                    str(branch).strip() for branch in item.get("also_port_to", [])
                    if str(branch).strip()
                ),
                skills=tuple(
                    str(skill).strip() for skill in item.get("skills", [])
                    if str(skill).strip()
                ),
                greet_new_members=str(item.get("greet_new_members", "")).strip(),
                rule_owner_ids=tuple(
                    str(user).strip() for user in item.get("rule_owner_ids", [])
                    if str(user).strip()
                ),
                triggers=tuple(
                    ChannelTrigger(
                        pattern=str(trigger.get("pattern", "")).strip(),
                        allow_bot_authors=bool(trigger.get("allow_bot_authors", True)),
                        author_app_ids=tuple(
                            str(app).strip() for app in trigger.get("author_app_ids", [])
                            if str(app).strip()
                        ),
                    )
                    for trigger in item.get("triggers", [])
                    if str(trigger.get("pattern", "")).strip()
                ),
            )
            for item in raw.get("channels", [])
        ]
        # Entries with a name but no id are PENDING: private channels ThreadHarbor
        # hasn't been invited to yet — they bind by name at bot-join/catch-up.
        channels = [channel for channel in channels if channel.id or channel.name]
        if not any(channel.id for channel in channels):
            raise ConfigError("config/threadharbor.toml must define at least one [[channels]] entry")
        for channel in channels:
            if channel.triage not in {"always", "agentic"}:
                raise ConfigError(f"channel {channel.id}: triage must be 'always' or 'agentic'")

        models_raw = dict(raw.get("models", {}))
        default_model = models_raw.pop("default", "gpt-5.2")
        if not isinstance(default_model, str):
            raise ConfigError("[models].default must be a string model name")
        role_models: dict[str, RoleModel] = {}
        for role, value in models_raw.items():
            if isinstance(value, str):
                role_models[role] = RoleModel(model=value)
            elif isinstance(value, dict):
                model = str(value.get("model", "")).strip()
                if not model:
                    raise ConfigError(f"[models.{role}] must set model")
                effort = value.get("reasoning_effort")
                role_models[role] = RoleModel(
                    model=model,
                    reasoning_effort=str(effort).strip() if effort else None,
                )
            else:
                raise ConfigError(f"[models.{role}] must be a string or table")

        approvals = raw.get("approvals", {})
        repos = raw.get("repos", {})
        limits = raw.get("limits", {})
        trust = raw.get("trust", {})
        jira_tbl = raw.get("jira", {})
        raw_sched = raw.get("scheduled_tasks", [])
        # Kill switch (also keeps the test suite deterministic: an armed
        # scheduler makes any catch_up-driven test wall-clock-dependent
        # inside the late-fire grace window). Also gates the reaction
        # reconciler, another catch_up-armed background loop.
        background_disabled = (
            env.get("THREADHARBOR_DISABLE_SCHEDULED_TASKS", "").strip().lower()
            in ("1", "true", "yes")
        )
        if background_disabled:
            raw_sched = []
        if isinstance(raw_sched, dict):
            raw_sched = [raw_sched]
        scheduled_tasks = tuple(
            ScheduledTask(
                name=str(entry.get("name", "")).strip(),
                kind=str(entry.get("kind", "")).strip(),
                channel_id=str(entry.get("channel_id", "")).strip(),
                hour=int(entry.get("hour", 0)),
                minute=int(entry.get("minute", 0)),
                tz=str(entry.get("tz", "America/New_York")).strip() or "America/New_York",
                grace_hours=int(entry.get("grace_hours", 8)),
                enabled=bool(entry.get("enabled", True)),
            )
            for entry in raw_sched
            if isinstance(entry, dict)
        )
        for task in scheduled_tasks:
            if task.enabled and not (task.name and task.kind and task.channel_id):
                raise ConfigError("[[scheduled_tasks]] entries need name, kind, and channel_id")
        raw_release = raw.get("release_notes", [])
        if isinstance(raw_release, dict):  # tolerate a single [release_notes] table
            raw_release = [raw_release]
        release_rules = tuple(
            ReleaseNotesRule(
                branch=str(entry.get("branch", "")).strip(),
                jobs=tuple(
                    str(j).strip() for j in entry.get("jobs", []) if str(j).strip()
                ),
                channel_id=str(entry.get("channel_id", "")).strip(),
                poll_seconds=int(entry.get("poll_seconds", 180)),
                enabled=bool(entry.get("enabled", True)),
                label=str(entry.get("label", "Beta")).strip() or "Beta",
            )
            for entry in raw_release
            if isinstance(entry, dict)
        )
        for rule in release_rules:
            if rule.enabled and not (rule.branch and rule.jobs and rule.channel_id):
                raise ConfigError(
                    "[[release_notes]] entries need branch, jobs, and channel_id"
                )

        # Multi-repo registry. The product repo ([repos]) is ALWAYS the first
        # entry, so integration behavior is unchanged when no [[repositories]] are
        # configured. Additional entries are foreign repos ThreadHarbor may work in
        # for operator-commissioned builds only. Static config: nothing here
        # is mutable at runtime.
        product_repo_path = Path(str(repos.get("product_path", ""))).expanduser()
        workspace_root = Path(env.get("HOME", str(Path.home()))).expanduser() / "threadharbor-workspace"
        repositories: list[RepositoryConfig] = [
            RepositoryConfig(
                name=str(repos.get("product_name", "")).strip() or (product_repo_path.name or "product"),
                git_url=str(repos.get("product_git_url", "")).strip(),
                default_branch=str(repos.get("product_branch", "main")).strip() or "main",
                path=product_repo_path,
                web_url=str(repos.get("product_web_url", "")).strip(),
                skills_repos=tuple(
                    str(u).strip() for u in repos.get("product_skills_repos", []) if str(u).strip()
                ),
                is_product=True,
            )
        ]
        raw_repos = raw.get("repositories", [])
        if isinstance(raw_repos, dict):  # tolerate a single [repositories] table
            raw_repos = [raw_repos]
        for entry in raw_repos:
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("name", "")).strip()
            git_url = str(entry.get("git_url", "")).strip()
            if not (name and git_url):
                raise ConfigError("[[repositories]] entries need name and git_url")
            path_val = str(entry.get("path", "")).strip()
            path = Path(path_val).expanduser() if path_val else (workspace_root / name)
            repositories.append(RepositoryConfig(
                name=name,
                git_url=git_url,
                default_branch=str(entry.get("default_branch", "main")).strip() or "main",
                path=path,
                web_url=str(entry.get("web_url", "")).strip(),
                skills_repos=tuple(
                    str(u).strip() for u in entry.get("skills_repos", []) if str(u).strip()
                ),
                is_product=False,
            ))
        seen_names: set[str] = set()
        for repo_cfg in repositories:
            if repo_cfg.name in seen_names:
                raise ConfigError(f"duplicate repository name in registry: {repo_cfg.name}")
            seen_names.add(repo_cfg.name)

        engineering_channel_id = str(slack.get("engineering_channel_id", "")).strip() or None
        engineering_mention = str(slack.get("engineering_mention", "")).strip() or None
        # Env overrides preserved from the legacy setup so existing .env files work.
        engineering_channel_id = env.get("SUPPORT_ENGINEERING_CHANNEL_ID", "").strip() or engineering_channel_id
        engineering_mention = env.get("SUPPORT_ENGINEERING_MENTION", "").strip() or engineering_mention
        if engineering_channel_id and engineering_channel_id.startswith("C..."):
            engineering_channel_id = None

        jira_email = (
            env.get("JIRA_EMAIL", "").strip()
            or env.get("JIRA_ATTACHMENT_EMAIL", "").strip()
            or None
        )
        jira_api_token = (
            env.get("JIRA_API_TOKEN", "").strip()
            or env.get("JIRA_ATTACHMENT_API_TOKEN", "").strip()
            or None
        )

        return cls(
            slack_bot_token=bot_token,
            slack_app_token=app_token,
            workspace_url=str(slack.get("workspace_url", "https://example.slack.com")).rstrip("/"),
            help_channel_id=str(slack.get("help_channel_id", channels[0].id)),
            help_channel_name=str(slack.get("help_channel_name", channels[0].name)),
            auto_echo_reactions=tuple(
                str(x).strip().strip(":") for x in slack.get("auto_echo_reactions", ["threadharbor_ack"]) if str(x).strip()
            ),
            # Streaming is opt-in since 2026-08-14: the draft/post race left
            # duplicate replies and "(edited)" stamps (operator: turn it off).
            reply_streaming_enabled=bool(slack.get("reply_streaming_enabled", False)),
            mpim_sponsor_user_ids=tuple(
                str(v).strip() for v in slack.get("mpim_sponsor_user_ids", []) if str(v).strip()
            ),
            reaction_reconcile_enabled=(
                not background_disabled
                and bool(slack.get("reaction_reconcile_enabled", True))
            ),
            reaction_reconcile_interval_seconds=float(
                slack.get("reaction_reconcile_interval_seconds", 90.0)
            ),
            reaction_reconcile_window_seconds=float(
                slack.get("reaction_reconcile_window_seconds", 43200.0)
            ),
            reaction_reconcile_max_threads=int(
                slack.get("reaction_reconcile_max_threads", 30)
            ),
            reaction_reconcile_pace_seconds=float(
                slack.get("reaction_reconcile_pace_seconds", 2.0)
            ),
            run_watchdog_enabled=(
                not background_disabled
                and bool(limits.get("run_watchdog_enabled", True))
            ),
            run_watchdog_interval_seconds=float(
                limits.get("run_watchdog_interval_seconds", 300.0)
            ),
            run_watchdog_alert_after_seconds=float(
                limits.get("run_watchdog_alert_after_seconds", 18000.0)
            ),
            sleep_gap_watchdog_enabled=(
                not background_disabled
                and bool(limits.get("sleep_gap_watchdog_enabled", True))
            ),
            channels=channels,
            engineering_channel_id=engineering_channel_id,
            engineering_mention=engineering_mention,
            default_model=RoleModel(model=default_model),
            role_models=role_models,
            approver_user_id=str(approvals.get("approver_user_id", "")).strip(),
            approver_mention=str(approvals.get("approver_mention", "")).strip(),
            approver_ldaps=tuple(str(v).strip().lower() for v in approvals.get("approver_ldaps", []) if str(v).strip()),
            release_approver_ids=tuple(
                str(v).strip() for v in approvals.get("release_approver_user_ids", []) if str(v).strip()
            )
            or ((str(approvals.get("approver_user_id", "")).strip(),) if str(approvals.get("approver_user_id", "")).strip() else ()),
            product_repo=Path(str(repos.get("product_path", ""))).expanduser(),
            product_branch=str(repos.get("product_branch", "main")),
            product_web_url=str(repos.get("product_web_url", "")),
            repositories=tuple(repositories),
            support_repo=Path(str(repos.get("support_path", PROJECT_ROOT))).expanduser(),
            support_branch=str(repos.get("support_branch", "main")),
            jira_email=jira_email,
            jira_api_token=jira_api_token,
            gitlab_token=env.get("GITLAB_PUSH_TOKEN", "").strip() or None,
            marketplace_base_url=(
                env.get("AI_MARKETPLACE_BASE_URL", "").strip()
                or "https://example.invalid"
            ),
            marketplace_api_key=env.get("AI_MARKETPLACE_API_KEY", "").strip() or None,
            marketplace_service_api_key=(
                env.get("AI_MARKETPLACE_SERVICE_API_KEY", "").strip() or None
            ),
            jira_support_epic=str(jira_tbl.get("support_epic", "")).strip(),
            jira_completed_label=str(jira_tbl.get("completed_label", "")).strip(),
            max_file_bytes=int(limits.get("max_file_bytes", 104857600)),
            max_turns=int(limits.get("max_turns", 40)),
            coding_max_turns=int(limits.get("coding_max_turns", 200)),
            bootstrap_window_seconds=int(limits.get("bootstrap_window_seconds", 0)),
            file_reply_visibility_timeout_seconds=int(limits.get("file_reply_visibility_timeout_seconds", 20)),
            cli_run_timeout_seconds=int(limits.get("cli_run_timeout_seconds", 1800)),
            coding_cli_run_timeout_seconds=int(
                limits.get("coding_cli_run_timeout_seconds", 14400)
            ),
            tool_call_timeout_seconds=int(limits.get("tool_call_timeout_seconds", 2700)),
            allowed_app_ids=frozenset(str(v).strip() for v in trust.get("allowed_app_ids", []) if str(v).strip()),
            allowed_bot_ids=frozenset(str(v).strip() for v in trust.get("allowed_bot_ids", []) if str(v).strip()),
            model_pricing={
                str(name): (float(pair[0]), float(pair[1]))
                for name, pair in raw.get("model_pricing", {}).items()
                if isinstance(pair, (list, tuple)) and len(pair) == 2
            },
            mcp_bridge_url=(
                env.get("INTEGRATION_MCP_BRIDGE_URL", "").strip()
                or str(raw.get("mcp_bridge", {}).get("url", "")).strip()
                or "http://127.0.0.1:8765"
            ),
            integration_bridge_url=(
                env.get("INTEGRATION_BRIDGE_URL", "").strip()
                or str(raw.get("integration_bridge", {}).get("url", "")).strip()
                or "http://127.0.0.1:8891/mcp"
            ),
            integration_bridge_token_file=(
                env.get("INTEGRATION_BRIDGE_TOKEN_FILE", "").strip()
                or env.get("INTEGRATION_MCP_BRIDGE_TOKEN_FILE", "").strip()
                or str(raw.get("integration_bridge", {}).get("token_file", "")).strip()
            ),
            integration_bridge_roles=tuple(
                str(r).strip() for r in raw.get("integration_bridge", {}).get(
                    "roles", [ROLE_DEBUGGING, ROLE_ENGINEERING, ROLE_SELF_IMPROVEMENT]
                ) if str(r).strip()
            ),
            release_notes=release_rules,
            scheduled_tasks=scheduled_tasks,
            config_path=path,
        )

    # -- lookups ------------------------------------------------------------

    def channel(self, channel_id: str) -> ChannelConfig | None:
        if not channel_id:
            return None  # pending entries have id="" and must never match here
        for channel in self.channels:
            if channel.id == channel_id:
                return channel
        return None

    def is_tracked_channel(self, channel_id: str) -> bool:
        return self.channel(channel_id) is not None

    def is_engineering_channel(self, channel_id: str) -> bool:
        return bool(self.engineering_channel_id) and channel_id == self.engineering_channel_id

    def is_generic_channel(self, channel_id: str) -> bool:
        tracked = self.channel(channel_id)
        return tracked is not None and tracked.profile == "generic"

    def unbound_channels(self) -> dict[str, "ChannelConfig"]:
        """Pending [[channels]] entries (name set, id empty), keyed by name.

        Private channels can't be resolved until ThreadHarbor is invited; these bind
        by name at bot-join or catch-up (IntakeService._bind_pending_channel).
        """
        return {c.name: c for c in self.channels if c.name and not c.id}

    def operator_ids(self) -> frozenset[str]:
        """Users who may steer/commission ThreadHarbor by DM (the maintainer, the co-maintainer, ...)."""
        ids = set(self.release_approver_ids)
        if self.approver_user_id:
            ids.add(self.approver_user_id)
        return frozenset(ids)

    def group_dm_sponsor_ids(self) -> frozenset[str]:
        """Members whose presence lets ThreadHarbor participate in a group DM.

        ThreadHarbor responds in a group DM only when at least one sponsor is in it
        (the maintainer's spec, 2026-08-12: "any group messages where the co-maintainer or I are
        members"). Empty config falls back to the operator set.
        """
        if self.mpim_sponsor_user_ids:
            return frozenset(self.mpim_sponsor_user_ids)
        return self.operator_ids()

    def is_operator(self, user_id: str | None) -> bool:
        return bool(user_id) and user_id in self.operator_ids()

    def integration_bridge_for_role(self, role: str) -> dict[str, str] | None:
        """MCP-proxy env for a role's session, or None when not granted.

        Granted only to the configured internal roles AND only when the token
        file is actually present — a missing file means the app (which mints
        the token) isn't set up, and a session with a broken MCP server wastes
        every run's first turns on connect errors.
        """
        if role not in self.integration_bridge_roles:
            return None
        token_file = self.integration_bridge_token_file
        if not token_file or not Path(token_file).expanduser().is_file():
            return None
        return {
            "INTEGRATION_BRIDGE_URL": self.integration_bridge_url,
            "INTEGRATION_BRIDGE_TOKEN_FILE": str(Path(token_file).expanduser()),
        }

    def register_channel(self, entry: "ChannelConfig") -> bool:
        """Register a runtime-onboarded channel; False if the id is known.

        Dynamic channels come from the operator-DM onboarding flow
        (threadharbor/channelsetup.py) and live in the DB, not the toml — a
        checked-in entry with the same id always wins."""
        if any(channel.id == entry.id for channel in self.channels if channel.id):
            return False
        self.channels.append(entry)
        return True

    @staticmethod
    def is_dm_channel(channel_id: str) -> bool:
        """Slack 1:1 IM channel ids start with 'D'. An operator DM conversation
        is private: its investigation stays in the DM, never the eng channel."""
        return bool(channel_id) and channel_id.startswith("D")

    def branch_policy_for(self, channel_id: str) -> tuple[str, tuple[str, ...]]:
        """(base branch, port branches) for fixes originating in a channel."""
        channel = self.channel(channel_id)
        if channel is None:
            return self.product_branch, ()
        return channel.product_branch or self.product_branch, channel.also_port_to

    def product_repository(self) -> RepositoryConfig:
        """The product repo entry (always the first registry entry)."""
        return self.repositories[0]

    def repository(self, ref: str) -> RepositoryConfig | None:
        """Resolve a repository by registry name or git URL. None if unknown —
        the registry is static, so an unknown ref is never auto-added."""
        ref = (ref or "").strip()
        if not ref:
            return None
        for repo_cfg in self.repositories:
            if repo_cfg.name == ref or (repo_cfg.git_url and repo_cfg.git_url == ref):
                return repo_cfg
        return None

    def repository_for_path(self, path: Path) -> RepositoryConfig | None:
        """The registry entry whose checkout contains `path` (e.g. a worktree
        is under a repo's parent). Used to resolve which GitLab project a
        run's worktree belongs to. None if no entry matches."""
        try:
            resolved = Path(path).resolve()
        except (OSError, RuntimeError):
            return None
        best: RepositoryConfig | None = None
        for repo_cfg in self.repositories:
            try:
                repo_resolved = repo_cfg.path.resolve()
            except (OSError, RuntimeError):
                continue
            if resolved == repo_resolved or repo_resolved in resolved.parents:
                # Prefer the deepest match (longest path) for nested layouts.
                if best is None or len(str(repo_cfg.path)) > len(str(best.path)):
                    best = repo_cfg
        return best

    def model_for(self, role: str) -> RoleModel:
        """Effective model for a role: [models.<role>] override in threadharbor.toml,
        else the agent's own agent.toml default, else [models].default."""
        override = self.role_models.get(role)
        if override is not None:
            return override
        from .agentspec import load_agent_specs

        spec = load_agent_specs().get(role)
        if spec is not None and spec.model is not None:
            return spec.model
        return self.default_model

    def model_slots(self) -> tuple[str, ...]:
        """All configurable model slots: known roles, agents.d entries, consult slots."""
        from .agentspec import load_agent_specs

        names = [*ALL_ROLES]
        for name in load_agent_specs():
            if name not in names:
                names.append(name)
        for slot in (SLOT_CONSULT_CODEX, SLOT_CONSULT_CLAUDE):
            if slot not in names:
                names.append(slot)
        return tuple(names)

    def ensure_local_dirs(self) -> None:
        for directory in (
            self.local_dir,
            self.files_dir,
            self.debug_logs_dir,
            self.jira_debug_logs_dir,
            self.worktrees_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)
