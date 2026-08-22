# ThreadHarbor

ThreadHarbor is a self-hosted orchestration runtime for guarded AI agents that
operate inside real engineering workflows. It turns a Slack conversation into a
durable job that can gather evidence, choose a specialized role, consult one or
more models, use authorized tools, request human approval, change code in an
isolated worktree, open a merge request, watch CI, and report the result back to
the original thread.

The project focuses on the infrastructure around an agent, not only the model
call: routing, authorization, state, recovery, human control, privacy, and
observability. Slack is the current conversation transport; Jira, GitLab,
knowledge search, model providers, marketplace APIs, and external MCP services
are explicit adapters. A clean checkout can be developed and tested without
connecting any of them.

The canonical product vocabulary and system boundaries live in
[`CONTEXT.md`](CONTEXT.md).

## What the system can do

### Run a support-to-engineering workflow

ThreadHarbor can classify a report, route it to support, feature, incident, or
engineering roles, search permitted knowledge, look for an existing Jira issue,
collect attachments or a debug bundle, and keep the conversation tied to one
durable record. Optional follow-up sweeps can revisit unresolved threads and
summarize engineering activity.

### Carry an investigation into a code change

A debugging run can safely extract supplied evidence, read the selected
repository, create an isolated Git worktree, run tests, and draft an
implementation plan. Plans can be reviewed by Codex, Claude, or both, rendered
with a required architecture or flow diagram, and parked behind a human
approval gate before implementation continues.

When GitLab is connected, the same workflow can commit and push a branch, open
a draft merge request, inspect failed CI jobs, wait for pipelines, and report
the final delivery state. Merge operations require an explicit human request
and are recorded with that authorization.

### Coordinate multiple model backends

Roles can run through the OpenAI Agents SDK, a locally authenticated Codex CLI,
or a locally authenticated Claude CLI. Consultation tools let one run ask a
second model for a plan, review, or verdict while preventing recursive agent
spawning. Model selection and reasoning effort are configuration, not event-loop
code.

### Operate long-running work reliably

Conversations, model runs, tool events, files, approvals, investigations, CI
watches, release drafts, and operator notes are persisted in SQLite. Startup
catch-up, message deduplication, bounded retries, interrupted-run recovery,
sleep-gap detection, and stalled-run watchdogs allow work to survive process
restarts and transient provider or network failures.

### Automate release and channel operations

Configured jobs can monitor GitLab release pipelines, compose release notes,
accept revision feedback, wait for an authorized approval, and publish to a
target Slack channel. Channel profiles support mention-only general assistants,
agentic triage, regex triggers, curated skills, owner-controlled rules, direct
messages, and runtime onboarding when the app joins a new channel.

### Improve the agent without bypassing review

A dedicated self-improvement role can work against the ThreadHarbor repository
in its own worktree, run the repository's validation commands, and publish a
reviewable change. It uses the same tool authorization, isolation, and approval
boundaries as product-repository work.

## Architecture

```mermaid
flowchart LR
    Slack[Slack Socket Mode] --> Intake[Event normalization<br/>trust checks and deduplication]
    Intake --> State[(SQLite state)]
    Intake --> Router[Channel policy<br/>and role router]
    Router --> Agent[Role instructions<br/>and curated skills]
    Agent --> Executor{Model executor}
    Executor --> SDK[OpenAI Agents SDK<br/>and LiteLLM]
    Executor --> Codex[Codex CLI]
    Executor --> Claude[Claude CLI]
    Agent --> Bus[Per-run guarded tool bus]
    Bus --> SlackTools[Slack tools]
    Bus --> Jira[Jira adapter]
    Bus --> Repo[Git worktrees<br/>GitLab MRs and CI]
    Bus --> Knowledge[Knowledge and<br/>document proxy]
    Bus --> MCP[Role-gated MCP bridge]
    State --> Recovery[Retries, catch-up<br/>watches and recovery]
    State --> TUI[Textual operations console]
    Approval[Human approvals] --> Agent
    Approval --> Repo
```

