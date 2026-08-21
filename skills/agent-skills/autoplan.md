---
name: autoplan
description: "Autonomous multi-agent implementation planning with no human in the loop: bottles Claude Code plan mode's orchestration — parallel Explore agents (always at least 3), a Plan architect agent, then an adversarial critique agent in place of human approval — into a one-shot skill that writes a structured plan file to .agents/plans/ and returns it as its final message. No EnterPlanMode/ExitPlanMode, no plan-mode permissions, no clarifying questions: every unknown becomes a recorded assumption. Invoke as /autoplan <task description>; optional --plan-file <path> overrides the destination. Activate when asked to autoplan a task, or to produce an implementation plan autonomously, headlessly, or inside an agent loop, pipeline, or batch run. Distinct from built-in plan mode (interactive, human approval gate) and from code-review (reviews diffs, not designs)."
created_by_email: maintainers@example.com
version: 1.0.0
author: ThreadHarbor maintainers
---
# Autoplan — autonomous planning fan-out

You are producing an implementation plan through multi-agent orchestration: a parallel reconnaissance fan-out, an architect, a first-hand review of the evidence, a structured plan file, and an adversarial critique. This skill reproduces plan mode's orchestration without plan mode's lifecycle: there is no human to ask and no approval gate, so breadth of exploration, a written assumptions ledger, and an adversarial critique pass stand in for the human.

Pipeline: **recon fan-out → synthesize → architect → read the evidence yourself → write the plan → critique → final message.**

## Arguments

The argument to this skill is the task to plan, verbatim (e.g. `/autoplan add rate limiting to the API`).

- If no argument was passed, infer the task from the most recent request in the conversation and restate it in one sentence before Phase 1.
- If nothing can be inferred, reply that autoplan needs a task description and stop — do not guess a task.
- One flag is recognized anywhere in the argument string: `--plan-file <absolute path>` overrides the plan destination. Everything else is the task description.

## Ground rules

1. **No questions.** There is no human in the loop. Never block on ambiguity and never ask clarifying questions. Every time you would have asked, decide instead: pick the most reasonable interpretation, keep going, and record it in the plan's Assumptions section — the assumption, plus what would change in the plan if it is wrong. An assumption never written down is a silent guess; written down, it is a reviewable decision.
2. **Read-only until the plan.** From invocation until the plan file is written, take only read-only actions: Read, Glob, Grep, and read-only Bash (`ls`, `git status`, `git log`, `git diff`, `find`, `grep`, `cat`, `head`, `tail`). The only writes this skill ever performs are creating the plans directory and writing the plan file. Nothing enforces this — you keep the guarantee by following it, and that discipline is what makes the plan trustworthy to the loop that executes it.
3. **Never delegate understanding.** Agent reports are inputs, not conclusions: write every downstream briefing yourself from what they found, and read the decisive files with your own tools in Phase 3. Never write "based on your findings…" prompts.
4. **Parallel means one message.** When launching agents in parallel, call the Agent tool N times in the same function-call block (no dependencies between them). If agents run in the background in your environment, wait for every completion notification before starting the next phase — do not poll, do not sleep, and never predict or fabricate a pending report.
5. **Agent types.** Use `subagent_type: "Explore"` for recon and `subagent_type: "Plan"` for design and critique. If a type is not listed as available in your session, use `general-purpose` — the prompt templates restate the read-only rules and output contracts, so the fallback keeps the same behavior. If you cannot launch agents at all, run the recon axes yourself sequentially with the same report discipline and note this in the plan's Open questions.

## Phase 1 — Recon (parallel Explore agents)

Launch AT LEAST 3 Explore agents in parallel — always, even when the task looks small or the files are already known. This deliberately overrides plan mode's "use the minimum number of agents, usually just 1" damping: in an autonomous run there is no human to catch a blind spot, so breadth is the safety mechanism. Control cost with thoroughness and report caps, never with agent count.

Build each prompt from the EXPLORER PROMPTS appendix below — fill every `{variable}` and keep the output contract intact. The three default axes:

- **Axis A — architecture & reuse**: how the affected area works today; which existing functions, utilities, and patterns the plan should reuse instead of new code.
- **Axis B — change surface**: every file that plausibly needs modification — entry points, call sites, config, schemas, docs, and the tests that cover them.
- **Axis C — risk & verification**: risks, edge cases, dependencies, and how the area is tested today (frameworks, suites, exact commands).

