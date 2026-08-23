"""Glean research tools: bridge calls, rendering, and graceful degradation."""

from __future__ import annotations

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx
from agents.tool_context import ToolContext

from threadharbor import db
from threadharbor.bus import Bus
from threadharbor.config import Config, DEFAULT_CONFIG_PATH
from threadharbor.convo import Conversation
from threadharbor.runtime import Runtime
from threadharbor.tools import ToolCtx
from threadharbor.tools.glean_tools import (
    _MAX_RESULT_CHARS,
    _bridge_post,
    _render,
    glean_chat,
    glean_search,
)

ENV = {
    "SLACK_BOT_TOKEN": "xoxb-test-not-real",
    "SUPPORT_ENGINEERING_CHANNEL_ID": "C0ENG",
}


class RenderTests(unittest.TestCase):
    def test_string_passthrough(self) -> None:
        self.assertEqual(_render("  hits  "), "hits")

    def test_structured_pretty_printed(self) -> None:
        self.assertIn('"a": 1', _render({"a": 1}))

    def test_truncation(self) -> None:
        text = _render("z" * (2 * _MAX_RESULT_CHARS))
        self.assertLess(len(text), 2 * _MAX_RESULT_CHARS)
        self.assertTrue(text.endswith("…[truncated]"))

    def test_empty(self) -> None:
        self.assertEqual(_render(""), "(empty Glean response)")


class _FakeResponse:
    def __init__(self, payload, status=200) -> None:
        self._payload = payload
        self.status_code = status

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("boom", request=None, response=None)  # type: ignore[arg-type]

    def json(self):
        return self._payload


class _FakeClient:
    calls: list[tuple[str, dict]] = []
    response: _FakeResponse = _FakeResponse("ok")
    raises: Exception | None = None

    def __init__(self, timeout=None) -> None:
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def post(self, url, json=None):
        if _FakeClient.raises is not None:
            raise _FakeClient.raises
        _FakeClient.calls.append((url, json))
        return _FakeClient.response


class GleanToolTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        cfg.state_db = Path(self.tmp.name) / "state.sqlite"
        self.conn = db.connect(cfg.state_db)
        db.init_schema(self.conn)
        self.rt = Runtime(cfg=cfg, conn=self.conn, bus=Bus(), slack=None)  # type: ignore[arg-type]
        self.conv = Conversation(
            channel_id="C0HELP", root_ts="100.000", root_text="help",
            user_id="U0USER", user_name="Test User", user_ldap="tuser",
        )
        _FakeClient.calls = []
        _FakeClient.response = _FakeResponse("ok")
        _FakeClient.raises = None

    async def asyncTearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

    def _toolctx(self) -> ToolCtx:
        from threadharbor.runs import RunRecorder

        recorder = RunRecorder.create(
            self.conn, self.rt.bus, channel_id="C0HELP", root_ts="100.000",
            role="support", model="test", job={}, input_summary="t",
        )
        return ToolCtx(rt=self.rt, conv=self.conv, recorder=recorder, run_id=recorder.run_id)

    async def _invoke(self, tool, ctx, **kwargs) -> str:
        payload = json.dumps(kwargs)
        wrapper = ToolContext(
            context=ctx, tool_name=tool.name, tool_call_id="t1", tool_arguments=payload,
        )
        return await tool.on_invoke_tool(wrapper, payload)

    async def test_search_posts_query_and_clamps_num_results(self) -> None:
        _FakeClient.response = _FakeResponse("documents[2]: …")
        with patch("threadharbor.tools.glean_tools.httpx.AsyncClient", _FakeClient):
            result = await self._invoke(
                glean_search, self._toolctx(), query="context compaction", num_results=99,
            )
        self.assertEqual(result, "documents[2]: …")
        url, payload = _FakeClient.calls[0]
        self.assertTrue(url.endswith("/glean/glean_search"))
        self.assertEqual(payload["query"], "context compaction")
        self.assertEqual(payload["num_results"], 25)
        self.assertNotIn("after", payload)
        # Privacy clamp: the operator-identity connection never leaves Slack.
        self.assertEqual(payload["app"], "slack")

    async def test_search_passes_after_and_floors_num_results(self) -> None:
        with patch("threadharbor.tools.glean_tools.httpx.AsyncClient", _FakeClient):
            await self._invoke(
                glean_search, self._toolctx(), query="q", num_results=0, after="2026-07-01",
            )
        _, payload = _FakeClient.calls[0]
        self.assertEqual(payload["num_results"], 1)
        self.assertEqual(payload["after"], "2026-07-01")

    async def test_search_rejects_empty_query(self) -> None:
        result = await self._invoke(glean_search, self._toolctx(), query="   ")
        self.assertEqual(result, "REJECTED: empty query")

    async def test_chat_posts_message_and_context(self) -> None:
        _FakeClient.response = _FakeResponse({"answer": 42})
        with patch("threadharbor.tools.glean_tools.httpx.AsyncClient", _FakeClient):
            result = await self._invoke(
                glean_chat, self._toolctx(), message="what changed?", context=["earlier q"],
            )
        self.assertIn('"answer": 42', result)
        url, payload = _FakeClient.calls[0]
        self.assertTrue(url.endswith("/glean/glean_chat"))
        self.assertEqual(payload["message"], "what changed?")
        self.assertEqual(payload["context"], ["earlier q"])

    async def test_chat_omits_empty_context_and_rejects_empty_message(self) -> None:
        with patch("threadharbor.tools.glean_tools.httpx.AsyncClient", _FakeClient):
            await self._invoke(glean_chat, self._toolctx(), message="hello")
        _, payload = _FakeClient.calls[0]
        self.assertNotIn("context", payload)
        result = await self._invoke(glean_chat, self._toolctx(), message="")
        self.assertEqual(result, "REJECTED: empty message")

    async def test_bridge_connect_error_degrades_gracefully(self) -> None:
        _FakeClient.raises = httpx.ConnectError("refused")
        with patch("threadharbor.tools.glean_tools.httpx.AsyncClient", _FakeClient):
            result = await self._invoke(glean_search, self._toolctx(), query="q")
        self.assertIn("Glean is unavailable right now (ConnectError)", result)
        self.assertIn("never surface this failure", result)

    async def test_bridge_http_error_degrades_gracefully(self) -> None:
        _FakeClient.response = _FakeResponse("nope", status=500)
        with patch("threadharbor.tools.glean_tools.httpx.AsyncClient", _FakeClient):
            result = await self._invoke(glean_chat, self._toolctx(), message="q")
        self.assertIn("Glean is unavailable right now (HTTPStatusError)", result)

    async def test_bridge_post_strips_trailing_slash(self) -> None:
        with patch("threadharbor.tools.glean_tools.httpx.AsyncClient", _FakeClient):
            await _bridge_post("http://bridge:1/", "glean_search", {"query": "q"})
        url, _ = _FakeClient.calls[0]
        self.assertEqual(url, "http://bridge:1/glean/glean_search")


if __name__ == "__main__":
    unittest.main()
