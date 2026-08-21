# agents.d — the agent roster

Every agent role is a directory here. The bot re-reads these files on **every
run**, so behavior edits take effect on the next agent run without a restart.

```
agents.d/
  _base.md            shared voice: Slack formatting, brevity, addressing people
  <role>/
    agent.toml        metadata: model, effort, skills, routes, role config
    AGENTS.md         the role's instructions (its "job description")
skills/agent-skills/  shared playbooks any agent can load (read_agent_skill)
```

The composed system prompt for a run is (see `threadharbor/agents/instructions.py`):
privacy preamble (injected from code, not editable here) + `_base.md` +
`<role>/AGENTS.md` + the skill docs listed in `agent.toml` + runtime context.
The same prompt is delivered to every backend — Claude, GPT via Codex, or the
Agents SDK — so behavior stays consistent across models.

## Anatomy of agent.toml

```toml
[agent]
name = "triage"                          # defaults to the directory name
description = "Jira intake, debug-log collection, escalation, dispatch"
model = "claude-cli/claude-fable-5"      # this role's default model
reasoning_effort = "max"                 # low|medium|high|xhigh|max (+ ultra for gpt-5.6-sol)
skills = ["debug-log-collection", "leadership-escalation"]  # inlined into the prompt
routes = ["support", "feature_request"]  # allowed route_to_agent targets
# include_base = true                    # fold in _base.md (default true)
# include_privacy = true                 # privacy preamble (default true; leave on)
# include_catalogue = false              # fold in the support catalogue skill

# Role-specific tables are allowed (the debugging agent uses these):
[planning]
planner = "claude-cli/claude-fable-5@max"
consortium = ["codex-cli/gpt-5.6-sol@ultra"]
max_review_rounds = 10
```

Model precedence per role: `[models.<role>]` in `config/threadharbor.toml` (what the
TUI `m` editor writes) → `agent.toml` `model`/`reasoning_effort` → the
`[models].default` fallback.

## Modify an existing agent

| Change | Where | Restart? |
|---|---|---|
| Behavior, tone, workflow | `<role>/AGENTS.md` (or `_base.md` for all agents) | no |
| Model or reasoning effort | TUI `m` key, or `agent.toml`, or `config/threadharbor.toml [models.<role>]` | no |
| Playbooks it always knows | `agent.toml skills=[...]` (docs live in `skills/agent-skills/`) | no |
| Who it may route to | `agent.toml routes=[...]` — omit the key to allow **all** agents | no |
| Review consortium / loops | `debugging/agent.toml [planning] [code_review] [verification]` | no |
| Escalation contacts | `skills/agent-skills/leadership-escalation.md` (e.g. uncomment the PM line) | no |
| Its tools | `_TOOLSETS` in `threadharbor/agents/registry.py` | yes |

Guardrails you cannot edit away: the privacy preamble is injected from code,
and `threadharbor/privacy.py`, the finalizer, and approvals are protected files.

## Add a new agent

1. **Create the directory**: `agents.d/<name>/agent.toml` + `AGENTS.md`
   (non-empty). Discovery is automatic — any directory with an `agent.toml`
   is a known agent (`threadharbor/agentspec.py load_agent_specs`), and it appears
   in the TUI model editor immediately.
2. **Give it tools** (code, needs restart): add a toolset entry for the role
   in `_TOOLSETS` in `threadharbor/agents/registry.py`. Start from an existing role's
   list; a role without an entry has **no tools**. Keep write-capable tools
   away from advisory roles.
3. **Wire it into the flow** — pick what fits:
   - **Routing target** (most common): add its name to the `routes` list of
     the agents that should hand work to it (e.g. the receptionist), and
     mention when to use it in their `AGENTS.md`. Routing flips the
     conversation's `current_agent`, so follow-ups go to the new agent
     automatically.
   - **First responder for a channel**: set `first_agent = "<name>"` on the
     channel entry in `config/threadharbor.toml [[channels]]`.
   - **New classifier destination** (rare, code): extend `TriageDecision`
     in `threadharbor/agents/registry.py`, `KIND_TO_ROLE`/`_apply_classifier_decision`
     in `threadharbor/manager.py`, and the kinds in `threadharbor/convo.py`.
4. **Set its model**: `model` in its `agent.toml` (or leave it to the default
   and tune later from the TUI).
5. **Test and validate**: extend `tests/test_agents_registry.py` (toolset
   pinning) and run `.venv/bin/python -m unittest && git diff --check`.
6. **Document it**: one line in the README layout if user-facing, and update
   the handbook (`docs/site/assets/content.js`) if the pipeline shape changed.

## Grow the review consortium

The debugging agent's plan/code reviews are driven by
`agents.d/debugging/agent.toml`. Reviewers are model specs
(`backend/model@effort`) — add as many as you like, mixing vendors:

```toml
[planning]
planner = "claude-cli/claude-fable-5@max"
consortium = [
  "codex-cli/gpt-5.6-sol@ultra",      # reviewer from the other vendor
  "claude-cli/claude-opus-4-8@max",   # optional second reviewer
]
max_review_rounds = 10                 # loop until unanimous APPROVED or limit

[code_review]
consortium = ["claude-cli/claude-fable-5@max"]
max_review_rounds = 3                  # code defects are cheaper per round; plans get 10

[verification]
max_pipeline_attempts = 5              # MR must end fully green
```

Ad-hoc consultants (`consult_codex` / `consult_claude` / `consult_both`) use
the `[models.consult_codex]` / `[models.consult_claude]` slots in
`config/threadharbor.toml`; consultant conduct lives in
`agents.d/consultant/AGENTS.md`, and the collaboration patterns in
`skills/agent-skills/polymodel-collaboration.md`.
