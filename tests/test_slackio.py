from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from threadharbor.slackio import (
    SlackIO,
    SlackIOError,
    is_debug_zip,
    is_top_level,
    is_user_message,
    message_files,
    message_mentions_user,
)


class SlackIOHelperTests(unittest.TestCase):
    def test_is_user_message_filters_types_subtypes_and_bot_user(self) -> None:
        self.assertTrue(is_user_message({"type": "message", "user": "U1", "ts": "1.0"}))
        self.assertTrue(is_user_message({"type": "message", "subtype": "file_share", "user": "U1", "ts": "1.0"}))
        self.assertTrue(is_user_message({"type": "message", "subtype": "thread_broadcast", "user": "U1", "ts": "1.0"}))
        self.assertFalse(is_user_message({"type": "reaction_added", "user": "U1", "ts": "1.0"}))
        self.assertFalse(is_user_message({"type": "message", "subtype": "bot_message", "user": "U1", "ts": "1.0"}))
        self.assertFalse(is_user_message({"type": "message", "user": "UBOT", "ts": "1.0"}, bot_user_id="UBOT"))
        self.assertFalse(is_user_message({"type": "message", "ts": "1.0"}))
        self.assertFalse(is_user_message({"type": "message", "user": "U1"}))

    def test_is_user_message_requires_allowlist_for_app_or_bot_messages(self) -> None:
        app_message = {"type": "message", "user": "U1", "ts": "1.0", "app_id": "A1"}
        bot_message = {"type": "message", "user": "U1", "ts": "1.0", "bot_id": "B1"}
        self.assertFalse(is_user_message(app_message))
        self.assertFalse(is_user_message(bot_message))
        self.assertTrue(is_user_message(app_message, allowed_app_ids=frozenset({"A1"})))
        self.assertTrue(is_user_message(bot_message, allowed_bot_ids=frozenset({"B1"})))
        self.assertFalse(is_user_message({"type": "message", "ts": "1.0", "app_id": "A1"}, allowed_app_ids=frozenset({"A1"})))

    def test_is_top_level_mentions_files_and_debug_zip(self) -> None:
        self.assertTrue(is_top_level({"ts": "1.0"}))
        self.assertTrue(is_top_level({"ts": "1.0", "thread_ts": "1.0"}))
        self.assertFalse(is_top_level({"ts": "1.1", "thread_ts": "1.0"}))

        self.assertTrue(message_mentions_user({"text": "hi <@U123>"}, "U123"))
        self.assertTrue(message_mentions_user({"text": "ThreadHarbor can you help?"}, None))
        self.assertFalse(message_mentions_user({"text": "indices only"}, None))

        files = message_files(
            {
                "files": [
                    {"id": "F1"},
                    {"id": "F2", "is_deleted": True},
                    {"id": "F3", "mode": "tombstone"},
                    "bad",
                ]
            }
        )
        self.assertEqual(files, [{"id": "F1"}])

        self.assertTrue(is_debug_zip({"name": "debug.zip"}))
        self.assertTrue(is_debug_zip({"mimetype": "application/zip"}))
        self.assertTrue(is_debug_zip({"filetype": "zip"}))
        self.assertFalse(is_debug_zip({"name": "debug.txt", "mimetype": "text/plain"}))


class FakeStreamResponse:
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def raise_for_status(self) -> None:
        return None

    async def aiter_bytes(self):
        for chunk in self._chunks:
            yield chunk


class FakeHTTP:
    def __init__(self) -> None:
        self.post_calls = []
        self.stream_calls = []

    def stream(self, method, url, headers):
        self.stream_calls.append((method, url, headers))
        return FakeStreamResponse([b"hello", b" world"])

    async def post(self, url, content, headers):
        self.post_calls.append((url, content, headers))

        class Response:
            def raise_for_status(self) -> None:
                return None

        return Response()

    async def aclose(self) -> None:
        return None


class FakeSlackClient:
    def __init__(self) -> None:
        self.complete_calls = []
        self.ticket = {"upload_url": "https://upload.example.test", "file_id": "FUP"}

    async def files_getUploadURLExternal(self, **kwargs):
        self.get_upload_kwargs = kwargs
        return self.ticket

    async def files_completeUploadExternal(self, **kwargs):
        self.complete_calls.append(kwargs)
        return {"ok": True, "files": [{"id": "FUP"}]}


