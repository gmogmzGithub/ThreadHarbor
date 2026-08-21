from __future__ import annotations

import asyncio
import logging
import mimetypes
import re
from pathlib import Path
from typing import Any, Awaitable, Callable, TypeVar

import httpx
from slack_sdk.errors import SlackApiError
from slack_sdk.web.async_client import AsyncWebClient

from .textutil import slack_bullets, slack_linkify

logger = logging.getLogger(__name__)


class SlackIOError(RuntimeError):
    pass


T = TypeVar("T")


def is_user_message(
    message: dict,
    *,
    bot_user_id: str | None = None,
    allowed_app_ids: frozenset[str] = frozenset(),
    allowed_bot_ids: frozenset[str] = frozenset(),
) -> bool:
    if message.get("type") != "message":
        return False
    if message.get("subtype") not in (None, "file_share", "thread_broadcast"):
        return False
    user = message.get("user")
    if not user or not message.get("ts"):
        return False
    if bot_user_id and user == bot_user_id:
        return False
    app_id = message.get("app_id")
    bot_id = message.get("bot_id")
    if app_id or bot_id:
        return bool((app_id and app_id in allowed_app_ids) or (bot_id and bot_id in allowed_bot_ids))
    return True


def is_top_level(message: dict) -> bool:
    thread_ts = message.get("thread_ts")
    return not thread_ts or thread_ts == message.get("ts")


def message_mentions_user(message: dict, user_id: str | None, *, strict: bool = False) -> bool:
    """Whether a message addresses the bot.

    strict=True accepts only a real <@id> mention — required in the
    engineering channel, where humans constantly talk ABOUT ThreadHarbor ("ask
    ThreadHarbor to do the merge" once adopted a human-to-human thread and
    volunteered for the work)."""
    text = str(message.get("text") or "")
    if user_id and f"<@{user_id}>" in text:
        return True
    if strict:
        return False
    return bool(re.search(r"\bthreadharbor\b", text, flags=re.IGNORECASE))


def message_files(message: dict) -> list[dict]:
    files = []
    for file_obj in message.get("files", []) or []:
        if not isinstance(file_obj, dict):
            continue
        if file_obj.get("mode") in {"tombstone", "hidden_by_limit"}:
            continue
        if file_obj.get("is_deleted") or file_obj.get("deleted") or file_obj.get("tombstoned"):
            continue
        files.append(file_obj)
    return files


def is_debug_zip(file_obj: dict) -> bool:
    name = str(file_obj.get("name") or file_obj.get("title") or "").lower()
    mimetype = str(file_obj.get("mimetype") or "").lower()
    filetype = str(file_obj.get("filetype") or "").lower()
    return bool(
        name.endswith(".zip")
        or mimetype in {"application/zip", "application/x-zip-compressed", "multipart/x-zip"}
        or filetype == "zip"
    )


def _safe_filename(file_id: str, name: str | None) -> str:
    clean_name = re.sub(r"[^A-Za-z0-9._-]+", "_", name or file_id).strip("._") or file_id
    return f"{file_id}-{clean_name}"


def _ts_key(message: dict) -> float:
    try:
        return float(message.get("ts") or 0)
    except (TypeError, ValueError):
        return 0.0