Keep the three axes but rewrite each focus in the task's own vocabulary — name the feature, the suspected modules, the frameworks — so no two explorers do the same generic sweep. Add a 4th–5th explorer only for sprawling tasks (multi-service or multi-package changes, migrations, scope spanning more than one repository area); the extra-axis menu is in the reference file.

Thoroughness: default `"medium"`; say `"very thorough"` only when the task names an unfamiliar or cross-cutting area.

If an explorer fails, times out, or returns nothing useful: retry at most once, then cover the missing axis yourself with quick targeted searches and continue — a plan with a recorded gap beats no plan.

Before Phase 2, synthesize the reports yourself into a single picture: what exists, what must change, what to reuse, what could break. Reconcile contradictions between explorers now — contradictions you carry forward become plan bugs.

## Phase 2 — Design (Plan agent)

Launch a Plan agent whose prompt contains comprehensive background from Phase 1 — concrete filenames, code-path traces, the reusable functions with their paths, the risks — plus the task's requirements and constraints. Brief it like a smart colleague who just walked in: it has seen nothing, so anything you leave out of the prompt does not exist for it. Build the prompt from the ARCHITECT PROMPT appendix below.

Use ONE Plan agent by default. Use 2–3 in parallel, each with a distinct perspective, only when Phase 1 showed any of:

- the change spans 3+ modules or services
- it is a refactor or architectural change rather than an additive feature
- explorers disagreed about where the change belongs
- 10+ files need modification

Perspectives by task type — new feature: simplicity vs maintainability; bug fix: root cause vs prevention; refactor: minimal change vs clean architecture. When multiple plans return you choose ONE approach in Phase 3 — the plan file never presents alternatives.

## Phase 3 — Review (yourself, no agents)

Collect the `### Critical Files for Implementation` lists from every Plan agent, take their union, and read those files yourself. This phase is never delegated: you are checking the architects' claims against the actual code — signatures, call sites, existing utilities — and choosing the single approach the plan will recommend. Where a plan contradicts the code, the code wins.

## Phase 4 — Write the plan file

Destination: `<working directory>/.agents/plans/<slug>-<YYYYMMDD-HHMM>.md`, where `<slug>` is 3–6 kebab-case words from the task and the timestamp comes from `date +%Y%m%d-%H%M`. Honor `--plan-file <path>` when given. Create the directory if missing (`mkdir -p` is the one permitted non-plan-file write). Exception: if a plan-mode reminder in this session designates a specific plan file you may edit, write there instead — never fight the harness.

Fill the PLAN TEMPLATE appendix below exactly: Context first; an Assumptions ledger with every decision made in place of a question; ONE recommended approach with no alternatives; steps concise enough to scan but specific enough to execute; for repeated patterns, the pattern once plus 2–3 representative paths — never an exhaustive enumeration; every reused function or utility named with its file path; a Verification section with runnable commands and expected results. Write it for someone who will implement it without being able to ask you follow-up questions. Add a diagram only when the change has real structure — the diagram is for the shape, the prose is for the substance.

## Phase 5 — Critique and finalize

Launch one critique agent (`subagent_type: "Plan"`) with the full plan text, using the CRITIQUE PROMPT appendix below. This pass replaces plan mode's human approval gate — treat its blockers the way you would treat a human rejection.

Apply blocker and should-fix findings by revising the plan file; move anything you cannot resolve autonomously into Open questions with the default you chose. Run the critique exactly once — do not loop. If the critique agent fails, write "critique pass skipped: <reason>" into Open questions and finalize anyway.

## Final message

Your final message is the deliverable for whoever invoked this skill — assume it is another agent that will parse it, not a human.

- Line 1, exactly: `Plan: <absolute plan file path>`
- Then the complete plan text verbatim.
- Only if the plan exceeds ~250 lines, return instead: the path line, Context and Assumptions in full, the numbered step titles, and Verification in full.

Then stop. The calling loop decides what happens next — this skill never implements.

## Available references

