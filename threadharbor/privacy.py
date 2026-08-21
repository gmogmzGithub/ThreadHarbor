from __future__ import annotations

import re
import shlex
from pathlib import Path, PurePosixPath

PROJECT_ROOT = Path(__file__).resolve().parent.parent
PUBLIC_UPLOAD_ROOT = (PROJECT_ROOT / "assets").resolve()


class PrivacyError(RuntimeError):
    def __init__(self, message: str, *, code: str | None = None, details: dict | None = None):
        super().__init__(message)
        self.code = code
        self.details = details or {}


CRITICAL_PRIVACY_BOUNDARY = """## Critical Privacy Boundary

Use local files, debug bundles, configured external-system data, and integration MCP tools only for the specific task in this prompt. Do not inspect unrelated DMs, private channels, local files, tickets, documents, or MCP data.

Never publish secrets, tokens, credentials, OAuth data, private key material, DM contents, unrelated private-channel contents, raw debug-log payloads, local filesystem paths, private document contents, or unrelated personal data to Slack, Jira, GitLab, merge requests, or Codex final replies.

Published output must be minimal, task-relevant, and redacted. Summarize sensitive evidence at a high level and route only user-safe text to user Slack threads. Engineering summaries may include technical conclusions and MR links, but not secrets or unrelated private content."""

UNSAFE_PUBLIC_TEXT_PATTERNS = (
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"), "slack_token"),
    (re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{16,}", re.IGNORECASE), "bearer_token"),
    (re.compile(r"\bBasic\s+[A-Za-z0-9+/=]{16,}", re.IGNORECASE), "basic_auth"),
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"), "private_key"),
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), "aws_key"),
    (re.compile(r"\b[A-Z][A-Z0-9_]*(?:TOKEN|SECRET|PASSWORD|KEY)\s*[:=]"), "secret_env_assignment"),
    (re.compile(r"\b(?:access|refresh|id|oauth)_token\s*[:=]", re.IGNORECASE), "oauth_token_value"),
    (re.compile(r"\bclient_secret\s*[:=]", re.IGNORECASE), "oauth_client_secret"),
    (re.compile(r"(^|[^\w.-])\.env([^\w.-]|$)"), "env_file_reference"),
    (re.compile(r"/Users/[^\s>]+"), "local_user_path"),
    (re.compile(r"(?:^|[\s\"'])/(?:tmp|var/folders|private/var)/[^\s>]+"), "local_temp_path"),
    (re.compile(r"(?:^|[\s\"'])\.local/(?:debug-logs|slack-files|jira-debug-logs)/[^\s>]+"), "local_router_path"),
    (re.compile(r"https?://[^/\s>]*slack[^/\s>]*/archives/D[A-Z0-9]+/p\d+", re.IGNORECASE), "slack_dm_permalink"),
)


# The local integration MCP bridge fronts configured external services under the
# deployment's integration identity, with no auth from localhost. Agent shells
# and fetches must never reach it (registered tools carry their own clamps).
BRIDGE_ACCESS_PATTERNS = (
    # Common local gateway ports are blocked. Sanctioned access is ONLY via the
    # per-role "integration" MCP server
    # (threadharbor.bridge_proxy); raw shell/fetch access stays blocked for everyone.
    re.compile(r"(?:127\.0\.0\.1|localhost|0\.0\.0\.0|\[::1\])\s*:\s*(?:8765|8766|8890|8891|3834|3838)", re.IGNORECASE),
    re.compile(r"\bmcpo(?:-[a-z0-9_-]+)?\s*:\s*(?:80|3834|8000|81\d\d)\b", re.IGNORECASE),
    re.compile(r"https?://[^\s\"']*\bmcpo\b", re.IGNORECASE),
)


def bridge_access_violation(text: str) -> bool:
    """True when a command/url tries to reach the local integration MCP bridge."""
    return any(pattern.search(text or "") for pattern in BRIDGE_ACCESS_PATTERNS)


# A deployment's live desktop-app data. Evidence comes from a supplied bundle,
# never from a running personal profile.
LIVE_APP_DATA_MARKERS = (
    "Application Support/threadharbor",
    "Caches/threadharbor",
)

