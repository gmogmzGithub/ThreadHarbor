# Slack app setup

`manifest.yaml` is a starting point for a ThreadHarbor Slack app using Socket
Mode. Review the scopes against the channels and adapters enabled in your own
deployment; remove scopes you do not need.

After applying the manifest:

1. Install the app and copy the bot token.
2. Create an app-level token with `connections:write`.
3. Put both values in the untracked `.env` as `SLACK_BOT_TOKEN` and
   `SLACK_APP_TOKEN`.
4. Invite the app to the configured channels.
5. Run `.venv/bin/threadharbor check` before starting the bot.

Use least-privilege scopes and separate apps/tokens for development and
production. Channel IDs, routing, and model settings remain in
`config/threadharbor.toml`.
