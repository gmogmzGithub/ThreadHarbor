# Documentation

The `site/` directory is a dependency-free static handbook for ThreadHarbor.
It explains the runtime boundary, configuration model, agent lifecycle, and
adapter safety rules without embedding deployment-specific data.

Preview it locally:

```sh
python3 -m http.server 8901 --directory docs/site
```

Validate the browser assets with:

```sh
node --check docs/site/assets/content.js
node --check docs/site/assets/app.js
```

For the complete clean-checkout validation and optional live-transport setup,
follow the [`local demo runbook`](local-demo.md).

Update `site/assets/content.js` when architecture or operational behavior
changes. Keep examples generic and never add credentials, private URLs, or
workspace exports.
