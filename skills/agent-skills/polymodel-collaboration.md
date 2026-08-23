# Independent model collaboration

ThreadHarbor can run independent read-only consultation agents during a parent
run. Use `consult_primary`, `consult_secondary`, or `consult_panel`.
Their models are deployment configuration, not hard-coded vendor choices.

Consultants may inspect the thread, selected Jira data, support references,
skills, debug artifacts, and the current worktree when those capabilities are
already authorized for the hiring role. They cannot post externally, mutate
tickets, or start nested consultations.

## When to consult

Use an independent reviewer when:

- evidence supports multiple plausible explanations;
- a plan changes authorization, persistence, privacy, or routing;
- a code change needs adversarial review before publication;
- the user explicitly requests a second opinion.

Give the reviewer a complete brief: the question, relevant evidence, important
constraints, work already attempted, and the exact return format. Do not ask it
to rediscover context that the parent already has.

## Planning pattern

1. Draft a concrete implementation plan with root cause, affected seams,
   validation commands, and risks.
2. Send it to `consult_secondary` for adversarial review.
3. Revise against substantive findings.
4. For high-risk changes, use `consult_panel` and reconcile both answers.

## Code-review pattern

After implementation and before publishing, ask an independent reviewer to
inspect the actual commit and diff from the worktree. Require findings ordered
by severity and a clear approval or issues verdict. Address blocking findings
and re-run the relevant test gate before publication.

The debugging role's planner and consortium settings automate the same pattern
with configurable model identifiers and bounded review rounds.
