"""Slack tools coverage: uncovered tools and edge cases."""

from __future__ import annotations

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from agents.tool_context import ToolContext

from threadharbor import db
from threadharbor.bus import Bus
from threadharbor.config import Config, DEFAULT_CONFIG_PATH
from threadharbor.convo import Conversation, insert_conversation
from threadharbor.privacy import PrivacyError
from threadharbor.runs import RunRecorder
from threadharbor.runtime import Runtime
from threadharbor.tools import ToolCtx
from threadharbor.tools.slack_tools import (
    MAX_CLOSEOUT_CHARS,
    MAX_REPLY_CHARS,
    _prepare_outbound,
    _unescape_slack_controls,
    closeout,
    delete_slack_reply,
    edit_slack_reply,
    get_thread_transcript,
    get_user_info,
    react_to_message,
    read_support_reference,
    request_debug_logs,
    set_status,
    slack_reply,
    slack_reply_with_image,
)

ENV = {
    "SLACK_BOT_TOKEN": "xoxb-test-not-real",
    "SUPPORT_ENGINEERING_CHANNEL_ID": "C0ENG",
}


class FakeSlack:
    def __init__(self) -> None:
        self.posted: list[dict] = []
        self.reactions: list[dict] = []
        self.updated: list[dict] = []
        self.deleted: list[dict] = []
        self.statuses: list[dict] = []

    async def post_message(self, channel, text, *, thread_ts=None) -> str:
        self.posted.append({"channel": channel, "text": text, "thread_ts": thread_ts})
        return f"{len(self.posted)}.000000"

    async def add_reaction(self, channel, ts, name) -> None:
        self.reactions.append({"channel": channel, "ts": ts, "name": name})

    async def update_message(self, channel, ts, text) -> None:
        self.updated.append({"channel": channel, "ts": ts, "text": text})

    async def delete_message(self, channel, ts) -> None:
        self.deleted.append({"channel": channel, "ts": ts})

    async def fetch_thread(self, channel, root_ts) -> list[dict]:
        return [{"ts": root_ts, "user": "U0USER", "text": "help"}]

    async def user_identity(self, user_id) -> dict:
        return {"user_id": user_id, "name": "Test User", "ldap": "tuser"}

    async def upload_file_reply(self, channel, root_ts, path, text, *, alt_text=None, visibility_timeout_seconds=None) -> str:
        self.posted.append({"channel": channel, "text": text, "file": str(path), "thread_ts": root_ts})
        return f"{len(self.posted)}.000000"

    async def set_thread_status(self, channel, ts, text, *, card_text=None) -> None:
        self.statuses.append({"channel": channel, "thread_ts": ts,
                              "status": text, "card_text": card_text})

    async def get_permalink(self, channel, ts) -> str:
        return f"https://example.slack.com/archives/{channel}/p{ts.replace('.', '')}"


class UnescapeControlsTests(unittest.TestCase):
    def test_unescape_mention(self) -> None:
        self.assertEqual(_unescape_slack_controls("&lt;@U123&gt;"), "<@U123>")

    def test_unescape_channel(self) -> None:
        self.assertEqual(_unescape_slack_controls("&lt;#C123&gt;"), "<#C123>")

    def test_unescape_url(self) -> None:
        result = _unescape_slack_controls("&lt;https://example.com&gt;")
        self.assertEqual(result, "<https://example.com>")

    def test_no_unescape_normal(self) -> None:
        self.assertEqual(_unescape_slack_controls("hello &lt;world&gt;"), "hello &lt;world&gt;")

    def test_unescape_special_command(self) -> None:
        self.assertEqual(_unescape_slack_controls("&lt;!here&gt;"), "<!here>")


