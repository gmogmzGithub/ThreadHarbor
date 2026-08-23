# Optional Jira intake

Use this reference only when a Jira adapter is configured and the request has
been authorized for ticketing.

1. Search for an active duplicate using the configured project key.
2. Prefer updating an existing issue over creating a duplicate.
3. Include the incident record fields and a safe Slack thread link.
4. Never copy secrets, raw private logs, local filesystem paths, or unrelated
   personal data into Jira.
5. Return the issue key and the next owner to the Slack thread.
