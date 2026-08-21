"""Privacy-gated reply streaming: nothing reaches Slack unvalidated.

The streamer mirrors the model's slack_reply text into Slack as it is
composed — behind the same assert_safe_public_text gate as every outbound
byte, with a holdback tail for half-written patterns, and with the fully
gated tool body always landing as the authoritative final message.
"""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from threadharbor import slackstream
from threadharbor.slackstream import (
    HOLDBACK_CHARS,
    MIN_START_CHARS,
    REPLY_STREAMER_KEY,
    ReplyStreamTap,
    ReplyStreamer,
    decode_partial_text_arg,
)


class FakeStreamSlack:
    def __init__(self, *, fail_start: str = "", fail_append: str = "", fail_stop: str = "") -> None:
        self.started: list[tuple[str, str, str]] = []
        self.appended: list[tuple[str, str, str]] = []
        self.stopped: list[tuple[str, str, str]] = []
        self.updated: list[tuple[str, str, str]] = []
        self.deleted: list[tuple[str, str]] = []
        self.fail_start = fail_start
        self.fail_append = fail_append
        self.fail_stop = fail_stop

    async def start_stream(self, channel, thread_ts, text, *, recipient_user_id=None):
        if self.fail_start:
            raise RuntimeError(self.fail_start)
        self.started.append((channel, thread_ts, text))
        self.recipients: list = getattr(self, "recipients", [])
        self.recipients.append(recipient_user_id)
        return {"ts": "555.000"}

    async def append_stream(self, channel, ts, text):
        if self.fail_append:
            raise RuntimeError(self.fail_append)
        self.appended.append((channel, ts, text))

    async def stop_stream(self, channel, ts, text=""):
        if self.fail_stop:
            raise RuntimeError(self.fail_stop)
        self.stopped.append((channel, ts, text))

    async def update_message(self, channel, ts, text):
        self.updated.append((channel, ts, text))

    async def delete_message(self, channel, ts):
        self.deleted.append((channel, ts))

    # Verify-then-replace support: None = "couldn't read it" → update path,
    # matching production's fail-toward-repair default.
    stored_text: str | None = None

    def preview_update(self, text):
        from threadharbor.slackio import SlackIO

        return SlackIO.preview_update(text)

    async def fetch_message_text(self, channel, ts):
        self.fetched: list = getattr(self, "fetched", [])
        self.fetched.append((channel, ts))
        return self.stored_text


def _streamer(slack=None) -> tuple[ReplyStreamer, FakeStreamSlack]:
    slack = slack or FakeStreamSlack()
    return ReplyStreamer(slack, "C1", "100.0"), slack


class DecodePartialTests(unittest.TestCase):
    def test_plain_and_completion(self) -> None:
        self.assertEqual(decode_partial_text_arg('{"text": "hi the'), ("hi the", False))
        self.assertEqual(decode_partial_text_arg('{"text": "hi"}'), ("hi", True))

    def test_key_not_yet_present(self) -> None:
        self.assertEqual(decode_partial_text_arg('{"te'), ("", False))

    def test_other_keys_before_text(self) -> None:
        raw = '{"language": "en", "text": "bonjour'
        self.assertEqual(decode_partial_text_arg(raw), ("bonjour", False))

    def test_escapes_and_split_escape(self) -> None:
        self.assertEqual(decode_partial_text_arg('{"text": "a\\nb\\"c'), ('a\nb"c', False))
        # Escape split across fragments: hold until it completes.
        self.assertEqual(decode_partial_text_arg('{"text": "ab\\'), ("ab", False))

    def test_unicode_escape_whole_split_and_invalid(self) -> None:
        self.assertEqual(decode_partial_text_arg('{"text": "\\u00e9t'), ("ét", False))
        self.assertEqual(decode_partial_text_arg('{"text": "x\\u00'), ("x", False))
        self.assertEqual(decode_partial_text_arg('{"text": "x\\uzzzz!'), ("x�!", False))


class ReplyStreamerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        slackstream._UNSUPPORTED_CHANNELS.clear()

    async def test_holdback_and_start_threshold(self) -> None:
        streamer, slack = _streamer()
        await streamer.feed("short draft")  # under holdback: nothing released
        self.assertEqual(slack.started, [])
        text = "A" * (HOLDBACK_CHARS + MIN_START_CHARS + 40)
        await streamer.feed(text)
        self.assertEqual(len(slack.started), 1)
        released = slack.started[0][2]
        self.assertLessEqual(len(released), len(text) - HOLDBACK_CHARS)
        self.assertTrue(text.startswith(released))

    async def test_appends_respect_throttle_and_boundaries(self) -> None:
        streamer, slack = _streamer()
        first = "First sentence goes here. " * 30  # well past holdback
        await streamer.feed(first)
        self.assertEqual(len(slack.started), 1)
        # Immediately feeding a LITTLE more is throttled (small backlog)…
        await streamer.feed(first + "More words arrive now. " * 5)
        self.assertEqual(slack.appended, [])
        # …until the flush interval elapses.
        streamer._last_flush = 0.0
        await streamer.feed(first + "More words arrive now. " * 40)
        self.assertEqual(len(slack.appended), 1)
        # Chunks join into a clean prefix of the text (boundary cuts).
        combined = slack.started[0][2] + slack.appended[0][2]
        self.assertTrue((first + "More words arrive now. " * 40).startswith(combined))

    async def test_burst_backlog_bypasses_the_throttle(self) -> None:
        # A model faster than the flush cadence must not leave a reply
        # 1%-streamed (10 of 934 chars, live incident 2026-08-06): a large
        # unreleased backlog flushes immediately, Astrolabe-style.
        streamer, slack = _streamer()
        first = "First sentence goes here. " * 30
        await streamer.feed(first)
        self.assertEqual(len(slack.started), 1)
        # Throttle window still open, but the backlog is huge — flush now.
        await streamer.feed(first + "The model wrote all of this at once. " * 10)
        self.assertEqual(len(slack.appended), 1)

    async def test_gate_refusal_withdraws_the_stream(self) -> None:
        streamer, slack = _streamer()
        await streamer.feed("Benign opener that is long enough to start. " * 20)
        self.assertEqual(len(slack.started), 1)
        streamer._last_flush = 0.0
        poison = (
            "Benign opener that is long enough to start. " * 20
            + "Now drag ~/threadharbor-workspace/threadharbor-managed to the Trash and empty it. "
            + "x" * (HOLDBACK_CHARS + 50)
        )
        await streamer.feed(poison)
        self.assertTrue(streamer.dead)
        self.assertEqual(slack.deleted, [("C1", "555.000")])

    async def test_unsupported_surface_is_cached_per_channel(self) -> None:
        streamer, slack = _streamer(FakeStreamSlack(fail_start="feature_not_enabled"))
        await streamer.feed("Long enough to attempt a stream start. " * 30)
        self.assertTrue(streamer.dead)
        self.assertIn("C1", slackstream._UNSUPPORTED_CHANNELS)
        again, slack2 = ReplyStreamer(slack, "C1", "101.0"), slack
        self.assertTrue(again.dead)

    async def test_expired_stream_reopens_with_the_full_prefix(self) -> None:
        class ExpiringSlack(FakeStreamSlack):
            def __init__(self) -> None:
                super().__init__()
                self.expired_once = False

            async def append_stream(self, channel, ts, text):
                if not self.expired_once:
                    self.expired_once = True
                    raise RuntimeError("message_not_in_streaming_state")
                await super().append_stream(channel, ts, text)

        slack = ExpiringSlack()
        streamer, _ = _streamer(slack)
        first = "Opening sentence streams out fine before the pause. " * 4
        await streamer.feed(first)
        self.assertEqual(len(slack.started), 1)
        streamer._last_flush = 0.0
        await streamer.feed(first + "And this part arrives after the stream expired. " * 4)
        # Reopened with everything released so far, husk deleted.
        self.assertEqual(len(slack.started), 2)
        self.assertTrue(slack.started[1][2].startswith(slack.started[0][2]))
        self.assertEqual(slack.deleted, [("C1", "555.000")])
        self.assertFalse(streamer.dead)

    async def test_recipient_rides_start_and_reopen(self) -> None:
        class ExpiringSlack(FakeStreamSlack):
            def __init__(self) -> None:
                super().__init__()
                self.expired_once = False

            async def append_stream(self, channel, ts, text):
                if not self.expired_once:
                    self.expired_once = True
                    raise RuntimeError("message_not_in_streaming_state")
                await super().append_stream(channel, ts, text)

        slack = ExpiringSlack()
        streamer = ReplyStreamer(slack, "C1", "100.0", recipient_user_id="U0OWNER")
        first = "Opening sentence streams out fine before the pause. " * 4
        await streamer.feed(first)
        streamer._last_flush = 0.0
        await streamer.feed(first + "And this part arrives after expiry. " * 4)
        # Fresh start AND the reopen both carried the recipient.
        self.assertEqual(slack.recipients, ["U0OWNER", "U0OWNER"])

    async def test_non_expiry_append_failure_kills_quietly(self) -> None:
        streamer, slack = _streamer()
        first = "Opening sentence streams out fine before the trouble. " * 4
        await streamer.feed(first)
        self.assertEqual(len(slack.started), 1)
        slack.fail_append = "socket hiccup"
        streamer._last_flush = 0.0
        await streamer.feed(first + "This part never lands. " * 6)
        self.assertTrue(streamer.dead)
        self.assertNotIn("C1", slackstream._UNSUPPORTED_CHANNELS)

    async def test_reopen_without_ts_kills_the_stream(self) -> None:
        class ExpiredThenNoTs(FakeStreamSlack):
            async def append_stream(self, channel, ts, text):
                raise RuntimeError("message_not_in_streaming_state")

            async def start_stream(self, channel, thread_ts, text, *, recipient_user_id=None):
                if self.started:  # the reopen attempt comes back tsless
                    return {}
                return await super().start_stream(
                    channel, thread_ts, text, recipient_user_id=recipient_user_id
                )

        slack = ExpiredThenNoTs()
        streamer, _ = _streamer(slack)
        first = "Opening sentence streams out fine before the pause. " * 4
        await streamer.feed(first)
        streamer._last_flush = 0.0
        await streamer.feed(first + "And this part arrives after expiry. " * 4)
        self.assertTrue(streamer.dead)
        # The husk is still cleaned up so the thread shows no half-reply.
        self.assertEqual(slack.deleted, [("C1", "555.000")])

    async def test_reopen_survives_a_failing_husk_delete(self) -> None:
        class ExpiringUndeletable(FakeStreamSlack):
            def __init__(self) -> None:
                super().__init__()
                self.expired_once = False

            async def append_stream(self, channel, ts, text):
                if not self.expired_once:
                    self.expired_once = True
                    raise RuntimeError("message_not_in_streaming_state")
                await super().append_stream(channel, ts, text)

            async def delete_message(self, channel, ts):
                raise RuntimeError("husk delete boom")

        slack = ExpiringUndeletable()
        streamer, _ = _streamer(slack)
        first = "Opening sentence streams out fine before the pause. " * 4
        await streamer.feed(first)
        streamer._last_flush = 0.0
        await streamer.feed(first + "And this part arrives after expiry. " * 4)
        self.assertEqual(len(slack.started), 2)
        self.assertFalse(streamer.dead)

    async def test_transient_send_failure_kills_quietly(self) -> None:
        streamer, slack = _streamer(FakeStreamSlack(fail_start="socket hiccup"))
        await streamer.feed("Long enough to attempt a stream start. " * 30)
        self.assertTrue(streamer.dead)
        self.assertNotIn("C1", slackstream._UNSUPPORTED_CHANNELS)

    async def test_finalize_replaces_with_the_full_body(self) -> None:
        # Never append a computed remainder: an SDK connection retry once
        # double-applied an append and the remainder math posted a repeated
        # sentence to the help channel (2026-08-06). Replace is drift-proof.
        streamer, slack = _streamer()
        text = "The answer is that the retry loop misfires. " * 30
        await streamer.feed(text)
        ts = await streamer.finalize(text)
        self.assertEqual(ts, "555.000")
        self.assertEqual(slack.stopped, [("C1", "555.000", "")])
        self.assertEqual(slack.updated, [("C1", "555.000", text)])

    async def test_finalize_divergent_body_overwrites(self) -> None:
        streamer, slack = _streamer()
        await streamer.feed("Raw draft text that will be linkified later. " * 30)
        final = "Completely rendered different body"
        ts = await streamer.finalize(final)
        self.assertEqual(ts, "555.000")
        self.assertEqual(slack.stopped[0][2], "")
        self.assertEqual(slack.updated, [("C1", "555.000", final)])

    async def test_finalize_skips_the_edit_when_the_stream_already_matches(self) -> None:
        # chat.update stamps "(edited)" even when it changes nothing, and
        # unconditional replacement put the tag on nearly every reply
        # (operator, 2026-08-11). A byte-identical stored message finalizes
        # untouched.
        streamer, slack = _streamer()
        text = "Plain prose with a <@U000OWNER> mention and `code`. " * 3
        await streamer.feed(text)
        slack.stored_text = text  # Slack holds exactly what the update would send
        ts = await streamer.finalize(text)
        self.assertEqual(ts, "555.000")
        self.assertEqual(len(slack.stopped), 1)
        self.assertEqual(slack.updated, [])
        self.assertEqual(slack.fetched, [("C1", "555.000")])

    async def test_finalize_logs_where_the_stream_diverged(self) -> None:
        # The skip path never fired in production; the divergence snippet is
        # the instrumentation that says what Slack normalized (local log only).
        streamer, slack = _streamer()
        text = "Plain prose that streams fully and then differs at the end. " * 3
        await streamer.feed(text)
        slack.stored_text = text.replace("differs", "diverges")
        with self.assertLogs("threadharbor.slackstream", level="INFO") as logs:
            ts = await streamer.finalize(text)
        self.assertEqual(ts, "555.000")
        self.assertEqual(len(slack.updated), 1)
        self.assertTrue(any("reply stream divergence" in line for line in logs.output))

    async def test_finalize_with_bullets_updates_without_fetching(self) -> None:
        # Rich-text blocks can't ride the stream, so a bulleted body always
        # takes the update path — no read wasted on a foregone conclusion.
        streamer, slack = _streamer()
        text = "Steps to fix it, in order, are these bullets:\n- first step\n- second step" * 2
        await streamer.feed(text)
        slack.stored_text = text
        ts = await streamer.finalize(text)
        self.assertEqual(ts, "555.000")
        self.assertEqual(getattr(slack, "fetched", []), [])
        self.assertEqual(len(slack.updated), 1)

    async def test_finalize_without_start_returns_none(self) -> None:
        streamer, _ = _streamer()
        self.assertIsNone(await streamer.finalize("anything"))
        self.assertTrue(streamer.finalized)

    async def test_finalize_failure_deletes_and_falls_back(self) -> None:
        slack = FakeStreamSlack(fail_stop="stream already closed")
        streamer, _ = _streamer(slack)
        await streamer.feed("Enough text to open the stream properly. " * 30)
        self.assertIsNone(await streamer.finalize("body"))
        self.assertEqual(slack.deleted, [("C1", "555.000")])

    async def test_abort_stops_and_deletes(self) -> None:
        streamer, slack = _streamer()
        await streamer.feed("Enough text to open the stream properly. " * 30)
        await streamer.abort()
        self.assertEqual(len(slack.stopped), 1)
        self.assertEqual(slack.deleted, [("C1", "555.000")])
        self.assertTrue(streamer.finalized)

    async def test_abort_before_start_is_a_noop(self) -> None:
        streamer, slack = _streamer()
        await streamer.abort()
        self.assertEqual(slack.deleted, [])

    async def test_start_threshold_holds_tiny_candidates(self) -> None:
        streamer, slack = _streamer()
        # Past the holdback but under the start threshold: keep waiting.
        # The live threshold is 1 (start as soon as anything clears the
        # holdback), so exercise the guard with a raised tunable.
        with patch.object(slackstream, "MIN_START_CHARS", 60):
            await streamer.feed("z" * (HOLDBACK_CHARS + 30))
        self.assertEqual(slack.started, [])
        self.assertFalse(streamer.dead)

    async def test_empty_chunk_send_is_a_noop(self) -> None:
        streamer, slack = _streamer()
        await streamer._send("")
        self.assertEqual(slack.started, [])

    async def test_start_without_ts_kills_the_stream(self) -> None:
        class NoTsSlack(FakeStreamSlack):
            async def start_stream(self, channel, thread_ts, text, *, recipient_user_id=None):
                return {}

        streamer, _ = _streamer(NoTsSlack())
        await streamer.feed("Long enough to attempt the stream start. " * 30)
        self.assertTrue(streamer.dead)

    async def test_abort_of_a_dead_unstarted_stream_returns_early(self) -> None:
        streamer, slack = _streamer()
        streamer.dead = True
        await streamer.abort()
        self.assertEqual(slack.stopped, [])
        self.assertEqual(slack.deleted, [])

    async def test_abort_survives_a_failing_stop(self) -> None:
        slack = FakeStreamSlack()
        streamer, _ = _streamer(slack)
        await streamer.feed("Enough text to open the stream properly. " * 30)
        slack.fail_stop = "stream gone"
        await streamer.abort()
        self.assertEqual(slack.deleted, [("C1", "555.000")])

    async def test_delete_quietly_edges(self) -> None:
        streamer, slack = _streamer()
        await streamer._delete_quietly()  # never started: nothing to delete
        self.assertEqual(slack.deleted, [])

        class FailingDelete(FakeStreamSlack):
            async def delete_message(self, channel, ts):
                raise RuntimeError("message_not_found")

        failing = FailingDelete()
        gone, _ = _streamer(failing)
        await gone.feed("Enough text to open the stream properly. " * 30)
        await gone.abort()  # delete raises; abort still completes
        self.assertTrue(gone.finalized)

    async def test_streaming_state_husk_is_stopped_then_deleted(self) -> None:
        # chat.delete refuses a message still in streaming state
        # (cant_delete_message) — one husk sat EMPTY in the help channel
        # this way (2026-08-06). Recovery: stop the stream, retry once.
        class StreamingStateDelete(FakeStreamSlack):
            def __init__(self) -> None:
                super().__init__()
                self.delete_attempts = 0

            async def delete_message(self, channel, ts):
                self.delete_attempts += 1
                if not self.stopped:  # still streaming: Slack refuses
                    raise RuntimeError("cant_delete_message")
                await super().delete_message(channel, ts)

        slack = StreamingStateDelete()
        streamer, _ = _streamer(slack)
        await streamer.feed("Enough text to open the stream properly. " * 30)
        await streamer._delete_quietly()
        self.assertEqual(slack.delete_attempts, 2)
        self.assertEqual(len(slack.stopped), 1)
        self.assertEqual(slack.deleted, [("C1", "555.000")])

    async def test_dead_and_shrinking_feeds_are_noops(self) -> None:
        streamer, slack = _streamer()
        streamer.dead = True
        await streamer.feed("Anything at all, truly anything here. " * 30)
        self.assertEqual(slack.started, [])
        alive, slack2 = _streamer()
        await alive.feed("b" * 900)
        await alive.feed("b" * 10)  # decoder hiccup: never regress
        self.assertEqual(len(slack2.started), 1)


class ReplyStreamTapTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        slackstream._UNSUPPORTED_CHANNELS.clear()
        self.slack = FakeStreamSlack()
        self.conv = SimpleNamespace(channel_id="C1", root_ts="100.0", user_id="U0OWNER")
        self.payload: dict = {}
        self.tap = ReplyStreamTap(self.slack, self.conv, self.payload, "mcp__threadharbor__")

    async def _start(self, name="mcp__threadharbor__slack_reply", index=1) -> None:
        await self.tap.on_event({
            "type": "content_block_start", "index": index,
            "content_block": {"type": "tool_use", "name": name},
        })

    async def test_reply_block_creates_and_feeds_a_streamer(self) -> None:
        await self._start()
        self.assertIn(REPLY_STREAMER_KEY, self.payload)
        long_text = "Streaming looks great in Slack, honestly. " * 30
        raw = '{"text": "' + long_text
        await self.tap.on_event({
            "type": "content_block_delta", "index": 1,
            "delta": {"type": "input_json_delta", "partial_json": raw},
        })
        self.assertEqual(len(self.slack.started), 1)
        # The thread owner rides as the stream recipient — channel surfaces
        # refuse to start without one (missing_recipient_team_id).
        self.assertEqual(self.slack.recipients, ["U0OWNER"])
        await self.tap.on_event({"type": "content_block_stop", "index": 1})
        self.assertIsNone(self.tap._index)

    async def test_ownerless_thread_streams_for_the_person_being_answered(self) -> None:
        # Bot-authored investigation threads ("Plan review: ISSUE-…") have no
        # conv.user_id; every reply there silently fell back to an unstreamed
        # post (missing_recipient_team_id, 2026-08-12). The followup payload's
        # reply_user is the next best recipient.
        self.conv.user_id = None
        self.payload["reply_user"] = "U0ASKER"
        tap = ReplyStreamTap(self.slack, self.conv, self.payload, "mcp__threadharbor__")
        await tap.on_event({
            "type": "content_block_start", "index": 1,
            "content_block": {"type": "tool_use", "name": "mcp__threadharbor__slack_reply"},
        })
        long_text = "The plan review found two blocking issues to discuss. " * 30
        await tap.on_event({
            "type": "content_block_delta", "index": 1,
            "delta": {"type": "input_json_delta", "partial_json": '{"text": "' + long_text},
        })
        self.assertEqual(self.slack.recipients, ["U0ASKER"])

    async def test_other_tools_and_other_indexes_are_ignored(self) -> None:
        await self._start(name="mcp__threadharbor__edit_slack_reply")
        self.assertNotIn(REPLY_STREAMER_KEY, self.payload)
        await self._start()
        await self.tap.on_event({
            "type": "content_block_delta", "index": 9,
            "delta": {"type": "input_json_delta", "partial_json": '{"text": "nope'},
        })
        self.assertEqual(self.slack.started, [])

    async def test_second_reply_block_aborts_an_unfired_orphan(self) -> None:
        await self._start(index=1)
        first = self.payload[REPLY_STREAMER_KEY]
        long_text = "An orphaned draft that streamed partially. " * 30
        await self.tap.on_event({
            "type": "content_block_delta", "index": 1,
            "delta": {"type": "input_json_delta", "partial_json": '{"text": "' + long_text},
        })
        self.assertTrue(first.started)
        await self._start(index=2)
        self.assertTrue(first.finalized)  # aborted
        self.assertEqual(self.slack.deleted, [("C1", "555.000")])
        self.assertIsNot(self.payload[REPLY_STREAMER_KEY], first)

    async def test_abort_orphan_cleans_the_payload(self) -> None:
        await self._start()
        streamer = self.payload[REPLY_STREAMER_KEY]
        await self.tap.abort_orphan()
        self.assertNotIn(REPLY_STREAMER_KEY, self.payload)
        self.assertTrue(streamer.finalized)
        await self.tap.abort_orphan()  # idempotent on empty payload


if __name__ == "__main__":
    unittest.main()
