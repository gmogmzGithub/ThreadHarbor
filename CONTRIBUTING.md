# Contributing

Start with a focused issue or discussion for behavior changes. Keep changes
small, generic, and independently testable.

Follow the [branching strategy](docs/development/branching-strategy.md): open
feature and bug-fix pull requests into `develop`; promote `develop` to `main`
only when it is ready to release.

```sh
UV_NO_CONFIG=1 uv sync --locked --extra dev --default-index https://pypi.org/simple
./run-tests.sh
git diff --check
```

`./run-tests.sh` validates the public lockfile and runs the full behavioral
test suite. GitHub Actions runs the same command for pushes and pull requests.

Do not commit `.env`, local databases, screenshots containing workspace data,
credentials, or organization-specific playbooks. New integrations should have
an explicit configuration boundary, authorization checks, failure handling, and
behavioral tests.
