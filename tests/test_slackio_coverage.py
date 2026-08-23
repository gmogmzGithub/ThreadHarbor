"""Coverage tests for threadharbor.slackio — exercises paths not yet covered.

Targets: _render_outbound (with/without bullets), set_thread_status,
post_message (with blocks), update_message (with blocks), delete_message,
add_reaction (duplicate suppression), get_permalink (success + error),
fetch_thread/fetch_history (pagination), user_identity (cached/fresh),
auth_test/bot_user_id, _slack_call retry on ratelimit, _slack_call general
errors, download edge cases, upload oversize guard, close().
"""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from slack_sdk.errors import SlackApiError

from threadharbor.slackio import SlackIO, SlackIOError, _safe_filename, _ts_key


class SafeFilenameTests(unittest.TestCase):
    def test_strips_special_characters(self) -> None:
        self.assertEqual(_safe_filename("F1", "bad name!.txt"), "F1-bad_name_.txt")

    def test_fallback_when_name_is_none(self) -> None:
        self.assertEqual(_safe_filename("F2", None), "F2-F2")

    def test_fallback_when_name_becomes_empty(self) -> None:
        result = _safe_filename("F3", "...")
        self.assertIn("F3", result)


class TsKeyTests(unittest.TestCase):
    def test_valid_ts(self) -> None:
        self.assertAlmostEqual(_ts_key({"ts": "123.456"}), 123.456)

    def test_missing_ts(self) -> None:
        self.assertEqual(_ts_key({}), 0.0)

    def test_invalid_ts(self) -> None:
        self.assertEqual(_ts_key({"ts": "notanumber"}), 0.0)

    def test_none_ts(self) -> None:
        self.assertEqual(_ts_key({"ts": None}), 0.0)


class FakeSlackResponse:
    def __init__(self, data, headers=None):
        self.data = data
        self.headers = headers or {}

    def get(self, key, default=None):
        return self.data.get(key, default)

    def __getitem__(self, key):
        return self.data[key]