class SlackIOAsyncTests(unittest.IsolatedAsyncioTestCase):
    async def test_member_channel_listing_paginates_and_filters(self) -> None:
        class MemberClient:
            def __init__(self):
                self.calls = []

            async def conversations_list(self, **kwargs):
                self.calls.append(kwargs)
                if kwargs.get("cursor") is None:
                    return {"channels": [
                        {"id": "C1", "name": "alpha", "is_member": True},
                        {"id": "C2", "name": "beta", "is_member": False},
                    ], "response_metadata": {"next_cursor": "p2"}}
                return {"channels": [{"id": "C3", "name": "gamma", "is_member": True}],
                        "response_metadata": {}}

        with tempfile.TemporaryDirectory() as tempdir:
            io = SlackIO("token", files_dir=Path(tempdir))
            io.client = MemberClient()
            channels = await io.list_member_channels()
            self.assertEqual(channels, [{"id": "C1", "name": "alpha"},
                                        {"id": "C3", "name": "gamma"}])
            self.assertEqual(io.client.calls[0]["types"], "public_channel,private_channel")
            self.assertEqual(io.client.calls[1]["cursor"], "p2")
            await io.close()

    async def test_group_dm_listing_and_membership_paginate(self) -> None:
        class GroupClient:
            def __init__(self):
                self.list_calls, self.member_calls = [], []

            async def conversations_list(self, **kwargs):
                self.list_calls.append(kwargs)
                if kwargs.get("cursor") is None:
                    return {"channels": [{"id": "G1"}, {"id": ""}],
                            "response_metadata": {"next_cursor": "c2"}}
                return {"channels": [{"id": "G2"}], "response_metadata": {}}

            async def conversations_members(self, **kwargs):
                self.member_calls.append(kwargs)
                if kwargs.get("cursor") is None:
                    return {"members": ["U1", ""],
                            "response_metadata": {"next_cursor": "m2"}}
                return {"members": ["U2"], "response_metadata": {}}

        with tempfile.TemporaryDirectory() as tempdir:
            io = SlackIO("token", files_dir=Path(tempdir))
            io.client = GroupClient()
            self.assertEqual(await io.list_group_dm_channels(), [{"id": "G1"}, {"id": "G2"}])
            self.assertEqual(io.client.list_calls[0]["types"], "mpim")
            self.assertEqual(io.client.list_calls[1]["cursor"], "c2")
            self.assertEqual(await io.conversation_members("G1"), ["U1", "U2"])
            self.assertEqual(io.client.member_calls[0]["channel"], "G1")
            self.assertEqual(io.client.member_calls[1]["cursor"], "m2")
            await io.close()

    async def test_fetch_message_text_reads_one_message_or_says_dont_know(self) -> None:
        class RepliesClient:
            def __init__(self, payload=None, boom=False):
                self.payload, self.boom = payload, boom
                self.kwargs = None

            async def conversations_replies(self, **kwargs):
                self.kwargs = kwargs
                if self.boom:
                    raise RuntimeError("nope")
                return self.payload

        with tempfile.TemporaryDirectory() as tempdir:
            io = SlackIO("token", files_dir=Path(tempdir))
            io.client = RepliesClient({"ok": True, "messages": [{"ts": "9.0", "text": "hello"}]})
            self.assertEqual(await io.fetch_message_text("C1", "9.0"), "hello")
            self.assertEqual(io.client.kwargs["inclusive"], True)
            # wrong ts in response → don't know
            io.client = RepliesClient({"ok": True, "messages": [{"ts": "8.0", "text": "other"}]})
            self.assertIsNone(await io.fetch_message_text("C1", "9.0"))
            # read failure → don't know, never raises
            io.client = RepliesClient(boom=True)
            self.assertIsNone(await io.fetch_message_text("C1", "9.0"))
            await io.close()

    def test_preview_update_mirrors_update_rendering(self) -> None:
        body, needs_blocks = SlackIO.preview_update("plain text with ISSUE-42 inside")
        self.assertIn("<https://example.atlassian.net/browse/ISSUE-42|ISSUE-42>", body)
        self.assertFalse(needs_blocks)
        _, bulleted = SlackIO.preview_update("intro line\n- one\n- two")
        self.assertTrue(bulleted)

    async def test_stream_passthroughs_hit_the_streaming_api(self) -> None:
        # Raw markdown_text passthroughs: streamed chunks must not be
        # re-rendered — the privacy gating lives in threadharbor.slackstream.
        calls: list[tuple[str, dict]] = []

        class StreamClient:
            # Signature mirrors the real SDK: thread_ts is a REQUIRED keyword
            # (omitting it raised TypeError in production, 2026-08-13).
            async def chat_startStream(self, *, channel, thread_ts, markdown_text, **kwargs):
                calls.append(("start", {"channel": channel, "thread_ts": thread_ts,
                                        "markdown_text": markdown_text, **kwargs}))
                return {"ts": "9.0"}

            async def chat_appendStream(self, **kwargs):
                calls.append(("append", kwargs))
                return {"ok": True}

            async def chat_stopStream(self, **kwargs):
                calls.append(("stop", kwargs))
                return {"ok": True}

        with tempfile.TemporaryDirectory() as tempdir:
            io = SlackIO("token", files_dir=Path(tempdir))
            io.client = StreamClient()
            response = await io.start_stream("C1", "100.0", "first chunk")
            self.assertEqual(response["ts"], "9.0")
            # Flat surfaces (group DMs) stream top-level: None must reach the
            # SDK as an explicit kwarg, never be omitted.
            await io.start_stream("C1", None, "flat chunk")
            await io.append_stream("C1", "9.0", "second chunk")
            await io.stop_stream("C1", "9.0", "the end")
            await io.stop_stream("C1", "9.0")  # no final text: bare stop
            await io.close()
        kinds = [kind for kind, _ in calls]
        self.assertEqual(kinds, ["start", "start", "append", "stop", "stop"])
        self.assertEqual(calls[0][1]["markdown_text"], "first chunk")
        self.assertEqual(calls[0][1]["thread_ts"], "100.0")
        self.assertIsNone(calls[1][1]["thread_ts"])  # flat: explicit None, never omitted
        # No recipient given: none sent (app DMs imply their own).
        self.assertNotIn("recipient_user_id", calls[0][1])
        self.assertEqual(calls[3][1]["markdown_text"], "the end")
        self.assertNotIn("markdown_text", calls[4][1])

    async def test_start_stream_carries_recipient_and_team(self) -> None:
        # Channel surfaces refuse chat.startStream without a recipient
        # (missing_recipient_team_id, 2026-08-06); the team id rides from
        # the cached auth payload with no extra API call.
        calls: list[dict] = []

        class StreamClient:
            async def chat_startStream(self, **kwargs):
                calls.append(kwargs)
                return {"ts": "9.0"}

        with tempfile.TemporaryDirectory() as tempdir:
            io = SlackIO("token", files_dir=Path(tempdir))
            io.client = StreamClient()
            io._auth_payload = {"team_id": "T0organization", "user_id": "U0BOT"}
            await io.start_stream("C1", "100.0", "chunk", recipient_user_id="U0OWNER")
            self.assertEqual(await io.team_id(), "T0organization")
            await io.close()
        self.assertEqual(calls[0]["recipient_user_id"], "U0OWNER")
        self.assertEqual(calls[0]["recipient_team_id"], "T0organization")

    async def test_team_id_missing_from_auth_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            io = SlackIO("token", files_dir=Path(tempdir))
            io._auth_payload = {"user_id": "U0BOT"}  # no team_id
            with self.assertRaises(SlackIOError):
                await io.team_id()
            await io.close()

    async def test_team_id_fetches_auth_when_uncached(self) -> None:
        class AuthClient:
            async def auth_test(self):
                return {"team_id": "T0FRESH", "user_id": "U0BOT"}

        with tempfile.TemporaryDirectory() as tempdir:
            io = SlackIO("token", files_dir=Path(tempdir))
            io.client = AuthClient()
            self.assertEqual(await io.team_id(), "T0FRESH")
            await io.close()

    async def test_download_file_saves_safe_path_and_uses_bearer(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            io = SlackIO("xoxb-secret", files_dir=Path(tempdir), max_file_bytes=100)
            fake_http = FakeHTTP()
            io.http = fake_http
            path = await io.download_file(
                {"id": "F1", "name": "bad name!.txt", "size": 11, "url_private_download": "https://file.example.test/F1"},
                "C1",
                "123.456",
            )
            self.assertEqual(path, Path(tempdir) / "C1" / "123.456" / "F1-bad_name_.txt")
            self.assertEqual(path.read_bytes(), b"hello world")
            self.assertEqual(fake_http.stream_calls[0][2]["Authorization"], "Bearer xoxb-secret")
            await io.close()

    async def test_download_file_rejects_declared_and_streamed_oversize(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            io = SlackIO("token", files_dir=Path(tempdir), max_file_bytes=3)
            io.http = FakeHTTP()
            with self.assertRaises(SlackIOError):
                await io.download_file({"id": "F1", "name": "a.txt", "size": 4, "url_private": "u"}, "C", "1")
            with self.assertRaises(SlackIOError):
                await io.download_file({"id": "F1", "name": "a.txt", "size": 3, "url_private": "u"}, "C", "1")
            await io.close()

    async def test_list_im_channels_paginates_and_normalizes(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            io = SlackIO("token", files_dir=Path(tempdir))
            pages = [
                {"channels": [{"id": "D1", "user": "U1"}],
                 "response_metadata": {"next_cursor": "c2"}},
                {"channels": [{"id": "D2", "user": "U2"}, {"id": None}],
                 "response_metadata": {"next_cursor": ""}},
            ]
            calls: list[dict] = []

            class FakeListClient:
                async def conversations_list(self, **kwargs):
                    calls.append(kwargs)
                    return pages[len(calls) - 1]

            io.client = FakeListClient()
            ims = await io.list_im_channels()
            self.assertEqual(ims, [
                {"id": "D1", "user": "U1"},
                {"id": "D2", "user": "U2"},
                {"id": "", "user": ""},
            ])
            self.assertEqual(calls[0]["types"], "im")
            self.assertIsNone(calls[0]["cursor"])
            self.assertEqual(calls[1]["cursor"], "c2")
            await io.close()

    async def test_upload_file_reply_external_flow_and_visibility_poll(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            upload_path = Path(tempdir) / "debug.zip"
            upload_path.write_bytes(b"zipbytes")
            io = SlackIO("token", files_dir=Path(tempdir), max_file_bytes=100)
            fake_http = FakeHTTP()
            fake_client = FakeSlackClient()
            io.http = fake_http
            io.client = fake_client

            async def fake_fetch_thread(channel, root_ts):
                return [{"ts": root_ts}, {"ts": "2.0", "files": [{"id": "FUP"}]}]

            io.fetch_thread = fake_fetch_thread
            reply_ts = await io.upload_file_reply("C1", "1.0", upload_path, "here", alt_text="debug logs")
            self.assertEqual(reply_ts, "2.0")
            self.assertEqual(fake_client.get_upload_kwargs["filename"], "debug.zip")
            self.assertEqual(fake_client.get_upload_kwargs["length"], len(b"zipbytes"))
            self.assertEqual(fake_http.post_calls[0][1], b"zipbytes")
            self.assertEqual(fake_client.complete_calls[0]["thread_ts"], "1.0")
            self.assertEqual(fake_client.complete_calls[0]["initial_comment"], "here")
            await io.close()

    async def test_upload_file_reply_caption_gets_the_full_link_treatment(self) -> None:
        # A debug-request caption shipped "Filed ISSUE-423" as plain text while
        # every non-file message linked its keys: the caption path applied
        # bullets but skipped slack_linkify (2026-08-11).
        with tempfile.TemporaryDirectory() as tempdir:
            upload_path = Path(tempdir) / "bug-icon.png"
            upload_path.write_bytes(b"png")
            io = SlackIO("token", files_dir=Path(tempdir), max_file_bytes=100)
            io.http = FakeHTTP()
            fake_client = FakeSlackClient()
            io.client = fake_client

            async def fake_fetch_thread(channel, root_ts):
                return [{"ts": root_ts}, {"ts": "2.0", "files": [{"id": "FUP"}]}]

            io.fetch_thread = fake_fetch_thread
            await io.upload_file_reply(
                "C1", "1.0", upload_path, "Filed ISSUE-423 to track this.\n- grab the zip"
            )
            comment = fake_client.complete_calls[0]["initial_comment"]
            self.assertIn("<https://example.atlassian.net/browse/ISSUE-423|ISSUE-423>", comment)
            self.assertNotIn(" ISSUE-423 ", comment)
            self.assertIn("•", comment)  # bullets still applied on top
            await io.close()


if __name__ == "__main__":
    unittest.main()
