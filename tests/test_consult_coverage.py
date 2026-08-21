"""Consult tools coverage: sub-agent execution, verdict parsing, consortium."""

from __future__ import annotations

import asyncio
import json
import unittest
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock, patch

from agents.tool_context import ToolContext

from threadharbor import db
from threadharbor.bus import Bus
from threadharbor.config import Config, DEFAULT_CONFIG_PATH, RoleModel, SLOT_CONSULT_CODEX, SLOT_CONSULT_CLAUDE
from threadharbor.convo import Conversation, insert_conversation
from threadharbor.runs import RunRecorder
from threadharbor.runtime import Runtime
from threadharbor.tools import ToolCtx
from threadharbor.tools.consult_tools import (
    MAX_CONSULT_RESULT,
    VERDICT_APPROVED,
    VERDICT_ISSUES,
    _consult_input,
    _consultant_tools,
    _debugging_extras,
    _run_sub_agent,
    consult_both,
    consult_claude,
    consult_codex,
    consortium_review,
    draft_implementation_plan,
    parse_reviewer_spec,
    parse_verdict,
)

ENV = {
    "SLACK_BOT_TOKEN": "xoxb-test-not-real",
    "SUPPORT_ENGINEERING_CHANNEL_ID": "C0ENG",
}


@dataclass
class FakeRunResult:
    final_text: str = "Analysis complete"
    turns: int = 3
    input_tokens: int = 1000
    output_tokens: int = 500


class ConsultCoverageTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        cfg.state_db = Path(self.tmp.name) / "state.sqlite"
        cfg.sessions_db = Path(self.tmp.name) / "sessions.sqlite"
        cfg.local_dir = Path(self.tmp.name)  # review artifacts land here
        self.conn = db.connect(cfg.state_db)
        db.init_schema(self.conn)
        self.rt = Runtime(cfg=cfg, conn=self.conn, bus=Bus(), slack=None)  # type: ignore[arg-type]
        self.conv = insert_conversation(
            self.conn,
            Conversation(
                channel_id="C0HELP", root_ts="100.000", root_text="bug",
                permalink="https://example.slack.com/test",
            ),
        )

    async def asyncTearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

    def _toolctx(self, role: str = "support", **extra) -> ToolCtx:
        recorder = RunRecorder.create(
            self.conn, self.rt.bus, channel_id="C0HELP", root_ts="100.000",
            role=role, model="test", job={}, input_summary="t",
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


class ParseReviewerSpecTests(unittest.TestCase):
    def test_model_only(self) -> None:
        spec = parse_reviewer_spec("gpt-5.2")
        self.assertEqual(spec.model, "gpt-5.2")
        self.assertIsNone(spec.reasoning_effort)

    def test_model_with_effort(self) -> None:
        spec = parse_reviewer_spec("claude-sonnet-4-5@max")
        self.assertEqual(spec.model, "claude-sonnet-4-5")
        self.assertEqual(spec.reasoning_effort, "max")

    def test_whitespace_stripped(self) -> None:
        spec = parse_reviewer_spec("  gpt-5.2@high  ")
        self.assertEqual(spec.model, "gpt-5.2")
        self.assertEqual(spec.reasoning_effort, "high")

    def test_empty_effort(self) -> None:
        spec = parse_reviewer_spec("gpt-5.2@")
        self.assertEqual(spec.model, "gpt-5.2")
        self.assertIsNone(spec.reasoning_effort)


class ParseVerdictTests(unittest.TestCase):
    def test_approved(self) -> None:
        self.assertEqual(parse_verdict("some review\nVERDICT: APPROVED"), "APPROVED")

    def test_issues(self) -> None:
        self.assertEqual(parse_verdict("issues found\n**VERDICT: ISSUES**"), "ISSUES")

    def test_unclear(self) -> None:
        self.assertIsNone(parse_verdict("no verdict line here"))

    def test_empty(self) -> None:
        self.assertIsNone(parse_verdict(""))

    def test_none(self) -> None:
        self.assertIsNone(parse_verdict(None))

    def test_approved_with_decoration(self) -> None:
        self.assertEqual(parse_verdict("text\n`VERDICT: APPROVED`\n"), "APPROVED")

    def test_multiple_lines_last_wins(self) -> None:
        text = "VERDICT: ISSUES\nmore text\nVERDICT: APPROVED"
        self.assertEqual(parse_verdict(text), "APPROVED")


class ConsultInputTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = TemporaryDirectory()
        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        cfg.state_db = Path(self.tmp.name) / "s.sqlite"
        conn = db.connect(cfg.state_db)
        db.init_schema(conn)
        rt = Runtime(cfg=cfg, conn=conn, bus=Bus(), slack=None)  # type: ignore[arg-type]
        conv = Conversation(
            channel_id="C1", root_ts="1.0",
            permalink="https://test.slack.com/p1",
        )
        recorder = RunRecorder.create(
            conn, rt.bus, channel_id="C1", root_ts="1.0",
            role="support", model="x", job={}, input_summary="t",
        )
        self.ctx = ToolCtx(rt=rt, conv=conv, recorder=recorder, run_id=recorder.run_id)

    def tearDown(self) -> None:
        self.ctx.rt.conn.close()
        self.tmp.cleanup()

    def test_basic_input(self) -> None:
        result = _consult_input(self.ctx, "Analyze this bug", "")
        self.assertIn("consulted about a live ThreadHarbor support case", result)
        self.assertIn("Analyze this bug", result)

    def test_with_context(self) -> None:
        result = _consult_input(self.ctx, "Review plan", "OAuth broker is broken")
        self.assertIn("OAuth broker is broken", result)

    def test_with_worktree(self) -> None:
        self.ctx.worktree = Path("/tmp/wt")
        result = _consult_input(self.ctx, "task", "")
        self.assertIn("Git worktree available", result)

    def test_with_extraction_dir(self) -> None:
        self.ctx.extraction_dir = Path("/tmp/debug")
        result = _consult_input(self.ctx, "task", "")
        self.assertIn("debug bundle is available", result)


class RunSubAgentTests(ConsultCoverageTests):
    async def test_depth_limit(self) -> None:
        ctx = self._toolctx(is_consult=True)
        result = await _run_sub_agent(ctx, "test", RoleModel(model="gpt-5.2"), "task", "")
        self.assertIn("depth limit", result)

    async def test_empty_task(self) -> None:
        ctx = self._toolctx()
        result = await _run_sub_agent(ctx, "test", RoleModel(model="gpt-5.2"), "   ", "")
        self.assertIn("must not be empty", result)

    async def test_agents_sdk_backend(self) -> None:
        ctx = self._toolctx()
        with patch("threadharbor.executors.agents_sdk.run_custom", new_callable=AsyncMock, return_value=FakeRunResult()):
            result = await _run_sub_agent(
                ctx, "consult_test", RoleModel(model="gpt-5.2"), "Analyze this", "context",
            )
        self.assertIn("Analysis complete", result)
        self.assertIn("consult_test", result)

    async def test_codex_cli_backend(self) -> None:
        ctx = self._toolctx()
        with patch("threadharbor.executors.codex_cli.run", new_callable=AsyncMock, return_value=FakeRunResult()):
            result = await _run_sub_agent(
                ctx, "codex_consult", RoleModel(model="codex-cli/gpt-5.2"), "task", "",
            )
        self.assertIn("Analysis complete", result)

    async def test_claude_cli_backend(self) -> None:
        ctx = self._toolctx()
        with patch("threadharbor.executors.claude_cli.run", new_callable=AsyncMock, return_value=FakeRunResult()):
            result = await _run_sub_agent(
                ctx, "claude_consult", RoleModel(model="claude-cli/claude-sonnet-4-5"), "task", "",
            )
        self.assertIn("Analysis complete", result)

    async def test_unknown_backend(self) -> None:
        ctx = self._toolctx()
        with patch("threadharbor.tools.consult_tools.parse_model_spec") as mock_parse:
            mock_parse.return_value = MagicMock(backend="unknown_backend")
            result = await _run_sub_agent(
                ctx, "test", RoleModel(model="unknown"), "task", "",
            )
        self.assertIn("failed", result)
        self.assertIn("Unknown backend", result)

    async def test_overload_failures_retry_in_place_then_succeed(self) -> None:
        # 529 storms killed whole consultations and the parent burned full
        # re-runs with zero delay (runs 2640, 2916, 2917 — 2026-08-13).
        ctx = self._toolctx()
        boom = RuntimeError(
            "Claude Code returned an error result: success — last agent "
            "message: API Error: Repeated 529 Overloaded errors."
        )
        sleeps: list[float] = []

        async def fake_sleep(delay):
            sleeps.append(delay)

        with patch("threadharbor.executors.claude_cli.run", new_callable=AsyncMock,
                   side_effect=[boom, FakeRunResult()]), \
             patch("threadharbor.tools.consult_tools.asyncio.sleep", side_effect=fake_sleep):
            result = await _run_sub_agent(
                ctx, "review", RoleModel(model="claude-cli/claude-fable-5"), "task", "",
            )
        self.assertIn("Analysis complete", result)
        self.assertEqual(sleeps, [45.0])

    async def test_overload_retries_exhaust_and_fail_honestly(self) -> None:
        ctx = self._toolctx()
        boom = RuntimeError("API Error: Repeated 529 Overloaded errors.")
        with patch("threadharbor.executors.claude_cli.run", new_callable=AsyncMock,
                   side_effect=[boom, boom, boom]), \
             patch("threadharbor.tools.consult_tools.asyncio.sleep", new_callable=AsyncMock):
            result = await _run_sub_agent(
                ctx, "review", RoleModel(model="claude-cli/claude-fable-5"), "task", "",
            )
        self.assertIn("failed", result)
        self.assertIn("529", result)

    async def test_non_overload_failures_do_not_retry(self) -> None:
        ctx = self._toolctx()
        with patch("threadharbor.executors.claude_cli.run", new_callable=AsyncMock,
                   side_effect=RuntimeError("worktree vanished")) as run_mock, \
             patch("threadharbor.tools.consult_tools.asyncio.sleep", new_callable=AsyncMock) as slept:
            result = await _run_sub_agent(
                ctx, "review", RoleModel(model="claude-cli/claude-fable-5"), "task", "",
            )
        self.assertIn("failed", result)
        self.assertEqual(run_mock.await_count, 1)
        slept.assert_not_awaited()

    async def test_execution_failure(self) -> None:
        ctx = self._toolctx()
        with patch("threadharbor.executors.agents_sdk.run_custom", new_callable=AsyncMock, side_effect=RuntimeError("model timeout")):
            result = await _run_sub_agent(
                ctx, "test", RoleModel(model="gpt-5.2"), "task", "",
            )
        self.assertIn("failed", result)
        self.assertIn("model timeout", result)

    async def test_result_truncation(self) -> None:
        ctx = self._toolctx()
        long_result = FakeRunResult(final_text="x" * (MAX_CONSULT_RESULT + 500))
        with patch("threadharbor.executors.agents_sdk.run_custom", new_callable=AsyncMock, return_value=long_result):
            result = await _run_sub_agent(
                ctx, "test", RoleModel(model="gpt-5.2"), "task", "",
            )
        self.assertIn("truncated", result)

    async def test_empty_result(self) -> None:
        ctx = self._toolctx()
        with patch("threadharbor.executors.agents_sdk.run_custom", new_callable=AsyncMock, return_value=FakeRunResult(final_text="")):
            result = await _run_sub_agent(
                ctx, "test", RoleModel(model="gpt-5.2"), "task", "",
            )
        self.assertIn("no text", result)


class AttachEdgeCaseTests(ConsultCoverageTests):
    def _prior_consult(self, label, task_hash, status, final_output=None):
        recorder = RunRecorder.create(
            self.conn, self.rt.bus, channel_id="C0HELP", root_ts="100.000",
            role=label, model="test",
            job={"kind": "consult", "parent_run_id": 1, "task_hash": task_hash},
            input_summary="review",
        )
        self.conn.execute(
            "UPDATE agent_runs SET status = ?, final_output = ? WHERE id = ?",
            (status, final_output, recorder.run_id),
        )
        self.conn.commit()
        return recorder.run_id

    async def test_running_transitions_to_failed_returns_none(self) -> None:
        from threadharbor.tools.consult_tools import _attach_to_existing_consult, _consult_task_hash, ATTACH_POLL_SECONDS
        from unittest.mock import AsyncMock as AM

        task_hash = _consult_task_hash("label_a", "task", "ctx")
        run_id = self._prior_consult("label_a", task_hash, "running")
        ctx = self._toolctx()
        poll_count = [0]

        async def fake_sleep(t):
            poll_count[0] += 1
            self.conn.execute("UPDATE agent_runs SET status = 'failed' WHERE id = ?", (run_id,))
            self.conn.commit()

        with patch("threadharbor.tools.consult_tools.asyncio.sleep", side_effect=fake_sleep):
            result = await _attach_to_existing_consult(ctx, "label_a", task_hash, RoleModel(model="m"))
        self.assertIsNone(result)

    async def test_succeeded_long_output_truncated(self) -> None:
        from threadharbor.tools.consult_tools import _attach_to_existing_consult, _consult_task_hash

        task_hash = _consult_task_hash("label_b", "task", "ctx")
        long_text = "x" * (MAX_CONSULT_RESULT + 500)
        self._prior_consult("label_b", task_hash, "succeeded", long_text)
        ctx = self._toolctx()
        result = await _attach_to_existing_consult(ctx, "label_b", task_hash, RoleModel(model="m"))
        self.assertIsNotNone(result)
        self.assertIn("truncated", result)
        self.assertIn("delivered from completed run", result)


class ConsultToolTests(ConsultCoverageTests):
    async def test_consult_codex(self) -> None:
        ctx = self._toolctx()
        with patch("threadharbor.tools.consult_tools._run_sub_agent", new_callable=AsyncMock) as mock_run:
            mock_run.return_value = "Codex says: looks good"
            result = await self._invoke(consult_codex, ctx, task="Review plan", context="bg")
        self.assertIn("looks good", result)

    async def test_consult_claude(self) -> None:
        ctx = self._toolctx()
        with patch("threadharbor.tools.consult_tools._run_sub_agent", new_callable=AsyncMock) as mock_run:
            mock_run.return_value = "Claude says: approved"
            result = await self._invoke(consult_claude, ctx, task="Review code")
        self.assertIn("approved", result)

    async def test_consult_both(self) -> None:
        ctx = self._toolctx()
        call_count = 0

        async def mock_run(c, label, model, task, context, session_id=None):
            nonlocal call_count
            call_count += 1
            return f"[{label}] analysis #{call_count}"

        with patch("threadharbor.tools.consult_tools._run_sub_agent", side_effect=mock_run):
            result = await self._invoke(consult_both, ctx, task="Review", context="bg")
        self.assertIn("analysis", result)
        self.assertEqual(call_count, 2)


class DebuggingExtrasTests(unittest.TestCase):
    def test_debugging_extras_with_spec(self) -> None:
        with TemporaryDirectory() as tmp:
            cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
            cfg.state_db = Path(tmp) / "s.sqlite"
            conn = db.connect(cfg.state_db)
            db.init_schema(conn)
            rt = Runtime(cfg=cfg, conn=conn, bus=Bus(), slack=None)  # type: ignore[arg-type]
            conv = Conversation(channel_id="C1", root_ts="1.0")
            recorder = RunRecorder.create(
                conn, rt.bus, channel_id="C1", root_ts="1.0",
                role="debugging", model="x", job={}, input_summary="t",
            )
            ctx = ToolCtx(rt=rt, conv=conv, recorder=recorder, run_id=recorder.run_id)
            extras = _debugging_extras(ctx)
            # Should return a dict (possibly empty if no debugging spec extras)
            self.assertIsInstance(extras, dict)
            conn.close()


class SessionResumeTests(ConsultCoverageTests):
    """Round-based loops resume the SAME brains (operator, 2026-08-20).

    Planner and consortium reviewers get conversation-scoped, slot-scoped
    session keys; one-shot consults stay sessionless — independence is
    their point."""

    def test_sub_session_key_format(self) -> None:
        from threadharbor.tools.consult_tools import _sub_session_key

        self.assertEqual(_sub_session_key("C0:1.0", "planner"), "C0:1.0:sub:planner")

    async def test_run_sub_agent_forwards_session_to_codex(self) -> None:
        ctx = self._toolctx()
        with patch("threadharbor.executors.codex_cli.run", new_callable=AsyncMock,
                   return_value=FakeRunResult()) as mock_run:
            await _run_sub_agent(
                ctx, "rev", RoleModel(model="codex-cli/gpt-5.6-sol"), "task", "",
                session_id="C0:1.0:sub:plan_review_1",
            )
        self.assertEqual(mock_run.call_args.kwargs["session_id"], "C0:1.0:sub:plan_review_1")

    async def test_run_sub_agent_forwards_session_to_claude(self) -> None:
        ctx = self._toolctx()
        with patch("threadharbor.executors.claude_cli.run", new_callable=AsyncMock,
                   return_value=FakeRunResult()) as mock_run:
            await _run_sub_agent(
                ctx, "rev", RoleModel(model="claude-cli/claude-fable-5"), "task", "",
                session_id="C0:1.0:sub:code_review_1",
            )
        self.assertEqual(mock_run.call_args.kwargs["session_id"], "C0:1.0:sub:code_review_1")

    async def test_default_stays_sessionless(self) -> None:
        ctx = self._toolctx()
        with patch("threadharbor.executors.claude_cli.run", new_callable=AsyncMock,
                   return_value=FakeRunResult()) as mock_run:
            await _run_sub_agent(
                ctx, "consult", RoleModel(model="claude-cli/claude-opus-5"), "task", "",
            )
        self.assertIsNone(mock_run.call_args.kwargs["session_id"])

    async def test_draft_plan_resumes_the_planner_session(self) -> None:
        ctx = self._toolctx(role="debugging")
        extras = {"planning": {"planner": "claude-cli/claude-fable-5@max"}}
        with patch("threadharbor.tools.consult_tools._debugging_extras", return_value=extras), \
             patch("threadharbor.tools.consult_tools._run_sub_agent",
                   new_callable=AsyncMock, return_value="plan") as mock_run:
            await self._invoke(draft_implementation_plan, ctx, brief="fix it")
        self.assertTrue(
            mock_run.call_args.kwargs["session_id"].endswith(":sub:planner")
        )

    async def test_consortium_reviewers_resume_their_slots(self) -> None:
        ctx = self._toolctx(role="debugging")
        extras = {"planning": {"consortium": ["codex-cli/gpt-5.6-sol@xhigh",
                                              "claude-cli/claude-opus-5@xhigh"],
                               "max_review_rounds": 3}}
        seen: dict[str, str | None] = {}

        async def mock_run(c, label, model, task, context, session_id=None):
            seen[label] = session_id
            return "fine\nVERDICT: APPROVED"

        with patch("threadharbor.tools.consult_tools._debugging_extras", return_value=extras), \
             patch("threadharbor.tools.consult_tools._run_sub_agent", side_effect=mock_run):
            await self._invoke(consortium_review, ctx, kind="plan", content="plan")
        self.assertTrue(seen["plan_review_1"].endswith(":sub:plan_review_1"))
        self.assertTrue(seen["plan_review_2"].endswith(":sub:plan_review_2"))

    async def test_code_reviewers_resume_their_slots(self) -> None:
        ctx = self._toolctx(role="debugging")
        extras = {"code_review": {"consortium": ["claude-cli/claude-fable-5@max"],
                                  "max_review_rounds": 3}}
        seen: dict[str, str | None] = {}

        async def mock_run(c, label, model, task, context, session_id=None):
            seen[label] = session_id
            return "fine\nVERDICT: APPROVED"

        with patch("threadharbor.tools.consult_tools._debugging_extras", return_value=extras), \
             patch("threadharbor.tools.consult_tools._run_sub_agent", side_effect=mock_run):
            await self._invoke(consortium_review, ctx, kind="code", content="diff")
        self.assertTrue(seen["code_review_1"].endswith(":sub:code_review_1"))


class ReviewArtifactTests(ConsultCoverageTests):
    """The artifact under review and each reviewer's review land on disk."""

    _EXTRAS = {"planning": {"consortium": ["codex-cli/gpt-5.6-sol@xhigh"],
                            "max_review_rounds": 3}}

    async def test_artifact_written_and_paths_in_prompt(self) -> None:
        ctx = self._toolctx(role="debugging")
        prompts: list[str] = []
        artifact_dir = self.rt.cfg.local_dir / "scratch" / f"run-{ctx.run_id}"

        async def mock_run(c, label, model, task, context, session_id=None):
            prompts.append(task)
            # The reviewer honors the contract: review file written.
            (artifact_dir / f"{label}_round1_review.md").write_text("VERDICT: APPROVED")
            return "fine\nVERDICT: APPROVED"

        with patch("threadharbor.tools.consult_tools._debugging_extras",
                   return_value=self._EXTRAS), \
             patch("threadharbor.tools.consult_tools._run_sub_agent", side_effect=mock_run), \
             self.assertLogs("threadharbor.consult", level="INFO") as captured:
            await self._invoke(consortium_review, ctx, kind="plan", content="THE PLAN")
        artifact = artifact_dir / "plan_under_review.md"
        self.assertEqual(artifact.read_text(encoding="utf-8"), "THE PLAN")
        self.assertIn(str(artifact), prompts[0])
        self.assertIn("plan_review_1_round1_review.md", prompts[0])
        self.assertTrue(any("review file written" in m for m in captured.output))

    async def test_missing_review_file_is_logged_not_fatal(self) -> None:
        ctx = self._toolctx(role="debugging")

        async def mock_run(c, label, model, task, context, session_id=None):
            return "fine\nVERDICT: APPROVED"  # never writes its file

        with patch("threadharbor.tools.consult_tools._debugging_extras",
                   return_value=self._EXTRAS), \
             patch("threadharbor.tools.consult_tools._run_sub_agent", side_effect=mock_run), \
             self.assertLogs("threadharbor.consult", level="INFO") as captured:
            result = await self._invoke(consortium_review, ctx, kind="plan", content="P")
        self.assertIn("CONSORTIUM APPROVED", result)
        self.assertTrue(any("not written (inline verdict used)" in m
                            for m in captured.output))

    async def test_artifact_write_failure_degrades_to_inline_only(self) -> None:
        ctx = self._toolctx(role="debugging")
        prompts: list[str] = []

        async def mock_run(c, label, model, task, context, session_id=None):
            prompts.append(task)
            return "fine\nVERDICT: APPROVED"

        with patch("threadharbor.tools.consult_tools._debugging_extras",
                   return_value=self._EXTRAS), \
             patch("threadharbor.tools.consult_tools._run_sub_agent", side_effect=mock_run), \
             patch("pathlib.Path.mkdir", side_effect=OSError("disk full")):
            result = await self._invoke(consortium_review, ctx, kind="plan", content="P")
        self.assertIn("CONSORTIUM APPROVED", result)
        self.assertNotIn("FILES:", prompts[0])  # no file note without a file


class DraftPlanTests(ConsultCoverageTests):
    async def test_no_planner_configured(self) -> None:
        ctx = self._toolctx(role="debugging")
        with patch("threadharbor.tools.consult_tools._debugging_extras", return_value={}):
            result = await self._invoke(draft_implementation_plan, ctx, brief="Fix the crash")
        self.assertIn("No planner configured", result)

    async def test_planner_configured(self) -> None:
        ctx = self._toolctx(role="debugging")
        extras = {"planning": {"planner": "gpt-5.2@high"}}
        with patch("threadharbor.tools.consult_tools._debugging_extras", return_value=extras), \
             patch("threadharbor.tools.consult_tools._run_sub_agent", new_callable=AsyncMock) as mock_run:
            mock_run.return_value = "Plan: fix file X"
            result = await self._invoke(draft_implementation_plan, ctx, brief="Fix the crash")
        self.assertIn("Plan: fix file X", result)


class ConsortiumReviewTests(ConsultCoverageTests):
    async def test_invalid_kind(self) -> None:
        ctx = self._toolctx(role="debugging")
        result = await self._invoke(
            consortium_review, ctx, kind="invalid", content="diff",
        )
        self.assertIn('must be "plan" or "code"', result)

    async def test_no_reviewers_configured(self) -> None:
        ctx = self._toolctx(role="debugging")
        with patch("threadharbor.tools.consult_tools._debugging_extras", return_value={}):
            result = await self._invoke(
                consortium_review, ctx, kind="plan", content="my plan",
            )
        self.assertIn("No consortium configured", result)

    async def test_round_limit_reached(self) -> None:
        ctx = self._toolctx(role="debugging")
        extras = {"planning": {"consortium": ["gpt-5.2"], "max_review_rounds": 2}}
        ctx.job_payload["_consortium_rounds_plan"] = 2
        with patch("threadharbor.tools.consult_tools._debugging_extras", return_value=extras):
            result = await self._invoke(
                consortium_review, ctx, kind="plan", content="my plan",
            )
        self.assertIn("ROUND LIMIT REACHED", result)

    async def test_round_counter_persisted_to_job_json(self) -> None:
        # A resurrected run rebuilds job_payload from agent_runs.job_json, so
        # an in-memory-only counter reset the loop to round 1 (the 2026-07-10
        # build got 4 plan reviews against a cap of 3).
        import json as _json

        ctx = self._toolctx(role="debugging")
        extras = {"planning": {"consortium": ["gpt-5.2"], "max_review_rounds": 3}}

        async def mock_run(c, label, model, task, context, session_id=None):
            return f"[{label}] fine\nVERDICT: APPROVED"

        with patch("threadharbor.tools.consult_tools._debugging_extras", return_value=extras), \
             patch("threadharbor.tools.consult_tools._run_sub_agent", side_effect=mock_run):
            await self._invoke(consortium_review, ctx, kind="plan", content="plan")
        row = ctx.rt.conn.execute(
            "SELECT job_json FROM agent_runs WHERE id = ?", (ctx.run_id,)
        ).fetchone()
        payload = _json.loads(row["job_json"]).get("payload", {})
        self.assertEqual(payload.get("_consortium_rounds_plan"), 1)

    async def test_round_counter_persistence_failure_is_swallowed(self) -> None:
        ctx = self._toolctx(role="debugging")
        extras = {"planning": {"consortium": ["gpt-5.2"], "max_review_rounds": 3}}

        async def mock_run(c, label, model, task, context, session_id=None):
            return f"[{label}] fine\nVERDICT: APPROVED"

        broken = MagicMock()
        broken.execute.side_effect = RuntimeError("db locked")
        with patch("threadharbor.tools.consult_tools._debugging_extras", return_value=extras), \
             patch("threadharbor.tools.consult_tools._run_sub_agent", side_effect=mock_run), \
             patch.object(ctx.rt, "conn", broken):
            result = await self._invoke(consortium_review, ctx, kind="plan", content="plan")
        self.assertIn("CONSORTIUM APPROVED", result)

    async def test_consortium_approved(self) -> None:
        ctx = self._toolctx(role="debugging")
        extras = {"planning": {"consortium": ["gpt-5.2", "claude-sonnet-4-5@max"], "max_review_rounds": 3}}

        async def mock_run(c, label, model, task, context, session_id=None):
            return f"[{label}] All good\nVERDICT: APPROVED"

        with patch("threadharbor.tools.consult_tools._debugging_extras", return_value=extras), \
             patch("threadharbor.tools.consult_tools._run_sub_agent", side_effect=mock_run):
            result = await self._invoke(
                consortium_review, ctx, kind="plan", content="plan text", context="evidence",
            )
        self.assertIn("CONSORTIUM APPROVED", result)

    async def test_round_two_reviews_the_revision_only(self) -> None:
        ctx = self._toolctx(role="debugging")
        extras = {"planning": {"consortium": ["gpt-5.2"], "max_review_rounds": 3}}
        tasks: list[str] = []

        async def mock_run(c, label, model, task, context, session_id=None):
            tasks.append(task)
            return f"[{label}] findings\nVERDICT: ISSUES"

        with patch("threadharbor.tools.consult_tools._debugging_extras", return_value=extras), \
             patch("threadharbor.tools.consult_tools._run_sub_agent", side_effect=mock_run):
            await self._invoke(consortium_review, ctx, kind="plan", content="plan v1")
            await self._invoke(consortium_review, ctx, kind="plan", content="plan v2")
        self.assertNotIn("ROUND 1 DISCIPLINE", tasks[0])
        self.assertNotIn("DISCIPLINE", tasks[0])
        self.assertIn("ROUND 2 DISCIPLINE", tasks[1])
        self.assertIn("new problems the revision itself introduces", tasks[1])

    async def test_consortium_found_issues(self) -> None:
        ctx = self._toolctx(role="debugging")
        extras = {"code_review": {"consortium": ["gpt-5.2"], "max_review_rounds": 3}}

        async def mock_run(c, label, model, task, context, session_id=None):
            return f"[{label}] Bug found\nVERDICT: ISSUES"

        with patch("threadharbor.tools.consult_tools._debugging_extras", return_value=extras), \
             patch("threadharbor.tools.consult_tools._run_sub_agent", side_effect=mock_run):
            result = await self._invoke(
                consortium_review, ctx, kind="code", content="diff text",
            )
        self.assertIn("CONSORTIUM FOUND ISSUES", result)

    async def test_consortium_mixed_verdicts(self) -> None:
        ctx = self._toolctx(role="debugging")
        extras = {"planning": {"consortium": ["gpt-5.2", "claude-sonnet-4-5"], "max_review_rounds": 3}}
        call_idx = 0

        async def mock_run(c, label, model, task, context, session_id=None):
            nonlocal call_idx
            call_idx += 1
            if call_idx == 1:
                return "All good\nVERDICT: APPROVED"
            return "Has issues\nVERDICT: ISSUES"

        with patch("threadharbor.tools.consult_tools._debugging_extras", return_value=extras), \
             patch("threadharbor.tools.consult_tools._run_sub_agent", side_effect=mock_run):
            result = await self._invoke(
                consortium_review, ctx, kind="plan", content="plan",
            )
        self.assertIn("CONSORTIUM FOUND ISSUES", result)

    async def test_consortium_unclear_verdict(self) -> None:
        ctx = self._toolctx(role="debugging")
        extras = {"planning": {"consortium": ["gpt-5.2"], "max_review_rounds": 3}}

        async def mock_run(c, label, model, task, context, session_id=None):
            return "No clear verdict given"

        with patch("threadharbor.tools.consult_tools._debugging_extras", return_value=extras), \
             patch("threadharbor.tools.consult_tools._run_sub_agent", side_effect=mock_run):
            result = await self._invoke(
                consortium_review, ctx, kind="plan", content="plan",
            )
        self.assertIn("CONSORTIUM FOUND ISSUES", result)
        self.assertIn("UNCLEAR", result)

    async def test_plan_reviewers_get_phase_note_code_reviewers_do_not(self) -> None:
        # A plan reviewer once rejected a plan because the worktree "did not
        # contain the implementation" — during PLAN review.
        ctx = self._toolctx(role="debugging")
        extras = {
            "planning": {"consortium": ["gpt-5.2"], "max_review_rounds": 3},
            "code_review": {"consortium": ["gpt-5.2"], "max_review_rounds": 3},
        }
        tasks: list[str] = []

        async def mock_run(c, label, model, task, context, session_id=None):
            tasks.append(task)
            return "VERDICT: APPROVED"

        with patch("threadharbor.tools.consult_tools._debugging_extras", return_value=extras), \
             patch("threadharbor.tools.consult_tools._run_sub_agent", side_effect=mock_run):
            await self._invoke(consortium_review, ctx, kind="plan", content="plan")
            await self._invoke(consortium_review, ctx, kind="code", content="diff")
        self.assertIn("you are reviewing a PLAN", tasks[0])
        self.assertIn("Implementation has NOT started", tasks[0])
        self.assertNotIn("reviewing a PLAN", tasks[1])

    async def test_consortium_round_cap_without_approval_sets_acceptance_criteria(self) -> None:
        # CODE reviews keep the proceed-with-disclosure semantics at the cap.
        ctx = self._toolctx(role="debugging")
        extras = {"code_review": {"consortium": ["gpt-5.2"], "max_review_rounds": 2}}

        async def mock_run(c, label, model, task, context, session_id=None):
            return "Still broken\nVERDICT: ISSUES"

        with patch("threadharbor.tools.consult_tools._debugging_extras", return_value=extras), \
             patch("threadharbor.tools.consult_tools._run_sub_agent", side_effect=mock_run):
            first = await self._invoke(consortium_review, ctx, kind="code", content="diff v1")
            capped = await self._invoke(consortium_review, ctx, kind="code", content="diff v2")
        self.assertIn("revise and resubmit", first)
        self.assertNotIn("ROUND CAP", first)
        self.assertIn("CONSORTIUM FOUND ISSUES AT THE ROUND CAP", capped)
        self.assertIn("acceptance criteria", capped)
        self.assertIn("without approval", capped)
        # The flag drives harness-enforced disclosure downstream (an agent
        # skipped the instructed Jira/MR note once — ISSUE-278).
        self.assertTrue(ctx.job_payload.get("_consortium_code_capped_unapproved"))

    async def test_plan_approval_routes_to_human_gate(self) -> None:
        # A reviewed PLAN is never implemented in the same run: both the
        # approved and the capped outcomes direct the agent to publish the
        # plan and submit it for human approval.
        ctx = self._toolctx(role="debugging")
        extras = {"planning": {"consortium": ["gpt-5.2"], "max_review_rounds": 2}}

        async def approve(c, label, model, task, context, session_id=None):
            return "fine\nVERDICT: APPROVED"

        with patch("threadharbor.tools.consult_tools._debugging_extras", return_value=extras), \
             patch("threadharbor.tools.consult_tools._run_sub_agent", side_effect=approve):
            approved = await self._invoke(consortium_review, ctx, kind="plan", content="plan")
        self.assertIn("CONSORTIUM APPROVED", approved)
        self.assertIn("Do NOT implement in this run", approved)
        self.assertIn("submit_plan_for_approval", approved)
        self.assertNotIn("no blocking issues. Proceed.", approved)

    async def test_plan_round_cap_still_gates(self) -> None:
        ctx = self._toolctx(role="debugging")
        extras = {"planning": {"consortium": ["gpt-5.2"], "max_review_rounds": 2}}

        async def reject(c, label, model, task, context, session_id=None):
            return "Still broken\nVERDICT: ISSUES"

        with patch("threadharbor.tools.consult_tools._debugging_extras", return_value=extras), \
             patch("threadharbor.tools.consult_tools._run_sub_agent", side_effect=reject):
            await self._invoke(consortium_review, ctx, kind="plan", content="plan v1")
            capped = await self._invoke(consortium_review, ctx, kind="plan", content="plan v2")
        self.assertIn("ROUND CAP", capped)
        self.assertIn("do NOT implement", capped)
        self.assertIn("submit_plan_for_approval", capped)
        self.assertIn("outstanding objections", capped)
        self.assertTrue(ctx.job_payload.get("_consortium_plan_capped_unapproved"))

    async def test_code_approval_still_says_proceed(self) -> None:
        ctx = self._toolctx(role="debugging")
        extras = {"code_review": {"consortium": ["gpt-5.2"], "max_review_rounds": 3}}

        async def approve(c, label, model, task, context, session_id=None):
            return "ok\nVERDICT: APPROVED"

        with patch("threadharbor.tools.consult_tools._debugging_extras", return_value=extras), \
             patch("threadharbor.tools.consult_tools._run_sub_agent", side_effect=approve):
            result = await self._invoke(consortium_review, ctx, kind="code", content="diff")
        self.assertIn("no blocking issues. Proceed.", result)
        self.assertNotIn("submit_plan_for_approval", result)

    async def test_cap_flag_cleared_when_late_approval_lands(self) -> None:
        ctx = self._toolctx(role="debugging")
        extras = {"planning": {"consortium": ["gpt-5.2"], "max_review_rounds": 2}}
        verdicts = iter(["VERDICT: ISSUES", "VERDICT: APPROVED"])

        async def mock_run(c, label, model, task, context, session_id=None):
            return next(verdicts)

        with patch("threadharbor.tools.consult_tools._debugging_extras", return_value=extras), \
             patch("threadharbor.tools.consult_tools._run_sub_agent", side_effect=mock_run):
            await self._invoke(consortium_review, ctx, kind="plan", content="plan v1")
            ctx.job_payload["_consortium_plan_capped_unapproved"] = True  # simulate stale flag
            approved = await self._invoke(consortium_review, ctx, kind="plan", content="plan v2")
        self.assertIn("CONSORTIUM APPROVED", approved)
        self.assertFalse(ctx.job_payload.get("_consortium_plan_capped_unapproved"))


if __name__ == "__main__":
    unittest.main()
