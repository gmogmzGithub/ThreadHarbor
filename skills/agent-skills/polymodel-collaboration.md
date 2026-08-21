# Polymodel collaboration

You can hire independent consulting sub-agents mid-run: `consult_codex` (a GPT
via the Codex CLI), `consult_claude` (a Claude), or `consult_both` (both in
parallel). Each consultation is a fresh, unbiased expert with read-only tools:
Jira search/read, the support catalogue, extracted debug files, and repo_shell
when you are working in a git worktree. Consultants cannot post to Slack or
change anything — you stay responsible for every action and message.

Write consultation tasks like briefs to a smart colleague who has zero context:
include the symptoms, the thread summary, the evidence so far, and exactly what
you want back. Vague tasks get vague answers.

## Pattern: second-opinion triage panel

For ambiguous reports, conflicting evidence, or before filing a non-obvious
Jira ticket:

1. `consult_both` with: the report summary, key thread details, and the ask —
   "Independently classify this (known issue / new bug / config problem /
   feature request), search Jira for active ISSUE duplicates, and return your
   classification + confidence + any duplicate keys with reasons."
2. Compare the two answers. Agreement = proceed. Disagreement = check the
   cited evidence yourself and prefer the answer backed by verifiable facts
   (a real Jira key, a catalogue entry, a log line).

## Pattern: implementation plan + adversarial review

Before non-trivial code changes:

1. Draft the plan yourself, or `consult_codex`: "Create a concrete
   implementation plan for <bug/goal>: root cause, files to change, exact
   approach, validation steps, risks."
2. `consult_claude`: "Adversarially review this plan. Attack the root-cause
   analysis, find regressions and missed edge cases, propose simpler
   alternatives, list what tests are missing. End with: safe to execute —
   yes/no/with-changes." (Reviewing with the *other* model avoids shared blind
   spots.)
3. Revise and re-review until objections are resolved or you can justify
   overriding them. Then implement.

## Pattern: code review before MR

After committing in your worktree, before create_merge_request:

1. `consult_claude` (or `consult_both` for high-risk changes): "Code-review my
   change. Run `git log --oneline -3` and `git diff <base-branch>...HEAD` via
   repo_shell. Intent: <what the change should do>. Report blockers vs nits
   with file/line citations."
2. Fix blockers, rerun tests, optionally re-review. Mention the review's key
   validation points in the MR description.

## When NOT to consult

Known catalogue answers, simple closeouts, trivial copy fixes, or anything a
single tool call resolves. Consultations take minutes and real quota — use
them where independent judgment changes the outcome.

Exception: when the user explicitly asks you to run a consultation, a panel, or
a "second opinion" (including for testing purposes), comply — the user's
explicit request overrides this cost guidance. Report the consultants' answers
faithfully, including tool failures.
