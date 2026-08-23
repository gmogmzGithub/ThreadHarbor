from __future__ import annotations

import re

JIRA_BASE_URL = "https://example.atlassian.net"

# Any Jira-looking key links (the maintainer 2026-08-05: "anything that looks like a
# JIRA ticket like JVL-159 and EXAMPLE-3358 should be wrapped in a hyperlink
# just like WALDO-4663" — the old pattern linked ISSUE only). Uppercase-strict
# plus a denylist keeps hash/standard/CVE lookalikes plain text.
# Zero capture groups: channel_memory's findall() consumes full keys.
JIRA_KEY_RE = re.compile(r"\b[A-Z][A-Z0-9]{1,9}-\d{1,7}\b")
JIRA_KEY_PREFIX_DENYLIST = frozenset({
    "SHA", "MD", "UTF", "ISO", "RFC", "CVE", "GPT", "HTTP", "HTTPS", "TLS",
    "SSL", "TCP", "UDP", "IPV", "COVID", "OAUTH", "AES", "RSA", "CRC",
})
PROTECTED_LINK_RE = re.compile(r"<[^>\n]+>|https?://\S+")

# Models sometimes emit Slack tokens HTML-escaped in tool arguments —
# "&lt;@U000CHANNELOWNER&gt;" shipped verbatim through a feature-request reply and
# rendered as literal angle-bracket text instead of tagging Zac (2026-08-14).
# Only strictly mention/channel/subteam/broadcast/link-shaped entities are
# restored; arbitrary &lt;...&gt; prose stays untouched.
ESCAPED_SLACK_TOKEN_RE = re.compile(
    r"&lt;("
    r"@[UW][A-Z0-9]{2,}"                       # user mention
    r"|#C[A-Z0-9]{2,}(?:\|[^&<>\n]*)?"         # channel reference
    r"|!subteam\^[A-Z0-9]+(?:\|[^&<>\n]*)?"    # user-group mention
    r"|!(?:here|channel)"                      # broadcast keywords
    r"|https?://[^&<>\s]+(?:\|[^&<>\n]+?)?"    # <url> / <url|label>
    r")&gt;"
)


def restore_slack_entities(text: str) -> str:
    """Un-escape Slack mention/link tokens a model emitted as HTML entities."""
    return ESCAPED_SLACK_TOKEN_RE.sub(r"<\1>", text or "")


_REPLY_WORD_RE = re.compile(r"[a-z0-9']+")


def reply_bigrams(text: str) -> set[tuple[str, str]]:
    """Adjacent-word pairs of `text`, lowercased — the restatement fingerprint."""
    words = _REPLY_WORD_RE.findall((text or "").lower())
    return set(zip(words, words[1:]))


def restatement_ratio(candidate: str, priors: list[str]) -> tuple[float, int]:
    """(share of candidate's bigrams already present in priors, candidate size).

    Calibrated 2026-08-17 on live traffic: every consecutive ThreadHarbor-reply pair
    at or above 0.30 containment was a confirmed public repeat ("It looks like
    you just repeated yourself" — Joe's thread, the group-DM scheduling
    replay, a stream-retry double post), while genuinely new answers in the
    same threads sat near 0.03."""
    candidate_grams = reply_bigrams(candidate)
    if not candidate_grams:
        return 0.0, 0
    prior_grams: set[tuple[str, str]] = set()
    for text in priors:
        prior_grams |= reply_bigrams(text)
    if not prior_grams:
        return 0.0, len(candidate_grams)
    return len(candidate_grams & prior_grams) / len(candidate_grams), len(candidate_grams)
MARKDOWN_PROTECTED_LINK_RE = re.compile(r"\[[^\]\n]+\]\([^) \n]+\)|<[^>\n]+>|https?://\S+")
JIRA_BROWSE_URL_RE = re.compile(
    rf"^{re.escape(JIRA_BASE_URL)}/browse/([A-Za-z][A-Za-z0-9]{{1,9}}-\d{{1,7}})(?:[?#]\S*)?$"
)


def _jira_key_sub(match: re.Match, render) -> str:
    if match.group(0).rsplit("-", 1)[0] in JIRA_KEY_PREFIX_DENYLIST:
        return match.group(0)
    return render(match.group(0))


def jira_key_link(issue_key: str) -> str:
    key = issue_key.upper()
    return f"<{JIRA_BASE_URL}/browse/{key}|{key}>"


def markdown_link(label: str, url: str) -> str:
    clean_label = re.sub(r"[\[\]\r\n]+", " ", label).strip() or url
    clean_url = url.strip()
    return f"[{clean_label}]({clean_url})"


