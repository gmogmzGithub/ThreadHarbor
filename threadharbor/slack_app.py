"""Slack Bolt app (Socket Mode) -> IntakeService."""

from __future__ import annotations

import logging

from slack_bolt.adapter.socket_mode.async_handler import AsyncSocketModeHandler
from slack_bolt.async_app import AsyncApp

from .events import Inbound
from .runtime import Runtime

logger = logging.getLogger("threadharbor.slack")


def build_bolt_app(rt: Runtime) -> AsyncApp:
    app = AsyncApp(token=rt.cfg.slack_bot_token)

    @app.event("message")
    async def on_message(body, event):  # noqa: ANN001
        inbound = Inbound.from_slack_event(event, body.get("event_id"))
        assert rt.intake is not None
        await rt.intake.handle(inbound)

    # A true @-mention delivers BOTH an app_mention and a message event for the
    # same ts. Only the message event may enter intake: app_mention payloads
    # have type "app_mention" (rejected as non-user messages) and would consume
    # the dedupe slot first, silently poisoning the real message event. The
    # handler exists purely so Bolt doesn't log "unhandled request".
    @app.event("app_mention")
    async def on_app_mention(body):  # noqa: ANN001
        return

    @app.event("member_joined_channel")
    async def on_member_joined(event):  # noqa: ANN001
        assert rt.intake is not None
        await rt.intake.handle_member_joined(event)

    @app.event("reaction_added")
    async def on_reaction_added(event):  # noqa: ANN001
        assert rt.intake is not None
        await rt.intake.handle_reaction_added(event)

    # agent_view (Agent messaging experience) lifecycle events. DMs themselves
    # arrive as message.im and go through intake's DM redirect; these two just
    # need clean acks so the agent surface sees a responsive app.
    @app.event("app_home_opened")
    async def on_app_home_opened(body):  # noqa: ANN001
        return

    @app.event("app_context_changed")
    async def on_app_context_changed(body):  # noqa: ANN001
        return

    return app


class SlackService:
    """Owns the Socket Mode connection lifecycle."""

    def __init__(self, rt: Runtime) -> None:
        if not rt.cfg.slack_app_token:
            raise RuntimeError(
                "SLACK_APP_TOKEN (xapp-, connections:write) is required for Socket Mode. "
                "Create it under the Slack app's Basic Information page and add it to .env."
            )
        self.rt = rt
        self.app = build_bolt_app(rt)
        self.handler = AsyncSocketModeHandler(self.app, rt.cfg.slack_app_token)

    async def start(self) -> None:
        self.rt.bus.publish("slack.connecting")
        await self.handler.start_async()

    async def connect(self) -> None:
        self.rt.bus.publish("slack.connecting")
        await self.handler.connect_async()
        self.rt.bus.publish("slack.connected")

    async def close(self) -> None:
        try:
            await self.handler.close_async()
        except Exception:  # noqa: BLE001
            logger.exception("error closing socket mode handler")