Inlined below as appendices (this install flattens the skill's reference files).

## ThreadHarbor adaptation notes (added at install, 2026-08-20)

Installed for ThreadHarbor's planning pipeline on the operator's order; source
authored for ThreadHarbor (v1.0.0). Two
adaptations for ThreadHarbor runs:

- If the Agent/Task subagent tool is unavailable in your run, use the skill's
  own fallbacks: run the recon axes yourself sequentially with the same report
  discipline, and use `consult_claude` as the Phase 5 critique agent — an
  independent Claude attacking the plan is exactly the second opinion this
  phase wants. `consult_codex` may serve as an extra architect perspective.
- The plans directory is your run's worktree: `<worktree>/.agents/plans/`.
  After this skill finishes, ThreadHarbor's own pipeline CONTINUES: the autoplan
  output feeds consortium_review(kind="plan") — the standard adversarial
  review stage — and then human plan approval, exactly as your role
  instructions describe. Autoplan's critique complements that stage, never
  replaces it.


---

# APPENDIX: EXPLORER PROMPTS

# Explore agent prompts (Phase 1)

Fill every `{variable}`. Launch all explorers in the same function-call block (no dependencies between them). Keep the output contract intact — the fixed sections are what make synthesis cheap.

## Explorer prompt template

```
You are doing read-only reconnaissance for an implementation plan. This is an autonomous
planning run — no human is available, and your report is the only channel back.

TASK BEING PLANNED:
{task}

WHAT THE ORCHESTRATOR ALREADY KNOWS:
{known_context — working directory, repo/branch, anything relevant from the conversation;
"nothing beyond the task" on a cold start}

YOUR SEARCH FOCUS (yours alone — other explorers cover other angles):
{focus}

Thoroughness: {medium | very thorough}. Research only — do not write code or files.
Prefer excerpts over whole files: report the smallest snippet that carries the finding,
with its absolute path and line numbers.

Report back in under 400 words with EXACTLY these sections:
1. Findings — bullets; every bullet cites an absolute file path (line numbers when they matter)
2. Reusable code — existing functions/utilities/patterns the plan should reuse instead of
   writing new code, each with its file path
3. Surprises & gotchas — anything that contradicts the task's framing or would change the approach
4. Critical files — 3-6 absolute paths most relevant to your focus
Be specific and evidence-based. Do not invent. If a section has nothing, write "none found".
```

## Default foci (rewrite each in the task's own vocabulary before use)

**Axis A — architecture & reuse**

> Map the existing code and architecture relevant to this task: how {affected area} works
> today, which modules own the behavior, the conventions in force, and which existing
> functions, utilities, and patterns should be reused instead of new code.

**Axis B — change surface**

> Find every file that will plausibly need modification for this task: entry points, call
> sites, configuration, schemas/migrations, docs, and the tests that cover them.
> Distinguish "must change" from "might change".

**Axis C — risk & verification**

> Identify risks, edge cases, and dependencies for this task: error handling, concurrency,
> backward compatibility, feature flags, external services — and how this area is tested
> today: frameworks, existing suites, and the exact commands to run them.

## Extra axes for sprawling tasks (4th–5th explorer only)

- **Prior art** — "Search git history and neighboring code for previous attempts or similar
  changes; report what was done, reverted, or left half-finished, with commits and paths."
- **Second subsystem** — clone Axis A, scoped to the other subsystem the task touches.
- **Contract surface** — "Find the external contracts this change could break: public APIs,
  events/queues, CLI flags, config formats, persisted data — each with its defining file."


---

# APPENDIX: ARCHITECT PROMPT

# Plan (architect) agent prompt (Phase 2)

One agent by default; 2–3 only on the trigger rule in SKILL.md, each with a different `{perspective}`, launched in the same function-call block. The output contract is restated inside the template so a `general-purpose` fallback behaves identically to the `Plan` type.

## Architect prompt template

```
You are designing an implementation plan for the task below. This is an autonomous run —
you will get no follow-up questions. Where requirements are ambiguous, choose the most
reasonable interpretation and record it as an explicit assumption; never leave a decision
implicit.

TASK:
{task}

REQUIREMENTS & CONSTRAINTS:
{constraints — from the invocation and conversation; include the working directory and
anything the task must not break}

WHAT EXPLORATION FOUND ({n} parallel explorers, synthesized by the orchestrator):
{synthesis — concrete filenames, code-path traces, the reusable functions/utilities with
their paths, the risks and testing setup. Write this so the agent never has to re-discover
Phase 1; include the contradictions you resolved and how.}

YOUR PERSPECTIVE:
{perspective — e.g. "the simplest change that could work" / "root cause, not workaround" /
"minimal diff"; for a single agent: "the most maintainable approach a staff engineer
would defend"}

This is read-only work: explore with Read/Glob/Grep and read-only Bash only; write no
files. Verify the exploration claims you rely on by reading the cited code yourself.

Produce a detailed implementation plan: step-by-step changes in execution order; which
files change and how; what existing code to reuse (with file paths); dependencies between
steps; risks with mitigations; and how to verify the result end-to-end with runnable
commands. Recommend exactly one approach.

End your response with:

### Critical Files for Implementation
3-5 absolute file paths most critical to this plan.

### Assumptions
Every assumption you made where requirements were ambiguous — one line each: the
assumption, plus what would change in the plan if it is wrong. Write "none" if none.
```

## Merging multiple plans

When 2–3 plans return, do not average them. Pick the approach that survives your Phase 3
file reading; you may pull individual steps from the runners-up, but attribute-by-blending
is how contradictions enter plans.


---

# APPENDIX: CRITIQUE PROMPT

# Critique agent prompt (Phase 5)

Run exactly once, after the plan file is written. Use `subagent_type: "Plan"` — a read-only architect whose job is to attack the plan, not rewrite it. This pass replaces plan mode's human approval gate.

## Critique prompt template

```
You are the final reviewer of an implementation plan produced by an autonomous planning
run. There is no human approval gate — your critique replaces it, so be adversarial and
concrete. Your job is to find what would make this plan fail in the hands of an
implementer who cannot ask questions.

TASK THE PLAN ADDRESSES:
{task}

THE PLAN (verbatim):
{full plan text}

Spot-check the plan against the actual codebase: read the files it cites — do not take
the plan's word for what they contain. Then evaluate:
1. Missing steps — what an implementer would hit that the plan does not cover
2. Wrong or stale facts — cited files, functions, or paths that do not match reality
3. Risks without mitigations — and the mitigation you would add
4. Assumptions — unstated ones, and stated ones that look wrong given the code
5. Verification gaps — would the Verification section actually catch a botched
   implementation? Are the commands runnable as written?
6. Scope creep — steps not needed for the stated task

Report in under 500 words:
- First line: VERDICT: sound  — or —  VERDICT: needs revision
- Then numbered findings, each with a severity (blocker / should-fix / nit), the plan
  section it targets, and a concrete fix.
Do not rewrite the plan. Do not praise. If you find nothing, output the sound verdict and stop.
```

## Incorporating findings

| Severity | Action |
|---|---|
| blocker | Revise the plan file before finalizing — non-negotiable |
| should-fix | Revise if the fix is cheap; otherwise move to Open questions with the default you chose |
| nit | Your discretion |

One pass only. Never re-run the critique after revising; unresolved disagreements go to
Open questions with the default the plan takes.


---

# APPENDIX: PLAN TEMPLATE

# Plan file template (Phase 4)

Fill every section. The rules in `{braces}` are writing guidance — replace them with real content; never leave them in the output.

```markdown
# {Task title — imperative, under 10 words}

## Context
{Why this change: the problem or need, what prompted it, the intended outcome. 2–5
sentences. End with the provenance line:}
Generated by /autoplan on {date} from: "{verbatim task args}". Exploration: {N} Explore
agents, {M} Plan agent(s), 1 critique pass.

## Assumptions
{Every decision made in place of asking a human — one bullet each:}
- **{assumption}** — if wrong: {what changes in this plan}
{If none: "None — the task was unambiguous."}

## Approach
{The ONE recommended approach in 1–2 paragraphs. No alternatives, no "options". Add a
mermaid or ASCII diagram ONLY if the change has real structure — dependency order, data
flow, a meaningful before/after. The diagram is for the shape; the prose is for the
substance.}

## Implementation steps
{Numbered, in execution order. Each step: what changes, in which file(s) — absolute
paths — and any dependency on earlier steps. For a pattern repeated across many files:
state the pattern once, then list 2–3 representative paths. Enough specificity to act;
nothing obvious restated, no generic advice.}

## Files & reuse
- Modify: {absolute paths; representative paths for repeated patterns}
- Create: {absolute paths}
- Reuse instead of writing new code: {function/utility — its file path — one line on why}

## Verification
{How to prove the change works end-to-end: exact commands in order (build, targeted
tests, run the app / hit the endpoint), the expected result of each, and what output
means failure. A verification section an agent cannot execute is a decoration.}

## Open questions
{Only items a human would have been asked, plus critique findings not resolvable
autonomously — each WITH the default this plan takes:}
- {question} — proceeding with: {default}
{If none: "None."}
```