def jira_key_markdown_link(issue_key: str) -> str:
    key = issue_key.upper()
    return markdown_link(key, f"{JIRA_BASE_URL}/browse/{key}")


def _link_raw_jira_url(url: str, render) -> str:
    trailing = ""
    clean_url = url
    while clean_url and clean_url[-1] in ".,);":
        trailing = clean_url[-1] + trailing
        clean_url = clean_url[:-1]
    match = JIRA_BROWSE_URL_RE.match(clean_url)
    if not match:
        return url
    return f"{render(match.group(1))}{trailing}"


def _link_jira_keys(text: str, protected_re, protected_prefixes: tuple[str, ...], render) -> str:
    """Link bare Jira keys outside already-linked spans.

    `protected_re` spans are passed through untouched when they start with one
    of `protected_prefixes` (already a link in the target syntax); otherwise a
    raw browse URL is rewritten into a link.
    """
    parts: list[str] = []
    index = 0

    def link_keys(chunk: str) -> str:
        return JIRA_KEY_RE.sub(lambda item: _jira_key_sub(item, render), chunk)

    for match in protected_re.finditer(text or ""):
        parts.append(link_keys(text[index : match.start()]))
        protected_text = match.group(0)
        if protected_text.startswith(protected_prefixes):
            parts.append(protected_text)
        else:
            parts.append(_link_raw_jira_url(protected_text, render))
        index = match.end()
    parts.append(link_keys(text[index:]))
    return "".join(parts)


def link_raw_jira_url_for_slack(url: str) -> str:
    return _link_raw_jira_url(url, jira_key_link)


def link_raw_jira_url_for_jira_markdown(url: str) -> str:
    return _link_raw_jira_url(url, jira_key_markdown_link)


def link_jira_keys_for_slack(text: str) -> str:
    return _link_jira_keys(text, PROTECTED_LINK_RE, ("<",), jira_key_link)


def link_jira_keys_for_jira_markdown(text: str) -> str:
    # Markdown also protects `[label](url)`, which Slack's syntax has no form of.
    return _link_jira_keys(text, MARKDOWN_PROTECTED_LINK_RE, ("[", "<"), jira_key_markdown_link)


GITLAB_MR_URL_RE = re.compile(r"https?://[^\s<>|]+?/-/merge_requests/(\d+)[^\s<>|]*")
GITLAB_PIPELINE_URL_RE = re.compile(r"https?://[^\s<>|]+?/-/pipelines/(\d+)[^\s<>|]*")


def _gitlab_label_sub(label_format: str):
    def substitute(match: re.Match) -> str:
        url, trailing = match.group(0), ""
        while url and url[-1] in ".,;:)]":
            trailing = url[-1] + trailing
            url = url[:-1]
        return f"<{url}|{label_format.format(match.group(1))}>{trailing}"

    return substitute


def _gitlab_labels(segment: str) -> str:
    segment = GITLAB_MR_URL_RE.sub(_gitlab_label_sub("MR !{}"), segment)
    return GITLAB_PIPELINE_URL_RE.sub(_gitlab_label_sub("pipeline #{}"), segment)


def link_gitlab_urls_for_slack(text: str) -> str:
    """Raw GitLab MR/pipeline URLs -> concise labeled links (MR !122)."""
    parts: list[str] = []
    index = 0
    for match in PROTECTED_LINK_RE.finditer(text or ""):
        parts.append(_gitlab_labels(text[index : match.start()]))
        protected_text = match.group(0)
        if protected_text.startswith("<") and "|" not in protected_text:
            # Slack angle-wraps bare URLs; an unlabeled <url> still deserves
            # a concise label. Labeled links pass through untouched.
            inner = protected_text[1:-1]
            relabeled = _gitlab_labels(inner)
            parts.append(relabeled if relabeled != inner else protected_text)
        elif protected_text.startswith("<"):
            parts.append(protected_text)
        else:
            parts.append(_gitlab_labels(protected_text))
        index = match.end()
    parts.append(_gitlab_labels(text[index:]))
    return "".join(parts)


# Agents often cite merge requests as bare "!74" shorthand, which Slack renders
# as dead text. ThreadHarbor works against exactly one product repository, so a bare
# reference is unambiguous once the manager wires that repo's web URL in at
# startup (set_mr_base_url). Without a base URL the pass is a no-op.
BARE_MR_REF_RE = re.compile(r"(?<![\w!/])!(\d+)\b")

_MR_BASE_URL = ""