The deterministic runtime owns policy and lifecycle; models supply reasoning.
Agent instructions are composed at run time from the shared safety preamble,
the selected role, channel policy, and reloadable skills. The role registry
then decides which callable tools exist for that run. CLI-backed models reach
those tools through an MCP-to-Unix-socket bridge carrying a per-run token, so a
model process does not receive ambient access to the runtime.

## Connection map

Every external connection is opt-in. Missing credentials disable or gracefully
degrade that capability instead of removing its extension point from the
system.

| Connection | Implemented capability | Activation boundary |
| --- | --- | --- |
| **Slack** | Socket Mode intake, threads, mentions, reactions, direct and group messages, user lookup, file collection, safe replies, edits, deletes, images, channel triggers, and channel onboarding | A live deployment needs a Slack app plus `SLACK_BOT_TOKEN` and `SLACK_APP_TOKEN`. Local tests and model smoke tests make no Slack writes. |
| **Jira** | JQL search, issue reads, duplicate-aware issue creation, comments, intake records, and attachment transfer from Slack | Optional. Enabled only when both `JIRA_EMAIL` and `JIRA_API_TOKEN` are present; partial credentials fail the configuration check. Project-specific policy remains deployment configuration. |
| **Git and GitLab** | Repository allowlist, public-repository bootstrap, isolated worktrees, guarded shell execution, commits, draft merge requests, explicit-human merges, CI failure inspection, pipeline waits, release watches, and branch ports | Local Git workflows need only an allowed repository. GitLab API operations use an authenticated `glab` session or `GITLAB_PUSH_TOKEN`. The Git-hosting boundary can be extended with another host adapter. |
| **Codex CLI** | Local-login model execution, session continuity, streaming tool events, and guarded MCP tools | Optional executor. Uses the operator's existing `codex login`; no API key is required. |
| **Claude CLI** | Local-login model execution, resumable sessions, streaming replies, permission hooks, and guarded MCP tools | Optional executor. Uses the operator's existing `claude auth`; no API key is required. |
| **OpenAI Agents SDK / LiteLLM** | API-backed role execution, structured classifier output, sessions, tool calls, usage, and model settings | Optional executor. Provider keys are required only for roles configured to use an API model. |
| **Knowledge-search proxy** | Read-only, source-clamped Slack knowledge search through a Glean-compatible local gateway, plus operator-approved Google Doc reads for release feedback | Optional. Configure `[mcp_bridge]` or `INTEGRATION_MCP_BRIDGE_URL`; failures return a bounded result and do not crash the run. |
| **Integration MCP bridge** | Discovers skills and tools and calls operator-granted external MCP capabilities from selected engineering roles | Optional and disabled by default. Requires `INTEGRATION_BRIDGE_URL`, `INTEGRATION_BRIDGE_TOKEN_FILE`, and a role allowlist. The proxy refuses Slack identity writes so external tools cannot speak as the configured integration identity. |
| **AI marketplace API** | Read-only listing lookup and search for diagnosing publication, ownership, visibility, and install problems | Optional. Configure the base URL and a legacy or service API key. Mutating marketplace calls are blocked from agent shell workflows. |
| **SQLite and local filesystem** | Durable workflow state, transcripts, approvals, notes, downloaded evidence, model sessions, worktrees, and recovery metadata | Built in. Runtime data stays under ignored `.local/` paths and is never part of the public repository. |

The bridge is deliberately generic: a deployment can expose services such as
documentation, source search, cloud operations, or other MCP servers without
hard-coding those systems into the router. Adding a connection still requires
an explicit adapter or bridge grant, configuration, authorization rules, and
failure tests; agents cannot discover new authority on their own.

## Guardrails and operational controls

- **Capability-based roles:** each role receives a curated toolset; a skill can
  guide behavior but cannot grant a capability.
- **Conversation- and run-scoped tools:** every call is bound to one durable
  conversation and one recorded run.
- **Repository isolation:** coding work happens in managed Git worktrees with
  an allowlisted repository root and a scrubbed subprocess environment.
