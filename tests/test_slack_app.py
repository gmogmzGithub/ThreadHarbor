"""Coverage tests for threadharbor.slack_app — Socket Mode service and Bolt app wiring.

Exercises build_bolt_app (event registration + dispatch), SlackService
lifecycle (start, connect, close with and without errors), and the
missing-app-token guard.
"""

from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock, patch

from threadharbor import db
from threadharbor.bus import Bus
from threadharbor.config import Config, DEFAULT_CONFIG_PATH
from threadharbor.events import Inbound
from threadharbor.runtime import Runtime

ENV = {"SLACK_BOT_TOKEN": "xoxb-test-not-real"}


def _make_rt(tmp: str, *, app_token: str | None = "xapp-fake-token"):
    cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
    cfg.state_db = Path(tmp) / "state.sqlite"
    cfg.slack_app_token = app_token
    conn = db.connect(cfg.state_db)
    db.init_schema(conn)
    rt = Runtime(cfg=cfg, conn=conn, bus=Bus(), slack=None)  # type: ignore[arg-type]
    return rt


class _RecordingApp:
    """Captures event handlers registered by build_bolt_app without Bolt."""

    def __init__(self, **kwargs):
        self.handlers: dict[str, list] = {}

    def event(self, event_type: str):
        def decorator(fn):
            self.handlers.setdefault(event_type, []).append(fn)
            return fn
        return decorator


class BuildBoltAppTests(unittest.IsolatedAsyncioTestCase):
    async def test_on_message_dispatches_to_intake(self) -> None:
        with TemporaryDirectory() as tmp:
            rt = _make_rt(tmp)
            intake = MagicMock()
            intake.handle = AsyncMock()
            rt.intake = intake

            recorder = _RecordingApp()
            with patch("threadharbor.slack_app.AsyncApp", return_value=recorder):
                from threadharbor.slack_app import build_bolt_app
                build_bolt_app(rt)

            self.assertIn("message", recorder.handlers)
            handler = recorder.handlers["message"][0]

            body = {"event_id": "Ev01"}
            event = {"type": "message", "channel": "C1", "ts": "1.0", "user": "U1", "text": "help"}
            await handler(body, event)

            intake.handle.assert_called_once()
            arg = intake.handle.call_args[0][0]
            self.assertIsInstance(arg, Inbound)
            self.assertEqual(arg.channel_id, "C1")
            rt.conn.close()

    async def test_member_joined_dispatches_to_intake(self) -> None:
        with TemporaryDirectory() as tmp:
            rt = _make_rt(tmp)
            intake = MagicMock()
            intake.handle_member_joined = AsyncMock()
            rt.intake = intake

            recorder = _RecordingApp()
            with patch("threadharbor.slack_app.AsyncApp", return_value=recorder):
                from threadharbor.slack_app import build_bolt_app
                build_bolt_app(rt)

            handler = recorder.handlers["member_joined_channel"][0]
            event = {"type": "member_joined_channel", "channel": "C1", "user": "U1"}
            await handler(event)
            intake.handle_member_joined.assert_called_once_with(event)
            rt.conn.close()

    async def test_reaction_added_dispatches_to_intake(self) -> None:
        with TemporaryDirectory() as tmp:
            rt = _make_rt(tmp)
            intake = MagicMock()
            intake.handle_reaction_added = AsyncMock()
            rt.intake = intake

            recorder = _RecordingApp()
            with patch("threadharbor.slack_app.AsyncApp", return_value=recorder):
                from threadharbor.slack_app import build_bolt_app
                build_bolt_app(rt)

            handler = recorder.handlers["reaction_added"][0]
            event = {"type": "reaction_added", "reaction": "threadharbor_ack",
                     "user": "U1", "item": {"type": "message", "channel": "C1", "ts": "1.0"}}
            await handler(event)
            intake.handle_reaction_added.assert_called_once_with(event)
            rt.conn.close()

    async def test_noop_handlers_return_none(self) -> None:
        with TemporaryDirectory() as tmp:
            rt = _make_rt(tmp)
            recorder = _RecordingApp()
            with patch("threadharbor.slack_app.AsyncApp", return_value=recorder):
                from threadharbor.slack_app import build_bolt_app
                build_bolt_app(rt)

            for event_type in ("app_mention", "app_home_opened", "app_context_changed"):
                self.assertIn(event_type, recorder.handlers, f"missing handler for {event_type}")
                handler = recorder.handlers[event_type][0]
                result = await handler({})
                self.assertIsNone(result)
            rt.conn.close()


class SlackServiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_init_requires_app_token(self) -> None:
        with TemporaryDirectory() as tmp:
            rt = _make_rt(tmp, app_token=None)
            from threadharbor.slack_app import SlackService
            with self.assertRaises(RuntimeError) as cm:
                SlackService(rt)
            self.assertIn("SLACK_APP_TOKEN", str(cm.exception))
            rt.conn.close()

    async def test_start_calls_handler_start(self) -> None:
        with TemporaryDirectory() as tmp:
            rt = _make_rt(tmp)
            with patch("threadharbor.slack_app.AsyncSocketModeHandler") as MockHandler, \
                 patch("threadharbor.slack_app.build_bolt_app") as mock_build:
                mock_build.return_value = MagicMock()
                handler_inst = MagicMock()
                handler_inst.start_async = AsyncMock()
                MockHandler.return_value = handler_inst

                from threadharbor.slack_app import SlackService
                svc = SlackService(rt)
                svc.handler = handler_inst

                queue = rt.bus.subscribe()
                await svc.start()

                handler_inst.start_async.assert_called_once()
                topics = []
                while not queue.empty():
                    topics.append(queue.get_nowait()["topic"])
                self.assertIn("slack.connecting", topics)
                rt.conn.close()

    async def test_connect_publishes_connected(self) -> None:
        with TemporaryDirectory() as tmp:
            rt = _make_rt(tmp)
            with patch("threadharbor.slack_app.AsyncSocketModeHandler") as MockHandler, \
                 patch("threadharbor.slack_app.build_bolt_app") as mock_build:
                mock_build.return_value = MagicMock()
                handler_inst = MagicMock()
                handler_inst.connect_async = AsyncMock()
                MockHandler.return_value = handler_inst

                from threadharbor.slack_app import SlackService
                svc = SlackService(rt)
                svc.handler = handler_inst

                queue = rt.bus.subscribe()
                await svc.connect()

                handler_inst.connect_async.assert_called_once()
                topics = []
                while not queue.empty():
                    topics.append(queue.get_nowait()["topic"])
                self.assertIn("slack.connecting", topics)
                self.assertIn("slack.connected", topics)
                rt.conn.close()

    async def test_close_success(self) -> None:
        with TemporaryDirectory() as tmp:
            rt = _make_rt(tmp)
            with patch("threadharbor.slack_app.AsyncSocketModeHandler") as MockHandler, \
                 patch("threadharbor.slack_app.build_bolt_app") as mock_build:
                mock_build.return_value = MagicMock()
                handler_inst = MagicMock()
                handler_inst.close_async = AsyncMock()
                MockHandler.return_value = handler_inst

                from threadharbor.slack_app import SlackService
                svc = SlackService(rt)
                svc.handler = handler_inst
                await svc.close()
                handler_inst.close_async.assert_called_once()
                rt.conn.close()

    async def test_close_swallows_error(self) -> None:
        with TemporaryDirectory() as tmp:
            rt = _make_rt(tmp)
            with patch("threadharbor.slack_app.AsyncSocketModeHandler") as MockHandler, \
                 patch("threadharbor.slack_app.build_bolt_app") as mock_build:
                mock_build.return_value = MagicMock()
                handler_inst = MagicMock()
                handler_inst.close_async = AsyncMock(side_effect=RuntimeError("gone"))
                MockHandler.return_value = handler_inst

                from threadharbor.slack_app import SlackService
                svc = SlackService(rt)
                svc.handler = handler_inst
                await svc.close()
                rt.conn.close()


if __name__ == "__main__":
    unittest.main()