# Per-run override (multi-repo, 2026-07-23). A build working a foreign repo
# sets this for the duration of its outbound posts so bare "!74" links resolve
# to THAT repo's project, not the global product default. Unset (None) — every
# non-build surface, release watchers — falls back to _MR_BASE_URL, identical
# to the single-repo behavior. A ContextVar keeps it run-local without
# threading a URL through every slack_linkify call site.
import contextvars

_MR_BASE_URL_OVERRIDE: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "mr_base_url_override", default=None
)


def set_mr_base_url(url: str) -> None:
    global _MR_BASE_URL
    _MR_BASE_URL = (url or "").strip().rstrip("/")


def set_run_mr_base_url(url: str | None):
    """Set the per-run MR base URL override; returns the ContextVar token so
    the caller can reset it. None/empty clears it (falls back to product)."""
    return _MR_BASE_URL_OVERRIDE.set((url or "").strip().rstrip("/") or None)


def reset_run_mr_base_url(token) -> None:
    _MR_BASE_URL_OVERRIDE.reset(token)


def _active_mr_base_url() -> str:
    return _MR_BASE_URL_OVERRIDE.get() or _MR_BASE_URL


def link_bare_mr_refs_for_slack(text: str) -> str:
    """Bare MR shorthand (!74) -> labeled repo links (<url|!74>), against the
    per-run repo when set, else the product default."""
    base = _active_mr_base_url()
    if not base:
        return text
    def _sub(match: re.Match) -> str:
        number = match.group(1)
        return f"<{base}/-/merge_requests/{number}|!{number}>"
    parts: list[str] = []
    index = 0
    for match in PROTECTED_LINK_RE.finditer(text or ""):
        parts.append(BARE_MR_REF_RE.sub(_sub, text[index : match.start()]))
        parts.append(match.group(0))
        index = match.end()
    parts.append(BARE_MR_REF_RE.sub(_sub, text[index:]))
    return "".join(parts)


# Code spans and fences must never be linkified: Slack renders no markup
# inside them, so a rewritten `fix/ISSUE-203-...` branch name displays the raw
# <url|ISSUE-203> gibberish.
_CODE_SPAN_RE = re.compile(r"```.*?```|`[^`\n]+`", re.DOTALL)


# Filenames whose extensions collide with real TLDs: Slack auto-links bare
# "app.rs" into http://app.rs at post time (.rs = Serbia; same for .md/.sh/
# .so/.cc). Backticking them at the outbound boundary stops the auto-link —
# Slack never links inside code spans. Guards: nothing dot/scheme/@-adjacent
# (subdomains, URLs, emails) and no path suffix.
_FILENAME_TLD_RE = re.compile(
    r"(?<![\w.@/:-])([A-Za-z0-9_][\w-]*\.(?:rs|md|sh|so|cc))(?![\w/])"
)


def _backtick_tld_filenames(segment: str) -> str:
    parts: list[str] = []
    index = 0
    # Never touch the inside of already-formed <url|label> links.
    for match in re.finditer(r"<[^>]*>", segment):
        parts.append(_FILENAME_TLD_RE.sub(r"`\1`", segment[index : match.start()]))
        parts.append(match.group(0))
        index = match.end()
    parts.append(_FILENAME_TLD_RE.sub(r"`\1`", segment[index:]))
    return "".join(parts)


# Raw Google Workspace URLs are unreadable in Slack — a 44-character file id
# plus drivesdk/ouid/rtpof query junk (the maintainer, 2026-08-06: "thats awful and
# hard to read... always use a clean hyperlink with clean text"). Agents are
# told to label their own links; this is the backstop that catches the ones
# they leave bare, and it also strips the noise params from links they DID
# label. Fragments (#heading=…) and meaningful params (tab=…) survive.
_GOOGLE_URL_RE = re.compile(
    r"https?://(?:docs|drive|sheets|slides)\.google\.com/[^\s<>|)\]]+"
)
_GOOGLE_NOISE_PARAMS = ("usp", "ouid", "rtpof", "sd", "authuser", "pli")
_GOOGLE_KIND_LABELS = (
    ("/document/", "Google Doc"),
    ("/spreadsheets/", "Google Sheet"),
    ("/presentation/", "Google Slides"),
    ("/forms/", "Google Form"),
    ("/file/", "Google Drive file"),
    ("/folders/", "Google Drive folder"),
)


def clean_google_url(url: str) -> str:
    """Drop Drive's tracking query params, keeping path, real params, fragment."""
    from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

    parts = urlsplit(url)
    if not parts.query:
        return url
    kept = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if key not in _GOOGLE_NOISE_PARAMS
    ]
    return urlunsplit(
        (parts.scheme, parts.netloc, parts.path, urlencode(kept), parts.fragment)
    )


