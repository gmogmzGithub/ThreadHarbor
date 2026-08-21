# ThreadHarbor

ThreadHarbor is a self-hosted Slack workflow runtime for building guarded,
multi-agent integrations. It turns a Slack thread into a durable work session,
routes the work through configurable roles, and exposes only the tools granted
to that role.

The project is intentionally integration-shaped rather than tied to one
company or product. Slack is the current transport, while Jira, Git hosting,
MCP servers, and model providers are optional adapters configured by the
operator.

The project vocabulary and boundaries are recorded in
[`CONTEXT.md`](CONTEXT.md).

## What it provides

- Slack Socket Mode intake with thread-aware routing and deduplication.
- Durable SQLite state for conversations, runs, transcripts, files, and
  approvals.
- Reloadable agent roles and Markdown skills under `agents.d/` and `skills/`.
- OpenAI Agents SDK, Codex CLI, and Claude CLI execution paths.
- A guarded tool bus with privacy checks for outbound text and file uploads.
- Optional ticketing, Git hosting, knowledge-search, and MCP bridge adapters.
- A Textual TUI for monitoring runs, transcripts, retries, and model settings.

## Architecture

```text
Slack Socket Mode
        |
        v
event normalization -> thread/session state -> role router
                                             |
                                             v
                                  model executor + skills
                                             |
                                             v
                              guarded tool bus / adapters
                                             |
                         Slack replies, tickets, repos, MCP tools
```

Agent instructions are composed at runtime from the privacy preamble, the
shared role guidance, the selected role, and any skills listed in its
`agent.toml`. This makes workflows easy to extend without changing the event
loop, while the tool registry remains the enforcement boundary.

## Quick start

Requirements: Python 3.12+, [`uv`](https://docs.astral.sh/uv/), and a Slack app
configured for Socket Mode.

PNG plan diagrams additionally need the native Cairo library. On macOS,
install it with `brew install cairo`; Linux distributions should use their
native `cairo` package.

```sh
uv sync --extra dev
cp .env.example .env
```

Fill in the Slack tokens and at least one model provider credential in `.env`,
then adjust `config/threadharbor.toml` for your workspace. The checked-in
configuration contains placeholders only; replace channel IDs, user IDs, model
names, and repository paths before connecting a live workspace.

```sh
uv run threadharbor check
uv run threadharbor tui
```

Use `uv run threadharbor run` for a headless process. `python -m threadharbor`
is equivalent to the installed command.

## Configuration

Non-secret settings live in
[`config/threadharbor.toml`](config/threadharbor.toml). Environment variables
are documented in [`.env.example`](.env.example). The most important settings
are:

- `[slack]` and `[[channels]]` for intake and routing.
- `[models]` and `agents.d/*/agent.toml` for executor selection.
- `[repos]` and `[[repositories]]` for explicitly permitted checkouts.
- `[integration_bridge]` for an optional local MCP proxy. Leave it disabled
  unless the operator has deliberately configured one.

The application does not discover or authorize arbitrary tools at runtime. Add
an adapter to the registry, define its configuration, and test its authorization
and failure behavior.

## Project structure

```text
threadharbor/       runtime, state, adapters, tools, and TUI
agents.d/           agent roles and model metadata
skills/             reusable playbooks and reference material
config/             safe example configuration
slack/              example Slack app manifest and setup notes
tests/              behavioral and integration tests
docs/               architecture and operations notes
```

## Security

Read [SECURITY.md](SECURITY.md) before deploying. Do not place secrets in TOML,
Markdown, tests, screenshots, SQLite files, or issue reports. The privacy guard
is part of the runtime contract; adapter implementations must not bypass it.

## License

ThreadHarbor is released under the MIT License. See [LICENSE](LICENSE).
