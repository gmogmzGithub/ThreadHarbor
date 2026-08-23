"""Coverage tests for threadharbor.executors.agents_sdk — exercises record_stream_event,
run(), and run_custom() without real LLM calls.

All Agents SDK objects (Runner, Agent, SQLiteSession) are mocked.
"""

from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from threadharbor import db
from threadharbor.bus import Bus
from threadharbor.config import Config, DEFAULT_CONFIG_PATH
from threadharbor.convo import Conversation
from threadharbor.executors.agents_sdk import record_stream_event, run, run_custom
from threadharbor.models import BACKEND_AGENTS_SDK, ModelSpec
from threadharbor.runs import RunRecorder
from threadharbor.runtime import Runtime
from threadharbor.tools import ToolCtx

ENV = {"SLACK_BOT_TOKEN": "xoxb-test-not-real"}


def _setup(tmp: str):
    cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
    cfg.state_db = Path(tmp) / "state.sqlite"
    cfg.sessions_db = Path(tmp) / "sessions.sqlite"
    conn = db.connect(cfg.state_db)
    db.init_schema(conn)
    rt = Runtime(cfg=cfg, conn=conn, bus=Bus(), slack=None)  # type: ignore[arg-type]
    conv = Conversation(channel_id="C1", root_ts="1.0", root_text="hi", title="test")
    recorder = RunRecorder.create(
        conn, rt.bus, channel_id="C1", root_ts="1.0", role="support",
        model="test", job={}, input_summary="t",
    )
    toolctx = ToolCtx(rt=rt, conv=conv, recorder=recorder, run_id=recorder.run_id)
    return toolctx, rt, recorder


def _recorder_only(tmp: str):
    cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
    cfg.state_db = Path(tmp) / "state.sqlite"
    conn = db.connect(cfg.state_db)
    db.init_schema(conn)
    recorder = RunRecorder.create(
        conn, Bus(), channel_id="C1", root_ts="1.0", role="support",
        model="test", job={}, input_summary="t",
    )
    return recorder, conn


def _events(conn, run_id):
    return conn.execute(
        "SELECT kind, payload FROM agent_events WHERE run_id = ? ORDER BY seq",
        (run_id,),
    ).fetchall()


class RecordStreamEventTests(unittest.TestCase):
    def test_message_output_item(self) -> None:
        with TemporaryDirectory() as tmp:
            recorder, conn = _recorder_only(tmp)
            event = SimpleNamespace(
                type="run_item_stream_event",
                item=SimpleNamespace(type="message_output_item"),
            )
            with patch("threadharbor.executors.agents_sdk.ItemHelpers") as mock_helpers:
                mock_helpers.text_message_output.return_value = "Hello"
                record_stream_event(recorder, event)
            self.assertEqual(_events(conn, recorder.run_id)[-1]["kind"], "message")
            conn.close()

    def test_tool_call_item(self) -> None:
        with TemporaryDirectory() as tmp:
            recorder, conn = _recorder_only(tmp)
            raw = SimpleNamespace(name="jira_search", arguments='{"jql":"test"}')
            event = SimpleNamespace(
                type="run_item_stream_event",
                item=SimpleNamespace(type="tool_call_item", raw_item=raw),
            )
            record_stream_event(recorder, event)
            self.assertEqual(_events(conn, recorder.run_id)[-1]["kind"], "tool_call")
            conn.close()

    def test_tool_call_item_no_name_uses_type(self) -> None:
        with TemporaryDirectory() as tmp:
            recorder, conn = _recorder_only(tmp)
            raw = SimpleNamespace(type="function")
            event = SimpleNamespace(
                type="run_item_stream_event",
                item=SimpleNamespace(type="tool_call_item", raw_item=raw),
            )
            record_stream_event(recorder, event)
            self.assertIn("function", _events(conn, recorder.run_id)[-1]["payload"])
            conn.close()

    def test_tool_call_item_no_arguments(self) -> None:
        with TemporaryDirectory() as tmp:
            recorder, conn = _recorder_only(tmp)
            raw = SimpleNamespace(name="tool_x")
            event = SimpleNamespace(
                type="run_item_stream_event",
                item=SimpleNamespace(type="tool_call_item", raw_item=raw),
            )
            record_stream_event(recorder, event)
            self.assertIn("tool_x()", _events(conn, recorder.run_id)[-1]["payload"])
            conn.close()

    def test_tool_call_output_item(self) -> None:
        with TemporaryDirectory() as tmp:
            recorder, conn = _recorder_only(tmp)
            event = SimpleNamespace(
                type="run_item_stream_event",
                item=SimpleNamespace(type="tool_call_output_item", output="result data"),
            )
            record_stream_event(recorder, event)
            self.assertEqual(_events(conn, recorder.run_id)[-1]["kind"], "tool_output")
            conn.close()

    def test_reasoning_item(self) -> None:
        with TemporaryDirectory() as tmp:
            recorder, conn = _recorder_only(tmp)
            event = SimpleNamespace(
                type="run_item_stream_event",
                item=SimpleNamespace(type="reasoning_item"),
            )
            record_stream_event(recorder, event)
            self.assertEqual(_events(conn, recorder.run_id)[-1]["kind"], "reasoning")
            conn.close()

    def test_agent_updated_event(self) -> None:
        with TemporaryDirectory() as tmp:
            recorder, conn = _recorder_only(tmp)
            event = SimpleNamespace(
                type="agent_updated_stream_event",
                new_agent=SimpleNamespace(name="support"),
            )
            record_stream_event(recorder, event)
            self.assertEqual(_events(conn, recorder.run_id)[-1]["kind"], "agent")
            conn.close()

    def test_exception_in_recording_swallowed(self) -> None:
        with TemporaryDirectory() as tmp:
            recorder, conn = _recorder_only(tmp)
            event = SimpleNamespace(type="run_item_stream_event", item=None)
            record_stream_event(recorder, event)
            conn.close()