class SlackIOCoverageTests(unittest.IsolatedAsyncioTestCase):

    def _make_io(self, tmp):
        io = SlackIO("xoxb-fake", files_dir=Path(tmp))
        io.http = MagicMock()
        io.http.aclose = AsyncMock()
        return io

    async def test_close(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            io = self._make_io(tmp)
            await io.close()
            io.http.aclose.assert_called_once()

    async def test_auth_test(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            io = self._make_io(tmp)
            io.client = MagicMock()
            io.client.auth_test = AsyncMock(return_value=FakeSlackResponse({"user_id": "UBOT", "team": "T"}))
            result = await io.auth_test()
            self.assertEqual(result["user_id"], "UBOT")
            self.assertEqual(io._auth_payload["user_id"], "UBOT")
            await io.close()

    async def test_bot_user_id_calls_auth_test_if_needed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            io = self._make_io(tmp)
            io.client = MagicMock()
            io.client.auth_test = AsyncMock(return_value=FakeSlackResponse({"user_id": "UBOT"}))
            uid = await io.bot_user_id()
            self.assertEqual(uid, "UBOT")
            await io.close()

    async def test_open_dm_returns_the_channel(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            io = self._make_io(tmp)
            io.client = MagicMock()
            io.client.conversations_open = AsyncMock(
                return_value=FakeSlackResponse({"channel": {"id": "D0NEW"}})
            )
            self.assertEqual(await io.open_dm("U0RECIPIENT"), "D0NEW")
            io.client.conversations_open.assert_awaited_once_with(users="U0RECIPIENT")
            await io.close()

    async def test_open_dm_without_a_channel_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            io = self._make_io(tmp)
            io.client = MagicMock()
            io.client.conversations_open = AsyncMock(return_value=FakeSlackResponse({"ok": True}))
            with self.assertRaises(SlackIOError):
                await io.open_dm("U0RECIPIENT")
            await io.close()

    async def test_bot_user_id_uses_cached_auth(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            io = self._make_io(tmp)
            io._auth_payload = {"user_id": "UCACHED"}
            uid = await io.bot_user_id()
            self.assertEqual(uid, "UCACHED")
            await io.close()

    async def test_bot_user_id_raises_on_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            io = self._make_io(tmp)
            io._auth_payload = {"ok": True}
            with self.assertRaises(SlackIOError) as cm:
                await io.bot_user_id()
            self.assertIn("user_id", str(cm.exception))
            await io.close()

    async def test_set_thread_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            io = self._make_io(tmp)
            io.client = MagicMock()
            io.client.assistant_threads_setStatus = AsyncMock(return_value=FakeSlackResponse({"ok": True}))
            await io.set_thread_status("C1", "1.0", "thinking", card_text="Analyzing...")
            io.client.assistant_threads_setStatus.assert_called_once()
            kwargs = io.client.assistant_threads_setStatus.call_args[1]
            self.assertEqual(kwargs["loading_messages"], ["Analyzing..."])
            await io.close()

    async def test_set_thread_status_without_card_text(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            io = self._make_io(tmp)
            io.client = MagicMock()
            io.client.assistant_threads_setStatus = AsyncMock(return_value=FakeSlackResponse({"ok": True}))
            await io.set_thread_status("C1", "1.0", "thinking")
            kwargs = io.client.assistant_threads_setStatus.call_args[1]
            self.assertNotIn("loading_messages", kwargs)
            await io.close()

    async def test_render_outbound_plain_text(self) -> None:
        body, blocks = SlackIO._render_outbound("Hello world")
        self.assertIsNotNone(body)
        self.assertIsNone(blocks)

    async def test_render_outbound_with_bullets(self) -> None:
        body, blocks = SlackIO._render_outbound("Here is a list:\n- item one\n- item two")
        self.assertIsNotNone(body)

    async def test_render_outbound_restores_escaped_mentions(self) -> None:
        # Transport-level guarantee: "&lt;@W...&gt;" from a model's tool args
        # must tag the person, whichever posting tool it rode in on — a
        # feature-request reply shipped one as literal text (Zac, 2026-08-14).
        body, _ = SlackIO._render_outbound("&lt;@U000CHANNELOWNER&gt; filed ISSUE-434 for this.")
        self.assertTrue(body.startswith("<@U000CHANNELOWNER> filed"))

    async def test_post_message_plain(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            io = self._make_io(tmp)
            io.client = MagicMock()
            io.client.chat_postMessage = AsyncMock(return_value=FakeSlackResponse({"ts": "1.0"}))
            ts = await io.post_message("C1", "hi", thread_ts="0.0")
            self.assertEqual(ts, "1.0")
            await io.close()

    async def test_post_message_with_blocks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            io = self._make_io(tmp)
            io.client = MagicMock()
            io.client.chat_postMessage = AsyncMock(return_value=FakeSlackResponse({"ts": "2.0"}))
            with patch.object(SlackIO, "_render_outbound", return_value=("text", [{"type": "section"}])):
                ts = await io.post_message("C1", "- item")
                self.assertEqual(ts, "2.0")
                kwargs = io.client.chat_postMessage.call_args[1]
                self.assertIn("blocks", kwargs)
            await io.close()

    async def test_post_message_missing_ts_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            io = self._make_io(tmp)
            io.client = MagicMock()
            io.client.chat_postMessage = AsyncMock(return_value=FakeSlackResponse({}))
            with self.assertRaises(SlackIOError):
                await io.post_message("C1", "hi")
            await io.close()

    async def test_update_message_plain(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            io = self._make_io(tmp)
            io.client = MagicMock()
            io.client.chat_update = AsyncMock(return_value=FakeSlackResponse({"ok": True}))
            await io.update_message("C1", "1.0", "updated")
            io.client.chat_update.assert_called_once()
            await io.close()

    async def test_update_message_with_blocks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            io = self._make_io(tmp)
            io.client = MagicMock()
            io.client.chat_update = AsyncMock(return_value=FakeSlackResponse({"ok": True}))
            with patch.object(SlackIO, "_render_outbound", return_value=("text", [{"type": "rich_text"}])):
                await io.update_message("C1", "1.0", "- item")
                kwargs = io.client.chat_update.call_args[1]
                self.assertIn("blocks", kwargs)
            await io.close()

    async def test_delete_message(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            io = self._make_io(tmp)
            io.client = MagicMock()
            io.client.chat_delete = AsyncMock(return_value=FakeSlackResponse({"ok": True}))
            await io.delete_message("C1", "1.0")
            io.client.chat_delete.assert_called_once()
            await io.close()

    async def test_add_reaction_success(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            io = self._make_io(tmp)
            io.client = MagicMock()
            io.client.reactions_add = AsyncMock(return_value=FakeSlackResponse({"ok": True}))
            await io.add_reaction("C1", "1.0", ":eyes:")
            io.client.reactions_add.assert_called_once()
            await io.close()

    async def test_add_reaction_already_reacted_suppressed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            io = self._make_io(tmp)
            io.client = MagicMock()
            resp = FakeSlackResponse({"error": "already_reacted"})
            io.client.reactions_add = AsyncMock(side_effect=SlackApiError("err", resp))
            await io.add_reaction("C1", "1.0", "eyes")
            await io.close()

    async def test_add_reaction_other_error_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            io = self._make_io(tmp)
            io.client = MagicMock()
            resp = FakeSlackResponse({"error": "channel_not_found"})
            io.client.reactions_add = AsyncMock(side_effect=SlackApiError("err", resp))
            with self.assertRaises(SlackIOError):
                await io.add_reaction("C1", "1.0", "eyes")
            await io.close()

    async def test_get_permalink_success(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            io = self._make_io(tmp)
            io.client = MagicMock()
            io.client.chat_getPermalink = AsyncMock(
                return_value=FakeSlackResponse({"permalink": "https://example.slack.com/p1"})
            )
            result = await io.get_permalink("C1", "1.0")
            self.assertEqual(result, "https://example.slack.com/p1")
            await io.close()

    async def test_get_permalink_no_permalink_falls_back(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            io = self._make_io(tmp)
            io.client = MagicMock()
            io.client.chat_getPermalink = AsyncMock(return_value=FakeSlackResponse({}))
            result = await io.get_permalink("C1", "1.0")
            self.assertIn("/archives/C1/p", result)
            await io.close()

    async def test_get_permalink_error_falls_back(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            io = self._make_io(tmp)
            io.client = MagicMock()
            resp = FakeSlackResponse({"error": "channel_not_found"})
            io.client.chat_getPermalink = AsyncMock(side_effect=SlackApiError("err", resp))
            result = await io.get_permalink("C1", "1.0")
            self.assertIn("/archives/C1/p", result)
            await io.close()

    async def test_fetch_thread_single_page(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            io = self._make_io(tmp)
            io.client = MagicMock()
            io.client.conversations_replies = AsyncMock(
                return_value=FakeSlackResponse({
                    "messages": [{"ts": "1.0"}, {"ts": "2.0"}],
                    "response_metadata": {},
                })
            )
            result = await io.fetch_thread("C1", "1.0")
            self.assertEqual(len(result), 2)
            await io.close()

    async def test_fetch_thread_paginated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            io = self._make_io(tmp)
            io.client = MagicMock()
            io.client.conversations_replies = AsyncMock(
                side_effect=[
                    FakeSlackResponse({
                        "messages": [{"ts": "1.0"}],
                        "response_metadata": {"next_cursor": "page2"},
                    }),
                    FakeSlackResponse({
                        "messages": [{"ts": "2.0"}],
                        "response_metadata": {},
                    }),
                ]
            )
            result = await io.fetch_thread("C1", "1.0")
            self.assertEqual(len(result), 2)
            self.assertEqual(io.client.conversations_replies.call_count, 2)
            await io.close()

    async def test_fetch_history_single_page(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            io = self._make_io(tmp)
            io.client = MagicMock()
            io.client.conversations_history = AsyncMock(
                return_value=FakeSlackResponse({
                    "messages": [{"ts": "10.0"}],
                    "response_metadata": {},
                })
            )
            result = await io.fetch_history("C1", oldest="9.0")
            self.assertEqual(len(result), 1)
            await io.close()

    async def test_fetch_history_paginated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            io = self._make_io(tmp)
            io.client = MagicMock()
            io.client.conversations_history = AsyncMock(
                side_effect=[
                    FakeSlackResponse({
                        "messages": [{"ts": "10.0"}],
                        "response_metadata": {"next_cursor": "c2"},
                    }),
                    FakeSlackResponse({
                        "messages": [{"ts": "11.0"}],
                        "response_metadata": {},
                    }),
                ]
            )
            result = await io.fetch_history("C1")
            self.assertEqual(len(result), 2)
            await io.close()

    async def test_user_identity_fresh(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            io = self._make_io(tmp)
            io.client = MagicMock()
            io.client.users_info = AsyncMock(
                return_value=FakeSlackResponse({
                    "user": {
                        "name": "jdoe",
                        "profile": {"display_name": "Jane Doe", "email": "jdoe@example.com"},
                    }
                })
            )
            result = await io.user_identity("U1")
            self.assertEqual(result["name"], "Jane Doe")
            self.assertEqual(result["ldap"], "jdoe")
            await io.close()

    async def test_user_identity_cached(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            io = self._make_io(tmp)
            io._user_cache["U1"] = {"user_id": "U1", "name": "cached", "ldap": "c"}
            result = await io.user_identity("U1")
            self.assertEqual(result["name"], "cached")
            await io.close()

    async def test_user_identity_no_email(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            io = self._make_io(tmp)
            io.client = MagicMock()
            io.client.users_info = AsyncMock(
                return_value=FakeSlackResponse({
                    "user": {"name": "jdoe", "profile": {"real_name": "John"}}
                })
            )
            result = await io.user_identity("U2")
            self.assertEqual(result["name"], "John")
            self.assertIsNone(result["ldap"])
            await io.close()

    async def test_user_identity_fallback_name(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            io = self._make_io(tmp)
            io.client = MagicMock()
            io.client.users_info = AsyncMock(
                return_value=FakeSlackResponse({"user": {"name": "fallback", "profile": {}}})
            )
            result = await io.user_identity("U3")
            self.assertEqual(result["name"], "fallback")
            await io.close()

    async def test_user_identity_no_user_name(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            io = self._make_io(tmp)
            io.client = MagicMock()
            io.client.users_info = AsyncMock(
                return_value=FakeSlackResponse({"user": {"profile": {}}})
            )
            result = await io.user_identity("U4")
            self.assertEqual(result["name"], "U4")
            await io.close()

    async def test_slack_call_ratelimit_retry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            io = self._make_io(tmp)
            io.client = MagicMock()
            ratelimit_resp = FakeSlackResponse({"error": "ratelimited"}, headers={"Retry-After": "0"})
            ok_resp = FakeSlackResponse({"ok": True, "ts": "1.0"})
            io.client.chat_postMessage = AsyncMock(
                side_effect=[SlackApiError("rate", ratelimit_resp), ok_resp]
            )
            ts = await io.post_message("C1", "hi")
            self.assertEqual(ts, "1.0")
            await io.close()

    async def test_slack_call_ratelimit_exhausted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            io = self._make_io(tmp)
            io.client = MagicMock()
            ratelimit_resp = FakeSlackResponse({"error": "ratelimited"}, headers={"Retry-After": "0"})
            io.client.chat_postMessage = AsyncMock(
                side_effect=[
                    SlackApiError("rate", ratelimit_resp),
                    SlackApiError("rate", ratelimit_resp),
                    SlackApiError("rate", ratelimit_resp),
                ]
            )
            with self.assertRaises(SlackIOError):
                await io.post_message("C1", "hi")
            await io.close()

    async def test_slack_call_non_ratelimit_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            io = self._make_io(tmp)
            io.client = MagicMock()
            resp = FakeSlackResponse({"error": "invalid_auth"})
            io.client.chat_postMessage = AsyncMock(side_effect=SlackApiError("err", resp))
            with self.assertRaises(SlackIOError):
                await io.post_message("C1", "hi")
            await io.close()

    async def test_slack_call_general_exception(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            io = self._make_io(tmp)
            io.client = MagicMock()
            io.client.chat_postMessage = AsyncMock(side_effect=ConnectionError("gone"))
            with self.assertRaises(SlackIOError):
                await io.post_message("C1", "hi")
            await io.close()

    async def test_download_no_file_id_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            io = self._make_io(tmp)
            with self.assertRaises(SlackIOError):
                await io.download_file({}, "C1", "1.0")
            await io.close()

    async def test_download_no_url_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            io = self._make_io(tmp)
            with self.assertRaises(SlackIOError):
                await io.download_file({"id": "F1", "size": 1}, "C1", "1.0")
            await io.close()

    async def test_download_generic_exception(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            io = SlackIO("tok", files_dir=Path(tmp), max_file_bytes=1000)

            class FailingStream:
                async def __aenter__(self):
                    return self
                async def __aexit__(self, *a):
                    return False
                def raise_for_status(self):
                    raise ConnectionError("network down")

            fake_http = MagicMock()
            fake_http.stream = MagicMock(return_value=FailingStream())
            fake_http.aclose = AsyncMock()
            io.http = fake_http
            with self.assertRaises(SlackIOError) as cm:
                await io.download_file({"id": "F1", "name": "a.txt", "size": 1, "url_private": "u"}, "C1", "1.0")
            self.assertIn("ConnectionError", str(cm.exception))
            await io.close()

    async def test_upload_oversize_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "big.bin"
            f.write_bytes(b"x" * 100)
            io = SlackIO("tok", files_dir=Path(tmp), max_file_bytes=10)
            io.http = MagicMock()
            io.http.aclose = AsyncMock()
            with self.assertRaises(SlackIOError):
                await io.upload_file_reply("C1", "1.0", f, "msg")
            await io.close()

    async def test_upload_http_failure_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "a.txt"
            f.write_bytes(b"content")
            io = SlackIO("tok", files_dir=Path(tmp), max_file_bytes=1000)
            io.client = MagicMock()
            io.client.files_getUploadURLExternal = AsyncMock(
                return_value=FakeSlackResponse({"upload_url": "https://up.test", "file_id": "F1"})
            )
            fake_http = MagicMock()
            fake_http.aclose = AsyncMock()

            class FailResp:
                def raise_for_status(self):
                    raise Exception("upload failed")
            fake_http.post = AsyncMock(return_value=FailResp())
            io.http = fake_http
            with self.assertRaises(SlackIOError):
                await io.upload_file_reply("C1", "1.0", f, "msg")
            await io.close()

    async def test_upload_empty_message_no_initial_comment(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "a.txt"
            f.write_bytes(b"content")
            io = SlackIO("tok", files_dir=Path(tmp), max_file_bytes=1000)
            io.client = MagicMock()
            io.client.files_getUploadURLExternal = AsyncMock(
                return_value=FakeSlackResponse({"upload_url": "https://up.test", "file_id": "FX"})
            )
            io.client.files_completeUploadExternal = AsyncMock(
                return_value=FakeSlackResponse({"ok": True})
            )
            fake_http = MagicMock()
            fake_http.aclose = AsyncMock()

            class OkResp:
                def raise_for_status(self):
                    pass
            fake_http.post = AsyncMock(return_value=OkResp())
            io.http = fake_http

            async def fake_fetch(ch, root):
                return [{"ts": "9.0", "files": [{"id": "FX"}]}]
            io.fetch_thread = fake_fetch
            ts = await io.upload_file_reply("C1", "1.0", f, "   ")
            self.assertEqual(ts, "9.0")
            kwargs = io.client.files_completeUploadExternal.call_args[1]
            self.assertNotIn("initial_comment", kwargs)
            await io.close()

    async def test_upload_visibility_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "a.txt"
            f.write_bytes(b"content")
            io = SlackIO("tok", files_dir=Path(tmp), max_file_bytes=1000)
            io.client = MagicMock()
            io.client.files_getUploadURLExternal = AsyncMock(
                return_value=FakeSlackResponse({"upload_url": "https://up.test", "file_id": "FTO"})
            )
            io.client.files_completeUploadExternal = AsyncMock(
                return_value=FakeSlackResponse({"ok": True})
            )
            fake_http = MagicMock()
            fake_http.aclose = AsyncMock()

            class OkResp:
                def raise_for_status(self):
                    pass
            fake_http.post = AsyncMock(return_value=OkResp())
            io.http = fake_http

            async def fake_fetch_empty(ch, root):
                return [{"ts": "1.0"}]
            io.fetch_thread = fake_fetch_empty
            with self.assertRaises(SlackIOError) as cm:
                await io.upload_file_reply("C1", "1.0", f, "msg", visibility_timeout_seconds=0)
            self.assertIn("Timed out", str(cm.exception))
            await io.close()

    async def test_upload_visibility_sleep_then_found(self) -> None:
        """Cover the asyncio.sleep path in upload_file_reply (line 335)."""
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "a.txt"
            f.write_bytes(b"content")
            io = SlackIO("tok", files_dir=Path(tmp), max_file_bytes=1000)
            io.client = MagicMock()
            io.client.files_getUploadURLExternal = AsyncMock(
                return_value=FakeSlackResponse({"upload_url": "https://up.test", "file_id": "FSLEEP"})
            )
            io.client.files_completeUploadExternal = AsyncMock(
                return_value=FakeSlackResponse({"ok": True})
            )
            fake_http = MagicMock()
            fake_http.aclose = AsyncMock()

            class OkResp:
                def raise_for_status(self):
                    pass
            fake_http.post = AsyncMock(return_value=OkResp())
            io.http = fake_http

            poll_count = 0

            async def fake_fetch(ch, root):
                nonlocal poll_count
                poll_count += 1
                if poll_count < 2:
                    return [{"ts": "1.0"}]
                return [{"ts": "99.0", "files": [{"id": "FSLEEP"}]}]

            io.fetch_thread = fake_fetch
            ts = await io.upload_file_reply("C1", "1.0", f, "msg", visibility_timeout_seconds=5)
            self.assertEqual(ts, "99.0")
            self.assertGreaterEqual(poll_count, 2)
            await io.close()

    async def test_slack_call_retry_after_missing_header(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            io = self._make_io(tmp)
            io.client = MagicMock()
            ratelimit_resp = FakeSlackResponse({"error": "ratelimited"}, headers={})
            ok_resp = FakeSlackResponse({"ok": True, "ts": "1.0"})
            io.client.chat_postMessage = AsyncMock(
                side_effect=[SlackApiError("rate", ratelimit_resp), ok_resp]
            )
            ts = await io.post_message("C1", "hi")
            self.assertEqual(ts, "1.0")
            await io.close()

    async def test_message_files_handles_none_list(self) -> None:
        from threadharbor.slackio import message_files
        result = message_files({"files": None})
        self.assertEqual(result, [])

    async def test_message_files_hidden_and_deleted(self) -> None:
        from threadharbor.slackio import message_files
        result = message_files({"files": [
            {"id": "F1", "mode": "hidden_by_limit"},
            {"id": "F2", "deleted": True},
            {"id": "F3", "tombstoned": True},
            {"id": "F4"},
        ]})
        self.assertEqual(result, [{"id": "F4"}])

    async def test_is_debug_zip_multipart(self) -> None:
        from threadharbor.slackio import is_debug_zip
        self.assertTrue(is_debug_zip({"mimetype": "multipart/x-zip"}))
        self.assertTrue(is_debug_zip({"mimetype": "application/x-zip-compressed"}))


if __name__ == "__main__":
    unittest.main()
