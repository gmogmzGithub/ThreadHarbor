"""Privacy-gated live streaming of ThreadHarbor's replies into Slack.

Slack's agent streaming API (chat.startStream / appendStream / stopStream)
renders a reply as it is composed. ThreadHarbor taps the model's partial tool-call
input while it writes `slack_reply(text=...)` and streams the text argument
— under the SAME privacy boundary as every other outbound byte:

- nothing is released until `assert_safe_public_text` approves the
  accumulated candidate, and a holdback tail keeps half-written patterns
  (a secret mid-token, a forbidden instruction mid-sentence) out of the
  candidate until they complete;
- the finished message is authoritative: when the real slack_reply tool call
  arrives, its fully-gated body replaces the streamed text if they differ,
  so the posted message is byte-identical to what the normal path would
  have posted;
- any gate refusal mid-stream deletes the streamed message outright and the
  run falls back to the ordinary (non-streamed) path.

Streaming is cosmetic transport: if the surface rejects the API, the run
posts normally and the channel is remembered as unsupported for the rest of
the process.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from functools import lru_cache
from typing import Any

from .privacy import assert_safe_public_text

logger = logging.getLogger("threadharbor.slackstream")

# Tuned against SRE Astrolabe (sre-copilot/sre-copilot-slack-robot), whose
# streaming visibly works: they append every chunk raw. ThreadHarbor's house style
# caps replies near ~500 chars, so the original 400-char holdback meant most
# replies never streamed at all (operator-observed, 2026-08-05). 48 chars
# still keeps a token-length secret out of the released prefix, the rolling
# gate still validates every accumulated candidate, and the finalize step
# remains byte-authoritative.
HOLDBACK_CHARS = 48
MIN_START_CHARS = 1
MIN_FLUSH_INTERVAL_SECONDS = 0.4
# A fast model can outrun the flush cadence: one live reply released 10 of
# 934 chars because the whole body arrived inside one throttle window
# (2026-08-06). When the unreleased backlog grows past this, flush anyway —
# Astrolabe's approach (append every chunk) never waits at all.
BURST_BYPASS_CHARS = 200

@lru_cache(maxsize=8)
def _key_prefix_re(key: str) -> re.Pattern:
    return re.compile(r'"' + re.escape(key) + r'"\s*:\s*"')
_ESCAPES = {
    "n": "\n", "t": "\t", "r": "\r", '"': '"', "\\": "\\", "/": "/",
    "b": "\b", "f": "\f",
}

# Channels where chat.startStream came back with a hard "not here" — retrying
# every reply would burn a failed API call per message.
_UNSUPPORTED_CHANNELS: set[str] = set()


def decode_partial_text_arg(raw_json: str, key: str = "text") -> tuple[str, bool]:
    """Decode the string value of `key` from a PARTIAL JSON object.

    Returns (text_so_far, complete). Tolerant by design: the fragment stream
    ends mid-escape, mid-codepoint, or mid-key routinely; anything not yet
    decodable is simply not returned yet.
    """
    match = _key_prefix_re(key).search(raw_json)
    if not match:
        return "", False
    out: list[str] = []
    i = match.end()
    while i < len(raw_json):
        char = raw_json[i]
        if char == '"':
            return "".join(out), True
        if char == "\\":
            if i + 1 >= len(raw_json):
                break  # escape split across fragments — wait for more
            esc = raw_json[i + 1]
            if esc == "u":
                if i + 6 > len(raw_json):
                    break
                try:
                    out.append(chr(int(raw_json[i + 2 : i + 6], 16)))
                except ValueError:
                    out.append("�")
                i += 6
                continue
            out.append(_ESCAPES.get(esc, esc))
            i += 2
            continue
        out.append(char)
        i += 1
    return "".join(out), False


class ReplyStreamer:
    """One streamed reply in one thread; feed() absolute text, then finalize."""

    def __init__(
        self,
        slack: Any,
        channel: str,
        thread_ts: str | None,
        *,
        recipient_user_id: str | None = None,
    ) -> None:
        self._slack = slack
        self.channel = channel
        self.thread_ts = thread_ts
        # chat.startStream needs a recipient on channel surfaces (DMs imply
        # theirs): the thread's owner is always known and always right enough.
        self._recipient = recipient_user_id
        self.ts: str | None = None
        self.dead = channel in _UNSUPPORTED_CHANNELS
        self.finalized = False
        self._released = 0
        self._text = ""
        self._last_flush = 0.0
        self._lock = asyncio.Lock()

    @property
    def started(self) -> bool:
        return self.ts is not None

    async def feed(self, text_so_far: str) -> None:
        """Absorb the decoded text so far; release what the gate approves."""
        if self.dead or len(text_so_far) < len(self._text):
            return
        self._text = text_so_far
        candidate_len = len(self._text) - HOLDBACK_CHARS
        if candidate_len <= self._released:
            return
        if not self.started and candidate_len < MIN_START_CHARS:
            return
        now = time.monotonic()
        if (
            self.started
            and now - self._last_flush < MIN_FLUSH_INTERVAL_SECONDS
            and candidate_len - self._released < BURST_BYPASS_CHARS
        ):
            return
        # Prefer a natural boundary inside the candidate so half-words don't
        # flicker; fall back to the raw cutoff when there is none.
        cutoff = candidate_len
        boundary = max(
            self._text.rfind("\n", self._released, candidate_len),
            self._text.rfind(". ", self._released, candidate_len),
            self._text.rfind(" ", self._released, candidate_len),
        )
        if boundary > self._released:
            cutoff = boundary + 1
        candidate = self._text[:cutoff]
        try:
            assert_safe_public_text(candidate, surface="slack_reply:stream")
        except Exception as exc:  # noqa: BLE001
            # The completed text may still pass (a holdback miss) or fail (the
            # tool's own gate handles messaging) — either way nothing more
            # streams, and what already streamed is withdrawn. The refusal
            # reason goes to the LOCAL log only (never Slack): without it,
            # gate refusals were untriageable (2026-08-06, run 2625 drafted
            # three times and the log couldn't say why).
            logger.info(
                "reply stream withdrawn: gate refused mid-stream candidate (%.200s)",
                exc,
            )
            await self.abort()
            return
        await self._send(candidate[self._released :])
        self._released = len(candidate)
        self._last_flush = now

    async def _send(self, chunk: str) -> None:
        if not chunk or self.dead:
            return
        async with self._lock:
            try:
                if self.ts is None:
                    response = await self._slack.start_stream(
                        self.channel, self.thread_ts, chunk,
                        recipient_user_id=self._recipient,
                    )
                    self.ts = str(response.get("ts") or "") or None
                    if self.ts is None:
                        self.dead = True
                    else:
                        logger.info(
                            "reply stream live in %s at %s (%d chars)",
                            self.channel, self.ts, len(chunk),
                        )
                    return
                try:
                    await self._slack.append_stream(self.channel, self.ts, chunk)
                except Exception as exc:  # noqa: BLE001
                    if "message_not_in_streaming_state" not in str(exc):
                        raise
                    # Slack expires idle streams; reopen and carry on
                    # (Astrolabe's recovery — their streams survive pauses).
                    # The reopened message must carry EVERYTHING released so
                    # far, and the expired husk goes away, or the thread shows
                    # two half-replies and finalize's remainder math breaks.
                    logger.info("reply stream expired in %s; reopening", self.channel)
                    expired_ts = self.ts
                    response = await self._slack.start_stream(
                        self.channel, self.thread_ts,
                        self._text[: self._released] + chunk,
                        recipient_user_id=self._recipient,
                    )
                    self.ts = str(response.get("ts") or "") or None
                    if self.ts is None:
                        self.dead = True
                    if expired_ts:
                        try:
                            await self._slack.delete_message(self.channel, expired_ts)
                        except Exception:  # noqa: BLE001
                            logger.debug("expired stream husk delete failed", exc_info=True)
            except Exception as exc:  # noqa: BLE001 - streaming is cosmetic
                self.dead = True
                message = str(exc)
                if any(
                    code in message
                    for code in ("not_allowed", "feature_not_enabled", "method_not_supported",
                                 "not_an_assistant_thread", "invalid_arguments", "missing_scope")
                ):
                    _UNSUPPORTED_CHANNELS.add(self.channel)
                    logger.info("reply streaming unsupported in %s (%s)", self.channel, exc)
                else:
                    # INFO, not debug: a channel reply silently fell back to a
                    # normal post and the log said nothing (2026-08-06) — the
                    # error string is the entire diagnosis.
                    logger.info("reply stream send failed in %s: %s", self.channel, exc)

    async def finalize(self, final_body: str) -> str | None:
        """Land the fully-gated final body; returns the message ts, or None.

        None means nothing streamed (never started, or the stream died) and
        the caller must post normally.
        """
        self.finalized = True
        if self.dead or not self.started:
            self.dead = True
            return None
        streamed = self._text[: self._released]
        async with self._lock:
            try:
                # Land the full body by REPLACING the message, never by
                # appending a computed remainder: the Slack SDK's connection
                # retry can double-apply an append (Slack then holds more text
                # than _released), and remainder math duplicates that chunk in
                # the final message — a live reply posted a repeated sentence
                # to the 949-member help channel (2026-08-06). stop + update
                # is drift-proof whatever the stream actually contains.
                #
                # But VERIFY before replacing: chat.update stamps "(edited)"
                # even when it changes nothing, and unconditional replacement
                # put that tag on nearly every reply (operator, 2026-08-11).
                # If Slack's stored text already equals — byte for byte — the
                # exact body an update would send, the update is a no-op and
                # is skipped. Any doubt (blocks needed, unreadable message,
                # any difference at all) takes the update path as before.
                await self._slack.stop_stream(self.channel, self.ts, "")
                body, needs_blocks = self._slack.preview_update(final_body)
                stored = None
                if not needs_blocks:
                    stored = await self._slack.fetch_message_text(self.channel, self.ts)
                if stored is not None and stored == body:
                    logger.info(
                        "reply stream finalized untouched in %s at %s "
                        "(stream matches final body, no edit; %d chars)",
                        self.channel, self.ts, len(body),
                    )
                    return self.ts
                if stored is not None:
                    # The skip path has never fired in production; without the
                    # actual divergence there is nothing to tune (the stored
                    # text is unrecoverable after the update). Log the first
                    # difference, local log only.
                    i = next(
                        (n for n, (a, b) in enumerate(zip(stored, body)) if a != b),
                        min(len(stored), len(body)),
                    )
                    logger.info(
                        "reply stream divergence in %s at %s: index %d of %d/%d "
                        "(stored %.40r vs body %.40r)",
                        self.channel, self.ts, i, len(stored), len(body),
                        stored[max(0, i - 10):i + 30], body[max(0, i - 10):i + 30],
                    )
                await self._slack.update_message(self.channel, self.ts, final_body)
            except Exception as exc:  # noqa: BLE001 - fall back to a normal post
                logger.warning("reply stream finalize failed in %s: %s", self.channel, exc)
                await self._delete_quietly()
                self.dead = True
                return None
        logger.info(
            "reply stream finalized in %s at %s (%d of %d chars were streamed; %s)",
            self.channel, self.ts, len(streamed), len(final_body),
            "rich-text blocks" if needs_blocks
            else ("stream unreadable" if stored is None else "stream differed"),
        )
        return self.ts

    async def abort(self) -> None:
        """Withdraw the streamed message entirely (gate refusal, tool reject)."""
        self.finalized = True
        if self.dead and self.ts is None:
            self.dead = True
            return
        ts = self.ts
        self.dead = True
        if ts is None:
            return
        async with self._lock:
            try:
                await self._slack.stop_stream(self.channel, ts, "")
            except Exception:  # noqa: BLE001
                logger.debug("stream stop during abort failed", exc_info=True)
            await self._delete_quietly()

    async def _delete_quietly(self) -> None:
        if self.ts is None:
            return
        try:
            await self._slack.delete_message(self.channel, self.ts)
        except Exception:  # noqa: BLE001
            # A message still in streaming state refuses chat.delete
            # (cant_delete_message) — stop it, then retry once. One husk
            # survived exactly this way and sat as an EMPTY ThreadHarbor bubble in
            # the 949-member help channel until a supervisor stopped and
            # deleted it by hand (2026-08-06).
            try:
                await self._slack.stop_stream(self.channel, self.ts, "")
                await self._slack.delete_message(self.channel, self.ts)
            except Exception:  # noqa: BLE001
                logger.info(
                    "stream husk survived delete in %s at %s",
                    self.channel, self.ts, exc_info=True,
                )
        self.ts = None


REPLY_STREAMER_KEY = "_reply_streamer"
_REPLY_TOOL = "slack_reply"


class ReplyStreamTap:
    """Watches raw model stream events for a slack_reply being composed.

    An execution adapter can feed every stream event here (when streaming is
    enabled); the tap tracks the one content block that is an
    `mcp__threadharbor__slack_reply` tool call, decodes its `text` argument as the
    JSON fragments arrive, and drives a ReplyStreamer. The streamer is handed
    to the actual tool call through the run's job_payload so the tool
    finalizes (or the executor aborts an orphan if the call never fires —
    e.g. a steering denial swallowed it)."""

    def __init__(
        self,
        slack: Any,
        conv: Any,
        job_payload: dict,
        tool_prefix: str,
        *,
        flat_replies: bool = False,
    ) -> None:
        self._slack = slack
        self._conv = conv
        self._payload = job_payload
        # Group DMs are flat: stream top-level, not into a thread nobody opens
        # (operator, 2026-08-13).
        self._flat = flat_replies
        self._tool_name = f"{tool_prefix}{_REPLY_TOOL}"
        self._index: int | None = None
        self._raw = ""
        # Diagnostic: how many raw stream events reached this tap. Zero after
        # a full run means the CLI never emitted partials — a silent failure
        # mode that cost a day of guessing (2026-08-06).
        self.events_seen = 0

    async def on_event(self, event: dict) -> None:
        self.events_seen += 1
        kind = event.get("type")
        if kind == "content_block_start":
            block = event.get("content_block") or {}
            if block.get("type") == "tool_use" and block.get("name") == self._tool_name:
                orphan = self._payload.get(REPLY_STREAMER_KEY)
                if orphan is not None and not orphan.finalized:
                    await orphan.abort()
                self._index = event.get("index")
                self._raw = ""
                logger.info(
                    "reply stream: tap engaged — model composing slack_reply for %s:%s",
                    self._conv.channel_id, self._conv.root_ts,
                )
                # Channel streams need a recipient. Bot-authored threads (the
                # "Plan review: ISSUE-…" investigation roots) have no owner, so
                # conv.user_id is empty and every reply there silently fell
                # back to an unstreamed post (missing_recipient_team_id,
                # noticed 2026-08-12). The person being answered is the next
                # best recipient; a thread with neither still degrades to a
                # normal post.
                self._payload[REPLY_STREAMER_KEY] = ReplyStreamer(
                    self._slack, self._conv.channel_id,
                    None if self._flat else self._conv.root_ts,
                    recipient_user_id=(
                        getattr(self._conv, "user_id", None)
                        or self._payload.get("reply_user")
                        or None
                    ),
                )
            return
        if self._index is None or event.get("index") != self._index:
            return
        if kind == "content_block_delta":
            delta = event.get("delta") or {}
            if delta.get("type") == "input_json_delta":
                self._raw += str(delta.get("partial_json") or "")
                text, _ = decode_partial_text_arg(self._raw)
                streamer = self._payload.get(REPLY_STREAMER_KEY)
                if text and streamer is not None:
                    await streamer.feed(text)
        elif kind == "content_block_stop":
            self._index = None

    async def abort_orphan(self) -> None:
        """End-of-run cleanup: a composed reply whose tool call never fired."""
        streamer = self._payload.pop(REPLY_STREAMER_KEY, None)
        if streamer is not None and not streamer.finalized:
            await streamer.abort()
