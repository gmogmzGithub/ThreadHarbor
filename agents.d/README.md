# Agent roster

Every role is a directory in this tree. ThreadHarbor reloads role metadata and
instructions for every run, so prompt, routing, skill, and model-policy changes
take effect without restarting the process.

```text
agents.d/
  _base.md
  <role>/
    agent.toml
    AGENTS.md
skills/agent-skills/
```

A role prompt combines the code-enforced privacy preamble, shared instructions,
role instructions, configured skills, and runtime context. All roles use the
same guarded API execution path. Model choice stays in configuration: use a
plain Agents SDK model name or a LiteLLM identifier.

## Role metadata

```toml
[agent]
name = "triage"
description = "Jira intake, debug-log collection, escalation, and dispatch"
model = "gpt-5.2"
reasoning_effort = "high"
skills = ["debug-log-collection", "leadership-escalation"]
routes = ["support", "feature_request"]

[planning]
planner = "gpt-5.2@high"
consortium = ["gpt-5.2@high"]
max_review_rounds = 3
```

Configuration precedence is a role override in
`config/threadharbor.toml`, then the role's `agent.toml`, then
`[models].default`.

## Change a role

| Change | Location | Restart? |
|---|---|---|
| Behavior or tone | `<role>/AGENTS.md` or `_base.md` | no |
| Model policy | `agent.toml` or `config/threadharbor.toml` | no |
| Attached playbooks | `agent.toml` and `skills/agent-skills/` | no |
| Allowed routing | `agent.toml` | no |
| Review loops | `debugging/agent.toml` | no |
| Callable tools | `threadharbor/agents/registry.py` | yes |

Privacy checks, approval rules, and outbound-action guards remain enforced in
runtime code and cannot be removed through role text.

## Add a role

1. Add `agents.d/<name>/agent.toml` and a non-empty `AGENTS.md`.
2. Add the minimum toolset required by the role to the registry.
3. Add routing, channel-first-agent, or classifier wiring as appropriate.
4. Add behavioral tests for tool authorization and routing.
5. Run `./run-tests.sh` and `git diff --check`.

## Independent review

Ad-hoc consultations use `consult_primary`, `consult_secondary`, and
`consult_panel`. Their model slots live in `config/threadharbor.toml`.
The debugging role can also configure a planner and an arbitrary review
consortium using plain or LiteLLM model identifiers.