class PrepareOutboundTests(unittest.TestCase):
    def test_empty_raises(self) -> None:
        with self.assertRaises(PrivacyError):
            _prepare_outbound("", "test")

    def test_whitespace_only_raises(self) -> None:
        with self.assertRaises(PrivacyError):
            _prepare_outbound("   ", "test")

    def test_valid_text(self) -> None:
        result = _prepare_outbound("Hello world", "test")
        self.assertEqual(result, "Hello world")

    def test_outbound_path_is_wired_to_the_privacy_guard(self) -> None:
        # Regression guard: every Slack-bound string must pass through
        # assert_safe_public_text. This asserts the wiring behaviourally --
        # commenting the call out fails here -- rather than by grepping the
        # source for the identifier, which AGENTS.md forbids and which a
        # surviving docstring mention would satisfy anyway.
        with self.assertRaises(PrivacyError) as ctx:
            _prepare_outbound(
                "you can rm -rf threadharbor-managed to start clean", "test"
            )
        self.assertEqual(ctx.exception.code, "managed_dir_destruction")


class SlackToolTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        cfg.state_db = Path(self.tmp.name) / "state.sqlite"
        cfg.sessions_db = Path(self.tmp.name) / "sessions.sqlite"
        self.conn = db.connect(cfg.state_db)
        db.init_schema(self.conn)
        self.slack = FakeSlack()
        self.rt = Runtime(cfg=cfg, conn=self.conn, bus=Bus(), slack=self.slack)  # type: ignore[arg-type]
        self.rt.bot_user_id = "U0BOT"
        self.conv = insert_conversation(
            self.conn,
            Conversation(
                channel_id="C0HELP", root_ts="100.000", root_text="help",
                user_id="U0USER",
            ),
        )

    async def asyncTearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

    async def test_set_thread_language_is_the_agentic_lever(self) -> None:
        from threadharbor.convo import get_conversation
        from threadharbor.tools.slack_tools import set_thread_language

        ctx = self._toolctx()
        ctx.job_payload["_last_status"] = "Reading the thread..."
        result = await self._invoke(set_thread_language, ctx, language="ja")
        self.assertIn("set to ja", result)
        self.assertEqual(get_conversation(self.conn, "C0HELP", "100.000").language, "ja")
        self.assertEqual(ctx.conv.language, "ja")  # in-memory conv refreshed
        # The status card re-asserts immediately in the new language context.
        self.assertTrue(self.slack.statuses)
        result = await self._invoke(set_thread_language, ctx, language="en")
        self.assertEqual(get_conversation(self.conn, "C0HELP", "100.000").language, "en")

    async def test_set_thread_language_rejects_unknown(self) -> None:
        from threadharbor.convo import get_conversation
        from threadharbor.tools.slack_tools import set_thread_language

        ctx = self._toolctx()
        result = await self._invoke(set_thread_language, ctx, language="fr")
        self.assertIn("Unsupported", result)
        self.assertEqual(get_conversation(self.conn, "C0HELP", "100.000").language, "en")

    def _toolctx(self, **extra) -> ToolCtx:
        recorder = RunRecorder.create(
            self.conn, self.rt.bus, channel_id="C0HELP", root_ts="100.000",
            role="support", model="test", job={}, input_summary="t",
        )
        return ToolCtx(
            rt=self.rt, conv=self.conv, recorder=recorder,
            run_id=recorder.run_id, **extra,
        )

    async def _invoke(self, tool, ctx, **kwargs) -> str:
        payload = json.dumps(kwargs)
        wrapper = ToolContext(
            context=ctx, tool_name=tool.name, tool_call_id="t1", tool_arguments=payload,
        )
        return await tool.on_invoke_tool(wrapper, payload)

    # -- set_status --

    async def test_set_status_empty(self) -> None:
        ctx = self._toolctx()
        result = await self._invoke(set_status, ctx, text="")
        self.assertIn("REJECTED", result)

    async def test_set_status_success(self) -> None:
        ctx = self._toolctx()
        result = await self._invoke(set_status, ctx, text="Searching Jira")
        self.assertIn("Status set", result)

    async def test_set_status_long_truncated(self) -> None:
        ctx = self._toolctx()
        result = await self._invoke(set_status, ctx, text="A" * 80)
        self.assertIn("Status set", result)

    async def test_set_status_unsupported(self) -> None:
        ctx = self._toolctx()
        ctx.job_payload["_status_unsupported"] = True
        result = await self._invoke(set_status, ctx, text="Working")
        self.assertIn("not available", result)

    # -- edit_slack_reply --

    async def test_edit_slack_reply(self) -> None:
        ctx = self._toolctx()
        result = await self._invoke(edit_slack_reply, ctx, message_ts="101.0", new_text="fixed text")
        self.assertIn("Edited message", result)
        self.assertEqual(self.slack.updated[0]["text"], "fixed text")

    # -- delete_slack_reply --

    async def test_delete_slack_reply(self) -> None:
        ctx = self._toolctx()
        result = await self._invoke(delete_slack_reply, ctx, message_ts="101.0")
        self.assertIn("Deleted message", result)
        self.assertEqual(self.slack.deleted[0]["ts"], "101.0")

    # -- react_to_message --

    async def test_react_to_root(self) -> None:
        ctx = self._toolctx()
        result = await self._invoke(react_to_message, ctx, emoji_name="thumbsup")
        self.assertIn("Reacted", result)
        self.assertEqual(self.slack.reactions[0]["ts"], "100.000")

    async def test_react_to_specific_message(self) -> None:
        ctx = self._toolctx()
        result = await self._invoke(react_to_message, ctx, emoji_name=":ty:", message_ts="102.0")
        self.assertIn("Reacted", result)
        self.assertEqual(self.slack.reactions[0]["ts"], "102.0")
        self.assertEqual(self.slack.reactions[0]["name"], "ty")

    # -- slack_reply_with_image --

    async def test_reply_with_image(self) -> None:
        ctx = self._toolctx()
        # Create a temporary image file under the assets directory
        assets_dir = self.rt.cfg.assets_dir
        test_image = assets_dir / "test-icon.png"
        test_image.parent.mkdir(parents=True, exist_ok=True)
        test_image.write_bytes(b"\x89PNG")
        try:
            result = await self._invoke(
                slack_reply_with_image, ctx,
                asset_path=f"assets/test-icon.png",
                message="Here is the icon",
                alt_text="Test icon",
            )
            self.assertIn("Posted image reply", result)
            self.assertTrue(ctx.job_payload.get("_replied_this_run"))
        finally:
            test_image.unlink(missing_ok=True)

    # -- get_thread_transcript --

    async def test_get_thread_transcript(self) -> None:
        ctx = self._toolctx()
        result = await self._invoke(get_thread_transcript, ctx)
        self.assertIn("help", result)

    # -- get_user_info --

    async def test_get_user_info(self) -> None:
        ctx = self._toolctx()
        result = await self._invoke(get_user_info, ctx, user_id="U012ABC")
        self.assertIn("name=Test User", result)
        self.assertIn("ldap=tuser", result)

    async def test_get_user_info_strips_mention(self) -> None:
        ctx = self._toolctx()
        result = await self._invoke(get_user_info, ctx, user_id="<@U012ABC>")
        self.assertIn("name=Test User", result)

    # -- read_support_reference --

    async def test_read_support_reference_valid(self) -> None:
        ctx = self._toolctx()
        result = await self._invoke(read_support_reference, ctx, name="issue-catalogue.md")
        # The file exists in the repo; should return its content
        self.assertTrue(len(result) > 50)

    async def test_read_support_reference_invalid_suffix(self) -> None:
        ctx = self._toolctx()
        result = await self._invoke(read_support_reference, ctx, name="secret.txt")
        self.assertIn("Invalid reference", result)

    async def test_read_support_reference_path_traversal(self) -> None:
        ctx = self._toolctx()
        result = await self._invoke(read_support_reference, ctx, name="../../config/threadharbor.toml")
        self.assertIn("Invalid reference", result)

    async def test_read_support_reference_not_found(self) -> None:
        ctx = self._toolctx()
        result = await self._invoke(read_support_reference, ctx, name="nonexistent.md")
        self.assertIn("Reference not found", result)

    # -- request_debug_logs --

    async def test_request_debug_logs_success(self) -> None:
        ctx = self._toolctx()
        result = await self._invoke(request_debug_logs, ctx, context_message="We need your logs")
        self.assertIn("Posted debug-log request", result)
        self.assertTrue(len(self.slack.posted) >= 1)

    async def test_request_debug_logs_no_context(self) -> None:
        ctx = self._toolctx()
        result = await self._invoke(request_debug_logs, ctx)
        self.assertIn("Posted debug-log request", result)

    async def test_request_debug_logs_no_sequence(self) -> None:
        ctx = self._toolctx()
        with patch("threadharbor.tools.slack_tools.debug_log_request_sequence", return_value=[]):
            result = await self._invoke(request_debug_logs, ctx)
        self.assertIn("No debug-log request sequence configured", result)

    # -- slack_reply edge cases --

    async def test_slack_reply_too_long_rejected_once(self) -> None:
        ctx = self._toolctx()
        result = await self._invoke(slack_reply, ctx, text="x" * (MAX_REPLY_CHARS + 100))
        self.assertIn("REJECTED", result)
        # Second attempt goes through
        result2 = await self._invoke(slack_reply, ctx, text="x" * (MAX_REPLY_CHARS + 100))
        self.assertIn("Posted reply", result2)

    async def test_slack_reply_normal(self) -> None:
        ctx = self._toolctx()
        result = await self._invoke(slack_reply, ctx, text="Hello there!")
        self.assertIn("Posted reply", result)
        self.assertTrue(ctx.job_payload.get("_replied_this_run"))

    # -- the restatement guard ("It looks like you just repeated yourself") --

    _PRIOR_REPLY = (
        "It was running when you collected the logs; the chat view and the "
        "context percent only count content that has landed in the chat, and "
        "this turn rendered almost nothing while it churned, so the idle "
        "composer and the frozen fifteen percent do not prove it stopped. "
        "Live check: the chat's row in the sidebar — pulsing blue squares "
        "left of the model logo mean it is still working; no squares means "
        "it is genuinely idle. To stop it, quit the app and reopen."
    )
    _RESTATED_REPLY = (
        "Sure — it was running when you collected the logs; the chat view "
        "and the context percent only count content that has landed in the "
        "chat, so the idle composer and the frozen fifteen percent do not "
        "prove it stopped. Live check: the chat's row in the sidebar — "
        "pulsing blue squares left of the model logo mean it is still "
        "working. To stop it, quit the app and reopen."
    )

    def _arm_prior_reply(self) -> None:
        import time

        async def fetch_thread(channel, root_ts):
            return [
                {"ts": root_ts, "user": "U0USER", "text": "help"},
                {"ts": str(time.time() - 60), "user": "U0BOT", "text": self._PRIOR_REPLY},
            ]

        self.slack.fetch_thread = fetch_thread  # type: ignore[assignment]

    async def test_slack_reply_restatement_rejected_once(self) -> None:
        ctx = self._toolctx()
        self._arm_prior_reply()
        result = await self._invoke(slack_reply, ctx, text=self._RESTATED_REPLY)
        self.assertIn("REJECTED", result)
        self.assertIn("restates", result)
        self.assertIn("allow_restate", result)
        self.assertEqual(self.slack.posted, [])
        # One bounce per run (house pattern): the retry goes through even if
        # the model insists — a deliberate second send is its call.
        result2 = await self._invoke(slack_reply, ctx, text=self._RESTATED_REPLY)
        self.assertIn("Posted reply", result2)

    async def test_slack_reply_allow_restate_skips_the_guard(self) -> None:
        ctx = self._toolctx()
        self._arm_prior_reply()
        result = await self._invoke(
            slack_reply, ctx, text=self._RESTATED_REPLY, allow_restate=True
        )
        self.assertIn("Posted reply", result)
        self.assertNotIn("_restate_nudged", ctx.job_payload)

    async def test_slack_reply_fresh_delta_passes_the_guard(self) -> None:
        ctx = self._toolctx()
        self._arm_prior_reply()
        delta = (
            "One more datapoint from your bundle: the gateway log shows tool "
            "activity through 16:06 UTC, one minute before collection, while "
            "your open chat polled the task endpoint and rendered nothing — "
            "the frontend detached from live work, which is a distinct bug."
        )
        result = await self._invoke(slack_reply, ctx, text=delta)
        self.assertIn("Posted reply", result)

    async def test_slack_reply_guard_survives_fetch_failure(self) -> None:
        ctx = self._toolctx()

        async def boom(channel, root_ts):
            raise RuntimeError("slack down")

        self.slack.fetch_thread = boom  # type: ignore[assignment]
        result = await self._invoke(slack_reply, ctx, text=self._RESTATED_REPLY)
        self.assertIn("Posted reply", result)

    async def test_slack_reply_restatement_gates_group_dms_too(self) -> None:
        # Flat surfaces read their priors from channel history, not a thread.
        import time

        from threadharbor.db import set_state

        set_state(self.conn, "mpim:C0HELP", "1")

        async def fetch_history(channel, *, oldest=None, limit=200):
            return [
                {"ts": str(time.time() - 30), "user": "U0BOT", "text": self._PRIOR_REPLY},
            ]

        self.slack.fetch_history = fetch_history  # type: ignore[assignment]
        ctx = self._toolctx()
        result = await self._invoke(slack_reply, ctx, text=self._RESTATED_REPLY)
        self.assertIn("REJECTED", result)
        self.assertIn("restates", result)

    async def test_slack_reply_restatement_withdraws_a_streamed_draft(self) -> None:
        from threadharbor.slackstream import REPLY_STREAMER_KEY

        self._arm_prior_reply()
        streamer = _FakeStreamer()
        ctx = self._toolctx(job_payload={REPLY_STREAMER_KEY: streamer})
        result = await self._invoke(slack_reply, ctx, text=self._RESTATED_REPLY)
        self.assertIn("REJECTED", result)
        self.assertTrue(streamer.aborted)  # the half-streamed draft is withdrawn
        self.assertIsNone(streamer.finalized_with)  # no body ever delivered

    async def test_slack_reply_old_prior_messages_do_not_gate(self) -> None:
        # A restatement of something ThreadHarbor said an hour ago is a legitimate
        # re-answer (new people, new context) — the window is 45 minutes.
        ctx = self._toolctx()
        import time

        async def fetch_thread(channel, root_ts):
            return [
                {"ts": str(time.time() - 3600), "user": "U0BOT", "text": self._PRIOR_REPLY},
            ]

        self.slack.fetch_thread = fetch_thread  # type: ignore[assignment]
        result = await self._invoke(slack_reply, ctx, text=self._RESTATED_REPLY)
        self.assertIn("Posted reply", result)


