#!/usr/bin/env python3
from __future__ import annotations

import argparse
from collections import Counter
import json
import re
import sys
from pathlib import Path


WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9_-]{3,}")
STOPWORDS = {
    "about",
    "after",
    "before",
    "create",
    "created",
    "define",
    "design",
    "done",
    "feature",
    "fix",
    "implement",
    "improve",
    "investigate",
    "issue",
    "management",
    "open",
    "progress",
    "project",
    "refactor",
    "reporting",
    "screening",
    "search",
    "support",
    "task",
    "test",
    "tests",
    "ticket",
    "tickets",
    "update",
    "work",
}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Compact Atlassian JIRA search payloads into a small summary."
    )
    parser.add_argument("--input", required=True, help="Path to raw JIRA JSON payload.")
    parser.add_argument("--output", help="Path to write compact JSON.")
    parser.add_argument("--max-issues", type=int, default=20)
    parser.add_argument("--summary-chars", type=int, default=180)
    return parser.parse_args()


def trim(text: str, limit: int) -> str:
    if limit <= 0 or len(text) <= limit:
        return text
    if limit <= 3:
        return text[:limit]
    return text[: limit - 3].rstrip() + "..."


def load_payload(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def normalize_issue_container(payload):
    if isinstance(payload, list):
        for item in payload:
            if isinstance(item, dict) and isinstance(item.get("issues"), list):
                return item
    if isinstance(payload, dict):
        return payload
    return {}


def compact_payload(payload, args: argparse.Namespace) -> dict:
    container = normalize_issue_container(payload)
    issues = container.get("issues") or []
    compact = []
    status_counts = Counter()
    project_counts = Counter()
    theme_counts = Counter()
    for raw in issues[: args.max_issues]:
        if not isinstance(raw, dict):
            continue
        key = raw.get("key")
        fields = raw.get("fields") if isinstance(raw.get("fields"), dict) else {}
        status = fields.get("status")
        if isinstance(status, dict):
            status = status.get("name")
        summary = str(fields.get("summary") or "")
        if key and "-" in key:
            project_counts[key.split("-", 1)[0]] += 1
        if status:
            status_counts[str(status)] += 1
        for token in WORD_RE.findall(summary.lower()):
            if token in STOPWORDS or token.startswith("ej"):
                continue
            theme_counts[token] += 1
        compact.append(
            {
                "key": key,
                "project": key.split("-", 1)[0] if isinstance(key, str) and "-" in key else None,
                "summary": trim(summary, args.summary_chars),
                "status": status,
                "updated": fields.get("updated"),
                "resolved": fields.get("resolved"),
            }
        )
    return {
        "kind": "jira_search_compact",
        "total_issues": len(issues),
        "returned_issues": len(compact),
        "project_counts": dict(project_counts),
        "status_counts": dict(status_counts),
        "top_terms": [
            {"term": term, "count": count}
            for term, count in theme_counts.most_common(8)
        ],
        "issues": compact,
        "keys": [issue["key"] for issue in compact if issue.get("key")],
    }


def build_stdout_summary(result: dict, output_path: Path | None) -> str:
    lines = []
    if output_path:
        lines.append(f"Wrote compact JIRA summary to {output_path}")
    lines.append(
        f"Summary: kept {result.get('returned_issues')} of {result.get('total_issues')} issues"
    )
    project_counts = result.get("project_counts") or {}
    if project_counts:
        rendered = ", ".join(
            f"{project}={count}" for project, count in sorted(project_counts.items())
        )
        lines.append(f"Projects: {trim(rendered, 180)}")
    status_counts = result.get("status_counts") or {}
    if status_counts:
        rendered = ", ".join(
            f"{status}={count}" for status, count in sorted(status_counts.items())
        )
        lines.append(f"Statuses: {trim(rendered, 180)}")
    top_terms = result.get("top_terms") or []
    if top_terms:
        rendered = ", ".join(
            f"{item['term']}({item['count']})"
            for item in top_terms
            if item.get("term")
        )
        lines.append(f"Themes: {trim(rendered, 180)}")
    lines.append("Compacted issue list:")
    for issue in (result.get("issues") or []):
        label = " | ".join(
            value
            for value in [issue.get("key"), issue.get("status"), issue.get("summary")]
            if value
        )
        lines.append(f"- {trim(label, 180)}")
    lines.append(
        "Use this summary first. Do not run jq/bash on raw JIRA overflow when this compact summary is available."
    )
    return trim("\n".join(lines).strip(), 3200)


def main() -> int:
    args = parse_args()
    input_path = Path(args.input)
    result = compact_payload(load_payload(input_path), args)
    result["source_path"] = str(input_path)
    serialized = json.dumps(result, ensure_ascii=True, indent=2) + "\n"
    output_path = Path(args.output) if args.output else None
    if output_path:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(serialized, encoding="utf-8")
        sys.stdout.write(build_stdout_summary(result, output_path) + "\n")
    else:
        sys.stdout.write(serialized)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