# Executables that start the desktop app or one of its long-lived services.
# Matched at COMMAND POSITION only, so reading/grepping these names is fine.
_APP_LAUNCH_BINARIES = frozenset(
    {"electron", "mcp-server", "screencapture", "osascript", "open"}
)
_NODE_RUNNERS = frozenset({"npm", "yarn", "pnpm", "npx", "bun"})
# Package scripts that boot the app rather than build or test it.
_APP_LAUNCH_SCRIPTS = frozenset({"start", "dev", "serve", "electron", "electron:dev"})
_SEGMENT_SPLIT = re.compile(r"\|\||&&|[;|\n]")
_ENV_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


# Whole-machine scans: minutes of wall clock, traversal of the operator's
# personal files, and no payoff — attachments and bundles already arrive with
# their paths. Matched at command position like the other guards.
_SCAN_BINARIES = frozenset({"find", "mdfind", "locate", "fd", "ripgrep"})
_BROAD_SCAN_ROOTS = ("/", "/Users", "/Users/", "~", "~/", "$HOME", "/System", "/Volumes", "/private")


def _command_segments(command: str):
    """Yield `(head, tokens)` for each command position in a shell string.

    Shared by the guards below so a tokenizing gap fixed in one cannot leave
    the other bypassable: segments split on shell separators, leading `NAME=`
    env assignments are dropped, and `head` is the bare lowercased binary name.
    """
    for segment in _SEGMENT_SPLIT.split(command or ""):
        try:
            tokens = shlex.split(segment)
        except ValueError:  # unbalanced quotes: fall back to whitespace
            tokens = segment.split()
        while tokens and _ENV_ASSIGNMENT.match(tokens[0]):
            tokens.pop(0)
        if not tokens:
            continue
        yield PurePosixPath(tokens[0]).name.lower(), tokens


def whole_filesystem_scan(command: str) -> str | None:
    """Reason why `command` scans the whole machine, else None.

    A support run looking for a Slack screenshot ran `find / -iname ...`, hung
    ~15 minutes and died without answering the reporter (run 1982, 2026-07-28).
    Attachments come with their paths now; nothing needs a disk-wide sweep.
    """
    for head, tokens in _command_segments(command):
        if head not in _SCAN_BINARIES:
            continue
        if head in ("mdfind", "locate"):
            return f"`{head}` queries a machine-wide index"
        for arg in tokens[1:]:
            if arg.startswith("-"):
                continue
            if arg in _BROAD_SCAN_ROOTS or arg.rstrip("/") in ("", "/Users", "~", "$HOME"):
                return f"`{head} {arg}` walks the entire machine"
            break  # only the first path operand decides
    return None


# The AI Marketplace holds other people's published agents and skills. A write
# there is not a local experiment: it can rewrite or soft-delete a listing
# someone's team depends on, and on the legacy /api/solutions route a delete has
# no restore at all. the maintainer's rule (2026-07-29): reads are fine, mutations are a
# LAST RESORT after guidance has been tried and failed, done carefully — which
# means with a human who owns the listing agreeing to it, not by an agent that
# has decided it knows best mid-run. Reads stay wide open, including the
# POST-based search endpoint.
_MARKETPLACE_ENDPOINT = re.compile(
    r"solutionsapi[\w.-]*|/api/solutions\b|/api/integrations/product/solutions\b",
    re.IGNORECASE,
)
_MARKETPLACE_SEARCH_PATH = re.compile(r"/api/solutions/search\b", re.IGNORECASE)
_EXPLICIT_METHOD = re.compile(
    r"(?:-X|--request)\s*=?\s*['\"]?(GET|POST|PUT|PATCH|DELETE)['\"]?", re.IGNORECASE
)
_SENDS_BODY = re.compile(r"(?:^|\s)(?:-d|--data|--data-raw|--data-binary|--json|-T|--upload-file)\b")
_MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def marketplace_mutation(command: str) -> str | None:
    """Reason why `command` would WRITE to the AI Marketplace, else None.

    Search is a POST, so the method alone cannot decide: a POST to
    /api/solutions/search is a read and stays allowed. Anything else that names
    a marketplace endpoint with a mutating verb — or sends a body without an
    explicit method, which curl turns into a POST — is a write.
    """
    text = command or ""
    if not _MARKETPLACE_ENDPOINT.search(text):
        return None
    methods = {m.group(1).upper() for m in _EXPLICIT_METHOD.finditer(text)}
    mutating = methods & _MUTATING_METHODS
    if not mutating and not methods and _SENDS_BODY.search(text):
        mutating = {"POST"}  # curl defaults to POST when a body is supplied
    if not mutating:
        return None
    if mutating == {"POST"} and _MARKETPLACE_SEARCH_PATH.search(text):
        return None  # the search endpoint is a read
    verb = sorted(mutating)[0]
    return (
        f"`{verb}` against the AI Marketplace would modify a published listing"
    )