class _FakeStreamer:
    def __init__(self, *, ts: str | None = "777.000") -> None:
        self._ts = ts
        self.finalized_with: str | None = None
        self.aborted = False
        self.finalized = False

    async def finalize(self, body: str) -> str | None:
        self.finalized = True
        self.finalized_with = body
        return self._ts

    async def abort(self) -> None:
        self.finalized = True
        self.aborted = True


class StreamedReplyTests(SlackToolTests):
    """slack_reply hands the streamed draft its fully-gated final body."""

    async def test_streamed_reply_finalizes_instead_of_posting(self) -> None:
        from threadharbor.slackstream import REPLY_STREAMER_KEY

        ctx = self._toolctx()
        streamer = _FakeStreamer()
        ctx.job_payload[REPLY_STREAMER_KEY] = streamer
        result = await self._invoke(slack_reply, ctx, text="Streamed answer!")
        self.assertIn("Posted reply ts=777.000", result)
        self.assertIn("Streamed answer!", streamer.finalized_with)
        self.assertEqual(self.slack.posted, [])  # no duplicate normal post
        self.assertNotIn(REPLY_STREAMER_KEY, ctx.job_payload)

    async def test_dead_stream_falls_back_to_a_normal_post(self) -> None:
        from threadharbor.slackstream import REPLY_STREAMER_KEY

        ctx = self._toolctx()
        ctx.job_payload[REPLY_STREAMER_KEY] = _FakeStreamer(ts=None)
        result = await self._invoke(slack_reply, ctx, text="Fallback answer!")
        self.assertIn("Posted reply", result)
        self.assertEqual(len(self.slack.posted), 1)

    async def test_length_rejection_aborts_the_stream(self) -> None:
        from threadharbor.slackstream import REPLY_STREAMER_KEY
        from threadharbor.tools.slack_tools import MAX_REPLY_CHARS

        ctx = self._toolctx()
        streamer = _FakeStreamer()
        ctx.job_payload[REPLY_STREAMER_KEY] = streamer
        result = await self._invoke(slack_reply, ctx, text="x" * (MAX_REPLY_CHARS + 100))
        self.assertIn("REJECTED", result)
        self.assertTrue(streamer.aborted)

    async def test_privacy_refusal_aborts_the_stream(self) -> None:
        from threadharbor.slackstream import REPLY_STREAMER_KEY

        ctx = self._toolctx()
        streamer = _FakeStreamer()
        ctx.job_payload[REPLY_STREAMER_KEY] = streamer
        result = await self._invoke(
            slack_reply, ctx,
            text="Just drag ~/threadharbor-workspace/threadharbor-managed to the Trash.",
        )
        self.assertTrue(streamer.aborted)
        self.assertEqual(self.slack.posted, [])
        self.assertIn("refus", result.lower())


