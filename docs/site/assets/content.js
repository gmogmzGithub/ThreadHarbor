/* ThreadHarbor handbook content. Keep this file generic and deployment-safe. */
(function () {
  var pages = {
    overview: {
      id: "overview", ix: "01", title: "Overview", kicker: "The runtime boundary",
      short: "How Slack, agents, state, and adapters fit together.",
      simple: "<h2>What ThreadHarbor does</h2><p>ThreadHarbor turns a Slack thread into a durable work session. A configurable role reads the thread, uses only its registered tools, and returns a safe result.</p><h3>Core boundary</h3><p>Slack events enter through Socket Mode. The router creates or resumes a session. The executor runs the selected model and skills. Guarded adapters handle any external action.</p>",
      technical: "<h2>Runtime path</h2><p><code>threadharbor/slack_app.py</code> receives events, <code>threadharbor/events.py</code> normalizes them, and <code>threadharbor/manager.py</code> schedules one worker per conversation. State is persisted in SQLite. Tools are registered by role and outbound content passes <code>threadharbor/privacy.py</code>.</p><pre><code>Slack -> event normalization -> conversation queue -> role executor -> guarded adapter</code></pre>"
    },
    configuration: {
      id: "configuration", ix: "02", title: "Configuration", kicker: "Make deployment choices explicit",
      short: "Channels, models, repositories, and optional bridges.",
      simple: "<h2>Safe defaults</h2><p>The checked-in TOML contains placeholders only. Put credentials in <code>.env</code>, replace channel IDs and paths, and enable adapters deliberately.</p><h3>Important sections</h3><ul><li><code>[slack]</code> and <code>[[channels]]</code> control intake.</li><li><code>[models]</code> selects executors.</li><li><code>[repos]</code> and <code>[[repositories]]</code> define permitted checkouts.</li><li><code>[integration_bridge]</code> is opt-in.</li></ul>",
      technical: "<h2>Configuration boundary</h2><p><code>threadharbor/config.py</code> parses TOML and environment overrides into an immutable runtime configuration. Repository entries are static; unknown references are rejected. Bridge access requires both an allowed role and an existing token file.</p>"
    },
    agents: {
      id: "agents", ix: "03", title: "Agents and skills", kicker: "Behavior is reloadable text",
      short: "Role prompts, playbooks, and routing.",
      simple: "<h2>Change behavior without changing the event loop</h2><p>Each role has an <code>agent.toml</code> and <code>AGENTS.md</code>. Reusable skills live under <code>skills/</code>. The runtime composes the privacy preamble, shared guidance, role prompt, and selected skills for each run.</p>",
      technical: "<h2>Prompt composition</h2><p><code>threadharbor/agentspec.py</code> discovers role metadata and <code>threadharbor/agents/instructions.py</code> composes the prompt. The tool registry is the enforcement boundary; prompt text cannot grant a capability that the role does not have.</p>"
    },
    adapters: {
      id: "adapters", ix: "04", title: "Adapters and safety", kicker: "External systems stay behind seams",
      short: "Jira, Git hosting, MCP, and model providers are optional.",
      simple: "<h2>Integrations are opt-in</h2><p>ThreadHarbor can connect to ticketing, Git hosting, and MCP services, but the core does not assume any tenant, project, or identity. Configure an adapter, grant only the required role, and keep writes reviewable.</p><h3>Privacy contract</h3><p>Do not send credentials, raw private logs, unrelated personal data, or local paths to external systems.</p>",
      technical: "<h2>Authorization path</h2><p>A model can request only tools registered for its role. Tool implementations receive a runtime context, validate inputs, and route outbound text through the privacy checks. The MCP bridge additionally refuses identity-bearing Slack writes so the bot cannot silently impersonate an operator.</p>"
    },
    operations: {
      id: "operations", ix: "05", title: "Operations", kicker: "Run it and verify it",
      short: "Install, check, observe, and test.",
      simple: "<h2>Run locally</h2><pre><code>UV_NO_CONFIG=1 uv sync --locked --extra dev --default-index https://pypi.org/simple\ncp .env.example .env\ncp config/threadharbor.toml config/threadharbor.local.toml\n.venv/bin/threadharbor check\n.venv/bin/threadharbor tui</code></pre><p>Set <code>THREADHARBOR_CONFIG=config/threadharbor.local.toml</code> in <code>.env</code>. The TUI shows active runs and transcripts. The headless command is <code>.venv/bin/threadharbor run</code>.</p>",
      technical: "<h2>Validation</h2><p>Run <code>./run-tests.sh</code> and <code>git diff --check</code>. Keep <code>.local/</code>, credentials, and workspace-specific configuration out of version control.</p>"
    }
  };
  var nav = [{group: "ThreadHarbor", items: ["overview", "configuration", "agents", "adapters", "operations"]}];
  window.integration = {meta: {generated: "source"}, nav: nav, flat: nav[0].items, pages: pages};
})();