def _mock_streamed(final_output, usage=None, events=None):
    mock = MagicMock()
    mock.final_output = final_output
    if usage:
        mock.context_wrapper = SimpleNamespace(usage=usage)
    else:
        mock.context_wrapper = None

    async def fake_events():
        for e in (events or []):
            yield e

    mock.stream_events = fake_events
    return mock


class RunTests(unittest.IsolatedAsyncioTestCase):
    async def test_run_happy_path(self) -> None:
        with TemporaryDirectory() as tmp:
            toolctx, rt, recorder = _setup(tmp)
            spec = ModelSpec(BACKEND_AGENTS_SDK, "gpt-5.2")
            usage = SimpleNamespace(requests=3, input_tokens=100, output_tokens=50)
            streamed = _mock_streamed("Final answer", usage=usage)

            with patch.object(rt.cfg, "sessions_db", Path(tmp) / "s.sqlite"), \
                 patch("threadharbor.executors.agents_sdk.Runner") as MockRunner, \
                 patch("threadharbor.executors.agents_sdk.SQLiteSession"), \
                 patch("threadharbor.agents.registry.build_agent", return_value=MagicMock()):
                MockRunner.run_streamed.return_value = streamed
                result = await run(
                    rt, spec, "support", toolctx, recorder, "help me",
                    session_id="sess-1",
                )

            self.assertEqual(result.final_text, "Final answer")
            self.assertEqual(result.turns, 3)
            self.assertEqual(result.input_tokens, 100)
            self.assertEqual(result.output_tokens, 50)
            rt.conn.close()

    async def test_run_none_output(self) -> None:
        with TemporaryDirectory() as tmp:
            toolctx, rt, recorder = _setup(tmp)
            spec = ModelSpec(BACKEND_AGENTS_SDK, "gpt-5.2")
            streamed = _mock_streamed(None)

            with patch.object(rt.cfg, "sessions_db", Path(tmp) / "s.sqlite"), \
                 patch("threadharbor.executors.agents_sdk.Runner") as MockRunner, \
                 patch("threadharbor.executors.agents_sdk.SQLiteSession"), \
                 patch("threadharbor.agents.registry.build_agent", return_value=MagicMock()):
                MockRunner.run_streamed.return_value = streamed
                result = await run(
                    rt, spec, "support", toolctx, recorder, "help me",
                    session_id="sess-1",
                )

            self.assertEqual(result.final_text, "")
            self.assertEqual(result.turns, 0)
            rt.conn.close()

    async def test_run_with_streaming_events(self) -> None:
        with TemporaryDirectory() as tmp:
            toolctx, rt, recorder = _setup(tmp)
            spec = ModelSpec(BACKEND_AGENTS_SDK, "gpt-5.2")
            events = [
                SimpleNamespace(
                    type="run_item_stream_event",
                    item=SimpleNamespace(type="reasoning_item"),
                ),
                SimpleNamespace(
                    type="agent_updated_stream_event",
                    new_agent=SimpleNamespace(name="support"),
                ),
            ]
            streamed = _mock_streamed("done", events=events)

            with patch.object(rt.cfg, "sessions_db", Path(tmp) / "s.sqlite"), \
                 patch("threadharbor.executors.agents_sdk.Runner") as MockRunner, \
                 patch("threadharbor.executors.agents_sdk.SQLiteSession"), \
                 patch("threadharbor.agents.registry.build_agent", return_value=MagicMock()):
                MockRunner.run_streamed.return_value = streamed
                result = await run(
                    rt, spec, "support", toolctx, recorder, "help me",
                    session_id="sess-1",
                )

            self.assertEqual(result.final_text, "done")
            rt.conn.close()


