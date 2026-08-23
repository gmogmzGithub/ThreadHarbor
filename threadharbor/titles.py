from __future__ import annotations

import re
import time
from typing import Any

MAX_TITLE_DESCRIPTION_LENGTH = 64
MAX_TITLE_DESCRIPTION_WORDS = 3


def title_case_phrase(text: str) -> str:
    words = []
    for word in re.split(r"\s+", text.strip()):
        if not word:
            continue
        if word.isupper() and len(word) > 1:
            words.append(word)
        else:
            words.append(word[:1].upper() + word[1:].lower())
    return " ".join(words)


def clean_slack_text(text: str) -> str:
    cleaned = re.sub(r"<[^|>]+\|([^>]+)>", r"\1", text or "")
    cleaned = re.sub(r"<[@#!][^>]+>", "", cleaned)
    cleaned = re.sub(r"https?://\S+", "", cleaned)
    cleaned = re.sub(r"[`*_~]+", "", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def brief_question_description(text: str, attachments: list[dict[str, Any]] | None = None) -> str:
    cleaned = clean_slack_text(text)
    if not cleaned and attachments:
        return "Review Attachment"
    if not cleaned:
        return "Support Request"

    quoted = re.search(r'"([^"]{2,80})"', cleaned) or re.search(r"'([^']{2,80})'", cleaned)
    lower = cleaned.lower()
    if quoted and (
        lower.startswith("what's the point")
        or lower.startswith("what is the point")
        or lower.startswith("what's this")
        or lower.startswith("what is this")
        or lower.startswith("why is")
        or lower.startswith("why does")
    ):
        return trim_title_description(f"Explain {title_case_phrase(quoted.group(1))}")

    issue_description = issue_report_description(cleaned)
    if issue_description:
        return issue_description

    cleaned = re.sub(r"^(please\s+)?(can|could)\s+(you|someone)\s+", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"^(what's|what is)\s+", "Explain ", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"^(how do i|how can i)\s+", "How To ", cleaned, flags=re.IGNORECASE)
    cleaned = cleaned.rstrip("?.! ")
    return trim_title_description(title_case_phrase(cleaned))


def issue_report_description(text: str) -> str | None:
    lower = text.lower()
    if not re.search(r"\b(not working|doesn't work|does not work|doesnt work|nothing happens|broken|fails?|errors?|bug)\b", lower):
        return None

    patterns = [
        r"^(?:this|the|my|our)\s+(.+?)\s+(?:is|are|was|were)\s+not\s+working\b",
        r"^(.+?)\s+(?:is|are|was|were)\s+not\s+working\b",
        r"^(?:this|the|my|our)\s+(.+?)\s+(?:doesn't|does not|doesnt)\s+work\b",
        r"^(.+?)\s+(?:doesn't|does not|doesnt)\s+work\b",
        r"^(?:this|the|my|our)\s+(.+?)\s+(?:is|are|was|were)\s+broken\b",
        r"^(.+?)\s+(?:is|are|was|were)\s+broken\b",
        r"^(?:this|the|my|our)\s+(.+?)\s+(?:fails?|errors?)\b",
        r"^(.+?)\s+(?:fails?|errors?)\b",
    ]
    subject = None
    for pattern in patterns:
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if match:
            subject = match.group(1)
            break

    if not subject and "nothing happens" in lower:
        subject = re.split(r"\bnothing happens\b", text, flags=re.IGNORECASE)[0]

    if not subject:
        return "Support Bug"

    subject = re.sub(r"\b(this|the|my|our|thing|issue|problem)\b", " ", subject, flags=re.IGNORECASE)
    subject = re.sub(r"\s+", " ", subject).strip(" .?!:-")
    if not subject:
        return "Support Bug"

    subject_words = title_case_phrase(subject).split()[: MAX_TITLE_DESCRIPTION_WORDS - 1]
    if not subject_words:  # pragma: no cover - kept as a defensive guard after the empty-subject check above.
        return "Support Bug"
    return trim_title_description(" ".join([*subject_words, "Bug"]))


def trim_title_description(text: str) -> str:
    text = re.sub(r"\s+", " ", text).strip(" -")
    if not text:
        return "Support Request"

    text = " ".join(text.split()[:MAX_TITLE_DESCRIPTION_WORDS])
    if len(text) <= MAX_TITLE_DESCRIPTION_LENGTH:
        return text
    return text[:MAX_TITLE_DESCRIPTION_LENGTH].rsplit(" ", 1)[0].strip(" -") or text[:MAX_TITLE_DESCRIPTION_LENGTH].strip(" -")


def title_date_from_ts(root_ts: str) -> str:
    try:
        return time.strftime("%m/%d/%Y", time.localtime(float(root_ts)))
    except ValueError:
        return time.strftime("%m/%d/%Y", time.localtime())


def ldap_from_email(email: str | None) -> str | None:
    if not email or "@" not in email:
        return None
    candidate = email.split("@", 1)[0].strip().lower()
    return normalize_ldap(candidate)


def normalize_ldap(value: str | None) -> str | None:
    if not value:
        return None
    candidate = value.strip().lower()
    candidate = re.sub(r"[^a-z0-9._-]+", "", candidate)
    if not candidate:
        return None
    return candidate


def conversation_title(root_ts: str, user_ldap: str | None, text: str, attachments: list[dict] | None = None) -> str:
    asker = normalize_ldap(user_ldap) or "unknown"
    description = brief_question_description(text, attachments)
    return f"{title_date_from_ts(root_ts)} - {asker} - {description}"