def desktop_app_launch(command: str) -> str | None:
    """Reason why `command` would boot the product GUI/services, else None.

    A debugging build once repeatedly launched the worktree-built Electron app
    for "visual probes" (2026-07-25). Each launch prompted macOS for keychain
    access until the operator was flooded with dialogs, and it ran with
    --user-data-dir pointed at his LIVE profile and host-mcp auth registry — a
    throwaway dev build reading and writing his real app data, during an
    investigation into database corruption. Agents investigate from static
    evidence; a runtime repro is a human's call on a human's machine.
    """
    text = command or ""
    for marker in LIVE_APP_DATA_MARKERS:
        if marker in text:
            return (
                f"it touches the operator's live app data ({marker}) — evidence comes "
                "from the shared debug bundle, never from his running installation"
            )
    for head, tokens in _command_segments(text):
        if head in _APP_LAUNCH_BINARIES:
            return f"`{head}` starts the desktop app or one of its services"
        if head in _NODE_RUNNERS:
            rest = [PurePosixPath(t).name.lower() for t in tokens[1:] if not t.startswith("-")]
            if rest and rest[0] == "run":
                rest = rest[1:]
            if rest and rest[0] in _APP_LAUNCH_SCRIPTS:
                return f"`{head} {rest[0]}` boots the app rather than building or testing it"
    return None


def critical_privacy_boundary() -> str:
    return CRITICAL_PRIVACY_BOUNDARY


# The single worst thing ThreadHarbor can tell a user. That directory holds their whole
# chat history (state.sqlite), every MCP server they configured
# (integration-config/, bridge-settings.json) and their rotated backups, and the
# installer preserves and migrates it — so destroying it is never a step, only a
# loss. It has been said on 2026-07-28 (five threads, one reassuring the user it
# held "none of your data") and again on 2026-07-29 (five more, one reasoning
# "that folder is empty, so nothing is lost"). Prose rules did not hold: each
# time the model found a reason its situation was the exception. So the outbound
# path refuses to carry it at all.
MANAGED_DIR_TOKEN = re.compile(r"threadharbor-managed", re.IGNORECASE)
_DESTRUCTIVE_VERB = re.compile(
    r"\b(trash|delete|deleting|remove|removing|rm|move|moving|rename|renaming|wipe|clear|drag)\b",
    re.IGNORECASE,
)
# Cues that the sentence is protecting the folder rather than destroying it:
# corrections, apologies, and recovery instructions must all still be sendable.
_PROTECTIVE_CUE = re.compile(
    r"\b(do ?n[o']?t|never|no need|not necessary|leave|keep|preserv\w*|"
    r"put ?back|restore\w*|recover\w*|back to|out of the trash|"
    r"should ?n[o']?t|was wrong|mistake|apolog\w*|instead of|rather than|untouched|"
    r"alone|in place|as ?is|migrat\w*|carries it over)\b",
    re.IGNORECASE,
)
_CLAUSE_SPLIT = re.compile(r"(?:[.!?\n•]|\bthen\b|;)+")


def managed_dir_destruction(text: str) -> str:
    """The offending clause if `text` tells a user to destroy the managed dir.

    Clause-scoped so a correction ("don't delete it", "put it back") passes
    while an instruction ("delete ~/threadharbor-workspace/threadharbor-managed") cannot.
    Ambiguity resolves toward blocking: a rejected message costs one retry, a
    sent one costs somebody their history.
    """
    for clause in _CLAUSE_SPLIT.split(text or ""):
        if not MANAGED_DIR_TOKEN.search(clause):
            continue
        if _DESTRUCTIVE_VERB.search(clause) and not _PROTECTIVE_CUE.search(clause):
            return " ".join(clause.split())[:200]
    return ""