class SlackIO:
    def __init__(
        self,
        bot_token: str,
        *,
        workspace_url: str = "https://example.slack.com",
        max_file_bytes: int = 104857600,
        files_dir: Path,
    ) -> None:
        self._bot_token = bot_token
        self.workspace_url = workspace_url.rstrip("/")
        self.max_file_bytes = max_file_bytes
        self.files_dir = Path(files_dir)
        self.client = AsyncWebClient(token=bot_token)
        self.http = httpx.AsyncClient(timeout=60.0, follow_redirects=True)
        self._auth_payload: dict[str, Any] | None = None
        self._user_cache: dict[str, dict[str, Any]] = {}

    @classmethod
    def from_config(cls, cfg) -> "SlackIO":
        """Single place the Slack adapter is wired from configuration, so a new
        constructor argument reaches the runtime and every CLI path alike."""
        return cls(
            cfg.slack_bot_token,
            workspace_url=cfg.workspace_url,
            max_file_bytes=cfg.max_file_bytes,
            files_dir=cfg.files_dir,
        )

    async def close(self) -> None:
        await self.http.aclose()

    async def _slack_call(self, method: str, call: Callable[[], Awaitable[T]]) -> T:
        last_error: Exception | None = None
        for attempt in range(3):
            try:
                response = await call()
                # slack_sdk returns AsyncSlackResponse; normalize to its plain
                # dict payload so callers can use dict() / .get() uniformly.
                return getattr(response, "data", response)
            except SlackApiError as exc:
                error = exc.response.get("error", "unknown_error") if exc.response else "unknown_error"
                retry_after = None
                headers = getattr(exc.response, "headers", {}) if exc.response else {}
                if headers:
                    retry_after = headers.get("Retry-After") or headers.get("retry-after")
                if error == "ratelimited" and attempt < 2:
                    delay = min(float(retry_after or 1), 30.0)
                    # Never nap silently: a startup sweep once sat through
                    # minutes of these with nothing in the log, and the bot
                    # looked wedged (the maintainer, 2026-08-05).
                    logger.info(
                        "Slack rate-limited %s; retrying in %.0fs (attempt %d/3)",
                        method, delay, attempt + 2,
                    )
                    await asyncio.sleep(delay)
                    continue
                last_error = exc
                raise SlackIOError(f"Slack API error for {method}: {error}") from exc
            except Exception as exc:  # noqa: BLE001 - normalize client/network errors
                last_error = exc
                raise SlackIOError(f"Slack API error for {method}: {exc}") from exc
        # Unreachable by construction (every loop path returns, raises, or
        # retries; the final attempt cannot retry) — kept as a backstop for
        # future edits to the retry policy.
        raise SlackIOError(f"Slack API error for {method}: {last_error}")  # pragma: no cover

    async def fetch_recent(self, channel: str, *, limit: int = 30) -> list[dict]:
        """Most recent messages of one channel (single page), oldest first."""
        payload = await self._slack_call(
            "conversations.history",
            lambda: self.client.conversations_history(channel=channel, limit=limit),
        )
        return sorted(payload.get("messages", []), key=_ts_key)

    async def channel_info(self, channel: str) -> dict:
        payload = await self._slack_call(
            "conversations.info", lambda: self.client.conversations_info(channel=channel)
        )
        return dict(payload.get("channel") or {})

    async def join_channel(self, channel: str) -> None:
        await self._slack_call(
            "conversations.join", lambda: self.client.conversations_join(channel=channel)
        )

    async def auth_test(self) -> dict:
        payload = await self._slack_call("auth.test", lambda: self.client.auth_test())
        self._auth_payload = dict(payload)
        return dict(payload)

    async def bot_user_id(self) -> str:
        if not self._auth_payload:
            await self.auth_test()
        user_id = (self._auth_payload or {}).get("user_id")
        if not user_id:
            raise SlackIOError("Slack auth.test did not return user_id")
        return str(user_id)

    async def team_id(self) -> str:
        if not self._auth_payload:
            await self.auth_test()
        team = (self._auth_payload or {}).get("team_id")
        if not team:
            raise SlackIOError("Slack auth.test did not return team_id")
        return str(team)

    async def set_thread_status(
        self, channel: str, thread_ts: str, status: str, *, card_text: str | None = None,
    ) -> None:
        """Show a typing/thinking indicator in an agent_view thread.

        status  — bottom-bar text (Slack prepends the bot name).
        card_text — text shown in the agent card under "ThreadHarbor AGENT".
        """
        kwargs: dict[str, Any] = {
            "channel_id": channel, "thread_ts": thread_ts, "status": status,
        }
        if card_text:
            kwargs["loading_messages"] = [card_text]
        await self._slack_call(
            "assistant.threads.setStatus",
            lambda: self.client.assistant_threads_setStatus(**kwargs),
        )

    @staticmethod
    def _render_outbound(text: str) -> tuple[str, list | None]:
        """(fallback text, blocks). Bulleted messages become native
        rich_text lists — the structure the Slack composer emits — because
        mrkdwn text bullets render without hanging indents. Anything the
        converter can't represent falls back to plain mrkdwn.

        Linkification happens HERE, not per-tool: every bespoke posting path
        that skipped it shipped a regression — a feature-request reply with a
        plain-text "ISSUE-412" and a plan post with a raw 44-char Drive URL
        landed the same morning (2026-08-07), both 24h after the operator
        reported the classes. slack_linkify is idempotent on existing
        <url|label> links and skips code spans, so double application is
        safe."""
        from .richtext import has_bullets, mrkdwn_to_rich_text
        from .textutil import restore_slack_entities, slack_linkify

        # Entity restoration also happens HERE, for the same reason as
        # linkification: an HTML-escaped "&lt;@W...&gt;" rode a bespoke
        # posting path and rendered as literal text instead of tagging the
        # reporter (2026-08-14).
        linked = slack_linkify(restore_slack_entities(text))
        body = slack_bullets(linked)
        blocks = mrkdwn_to_rich_text(linked) if has_bullets(linked) else None
        return body, blocks

    async def post_message(self, channel: str, text: str, *, thread_ts: str | None = None) -> str:
        body, blocks = self._render_outbound(text)
        kwargs: dict = {"channel": channel, "text": body, "thread_ts": thread_ts}
        if blocks:
            kwargs["blocks"] = blocks
        payload = await self._slack_call(
            "chat.postMessage", lambda: self.client.chat_postMessage(**kwargs)
        )
        ts = payload.get("ts")
        if not ts:
            raise SlackIOError("Slack chat.postMessage did not return ts")
        return str(ts)

    @classmethod
    def preview_update(cls, text: str) -> tuple[str, bool]:
        """(body, needs_blocks) exactly as update_message would send them.

        Lets the reply streamer decide whether a finalize update would change
        anything at all before paying the chat.update that stamps "(edited)".
        """
        from .richtext import resplit_flattened_bullets

        body, blocks = cls._render_outbound(resplit_flattened_bullets(text))
        return body, bool(blocks)

    async def update_message(self, channel: str, ts: str, text: str) -> None:
        from .richtext import resplit_flattened_bullets

        # Editors routinely start from a fetched message's `text`, which for a
        # rich_text message is Slack's FLATTENED fallback — bullets collapsed
        # inline. Rendering that flattened form silently degrades the message
        # to a one-line blob (it has happened twice); restore the line
        # structure first.
        body, blocks = self._render_outbound(resplit_flattened_bullets(text))
        kwargs: dict = {"channel": channel, "ts": ts, "text": body}
        if blocks:
            kwargs["blocks"] = blocks
        await self._slack_call("chat.update", lambda: self.client.chat_update(**kwargs))

    async def fetch_message_text(self, channel: str, ts: str) -> str | None:
        """The stored `text` of one message, or None if it cannot be read.

        None means "don't know" — callers deciding between edit-or-skip must
        treat it as "edit".
        """
        try:
            payload = await self._slack_call(
                "conversations.replies",
                lambda: self.client.conversations_replies(
                    channel=channel, ts=ts, limit=1, inclusive=True
                ),
            )
        except Exception:  # noqa: BLE001 - a failed read must never block a repair
            return None
        for message in payload.get("messages") or []:
            if str(message.get("ts")) == ts:
                text = message.get("text")
                return str(text) if text is not None else None
        return None

    async def delete_message(self, channel: str, ts: str) -> None:
        await self._slack_call("chat.delete", lambda: self.client.chat_delete(channel=channel, ts=ts))

    # -- agent reply streaming (chat.startStream family) ----------------------
    # Raw markdown_text passthroughs: streamed chunks are partial by nature, so
    # the rich-text re-rendering that post/update do would mangle them. The
    # privacy gating lives in threadharbor.slackstream, which owns these calls.

    async def start_stream(
        self,
        channel: str,
        thread_ts: str | None,
        text: str,
        *,
        recipient_user_id: str | None = None,
    ) -> dict:
        # thread_ts=None streams a TOP-LEVEL message (group DMs since
        # 2026-08-13). The SDK declares thread_ts as a REQUIRED keyword —
        # omitting it raises TypeError (live, 2026-08-13); passing None is
        # the supported spelling (the SDK drops null params from the call).
        kwargs: dict[str, Any] = {
            "channel": channel, "thread_ts": thread_ts, "markdown_text": text,
        }
        if recipient_user_id:
            # chat.startStream refuses channel surfaces without a recipient
            # (missing_recipient_team_id, found 2026-08-06); app DMs imply
            # their own. team_id comes from the auth cache — no extra call.
            kwargs["recipient_user_id"] = recipient_user_id
            kwargs["recipient_team_id"] = await self.team_id()
        return await self._slack_call(
            "chat.startStream", lambda: self.client.chat_startStream(**kwargs)
        )

    async def append_stream(self, channel: str, ts: str, text: str) -> None:
        await self._slack_call(
            "chat.appendStream",
            lambda: self.client.chat_appendStream(channel=channel, ts=ts, markdown_text=text),
        )

    async def stop_stream(self, channel: str, ts: str, text: str = "") -> None:
        kwargs: dict = {"channel": channel, "ts": ts}
        if text:
            kwargs["markdown_text"] = text
        await self._slack_call(
            "chat.stopStream", lambda: self.client.chat_stopStream(**kwargs)
        )

    async def add_reaction(self, channel: str, ts: str, name: str) -> None:
        try:
            await self._slack_call("reactions.add", lambda: self.client.reactions_add(channel=channel, timestamp=ts, name=name.strip(": ")))
        except SlackIOError as exc:
            if "already_reacted" not in str(exc):
                raise

    async def get_permalink(self, channel: str, ts: str) -> str | None:
        try:
            payload = await self._slack_call("chat.getPermalink", lambda: self.client.chat_getPermalink(channel=channel, message_ts=ts))
            return payload.get("permalink") or f"{self.workspace_url}/archives/{channel}/p{ts.replace('.', '')}"
        except SlackIOError:
            return f"{self.workspace_url}/archives/{channel}/p{ts.replace('.', '')}"

    async def fetch_thread(self, channel: str, root_ts: str) -> list[dict]:
        messages: list[dict] = []
        cursor = None
        while True:
            payload = await self._slack_call(
                "conversations.replies",
                lambda: self.client.conversations_replies(channel=channel, ts=root_ts, cursor=cursor, limit=200),
            )
            messages.extend(payload.get("messages", []))
            cursor = payload.get("response_metadata", {}).get("next_cursor")
            if not cursor:
                return sorted(messages, key=_ts_key)

    async def list_im_channels(self) -> list[dict]:
        """All 1:1 IM channels the bot has open, as {'id', 'user'} dicts.

        Slack opens an IM channel on first contact, so this includes anyone
        who has ever DMed the bot — the catch-up sweep filters to operators.
        """
        channels: list[dict] = []
        cursor = None
        while True:
            payload = await self._slack_call(
                "conversations.list",
                lambda: self.client.conversations_list(types="im", cursor=cursor, limit=200),
            )
            for channel in payload.get("channels", []):
                channels.append({"id": str(channel.get("id") or ""), "user": str(channel.get("user") or "")})
            cursor = payload.get("response_metadata", {}).get("next_cursor")
            if not cursor:
                return channels

    async def list_member_channels(self) -> list[dict]:
        """Channels (public + private) the bot is a member of, as {'id','name'}."""
        channels: list[dict] = []
        cursor = None
        while True:
            payload = await self._slack_call(
                "conversations.list",
                lambda: self.client.conversations_list(
                    types="public_channel,private_channel", cursor=cursor, limit=200
                ),
            )
            for channel in payload.get("channels", []):
                if channel.get("id") and channel.get("is_member"):
                    channels.append(
                        {"id": str(channel["id"]), "name": str(channel.get("name") or "")}
                    )
            cursor = payload.get("response_metadata", {}).get("next_cursor")
            if not cursor:
                return channels

    async def list_group_dm_channels(self) -> list[dict]:
        """All group DMs (MPIMs) the bot is in, as {'id'} dicts."""
        channels: list[dict] = []
        cursor = None
        while True:
            payload = await self._slack_call(
                "conversations.list",
                lambda: self.client.conversations_list(types="mpim", cursor=cursor, limit=200),
            )
            for channel in payload.get("channels", []):
                if channel.get("id"):
                    channels.append({"id": str(channel["id"])})
            cursor = payload.get("response_metadata", {}).get("next_cursor")
            if not cursor:
                return channels

    async def conversation_members(self, channel: str) -> list[str]:
        """User ids in a conversation (group DM membership checks)."""
        members: list[str] = []
        cursor = None
        while True:
            payload = await self._slack_call(
                "conversations.members",
                lambda: self.client.conversations_members(channel=channel, cursor=cursor, limit=200),
            )
            members.extend(str(m) for m in payload.get("members", []) if m)
            cursor = payload.get("response_metadata", {}).get("next_cursor")
            if not cursor:
                return members

    async def fetch_history(self, channel: str, *, oldest: str | None = None, limit: int = 200) -> list[dict]:
        messages: list[dict] = []
        cursor = None
        while True:
            payload = await self._slack_call(
                "conversations.history",
                lambda: self.client.conversations_history(channel=channel, oldest=oldest, cursor=cursor, limit=limit),
            )
            messages.extend(payload.get("messages", []))
            cursor = payload.get("response_metadata", {}).get("next_cursor")
            if not cursor:
                return sorted(messages, key=_ts_key)

    async def open_dm(self, user_id: str) -> str:
        """DM channel id for `user_id`, opening one if none exists.

        Needs the im:write scope; without it Slack answers missing_scope even for
        a conversation that is already open, so chat:write alone can only reach
        people who messaged ThreadHarbor first.
        """
        payload = await self._slack_call(
            "conversations.open", lambda: self.client.conversations_open(users=user_id)
        )
        channel = (payload.get("channel") or {}).get("id")
        if not channel:
            raise SlackIOError(f"Slack conversations.open returned no channel for {user_id}")
        return str(channel)

    async def user_identity(self, user_id: str) -> dict:
        if user_id in self._user_cache:
            return dict(self._user_cache[user_id])
        payload = await self._slack_call("users.info", lambda: self.client.users_info(user=user_id))
        user = payload.get("user") or {}
        profile = user.get("profile") or {}
        email = profile.get("email") or ""
        identity = {
            "user_id": user_id,
            "name": profile.get("display_name") or profile.get("real_name") or user.get("name") or user_id,
            "ldap": email.split("@", 1)[0] if "@" in email else None,
        }
        self._user_cache[user_id] = identity
        return dict(identity)

    async def download_file(self, file_obj: dict, channel_id: str, root_ts: str) -> Path:
        file_id = file_obj.get("id")
        if not file_id:
            raise SlackIOError("Cannot download Slack file without file id")
        size = file_obj.get("size")
        if isinstance(size, int) and self.max_file_bytes and size > self.max_file_bytes:
            raise SlackIOError(f"Slack file exceeds max_file_bytes: {size}>{self.max_file_bytes}")
        url = file_obj.get("url_private_download") or file_obj.get("url_private")
        if not url:
            raise SlackIOError("Slack file is missing private download URL")
        target_dir = self.files_dir / channel_id / root_ts
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / _safe_filename(str(file_id), file_obj.get("name"))
        tmp = target.with_suffix(target.suffix + ".tmp")
        total = 0
        try:
            async with self.http.stream("GET", url, headers={"Authorization": f"Bearer {self._bot_token}"}) as response:
                response.raise_for_status()
                with tmp.open("wb") as handle:
                    async for chunk in response.aiter_bytes():
                        total += len(chunk)
                        if self.max_file_bytes and total > self.max_file_bytes:
                            raise SlackIOError(f"Slack download exceeds max_file_bytes: {total}>{self.max_file_bytes}")
                        handle.write(chunk)
        except SlackIOError:
            tmp.unlink(missing_ok=True)
            raise
        except Exception as exc:  # noqa: BLE001
            tmp.unlink(missing_ok=True)
            raise SlackIOError(f"Slack file download failed: {exc.__class__.__name__}") from exc
        tmp.replace(target)
        return target

    async def upload_file_reply(
        self,
        channel: str,
        thread_ts: str,
        path: Path,
        message: str,
        *,
        alt_text: str | None = None,
        visibility_timeout_seconds: int = 20,
    ) -> str:
        body = Path(path).read_bytes()
        if self.max_file_bytes and len(body) > self.max_file_bytes:
            raise SlackIOError(f"Slack upload file exceeds max_file_bytes: {len(body)}>{self.max_file_bytes}")
        ticket = await self._slack_call(
            "files.getUploadURLExternal",
            lambda: self.client.files_getUploadURLExternal(filename=Path(path).name, length=len(body), alt_text=alt_text),
        )
        content_type = mimetypes.guess_type(Path(path).name)[0] or "application/octet-stream"
        try:
            response = await self.http.post(ticket["upload_url"], content=body, headers={"Content-Type": content_type, "Content-Length": str(len(body))})
            response.raise_for_status()
        except Exception as exc:  # noqa: BLE001
            raise SlackIOError(f"Slack external upload failed: {exc.__class__.__name__}") from exc
        complete_kwargs: dict = {
            "files": [{"id": ticket["file_id"], "title": Path(path).name}],
            "channel_id": channel,
            "thread_ts": thread_ts,
        }
        if message.strip():
            # Same normalization as _render_outbound minus rich-text blocks
            # (completeUploadExternal only takes a string). Bullets-only here
            # once shipped a plain-text "ISSUE-423" in a debug-request caption
            # while every non-file message linked its keys (2026-08-11).
            from .textutil import restore_slack_entities

            complete_kwargs["initial_comment"] = slack_bullets(
                slack_linkify(restore_slack_entities(message))
            )
        await self._slack_call(
            "files.completeUploadExternal",
            lambda: self.client.files_completeUploadExternal(**complete_kwargs),
        )
        deadline = asyncio.get_running_loop().time() + visibility_timeout_seconds
        while True:
            for item in await self.fetch_thread(channel, thread_ts):
                if any(file_obj.get("id") == ticket["file_id"] for file_obj in item.get("files", []) or []):
                    if item.get("ts"):
                        return str(item["ts"])
            if asyncio.get_running_loop().time() >= deadline:
                raise SlackIOError("Timed out waiting for Slack to show the uploaded file reply")
            await asyncio.sleep(min(1.0, max(0.0, deadline - asyncio.get_running_loop().time())))
