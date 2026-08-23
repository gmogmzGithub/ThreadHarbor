# Debug-log collection

Debug bundles are the highest-value evidence for the debugging agent and the
engineers: they contain the app's local logs, container status, and
environment snapshot. Decide per issue whether they would materially help.

## When logs help

- Runtime failures: hangs, spinners that never finish, crashes, integrations
  stuck (e.g. "Checking..."), model errors, upload/download failures, MCP tool
  failures, container issues.
- Anything intermittent or environment-dependent.

## When logs are unnecessary

- Pure how-to questions and documented known issues with a config fix.
- Documented known issues with an already-open root-cause ticket: give the
  documented workaround and link the ticket — do NOT collect a per-user bundle
  unless the catalogue entry explicitly asks for one or the documented
  workaround fails for this user.
- Self-contained UI/copy/layout issues fully captured by a screenshot.
- Feature requests.

Rule of thumb: catalogue first. If the symptoms match a documented entry, the
documented response IS the response; logs only enter when the documented path
is exhausted.

## How to request them — ALWAYS use the request_debug_logs tool

Never type the instructions by hand. The tool posts the guided visual flow the
team knows: it tags the reporter, explains why you need the bundle (pass a
short context_message), then walks them through it with screenshots — the bug
icon in the top-right of the app, the red "Collect Debug Info" button, and
attaching the generated zip to the thread. It is localized (English/Japanese)
automatically.

After requesting, stop and wait for the upload; the zip arriving wakes you.
Then: attach_slack_file_to_jira(file_id, issue_key) → extract_debug_zip(file_id)
→ ack_debug_bundle(file_id) — ack is the single thank-you message; do not post
another. Investigate with list_debug_files / read_debug_file.

If the reporter already attached the bundle to the Jira ticket instead, use
extract_jira_debug_zip(issue_key, attachment_id) and skip the request.

## Reuse a recent bundle before asking again

A debug bundle captures roughly the last 24 hours of diagnostics for that
machine — not just the instant of one problem. So a bundle a reporter already
shared, even in a DIFFERENT thread for a DIFFERENT issue, very often already
contains what a new issue needs. Before you ever call request_debug_logs:

1. Call `find_recent_debug_bundles` and see what this reporter has already
   given you (their bundles are marked). ThreadHarbor should know what has already
   happened — do not act as if the thread started from nothing.
2. Judge time-relevance yourself. Each entry shows how long ago it was
   collected. If the new symptom clearly happened *after* the bundle was taken
   (e.g. they installed a new build since), or needs diagnostics that capture
   can't hold, the old bundle is stale — ask for a fresh one.
3. If a bundle is recent and plausibly covers the new issue, reuse it:
   `reuse_debug_bundle(file_id)`, then investigate with list_debug_files /
   read_debug_file. Tell the reporter you're doing this — e.g. "you shared logs
   a few minutes ago in the other thread, so I'll look at those first and only
   ask for a fresh bundle if we need one." That way they know you're not
   ignoring them, and they're not asked to repeat work.
4. Only if the reused bundle turns out not to cover the new issue do you then
   turn around and request fresh logs — say why the earlier ones weren't
   enough.

Never ask a reporter to collect the same logs twice, and never ask for logs a
bundle they *just* shared already covers.