# the maintainer's hard rule, 2026-07-28: "ThreadHarbor needs to not ever lie about recording
# guidance or self improving." He had asked ThreadHarbor to record a ruling; it replied
# "Recorded — now my standard guidance" having written only a 10-slot note that
# evicted within hours, and five days later two users got the improvised wrong
# answer that ruling existed to prevent. On 2026-07-30 he asked again, warning he
# had been lied to before. That run did it correctly — but the rule was still
# only prose, and prose lost twice on the managed folder before a mechanical
# block held. So a claim of having recorded something is now checkable: it may
# only be posted by a run that actually called record_standing_guidance.
_RECORDED_CLAIM_RE = re.compile(
    r"knowledge base (?:is |has been |was |now )?updated"
    r"|updat\w+ my (?:internal )?knowledge base"
    r"|(?:I(?:'ve| have) )?recorded (?:this|that|it|your)"
    # The verbatim phrase from the 2026-07-28 incident, where "Recorded —" led a
    # message. Excludes "recorded in/at/on/by the log", which describes a log
    # line rather than claiming a memory write.
    r"|(?:^|[.!?\n]\s*|—\s*)recorded\b(?!\s+(?:in|at|on|by)\b)"
    r"|noted for next time"
    r"|(?:that|this) (?:is |'s )?(?:now )?my standard guidance"
    r"|I(?:'ll| will) remember (?:this|that)"
    r"|added (?:this|that|it) to my (?:knowledge base|guidance)"
    r"|I(?:'ve| have) (?:updated|improved) my (?:instructions|guidance)",
    re.IGNORECASE,
)


def unbacked_memory_claim(text: str) -> str:
    """The phrase in `text` that claims a durable recording, else "".

    The caller checks whether the run actually recorded anything; this only
    spots the claim.
    """
    match = _RECORDED_CLAIM_RE.search(text or "")
    return match.group(0) if match else ""


# The retired give-up template. It went out unprompted as a top-level message in
# #integration-users on 2026-07-30 — a deleted parent meant Slack dropped the
# threading and broadcast it to a channel quiet for eight days. the maintainer's ruling:
# never again, anywhere. The code path is gone; this stops it coming back, whether
# from a future template or an agent that recalls the phrasing.
_CANNED_PAUSE_APOLOGY_RE = re.compile(
    r"hit a temporary problem"
    r"|paused work on (?:this|it) for now"
    r"|give this thread a nudge"
    r"|I(?:'ll| will) pick (?:it|this) back up automatically",
    re.IGNORECASE,
)

# A Slack mention is <@U…>/<@W…> or <!subteam^S…>. Anything else in that syntax is
# a word the model wrote believing it addressed someone. Run 2199 answered an
# internal steering note with "<@supervisor> I'll broaden the plan…" in a
# reporter's public help thread — a broken mention AND a leak of the fact that
# an operator is steering it. Both are invisible to a prose rule and obvious here.
#
# SHAPE is what discriminates, not length: a real id starts with U/W/B and
# continues in upper-case alphanumerics, which no English word does — "supervisor"
# and "operator" fail on the first character, "Bob" and "Uma" on the second. Kept
# permissive on length deliberately, because a false refusal here silences a
# legitimate answer, which is worse than letting an odd-looking id through.
SLACK_MENTIONABLE_ID = re.compile(r"^[UWB][A-Z0-9]+$")
_FAKE_MENTION_RE = re.compile(r"<@(?!(?:[UWB][A-Z0-9]+))([^>]{1,40})>")

# Machinery only ever named inside a run's own harness plumbing.
_OPERATOR_CHANNEL_RE = re.compile(
    r"INTERNAL OPERATOR INSTRUCTION"
    r"|=== BUDGET CHECK ==="
    r"|\bsteering note\b"
    r"|\boperator instruction\b",
    re.IGNORECASE,
)


def canned_pause_apology(text: str) -> str:
    """The retired give-up-template phrase in `text`, else ""."""
    match = _CANNED_PAUSE_APOLOGY_RE.search(text or "")
    return match.group(0) if match else ""


