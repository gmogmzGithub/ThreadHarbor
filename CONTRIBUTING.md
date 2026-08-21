# Contributing

Start with a focused issue or discussion for behavior changes. Keep changes
small, generic, and independently testable.

```sh
uv sync --extra dev
uv run python -m unittest -q
git diff --check
```

When changing dependencies, verify the lockfile against the public index:

```sh
UV_NO_CONFIG=1 uv lock --check --default-index https://pypi.org/simple
```

Do not commit `.env`, local databases, screenshots containing workspace data,
credentials, or organization-specific playbooks. New integrations should have
an explicit configuration boundary, authorization checks, failure handling, and
behavioral tests.
