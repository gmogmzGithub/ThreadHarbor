# Local demo runbook

This runbook separates what works from a clean checkout from the external
accounts needed for a live Slack demonstration. Jira, Git hosting, knowledge,
marketplace, model, and MCP connections remain available extension points; only
the connections used in a specific deployment need credentials.

## Repository-only baseline

No external account or secret is needed for this gate:

```sh
UV_NO_CONFIG=1 uv sync --locked --extra dev --default-index https://pypi.org/simple
./run-tests.sh
git diff --check
uv run threadharbor --help
```

The suite uses disposable repositories, temporary SQLite databases, captured
adapter calls, and fake transport responses. It exercises routing, roles,
approval rules, privacy checks, worktrees, CI monitoring, release automation,
retries, restart recovery, the guarded tool bus, and TUI behavior without
writing to a real service.

The static architecture handbook is also available offline:

```sh
python3 -m http.server 8901 --directory docs/site
```

Open `http://127.0.0.1:8901` and choose the technical view.

## Human setup for a live transport

1. Create or choose a disposable Slack workspace.
2. Create an app from `slack/manifest.yaml`, install it, and create an app-level
   token with `connections:write` for Socket Mode.
3. Copy the bot and app tokens into an untracked `.env`.
4. Invite the app to the channels used in the demonstration and copy their IDs.
5. Create a model API credential for the configured model.
6. Choose a disposable Git repository if demonstrating the coding workflow.
   Do not point a public demonstration at employer or customer source code.

Detailed Slack steps and least-privilege guidance are in
[`slack/README.md`](../slack/README.md).

## Local deployment configuration

```sh
cp .env.example .env
cp config/threadharbor.toml config/threadharbor.local.toml
```

Set the live transport and model values in `.env`:

```dotenv
THREADHARBOR_CONFIG=config/threadharbor.local.toml
SLACK_BOT_TOKEN=xoxb-...
SLACK_APP_TOKEN=xapp-...
OPENAI_API_KEY=...
```

In `config/threadharbor.local.toml`, replace the example workspace URL, channel
IDs, maintainer IDs, and repository paths. Keep only the channel entries needed
for the demo. A stable first flow uses `profile = "generic"`, which responds
only to direct mentions and carries no product-specific support catalogue.

Leave Jira, Git-hosting, marketplace, knowledge, and integration-bridge
credentials empty unless that adapter is being demonstrated. The runtime check
reports those adapters as optional rather than treating their absence as a
broken installation.

## Start and demonstrate

```sh
uv run threadharbor check
uv run threadharbor tui
```

The check validates configuration, required transport tokens, model selection,
repository paths, local state, and live Slack authentication. In the configured
generic channel, mention ThreadHarbor and ask it to summarize supplied material
or analyze a small engineering decision. Open the run in the TUI to show:

- the selected role and model policy;
- the live transcript and guarded tool calls;
- durable status, token accounting, retries, and failures;
- cancellation, requeue, catch-up, and model controls.

Press `q` to stop cleanly. `uv run threadharbor run` starts the same runtime
headlessly.

## Optional adapter demonstrations

- **Jira:** add both Jira environment values, then demonstrate search or intake
  against a disposable project.
- **GitLab:** authenticate `glab` or add `GITLAB_PUSH_TOKEN`, then demonstrate a
  worktree, draft merge request, and CI watch in a disposable repository.
- **MCP bridge:** configure its URL, token file, and exact role allowlist; show
  that unlisted roles cannot call it.
- **Knowledge or marketplace:** configure only read-only test endpoints and use
  synthetic data.

These are independent activation steps. A missing optional account should
reduce capability, not prevent the core checkout and test gate from working.