class RunCustomTests(unittest.IsolatedAsyncioTestCase):
    async def test_run_custom_happy_path(self) -> None:
        with TemporaryDirectory() as tmp:
            toolctx, rt, recorder = _setup(tmp)
            spec = ModelSpec(BACKEND_AGENTS_SDK, "gpt-5.2")
            usage = SimpleNamespace(requests=1, input_tokens=10, output_tokens=5)
            events = [
                SimpleNamespace(
                    type="run_item_stream_event",
                    item=SimpleNamespace(type="reasoning_item"),
                ),
            ]
            streamed = _mock_streamed("custom result", usage=usage, events=events)

            with patch("threadharbor.executors.agents_sdk.Runner") as MockRunner, \
                 patch("agents.Agent") as MockAgent, \
                 patch("threadharbor.models.resolve_model", return_value="gpt-5.2"), \
                 patch("threadharbor.models.resolve_model_settings", return_value=None):
                MockAgent.return_value = MagicMock()
                MockRunner.run_streamed.return_value = streamed
                result = await run_custom(
                    rt, spec, "consult", toolctx, recorder, "question",
                    instructions="be helpful", tools=[],
                )

            self.assertEqual(result.final_text, "custom result")
            self.assertEqual(result.turns, 1)
            rt.conn.close()

    async def test_run_custom_with_model_settings(self) -> None:
        with TemporaryDirectory() as tmp:
            toolctx, rt, recorder = _setup(tmp)
            spec = ModelSpec(BACKEND_AGENTS_SDK, "gpt-5.2", reasoning_effort="high")
            streamed = _mock_streamed("result")

            with patch("threadharbor.executors.agents_sdk.Runner") as MockRunner, \
                 patch("agents.Agent") as MockAgent, \
                 patch("threadharbor.models.resolve_model", return_value="gpt-5.2"), \
                 patch("threadharbor.models.resolve_model_settings") as mock_settings:
                fake_settings = MagicMock()
                mock_settings.return_value = fake_settings
                MockAgent.return_value = MagicMock()
                MockRunner.run_streamed.return_value = streamed
                result = await run_custom(
                    rt, spec, "consult_thing", toolctx, recorder, "q",
                    instructions="instructions", tools=[],
                )

            self.assertEqual(result.final_text, "result")
            rt.conn.close()

    async def test_run_custom_none_output(self) -> None:
        with TemporaryDirectory() as tmp:
            toolctx, rt, recorder = _setup(tmp)
            spec = ModelSpec(BACKEND_AGENTS_SDK, "gpt-5.2")
            streamed = _mock_streamed(None)

            with patch("threadharbor.executors.agents_sdk.Runner") as MockRunner, \
                 patch("agents.Agent") as MockAgent, \
                 patch("threadharbor.models.resolve_model", return_value="gpt-5.2"), \
                 patch("threadharbor.models.resolve_model_settings", return_value=None):
                MockAgent.return_value = MagicMock()
                MockRunner.run_streamed.return_value = streamed
                result = await run_custom(
                    rt, spec, "consult", toolctx, recorder, "q",
                    instructions="i", tools=[],
                )

            self.assertEqual(result.final_text, "")
            rt.conn.close()


if __name__ == "__main__":
    unittest.main()
