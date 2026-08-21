# Contributing

Start with a focused issue or discussion for behavior changes. Keep changes
small, generic, and independently testable.

```sh
uv sync --extra dev
./run-tests.sh
git diff --check
```

`./run-tests.sh` validates the public lockfile and runs the full behavioral
test suite. GitHub Actions runs the same command for pushes and pull requests.

Do not commit `.env`, local databases, screenshots containing workspace data,
credentials, or organization-specific playbooks. New integrations should have
an explicit configuration boundary, authorization checks, failure handling, and
behavioral tests.