- **Human authorization:** implementation plans can wait for approval, and an
  MR cannot be merged without the human's explicit request for that MR.
- **Outbound privacy checks:** Slack messages, Jira comments, and uploads pass
  deterministic secret, private-path, identity, and file-location guards.
- **Controlled external identity:** raw access to local bridges is blocked from
  repository shells; selected roles receive only the configured proxy surface.
- **Observable state:** the TUI exposes active runs, transcripts, tool events,
  failures, retries, model assignments, and operator controls.
- **Recoverable execution:** transient connect failures retry only before a
  tool could have executed, avoiding accidental duplicate writes.

These boundaries make the runtime useful as an AI-infrastructure reference:
the model is replaceable, but the control plane, audit trail, and operational
contracts remain stable.

## Extending ThreadHarbor

The main extension seams are version-controlled and reviewable:

- Add or modify a role in `agents.d/<role>/`.
- Add reusable task guidance under `skills/` and attach it to a role or channel.
- Register tools explicitly in `threadharbor/agents/registry.py`.
- Add a direct adapter around an external service, or grant selected roles
  access through the integration MCP bridge.
- Add repositories, channel policies, scheduled jobs, and release rules in an
  untracked deployment TOML.
- Select model backends per role without changing the intake or persistence
  layers.

The checked-in `integration` profile demonstrates the full support and
engineering pipeline. The `generic` profile is the portable starting point for
another team: it responds on mention with a smaller general-assistant toolset
and no product-specific support behavior.

## Quick start

Requirements: Python 3.12+, [`uv`](https://docs.astral.sh/uv/), and, for the
live end-to-end workflow, a Slack app configured for Socket Mode.

PNG plan diagrams additionally need the native Cairo library. On macOS,
install it with `brew install cairo`; Linux distributions should use their
native `cairo` package.

```sh
UV_NO_CONFIG=1 uv sync --locked --extra dev --default-index https://pypi.org/simple
cp .env.example .env
cp config/threadharbor.toml config/threadharbor.local.toml
./run-tests.sh
```

Keep deployment values out of the public example:

```dotenv
THREADHARBOR_CONFIG=config/threadharbor.local.toml
SLACK_BOT_TOKEN=xoxb-...
SLACK_APP_TOKEN=xapp-...
```

Replace the placeholder workspace, channel, maintainer, and repository values
in `config/threadharbor.local.toml`. Jira, GitLab, API-model, marketplace,
knowledge, and integration-bridge credentials can remain empty until that
connection is part of the deployment.

```sh
.venv/bin/threadharbor check
.venv/bin/threadharbor tui
```

Use `.venv/bin/threadharbor run` for a headless process.
`.venv/bin/python -m threadharbor` is equivalent to the installed command. The
[`local interview demo runbook`](docs/local-demo.md) separates the setup Codex
can validate from the Slack workspace and token steps that require a human.

## Verification

The repository uses behavioral tests around public functions, rendered output,
captured adapter calls, and persisted state. The full local gate contains more
than 2,100 automated tests, followed by whitespace validation:

```sh
./run-tests.sh
git diff --check
```

The two executor smoke tests use a tiny prompt, one guarded read tool, a
temporary SQLite database, and no Slack writes:

```sh
.venv/bin/python tests/smoke_cli_backends.py codex
.venv/bin/python tests/smoke_cli_backends.py claude
```

## Repository map

```text
threadharbor/       orchestration, state, adapters, tools, executors, and TUI
agents.d/           reloadable role instructions and model metadata
skills/             reusable task playbooks and reference material
config/             safe example configuration
slack/              Slack app manifest and setup notes
tests/              behavioral, integration, recovery, and executor tests
docs/               architecture, operations, development, and demo notes
```

## Security

Read [`SECURITY.md`](SECURITY.md) before deploying. Do not place secrets in
TOML, Markdown, tests, screenshots, SQLite files, or issue reports. The privacy
guard is part of the runtime contract; adapter implementations must not bypass
it.

## License

ThreadHarbor is released under the MIT License. See [`LICENSE`](LICENSE).
