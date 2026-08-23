"""bridge_proxy proxy: stdio MCP → integration host-mcp bridge (HTTP + bearer token)."""

from __future__ import annotations

import contextlib
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import mcp.types as mcp_types

from threadharbor import bridge_proxy


class _FakeSession:
    """Stands in for mcp ClientSession: records calls, returns scripted results."""

    calls: list[tuple] = []
    list_result = None
    call_result = None
    raise_on_call: Exception | None = None

    def __init__(self, read_stream, write_stream):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def initialize(self):
        type(self).calls.append(("initialize",))

    async def list_tools(self):
        type(self).calls.append(("list_tools",))
        return type(self).list_result

    async def call_tool(self, name, arguments):
        type(self).calls.append(("call_tool", name, arguments))
        if type(self).raise_on_call is not None:
            raise type(self).raise_on_call
        return type(self).call_result


@contextlib.asynccontextmanager
async def _fake_transport():
    yield (object(), object(), object())


class _Result:
    def __init__(self, **kw):
        self.__dict__.update(kw)


class WithSessionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.token_file = Path(self.tmp.name) / "token"
        self.token_file.write_text("sekret-token\n")
        self.env = {
            "INTEGRATION_BRIDGE_URL": "http://127.0.0.1:8891/mcp",
            "INTEGRATION_BRIDGE_TOKEN_FILE": str(self.token_file),
        }
        _FakeSession.calls = []

    def tearDown(self) -> None:
        self.tmp.cleanup()

    async def test_read_token_strips(self) -> None:
        self.assertEqual(bridge_proxy._read_token(str(self.token_file)), "sekret-token")

    async def test_success_path_passes_bearer(self) -> None:
        captured: dict = {}

        async def fake_open(url, token):
            captured["url"] = url
            captured["token"] = token
            return _fake_transport(), _FakeSession

        async def func(session):
            return "ok"

        with patch.dict("os.environ", self.env), \
             patch.object(bridge_proxy, "_open_session", fake_open):
            result = await bridge_proxy._with_session(func)
        self.assertEqual(result, "ok")
        self.assertEqual(captured["url"], "http://127.0.0.1:8891/mcp")
        self.assertEqual(captured["token"], "sekret-token")
        self.assertIn(("initialize",), _FakeSession.calls)

    async def test_retries_transient_connect_failures(self) -> None:
        attempts = {"n": 0}

        async def flaky_open(url, token):
            attempts["n"] += 1
            if attempts["n"] < 3:
                raise OSError("connection refused")
            return _fake_transport(), _FakeSession

        async def func(session):
            return attempts["n"]

        with patch.dict("os.environ", self.env), \
             patch.object(bridge_proxy, "_open_session", flaky_open), \
             patch("asyncio.sleep", return_value=None):
            result = await bridge_proxy._with_session(func)
        self.assertEqual(result, 3)

    async def test_exhausted_retries_raise(self) -> None:
        async def dead_open(url, token):
            raise OSError("no route to host")

        async def func(session):  # pragma: no cover - never reached
            return "unreachable"

        with patch.dict("os.environ", self.env), \
             patch.object(bridge_proxy, "_open_session", dead_open), \
             patch("asyncio.sleep", return_value=None):
            with self.assertRaises(RuntimeError) as caught:
                await bridge_proxy._with_session(func)
        self.assertIn("cannot reach the integration bridge", str(caught.exception))

    async def test_open_session_builds_auth_header(self) -> None:
        captured: dict = {}

        def fake_client(url, headers=None):
            captured["url"] = url
            captured["headers"] = headers
            return "transport"

        with patch("mcp.client.streamable_http.streamablehttp_client", fake_client):
            transport, session_cls = await bridge_proxy._open_session(
                "http://127.0.0.1:8891/mcp", "tok123"
            )
        self.assertEqual(transport, "transport")
        self.assertEqual(captured["headers"], {"Authorization": "Bearer tok123"})
        from mcp.client.session import ClientSession

        self.assertIs(session_cls, ClientSession)


class ServerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = TemporaryDirectory()
        token_file = Path(self.tmp.name) / "token"
        token_file.write_text("t")
        self.env = {
            "INTEGRATION_BRIDGE_URL": "http://127.0.0.1:8891/mcp",
            "INTEGRATION_BRIDGE_TOKEN_FILE": str(token_file),
        }
        _FakeSession.calls = []
        _FakeSession.raise_on_call = None
        # The mcp Server resolves the tool definition (via list_tools) before
        # every call for output-schema checks — give it a permissive catalog.
        _FakeSession.list_result = _Result(
            tools=[
                mcp_types.Tool(name=n, description="", inputSchema={"type": "object"})
                for n in ("call_bridge_tool", "find_relevant_skills", "x")
            ]
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _patched(self):
        async def fake_open(url, token):
            return _fake_transport(), _FakeSession

        return patch.object(bridge_proxy, "_open_session", fake_open)

    async def test_list_tools_forwards(self) -> None:
        tool = mcp_types.Tool(name="call_bridge_tool", description="x", inputSchema={"type": "object"})
        _FakeSession.list_result = _Result(tools=[tool])
        server = bridge_proxy.build_server()
        handler = server.request_handlers[mcp_types.ListToolsRequest]
        with patch.dict("os.environ", self.env), self._patched():
            result = await handler(mcp_types.ListToolsRequest(method="tools/list"))
        self.assertEqual([t.name for t in result.root.tools], ["call_bridge_tool"])

    async def test_output_schema_stripped_so_calls_survive(self) -> None:
        # REGRESSION: forwarding outputSchema made mcp's server reject every
        # call whose handler returned only text — the four discovery tools
        # (find_relevant_skills/tools, load_skills, load_skill_resource) failed
        # 100% of the time in production while call_bridge_tool worked.
        schema_tool = mcp_types.Tool(
            name="find_relevant_skills", description="x",
            inputSchema={"type": "object"},
            outputSchema={"type": "object", "properties": {"skills": {"type": "array"}}},
        )
        _FakeSession.list_result = _Result(tools=[schema_tool])
        server = bridge_proxy.build_server()
        list_handler = server.request_handlers[mcp_types.ListToolsRequest]
        with patch.dict("os.environ", self.env), self._patched():
            listed = await list_handler(mcp_types.ListToolsRequest(method="tools/list"))
        self.assertIsNone(listed.root.tools[0].outputSchema)

        # ...and the call itself round-trips text rather than erroring.
        _FakeSession.call_result = _Result(
            content=[mcp_types.TextContent(type="text", text='{"skills":[]}')],
            structuredContent=None,
        )
        call_handler = server.request_handlers[mcp_types.CallToolRequest]
        request = mcp_types.CallToolRequest(
            method="tools/call",
            params=mcp_types.CallToolRequestParams(
                name="find_relevant_skills", arguments={"query": "docx"}
            ),
        )
        with patch.dict("os.environ", self.env), self._patched():
            called = await call_handler(request)
        self.assertFalse(called.root.isError)
        self.assertIn("skills", called.root.content[0].text)

    async def test_structured_content_passes_through(self) -> None:
        _FakeSession.call_result = _Result(
            content=[mcp_types.TextContent(type="text", text="{}")],
            structuredContent={"skills": ["docx"]},
        )
        server = bridge_proxy.build_server()
        handler = server.request_handlers[mcp_types.CallToolRequest]
        request = mcp_types.CallToolRequest(
            method="tools/call",
            params=mcp_types.CallToolRequestParams(name="find_relevant_skills", arguments={}),
        )
        with patch.dict("os.environ", self.env), self._patched():
            result = await handler(request)
        self.assertEqual(result.root.structuredContent, {"skills": ["docx"]})

    async def test_call_tool_forwards_text(self) -> None:
        _FakeSession.call_result = _Result(
            content=[mcp_types.TextContent(type="text", text="hello")]
        )
        server = bridge_proxy.build_server()
        handler = server.request_handlers[mcp_types.CallToolRequest]
        request = mcp_types.CallToolRequest(
            method="tools/call",
            params=mcp_types.CallToolRequestParams(
                name="find_relevant_skills", arguments={"query": "docx"}
            ),
        )
        with patch.dict("os.environ", self.env), self._patched():
            result = await handler(request)
        self.assertEqual(result.root.content[0].text, "hello")
        self.assertIn(("call_tool", "find_relevant_skills", {"query": "docx"}), _FakeSession.calls)

    async def _call(self, name: str, arguments: dict):
        server = bridge_proxy.build_server()
        handler = server.request_handlers[mcp_types.CallToolRequest]
        request = mcp_types.CallToolRequest(
            method="tools/call",
            params=mcp_types.CallToolRequestParams(name=name, arguments=arguments),
        )
        with patch.dict("os.environ", self.env), self._patched():
            return await handler(request)

    async def test_slack_writes_through_the_bridge_are_refused(self) -> None:
        # 2026-08-06: a run cross-posted to #ISSUE-core-dev via
        # slack__conversations_add_message — the bridge runs under the
        # configured integration identity, so the message was authored by OWNER and the
        # bot token could not delete it (cant_delete_message). Refused in
        # code now; no prompt can talk past it.
        _FakeSession.call_result = _Result(
            content=[mcp_types.TextContent(type="text", text="posted")]
        )
        for name, arguments in (
            ("call_bridge_tool", {"tool_name": "slack__conversations_add_message",
                                  "arguments": {"channel_id": "C1", "text": "hi"}}),
            ("call_bridge_tool", {"tool_name": "glean__slack_mcp_slack_send_message",
                                  "arguments": {"channel_id": "C1", "message": "hi"}}),
            ("call_bridge_tool", {"tool_name": "glean__slack_mcp_slack_schedule_message",
                                  "arguments": {}}),
            ("call_bridge_tool", {"tool_name": "slack__usergroups_users_update",
                                  "arguments": {}}),
            ("glean__slack_mcp_slack_send_message", {"channel_id": "C1", "message": "hi"}),
        ):
            result = await self._call(name, arguments)
            text = result.root.content[0].text
            self.assertIn("REFUSED by the integration bridge proxy", text)
            self.assertIn("speaks only as itself", text)
        # Nothing ever reached the bridge session.
        self.assertEqual(
            [c for c in _FakeSession.calls if c[0] == "call_tool"], []
        )

    async def test_reads_and_non_slack_writes_still_pass(self) -> None:
        _FakeSession.call_result = _Result(
            content=[mcp_types.TextContent(type="text", text="ok")]
        )
        for arguments in (
            {"tool_name": "slack__conversations_replies", "arguments": {}},   # read
            {"tool_name": "slack__conversations_history", "arguments": {}},    # read
            {"tool_name": "google_workspace__create_drive_file", "arguments": {}},
        ):
            result = await self._call("call_bridge_tool", arguments)
            self.assertEqual(result.root.content[0].text, "ok")

    async def test_call_tool_nontext_and_empty_content(self) -> None:
        _FakeSession.call_result = _Result(
            content=[mcp_types.ImageContent(type="image", data="aGk=", mimeType="image/png")]
        )
        server = bridge_proxy.build_server()
        handler = server.request_handlers[mcp_types.CallToolRequest]
        request = mcp_types.CallToolRequest(
            method="tools/call",
            params=mcp_types.CallToolRequestParams(name="x", arguments=None),
        )
        with patch.dict("os.environ", self.env), self._patched():
            result = await handler(request)
        self.assertIn("non-text content", result.root.content[0].text)

        _FakeSession.call_result = _Result(content=[])
        with patch.dict("os.environ", self.env), self._patched():
            result = await handler(request)
        self.assertEqual(result.root.content[0].text, "")

    async def test_call_tool_error_becomes_text(self) -> None:
        # The session connects (list_tools works) but the tool call itself
        # blows up — the agent must get a readable error, not a dead run.
        _FakeSession.raise_on_call = RuntimeError("bridge exploded")
        server = bridge_proxy.build_server()
        handler = server.request_handlers[mcp_types.CallToolRequest]
        request = mcp_types.CallToolRequest(
            method="tools/call",
            params=mcp_types.CallToolRequestParams(name="x", arguments={}),
        )
        with patch.dict("os.environ", self.env), self._patched(), \
             patch("asyncio.sleep", return_value=None):
            result = await handler(request)
        self.assertIn("integration bridge error", result.root.content[0].text)
        self.assertIn("bridge exploded", result.root.content[0].text)


class MainTests(unittest.TestCase):
    def test_missing_env_exits_2(self) -> None:
        with patch.dict("os.environ", {"INTEGRATION_BRIDGE_URL": "", "INTEGRATION_BRIDGE_TOKEN_FILE": ""}):
            self.assertEqual(bridge_proxy.main(), 2)

    def test_missing_token_file_exits_2(self) -> None:
        with patch.dict(
            "os.environ",
            {"INTEGRATION_BRIDGE_URL": "http://x/mcp", "INTEGRATION_BRIDGE_TOKEN_FILE": "/nope/absent"},
        ):
            self.assertEqual(bridge_proxy.main(), 2)

    def test_main_runs_server(self) -> None:
        with TemporaryDirectory() as tmp:
            token = Path(tmp) / "token"
            token.write_text("t")
            with patch.dict(
                "os.environ",
                {"INTEGRATION_BRIDGE_URL": "http://x/mcp", "INTEGRATION_BRIDGE_TOKEN_FILE": str(token)},
            ), patch.object(bridge_proxy.anyio, "run") as run_mock:
                self.assertEqual(bridge_proxy.main(), 0)
            run_mock.assert_called_once()


class RunWiringTests(unittest.IsolatedAsyncioTestCase):
    async def test_run_starts_stdio_server(self) -> None:
        started: dict = {}

        @contextlib.asynccontextmanager
        async def fake_stdio():
            yield ("r", "w")

        class _FakeServer:
            def create_initialization_options(self):
                return {}

            async def run(self, read_stream, write_stream, options):
                started["streams"] = (read_stream, write_stream)

        with patch("mcp.server.stdio.stdio_server", fake_stdio), \
             patch.object(bridge_proxy, "build_server", return_value=_FakeServer()):
            await bridge_proxy._run()
        self.assertEqual(started["streams"], ("r", "w"))


if __name__ == "__main__":
    unittest.main()


class McpV1ImportContractTests(unittest.TestCase):
    """Both stdio bridges carry every tool call from primary-backed runs and all
    integration bridge traffic, on PyPI `mcp` v1 import paths. v2 (2026-07-28) renamed
    those symbols, and `mcp` reaches us only transitively — so pin the major and
    assert the paths we depend on still resolve."""

    def test_v1_import_paths_resolve(self) -> None:
        import importlib
        for path, attr in (
            ("mcp.server.lowlevel", "Server"),
            ("mcp.server.stdio", "stdio_server"),
            ("mcp.types", "Tool"),
        ):
            module = importlib.import_module(path)
            self.assertTrue(hasattr(module, attr), f"{path}.{attr} missing — mcp v2?")

    def test_major_version_is_pinned_below_two(self) -> None:
        import importlib.metadata as meta
        installed = meta.version("mcp")
        self.assertEqual(installed.split(".")[0], "1", f"mcp {installed} is not v1")
