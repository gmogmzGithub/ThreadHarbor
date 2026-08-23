# Branching strategy

ThreadHarbor uses two protected long-lived branches:

- `develop` is the integration branch. Feature, bug-fix, documentation, and
  maintenance branches open pull requests into it.
- `main` is the release branch. It accepts pull requests from `develop` only.

## Day-to-day flow

1. Start from current `develop`.
2. Create a focused branch such as `feature/role-routing`,
   `fix/retry-backoff`, or `docs/quick-start`.
3. Open a pull request into `develop`. The public test gate must pass; an
   approval is optional, but the pull request and its discussion are retained.
4. When `develop` is stable and ready to release, open a pull request from
   `develop` into `main`. The branch-policy check rejects every other source
   branch for `main`.

## GitHub safeguards

Both `develop` and `main` require a pull request, an up-to-date passing test
gate, and resolved conversations. Direct pushes, force pushes, and branch
deletion are blocked, including for repository administrators. No approval
count is required, so a maintainer can merge a passing pull request without
waiting for another reviewer.

Dependabot targets `develop`, which keeps automated dependency changes out of
the release branch until they have passed the same integration path.