def operator_channel_leak(text: str) -> str:
    """A fake mention or harness-machinery phrase in `text`, else ""."""
    match = _FAKE_MENTION_RE.search(text or "")
    if match:
        return match.group(0)
    machinery = _OPERATOR_CHANNEL_RE.search(text or "")
    return machinery.group(0) if machinery else ""


def assert_safe_public_text(text: str, *, surface: str) -> str:
    canned = canned_pause_apology(text)
    if canned:
        raise PrivacyError(
            "Refusing to post: this is the retired 'temporary problem / I'll pick it "
            "back up' template. It was sent unprompted into a quiet channel and is "
            "never to be used again, anywhere. If a run is genuinely stuck, say "
            "something true and specific for THIS thread — what you found, what you "
            "still need, or that a human is picking it up — or say nothing and let "
            "the operator alert handle it. Never promise unattended progress. "
            f"Offending text: {canned!r}",
            code="canned_pause_apology",
            details={"surface": surface, "phrase": canned},
        )
    leak = operator_channel_leak(text)
    if leak:
        raise PrivacyError(
            "Refusing to post: this addresses the harness rather than the thread. "
            f"{leak!r} is either not a real Slack mention (only <@U…>/<@W…> and "
            "<!subteam^S…> resolve — anything else renders as broken text) or it "
            "names internal steering machinery. Operator instructions are never "
            "acknowledged in a thread: apply them silently and write only what this "
            "thread's reader needs.",
            code="operator_channel_leak",
            details={"surface": surface, "phrase": leak},
        )
    offending = managed_dir_destruction(text)
    if offending:
        raise PrivacyError(
            "Refusing to post: this tells the user to destroy "
            "~/threadharbor-workspace/threadharbor-managed, which holds their entire chat history, "
            "every MCP server they configured, and their backups. The installer "
            "preserves and migrates that directory, so a reinstall is APP-ONLY: quit, "
            "drag the configured service from /Applications to the Trash, install the fresh "
            "DMG, and leave that folder exactly where it is. This holds even when you "
            "believe the folder is empty — you cannot know that from a debug bundle, "
            "and it has cost users their history twice. Rewrite without that step. "
            f"Offending text: {offending!r}",
            code="managed_dir_destruction",
            details={"surface": surface, "clause": offending},
        )
    for pattern, reason in UNSAFE_PUBLIC_TEXT_PATTERNS:
        if pattern.search(text):
            raise PrivacyError(
                "Refusing to publish potentially sensitive content. Redact secrets, private data, DM content, and local paths before retrying.",
                code="unsafe_public_content",
                details={"surface": surface, "reason": reason},
            )
    return text


def resolve_public_upload_path(path_value: str) -> Path:
    path = Path(path_value).expanduser()
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    resolved = path.resolve()
    try:
        resolved.relative_to(PUBLIC_UPLOAD_ROOT)
    except ValueError as exc:
        raise PrivacyError(
            "Slack file uploads are restricted to committed public assets under assets/.",
            code="unsafe_upload_file",
            details={"path": str(resolved), "allowed_root": str(PUBLIC_UPLOAD_ROOT)},
        ) from exc
    if not resolved.is_file():
        raise PrivacyError(f"Slack upload file does not exist: {resolved}", code="missing_upload_file")
    return resolved


# Vocabulary that is NEVER appropriate in a reporter-facing message: it
# describes ThreadHarbor's internal machinery, not anything a user can see or act
# on. A dying fix run once told a security reporter "the fix workspace
# became unavailable during review" (2026-07-22) — pure internal noise.
_INTERNAL_PROCESS_RE = re.compile(
    r"(?i)\b(worktree|fix workspace|consortium|plan review|code review|"
    r"review round|steering note|harness|sandbox clone|re-?dispatch|"
    r"resurrect\w*|agent run|run #\d+)\b"
)


def internal_process_jargon(text: str) -> str | None:
    """The first internal-machinery term found in reporter-facing text, or
    None. Callers reject the message and tell the agent to keep process
    events in the investigation thread."""
    m = _INTERNAL_PROCESS_RE.search(text or "")
    return m.group(0) if m else None
