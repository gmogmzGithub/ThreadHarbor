# Local interview demo

This runbook brings up ThreadHarbor with Slack as the conversation transport
and local CLI-backed models. Jira, Git hosting, API-model providers, and the MCP
bridge remain available adapters; they do not need credentials for this demo.

## Verified local baseline

```sh
UV_NO_CONFIG=1 uv sync --locked --extra dev --default-index https://pypi.org/simple
./run-tests.sh
.venv/bin/python tests/smoke_cli_backends.py codex
.venv/bin/python tests/smoke_cli_backends.py claude
```

The smoke tests use a tiny prompt, one guarded read tool, local CLI login, a
temporary SQLite database, and no Slack writes.

## Human-only Slack setup

1. Create or choose a disposable Slack workspace for the demo.
2. Create an app from `slack/manifest.yaml`, install it, and create an app-level
   token with `connections:write` for Socket Mode.
3. Copy the bot token and app token into an untracked `.env`.
4. Invite the app to the channels used in the demo and copy their channel IDs.
5. Choose a disposable Git repository that the coding workflow may inspect or
   change. Do not point an interview demo at an employer or customer repository.

## Local deployment configuration

```sh
cp .env.example .env
cp config/threadharbor.toml config/threadharbor.local.toml
```

Set this in `.env`:

```dotenv
THREADHARBOR_CONFIG=config/threadharbor.local.toml
SLACK_BOT_TOKEN=xoxb-...
SLACK_APP_TOKEN=xapp-...
```

In `config/threadharbor.local.toml`, replace the example workspace URL, channel
IDs, maintainer user IDs, and repository paths. Keep only the channel entries
you intend to demonstrate. A stable first demo uses a channel with
`profile = "generic"`; ThreadHarbor responds there only when directly
mentioned. Leave the Jira, Git-hosting, and integration-bridge credentials
empty unless that adapter is part of the demo.

The checked-in roles use both local model CLIs. Confirm their login state with:

```sh
codex login status
claude auth status
```

## Start and demonstrate

```sh
.venv/bin/threadharbor check
.venv/bin/threadharbor tui
```

The check must pass before the interview. In Slack, directly mention
ThreadHarbor in the configured generic channel and ask it to summarize supplied
material or explain a small engineering decision. In the TUI, open the run to
show the selected role, live transcript, tool calls, durable state, and terminal
status. Press `q` to stop cleanly.

If Slack is unavailable during the interview, use the two CLI smoke commands as
the backup demonstration of model execution, guarded tools, transcripts, and
local state.