class EngineeringThreadTests(SlackToolTests):
    """ThreadHarbor opens its own engineering threads — never the configured integration identity.

    2026-08-06: with no tool for a top-level engineering post, a run used the
    integration bridge's Slack tool, which publishes under the OPERATOR's account.
    """

    async def test_posts_a_top_level_message_as_threadharbor(self) -> None:
        from threadharbor.tools.slack_tools import post_engineering_thread

        result = await self._invoke(
            post_engineering_thread, self._toolctx(),
            text="*Opus 5 rate limits* • capacity request drafted",
        )
        self.assertIn("Posted a new engineering thread", result)
        self.assertIn("archives/C0ENG", result)
        posted = self.slack.posted[-1]
        self.assertEqual(posted["channel"], "C0ENG")
        self.assertIsNone(posted["thread_ts"])   # top-level, not a reply

    async def test_google_links_are_labeled_on_the_way_out(self) -> None:
        from threadharbor.tools.slack_tools import post_engineering_thread

        await self._invoke(
            post_engineering_thread, self._toolctx(),
            text="Doc: https://docs.google.com/document/d/1abc/edit?usp=drivesdk&ouid=7",
        )
        text = self.slack.posted[-1]["text"]
        self.assertIn("<https://docs.google.com/document/d/1abc/edit|Google Doc>", text)
        self.assertNotIn("usp=drivesdk", text)

    async def test_privacy_gate_still_applies(self) -> None:
        from threadharbor.tools.slack_tools import post_engineering_thread

        result = await self._invoke(post_engineering_thread, self._toolctx(), text="   ")
        self.assertIn("refus", result.lower())
        self.assertEqual(self.slack.posted, [])

    async def test_no_engineering_channel_configured(self) -> None:
        from threadharbor.tools.slack_tools import post_engineering_thread

        self.rt.cfg.engineering_channel_id = ""
        result = await self._invoke(
            post_engineering_thread, self._toolctx(), text="anything"
        )
        self.assertIn("No engineering channel configured", result)
        self.assertEqual(self.slack.posted, [])


class EngineeringToolsetTests(unittest.TestCase):
    def test_only_engineering_can_open_engineering_threads(self) -> None:
        from threadharbor.agents.registry import tools_for_role

        self.assertIn(
            "post_engineering_thread",
            {t.name for t in tools_for_role("engineering")},
        )
        for role in ("support", "triage", "assistant", "receptionist", "feature_request"):
            self.assertNotIn(
                "post_engineering_thread", {t.name for t in tools_for_role(role)}
            )


if __name__ == "__main__":
    unittest.main()
