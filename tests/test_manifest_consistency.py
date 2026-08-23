"""Guards against the 2026-07-23 reaction-echo outage: the reaction_added
handler shipped in code but slack/manifest.yaml never subscribed the event, so
Socket Mode delivered nothing and the feature silently did nothing live.

The durable invariant: the set of Slack events the code registers an
@app.event handler for MUST equal the set the manifest subscribes to. A handler
without a subscription is a silently-dead feature; a subscription without a
handler makes Bolt log "unhandled request" noise. Either direction is a bug.
"""

from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import yaml

from threadharbor import db
from threadharbor.bus import Bus
from threadharbor.config import Config, DEFAULT_CONFIG_PATH
from threadharbor.runtime import Runtime

ENV = {"SLACK_BOT_TOKEN": "xoxb-test-not-real"}
MANIFEST_PATH = Path(__file__).resolve().parents[1] / "slack" / "manifest.yaml"


def _normalize(event_type: str) -> str:
    """A single @app.event("message") handler serves every message.* subtype
    (message.im / message.groups / message.channels / …). Collapse them so the
    two sides compare apples to apples."""
    if event_type == "message" or event_type.startswith("message."):
        return "message"
    return event_type


class _RecordingApp:
    def __init__(self, **kwargs):
        self.handlers: dict[str, list] = {}

    def event(self, event_type: str):
        def decorator(fn):
            self.handlers.setdefault(event_type, []).append(fn)
            return fn
        return decorator


class ManifestConsistencyTests(unittest.TestCase):
    def _code_events(self) -> set[str]:
        from unittest.mock import patch

        with TemporaryDirectory() as tmp:
            cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
            cfg.state_db = Path(tmp) / "state.sqlite"
            conn = db.connect(cfg.state_db)
            db.init_schema(conn)
            rt = Runtime(cfg=cfg, conn=conn, bus=Bus(), slack=None)  # type: ignore[arg-type]
            recorder = _RecordingApp()
            with patch("threadharbor.slack_app.AsyncApp", return_value=recorder):
                from threadharbor.slack_app import build_bolt_app
                build_bolt_app(rt)
            conn.close()
            return {_normalize(e) for e in recorder.handlers}

    def _manifest_events(self) -> set[str]:
        data = yaml.safe_load(MANIFEST_PATH.read_text())
        bot_events = data["settings"]["event_subscriptions"]["bot_events"]
        return {_normalize(e) for e in bot_events}

    def test_handlers_and_subscriptions_match(self) -> None:
        code = self._code_events()
        manifest = self._manifest_events()
        unsubscribed = code - manifest
        unhandled = manifest - code
        self.assertEqual(
            unsubscribed, set(),
            f"@app.event handler(s) with no manifest subscription (silently dead "
            f"until subscribed): {sorted(unsubscribed)}",
        )
        self.assertEqual(
            unhandled, set(),
            f"manifest subscribes event(s) with no handler (Bolt logs unhandled "
            f"request): {sorted(unhandled)}",
        )

    def test_reaction_added_is_subscribed(self) -> None:
        # The specific regression: the echo feature needs this event live.
        self.assertIn("reaction_added", self._manifest_events())

    def test_reactions_read_scope_present(self) -> None:
        data = yaml.safe_load(MANIFEST_PATH.read_text())
        scopes = data["oauth_config"]["scopes"]["bot"]
        # reaction_added delivery requires reactions:read, not just :write.
        self.assertIn("reactions:read", scopes)
        self.assertIn("reactions:write", scopes)


if __name__ == "__main__":
    unittest.main()
