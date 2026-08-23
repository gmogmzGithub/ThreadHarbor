---
name: support-catalogue
description: Generic playbook for turning Slack support threads into safe, evidence-based answers and follow-up work.
---

# Support playbook

Use this skill when a configured support channel receives a question, incident
report, or feature request.

1. Read the complete thread before acting.
2. Separate observed facts, reproduction steps, hypotheses, and open questions.
3. Use only the tools and references relevant to the request.
4. Draft a concise answer with the current result and the next action.
5. Ask for confirmation before any consequential external write unless the
   configured workflow explicitly authorizes that action.
6. Redact credentials, private URLs, local paths, personal data, and unrelated
   conversation content from every outbound message.

Load the references below when the corresponding task applies:

- `references/common-questions.md` for reusable answer patterns.
- `references/issue-catalogue.md` for a generic incident record template.
- `references/jira-intake.md` for optional Jira issue creation and deduplication.
- `references/marketplace-integration.md` for optional skill/tool publishing.
