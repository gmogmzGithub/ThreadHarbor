# Contributor and agent guide

ThreadHarbor is a public, local-first workbench for building guarded AI agents.
It connects Slack threads to configurable agent roles, skills, model backends,
workspaces, and optional service adapters. Keep the core useful without
requiring any particular organization, repository, vendor account, or private
bridge.

## Repository map

- `threadharbor/` contains runtime code and guarded tools.
- `agents.d/` contains reloadable role prompts and model metadata.
- `skills/` contains generic, task-focused playbooks.
- `config/threadharbor.toml` is a safe example configuration; credentials belong
  only in an untracked `.env`.
- `slack/` contains the Slack app manifest and its setup notes.
- `docs/` contains the architecture and operating notes.

Use [`CONTEXT.md`](CONTEXT.md) as the canonical glossary for ThreadHarbor,
especially when adding a new adapter, role, skill, or deployment concept.

## Development

```sh
UV_NO_CONFIG=1 uv sync --locked --extra dev --default-index https://pypi.org/simple
./run-tests.sh
git diff --check
```

Use behavioral tests. Do not test implementation by reading source text or
matching source-code strings; exercise public functions, rendered output,
captured adapter calls, and persisted state instead.

## Safety and portability

- Never commit tokens, credentials, private URLs, user data, workspace exports,
  local database files, or customer-specific playbooks.
- Treat Slack, Jira, Git hosting, and MCP integrations as optional adapters.
  Keep their boundaries explicit and make authorization/configuration visible.
- Outbound messages and uploaded files must pass the privacy guards in
  `threadharbor/privacy.py`.
- New defaults must work from a clean checkout with public dependencies and no
  private filesystem paths.
- Keep role prompts concise, generic, and specific about their tools and
  completion criteria.

When behavior or architecture changes, update the relevant README or document
and add a regression test before declaring the change complete.