def _google_label(url: str) -> str:
    for needle, label in _GOOGLE_KIND_LABELS:
        if needle in url:
            return label
    return "Google Drive link"


def _slack_google_link(match: re.Match) -> str:
    # Trailing sentence punctuation is not part of the URL.
    url = match.group(0)
    trailing = ""
    while url and url[-1] in ".,;:!?":
        trailing = url[-1] + trailing
        url = url[:-1]
    return f"<{clean_google_url(url)}|{_google_label(url)}>{trailing}"


def link_google_urls_for_slack(text: str) -> str:
    """Wrap bare Google Workspace URLs in a readable label; de-noise all of them."""
    parts: list[str] = []
    index = 0
    for match in re.finditer(r"<[^>]*>", text or ""):
        # Inside an existing <url|label> link the agent already wrote a good
        # label — keep it, just strip the URL's tracking noise.
        parts.append(_GOOGLE_URL_RE.sub(_slack_google_link, text[index : match.start()]))
        parts.append(_GOOGLE_URL_RE.sub(
            lambda m: clean_google_url(m.group(0)), match.group(0)
        ))
        index = match.end()
    parts.append(_GOOGLE_URL_RE.sub(_slack_google_link, text[index:]))
    return "".join(parts)


def _linkify_segment(segment: str) -> str:
    return _backtick_tld_filenames(
        link_google_urls_for_slack(
            link_bare_mr_refs_for_slack(
                link_gitlab_urls_for_slack(link_jira_keys_for_slack(segment))
            )
        )
    )


def slack_linkify(text: str) -> str:
    """All outbound Slack link normalization: Jira keys + GitLab MR/pipeline
    URLs + bare MR refs — applied outside code spans/fences only."""
    parts: list[str] = []
    index = 0
    for match in _CODE_SPAN_RE.finditer(text or ""):
        parts.append(_linkify_segment(text[index : match.start()]))
        parts.append(match.group(0))
        index = match.end()
    parts.append(_linkify_segment(text[index:]))
    return "".join(parts)


# Markdown-style list markers ("- item" / "* item") render as literal dashes
# and asterisks in Slack mrkdwn, and Slack strips ordinary leading spaces, so
# indentation typed by agents is lost. At the outbound boundary convert every
# bullet line (-, *, •, ◦) to real bullets indented with non-breaking spaces,
# which Slack preserves. Bold text like "*word*" is safe: the pattern requires
# whitespace after the marker.
BULLET_LINE_RE = re.compile(r"^([ \t\u00a0]*)([-*•◦])[ \t]+(?=\S)")
_BULLET_TOP_INDENT = "\u00a0" * 3
_BULLET_NESTED_INDENT = "\u00a0" * 7


def slack_bullets(text: str) -> str:
    """Normalize bullet lines to indented Slack bullets (• top, ◦ nested).
    Lines inside ``` code fences are left untouched."""
    lines = (text or "").split("\n")
    out: list[str] = []
    in_fence = False
    for line in lines:
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            out.append(line)
            continue
        if not in_fence:
            match = BULLET_LINE_RE.match(line)
            if match:
                indent, marker = match.group(1), match.group(2)
                if "\u00a0" in indent:
                    nested = marker == "◦"  # already normalized; trust the marker
                else:
                    nested = marker == "◦" or bool(indent)
                prefix = _BULLET_NESTED_INDENT if nested else _BULLET_TOP_INDENT
                bullet = "◦" if nested else "•"
                line = f"{prefix}{bullet} {line[match.end():]}"
        out.append(line)
    return "\n".join(out)


def bug_gist(text: str, limit: int = 120) -> str:
    """First sentence of a bug report, mentions stripped, capped at `limit`."""
    cleaned = re.sub(r"<@[^>]+>", "", text or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    for sep in (". ", "! ", "? "):
        idx = cleaned.find(sep)
        if 0 < idx < limit:
            return cleaned[: idx + 1]
    if len(cleaned) > limit:
        return cleaned[: limit - 1].rstrip() + "…"
    return cleaned


def slack_thread_markdown_link(permalink: str, label: str = "Slack thread") -> str:
    return markdown_link(label, permalink)


def slack_channel_markdown_link(workspace_url: str, channel_id: str, channel_name: str | None = None) -> str:
    label = f"#{channel_name.strip().lstrip('#')}" if channel_name else channel_id
    return markdown_link(label, f"{workspace_url.rstrip('/')}/archives/{channel_id}")
