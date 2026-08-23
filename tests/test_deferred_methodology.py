"""The methodology recap posts after the run finishes, with its cost included."""

from __future__ import annotations

import unittest
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from threadharbor.convo import Conversation, insert_conversation
from threadharbor.manager import AgentManager, Job
from threadharbor.runs import RunRecorder

from .test_manager_coverage import ALWAYS, FakeResult, _make_rt


class DeferredMethodologyTests(unittest.IsolatedAsyncioTestCase):
    async def test_execute_job_posts_scheduled_recap_after_finish(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="1.0", root_text="bug", status="active",
                current_agent="debugging",
            ))
            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="1.0",
                role="debugging", model="stub",
                job={"kind": "followup", "channel_id": ALWAYS, "root_ts": "1.0"},
                input_summary="test",
            )

            async def backend(job, role, conv, toolctx, recorder, input_text, session_suffix):
                toolctx.job_payload["_methodology_on_finish"] = {
                    "channel": "C0ENG", "root": "200.000",
                }
                return FakeResult(input_tokens=4424, output_tokens=90649)

            calls: list[dict] = []

            async def fake_render_post(rt_arg, **kwargs):
                run = rt_arg.conn.execute(
                    "SELECT status, output_tokens FROM agent_runs WHERE id = ?",
                    (kwargs["run_id"],),
                ).fetchone()
                calls.append({**kwargs, "run_status": run["status"],
                              "run_output_tokens": run["output_tokens"]})
                return "posted"

            with patch.object(mgr, "_execute_backend", side_effect=backend), \
                 patch("threadharbor.tools.investigation_tools.render_and_post_methodology",
                       side_effect=fake_render_post):
                await mgr._execute_job(
                    Job("followup", ALWAYS, "1.0",
                        {"reply_ts": "2.0", "reply_user": "U1", "reply_text": "go",
                         "jira_key": "ISSUE-201"}),
                    recorder,
                )
            self.assertEqual(len(calls), 1)
            call = calls[0]
            self.assertEqual(call["channel"], "C0ENG")
            self.assertEqual(call["root"], "200.000")
            self.assertEqual(call["jira_key"], "ISSUE-201")
            self.assertEqual(call["run_id"], recorder.run_id)
            # The run's usage was already recorded when the recap rendered —
            # the whole point of deferring.
            self.assertEqual(call["run_status"], "succeeded")
            self.assertEqual(call["run_output_tokens"], 90649)
            await mgr.close()
            rt.conn.close()

    async def test_recap_failure_never_fails_the_run(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="1.0", root_text="bug", status="active",
                current_agent="debugging",
            ))
            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="1.0",
                role="debugging", model="stub",
                job={"kind": "followup", "channel_id": ALWAYS, "root_ts": "1.0"},
                input_summary="test",
            )

            async def backend(job, role, conv, toolctx, recorder, input_text, session_suffix):
                toolctx.job_payload["_methodology_on_finish"] = {
                    "channel": "C0ENG", "root": "200.000",
                }
                return FakeResult()

            with patch.object(mgr, "_execute_backend", side_effect=backend), \
                 patch("threadharbor.tools.investigation_tools.render_and_post_methodology",
                       new_callable=AsyncMock, side_effect=RuntimeError("render broke")):
                await mgr._execute_job(
                    Job("followup", ALWAYS, "1.0",
                        {"reply_ts": "2.0", "reply_user": "U1", "reply_text": "go"}),
                    recorder,
                )
            run = rt.conn.execute(
                "SELECT status FROM agent_runs WHERE id = ?", (recorder.run_id,)
            ).fetchone()
            self.assertEqual(run["status"], "succeeded")
            await mgr.close()
            rt.conn.close()

    async def test_runs_without_schedule_do_not_post(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="1.0", root_text="hi", status="active",
                current_agent="support",
            ))
            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="1.0",
                role="support", model="stub",
                job={"kind": "followup", "channel_id": ALWAYS, "root_ts": "1.0"},
                input_summary="test",
            )
            with patch.object(mgr, "_execute_backend", new_callable=AsyncMock,
                              return_value=FakeResult()), \
                 patch("threadharbor.tools.investigation_tools.render_and_post_methodology",
                       new_callable=AsyncMock) as render_mock:
                await mgr._execute_job(
                    Job("followup", ALWAYS, "1.0",
                        {"reply_ts": "2.0", "reply_user": "U1", "reply_text": "hey"}),
                    recorder,
                )
            render_mock.assert_not_called()
            await mgr.close()
            rt.conn.close()


if __name__ == "__main__":
    unittest.main()
