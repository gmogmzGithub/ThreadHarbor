"""Tests for tool-activity → Agent View status derivation."""

from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace

from threadharbor.statuses import push_custom_status, push_tool_status, status_for_tool


class StatusForToolTests(unittest.TestCase):
    def test_threadharbor_tools_map_with_and_without_prefix(self) -> None:
        self.assertEqual(status_for_tool("jira_search"), "Searching existing Jira tickets...")
        self.assertEqual(
            status_for_tool("mcp__threadharbor__jira_search"), "Searching existing Jira tickets..."
        )
        self.assertEqual(status_for_tool("start_debugging"), "Dispatching a fix run...")

    def test_minor_and_reply_tools_are_silent(self) -> None:
        for name in ("slack_reply", "closeout", "react_to_message", "get_user_info"):
            self.assertIsNone(status_for_tool(name), name)

    def test_builtin_tools_map(self) -> None:
        self.assertIsNone(status_for_tool("Bash"))  # filler text says nothing
        self.assertEqual(status_for_tool("Edit"), "Writing changes...")
        self.assertEqual(status_for_tool("Grep"), "Reading code...")
        self.assertEqual(status_for_tool("Skill"), "Reading documentation...")
        self.assertIsNone(status_for_tool("ToolSearch"))
        self.assertIsNone(status_for_tool("SomeUnknownTool"))


class _FakeSlack:
    def __init__(self, fail: bool = False) -> None:
        self.calls: list[tuple] = []
        self.fail = fail
        self.fail_error = "not_an_assistant_thread"

    async def set_thread_status(self, channel, thread_ts, status, *, card_text=None):
        if self.fail:
            raise RuntimeError(self.fail_error)
        self.calls.append((channel, thread_ts, status, card_text))


def _ctx(fail: bool = False, is_consult: bool = False) -> SimpleNamespace:
    return SimpleNamespace(
        rt=SimpleNamespace(slack=_FakeSlack(fail=fail)),
        conv=SimpleNamespace(channel_id="C1", root_ts="1.0"),
        job_payload={},
        is_consult=is_consult,
    )


class PushToolStatusTests(unittest.TestCase):
    def test_pushes_and_dedupes(self) -> None:
        import time

        ctx = _ctx()
        asyncio.run(push_tool_status(ctx, "jira_search"))
        asyncio.run(push_tool_status(ctx, "jira_search"))  # deduped
        ctx.job_payload["_last_status_ts"] = time.time() - 13  # past MIN_HOLD_SECONDS
        asyncio.run(push_tool_status(ctx, "jira_create_issue"))
        self.assertEqual(
            [call[3] for call in ctx.rt.slack.calls],
            ["Searching existing Jira tickets...", "Filing a Jira ticket..."],
        )
        self.assertEqual(ctx.rt.slack.calls[0][2], "is working...")

    def test_rapid_different_status_is_held(self) -> None:
        ctx = _ctx()
        asyncio.run(push_tool_status(ctx, "jira_search"))
        asyncio.run(push_tool_status(ctx, "jira_create_issue"))  # within MIN_HOLD
        self.assertEqual(
            [call[3] for call in ctx.rt.slack.calls],
            ["Searching existing Jira tickets..."],
        )
        # The held-back status did not overwrite the recorded state.
        self.assertEqual(ctx.job_payload["_last_status"], "Searching existing Jira tickets...")

    def test_same_status_refreshes_after_interval(self) -> None:
        import time

        ctx = _ctx()
        asyncio.run(push_tool_status(ctx, "jira_search"))
        ctx.job_payload["_last_status_ts"] = time.time() - 300  # past REFRESH_SECONDS
        asyncio.run(push_tool_status(ctx, "jira_search"))
        self.assertEqual(len(ctx.rt.slack.calls), 2)

    def test_hard_failure_disables_future_pushes(self) -> None:
        ctx = _ctx(fail=True)  # fake raises not_an_assistant_thread
        asyncio.run(push_tool_status(ctx, "jira_search"))
        self.assertTrue(ctx.job_payload["_status_unsupported"])
        ctx.rt.slack.fail = False
        asyncio.run(push_tool_status(ctx, "jira_create_issue"))
        self.assertEqual(ctx.rt.slack.calls, [])

    def test_transient_failure_does_not_latch(self) -> None:
        ctx = _ctx(fail=True)
        ctx.rt.slack.fail_error = "invalid_arguments"  # transient — no latch
        asyncio.run(push_tool_status(ctx, "jira_search"))
        self.assertNotIn("_status_unsupported", ctx.job_payload)
        ctx.rt.slack.fail = False
        import time

        ctx.job_payload["_last_status_ts"] = time.time() - 13  # past MIN_HOLD_SECONDS
        asyncio.run(push_tool_status(ctx, "jira_create_issue"))
        self.assertEqual(len(ctx.rt.slack.calls), 1)  # pushes resume

    def test_consult_runs_stay_silent(self) -> None:
        ctx = _ctx(is_consult=True)
        asyncio.run(push_tool_status(ctx, "jira_search"))
        self.assertEqual(ctx.rt.slack.calls, [])

    def test_silent_tools_do_not_touch_slack(self) -> None:
        ctx = _ctx()
        asyncio.run(push_tool_status(ctx, "slack_reply"))
        self.assertEqual(ctx.rt.slack.calls, [])


class CustomStatusTests(unittest.TestCase):
    def test_custom_status_outranks_tool_statuses(self) -> None:
        ctx = _ctx()
        self.assertTrue(asyncio.run(push_custom_status(ctx, "Tracing the OAuth broker...")))
        asyncio.run(push_tool_status(ctx, "jira_search"))  # held: no text change
        self.assertEqual(
            [call[3] for call in ctx.rt.slack.calls],
            ["Tracing the OAuth broker..."],
        )

    def test_tool_call_keeps_custom_status_alive(self) -> None:
        import time

        ctx = _ctx()
        asyncio.run(push_custom_status(ctx, "Tracing the OAuth broker..."))
        # Refresh interval elapsed, hold still active -> re-push custom text.
        ctx.job_payload["_last_status_ts"] = time.time() - 150
        asyncio.run(push_tool_status(ctx, "repo_shell"))
        self.assertEqual(
            [call[3] for call in ctx.rt.slack.calls],
            ["Tracing the OAuth broker...", "Tracing the OAuth broker..."],
        )

    def test_tool_statuses_resume_after_hold_expires(self) -> None:
        import time

        ctx = _ctx()
        asyncio.run(push_custom_status(ctx, "Tracing the OAuth broker..."))
        ctx.job_payload["_custom_status_ts"] = time.time() - 500  # past hold
        ctx.job_payload["_last_status_ts"] = time.time() - 13  # past MIN_HOLD_SECONDS
        asyncio.run(push_tool_status(ctx, "repo_shell"))
        self.assertEqual(ctx.rt.slack.calls[-1][3], "Investigating the code...")

    def test_custom_status_unavailable_paths(self) -> None:
        self.assertFalse(asyncio.run(push_custom_status(_ctx(is_consult=True), "X...")))
        failing = _ctx(fail=True)
        self.assertFalse(asyncio.run(push_custom_status(failing, "X...")))
        self.assertTrue(failing.job_payload["_status_unsupported"])


if __name__ == "__main__":
    unittest.main()


class ReassertStatusTests(unittest.IsolatedAsyncioTestCase):
    class _Ctx:
        def __init__(self, payload):
            self.job_payload = payload
            self.sent = []
            self.is_consult = False
            # reassert_status routes through _send, which needs conv + rt.
            class Conv:
                channel_id = "C1"
                root_ts = "1.0"
            class Slack:
                def __init__(self, outer):
                    self.outer = outer
                async def set_thread_status(self, channel, root, status, *, card_text=None):
                    self.outer.sent.append(card_text)
            class Rt:
                def __init__(self, outer):
                    self.slack = Slack(outer)
            self.conv = Conv()
            self.rt = Rt(self)

    async def test_reasserts_last_status_after_post(self) -> None:
        from threadharbor.statuses import reassert_status

        ctx = self._Ctx({"_last_status": "Waiting on CI..."})
        await reassert_status(ctx)
        self.assertEqual(ctx.sent, ["Waiting on CI..."])
        self.assertIn("_last_status_ts", ctx.job_payload)

    async def test_noop_without_status_or_when_unsupported(self) -> None:
        from threadharbor.statuses import reassert_status

        ctx = self._Ctx({})
        await reassert_status(ctx)
        self.assertEqual(ctx.sent, [])
        ctx = self._Ctx({"_last_status": "x", "_status_unsupported": True})
        await reassert_status(ctx)
        self.assertEqual(ctx.sent, [])
        await reassert_status(type("NoPayload", (), {"job_payload": None})())


class DualThreadStatusTests(unittest.IsolatedAsyncioTestCase):
    async def test_investigation_thread_gets_detail_reporter_gets_friendly(self) -> None:
        ctx = _ctx()
        ctx.job_payload["investigation_channel_id"] = "C0ENG"
        ctx.job_payload["investigation_root_ts"] = "900.0"
        await push_tool_status(ctx, "jira_search")
        targets = [(c[0], c[1], c[3]) for c in ctx.rt.slack.calls]
        self.assertIn(("C1", "1.0", "Working on a fix..."), targets)
        self.assertIn(("C0ENG", "900.0", "Searching existing Jira tickets..."), targets)

    async def test_japanese_reporter_gets_japanese_friendly(self) -> None:
        ctx = _ctx()
        ctx.conv.language = "ja"
        ctx.job_payload["investigation_channel_id"] = "C0ENG"
        ctx.job_payload["investigation_root_ts"] = "900.0"
        await push_tool_status(ctx, "jira_search")
        targets = [(c[0], c[3]) for c in ctx.rt.slack.calls]
        self.assertIn(("C1", "修正に取り組んでいます..."), targets)

    async def test_same_thread_sends_once(self) -> None:
        ctx = _ctx()
        ctx.job_payload["investigation_channel_id"] = "C1"
        ctx.job_payload["investigation_root_ts"] = "1.0"
        await push_tool_status(ctx, "jira_search")
        self.assertEqual(len(ctx.rt.slack.calls), 1)


class KeepaliveTests(unittest.IsolatedAsyncioTestCase):
    async def test_fans_out_with_audience_specific_elapsed_markers(self) -> None:
        import time

        from threadharbor.statuses import push_keepalive

        ctx = _ctx()
        ctx.job_payload["investigation_channel_id"] = "C0ENG"
        ctx.job_payload["investigation_root_ts"] = "900.0"
        ctx.job_payload["_last_status"] = "Drafting the fix plan..."
        ctx.job_payload["_run_started_ts"] = time.time() - 45 * 60
        ctx.job_payload["_status_anchor_ts"] = time.time() - 15 * 60
        await push_keepalive(ctx)
        targets = [(c[0], c[1], c[3]) for c in ctx.rt.slack.calls]
        # The reporter's clock counts the whole run; the engineering thread's
        # counts the current phase.
        self.assertIn(("C1", "1.0", "Working on a fix... · 45m"), targets)
        self.assertIn(("C0ENG", "900.0", "Drafting the fix plan... · 15m"), targets)

    async def test_fresh_status_repushes_without_marker(self) -> None:
        import time

        from threadharbor.statuses import push_keepalive

        ctx = _ctx()
        ctx.job_payload["_last_status"] = "Reading code..."
        ctx.job_payload["_status_anchor_ts"] = time.time() - 30  # under 2 minutes
        await push_keepalive(ctx)
        self.assertEqual(ctx.rt.slack.calls[-1][3], "Reading code...")

    async def test_skips_without_status_or_when_unsupported(self) -> None:
        from threadharbor.statuses import push_keepalive

        ctx = _ctx()
        await push_keepalive(ctx)  # nothing recorded yet
        ctx.job_payload["_last_status"] = "x"
        ctx.job_payload["_status_unsupported"] = True
        await push_keepalive(ctx)
        self.assertEqual(ctx.rt.slack.calls, [])
        await push_keepalive(type("NoPayload", (), {"job_payload": None})())

    async def test_refreshes_conversation_and_survives_refresh_failure(self) -> None:
        from threadharbor.statuses import push_keepalive

        ctx = _ctx()
        ctx.job_payload["_last_status"] = "Working..."
        calls = []
        ctx.refresh_conversation = lambda: calls.append(True)
        await push_keepalive(ctx)
        self.assertTrue(calls)  # conversation re-read each tick

        def broken():
            raise RuntimeError("db locked")

        ctx.refresh_conversation = broken
        await push_keepalive(ctx)  # must not raise
        self.assertEqual(len(ctx.rt.slack.calls), 2)

    async def test_heartbeat_logging_cadence(self) -> None:
        from threadharbor.statuses import push_keepalive

        ctx = _ctx()
        ctx.job_payload["_last_status"] = "Working..."
        with self.assertLogs("threadharbor.statuses", level="DEBUG") as captured:
            await push_keepalive(ctx)  # push #1 → INFO
            await push_keepalive(ctx)  # push #2 → DEBUG
        levels = [record.levelname for record in captured.records
                  if "keepalive push" in record.getMessage()]
        self.assertEqual(levels, ["INFO", "DEBUG"])
        self.assertEqual(ctx.job_payload["_keepalive_count"], 2)


class SeedStatusTests(unittest.IsolatedAsyncioTestCase):
    async def test_seed_records_and_fans_out(self) -> None:
        from threadharbor.statuses import push_seed_status

        ctx = _ctx()
        ctx.job_payload["investigation_channel_id"] = "C0ENG"
        ctx.job_payload["investigation_root_ts"] = "900.0"
        await push_seed_status(ctx, "Working the requested follow-up...")
        self.assertEqual(ctx.job_payload["_last_status"], "Working the requested follow-up...")
        self.assertGreater(ctx.job_payload["_status_anchor_ts"], 0)
        channels = {c[0] for c in ctx.rt.slack.calls}
        self.assertEqual(channels, {"C1", "C0ENG"})

    async def test_seed_keeps_the_investigation_clock_on_recovery(self) -> None:
        import time

        from threadharbor.statuses import push_seed_status

        ctx = _ctx()
        ctx.job_payload["investigation_started_at"] = time.time() - 47 * 60
        await push_seed_status(ctx, "Getting started...")
        self.assertLess(ctx.job_payload["_run_started_ts"], time.time() - 46 * 60)

    async def test_seed_with_bogus_recovery_clock_falls_back_to_now(self) -> None:
        import time

        from threadharbor.statuses import push_seed_status

        ctx = _ctx()
        ctx.job_payload["investigation_started_at"] = "garbage"
        await push_seed_status(ctx, "Getting started...")
        self.assertAlmostEqual(ctx.job_payload["_run_started_ts"], time.time(), delta=5)


class MarkerConsistencyTests(unittest.IsolatedAsyncioTestCase):
    async def test_tool_repush_of_same_status_keeps_the_marker(self) -> None:
        # Elapsed time must show on EVERY push: when only the keepalive
        # carried it, each tool-driven push wiped the marker off the card.
        import time

        ctx = _ctx()
        await push_tool_status(ctx, "repo_shell")
        ctx.job_payload["_status_anchor_ts"] = time.time() - 7 * 60
        ctx.job_payload["_last_status_ts"] = time.time() - 121  # past refresh window
        await push_tool_status(ctx, "repo_shell")  # same status, re-pushed
        self.assertEqual(ctx.rt.slack.calls[-1][3], "Investigating the code... · 7m")

    async def test_status_change_resets_the_phase_clock(self) -> None:
        import time

        ctx = _ctx()
        await push_tool_status(ctx, "repo_shell")
        ctx.job_payload["_status_anchor_ts"] = time.time() - 7 * 60
        ctx.job_payload["_last_status_ts"] = time.time() - 13
        await push_tool_status(ctx, "jira_create_issue")  # new phase
        self.assertEqual(ctx.rt.slack.calls[-1][3], "Filing a Jira ticket...")

    async def test_reassert_after_post_keeps_the_marker(self) -> None:
        import time

        from threadharbor.statuses import reassert_status

        ctx = _ctx()
        ctx.job_payload["_last_status"] = "Waiting on CI..."
        ctx.job_payload["_status_anchor_ts"] = time.time() - 3 * 60
        await reassert_status(ctx)
        self.assertEqual(ctx.rt.slack.calls[-1][3], "Waiting on CI... · 3m")


class AnchorTrackingTests(unittest.TestCase):
    def test_anchor_moves_only_when_text_changes(self) -> None:
        import time

        ctx = _ctx()
        asyncio.run(push_tool_status(ctx, "jira_search"))
        first_anchor = ctx.job_payload["_status_anchor_ts"]
        ctx.job_payload["_last_status_ts"] = time.time() - 121  # past refresh
        asyncio.run(push_tool_status(ctx, "jira_search"))  # same text re-push
        self.assertEqual(ctx.job_payload["_status_anchor_ts"], first_anchor)
        ctx.job_payload["_last_status_ts"] = time.time() - 13
        asyncio.run(push_tool_status(ctx, "jira_create_issue"))  # text change
        self.assertGreater(ctx.job_payload["_status_anchor_ts"], first_anchor)

    def test_custom_status_change_moves_anchor(self) -> None:
        ctx = _ctx()
        asyncio.run(push_custom_status(ctx, "Tracing the OAuth broker"))
        first_anchor = ctx.job_payload["_status_anchor_ts"]
        asyncio.run(push_custom_status(ctx, "Tracing the OAuth broker"))  # same
        self.assertEqual(ctx.job_payload["_status_anchor_ts"], first_anchor)
        asyncio.run(push_custom_status(ctx, "Fixing the CI lint failure"))
        self.assertGreater(ctx.job_payload["_status_anchor_ts"], first_anchor)


class QuietRunTests(unittest.TestCase):
    """Quiet runs show nothing until they post.

    2026-08-05: eleven "Triaging..." cards flashed over one 40-minute
    human-to-human conversation — one per followup run the replies woke.
    A followup whose burst doesn't mention the bot now runs status-silent;
    its first actual post (reassert_status) lifts the quiet.
    """

    def test_tool_status_is_suppressed_while_quiet(self) -> None:
        ctx = _ctx()
        ctx.job_payload["_status_quiet"] = True
        asyncio.run(push_tool_status(ctx, "jira_search"))
        self.assertEqual(ctx.rt.slack.calls, [])
        self.assertNotIn("_last_status", ctx.job_payload)

    def test_custom_status_is_suppressed_while_quiet(self) -> None:
        ctx = _ctx()
        ctx.job_payload["_status_quiet"] = True
        ok = asyncio.run(push_custom_status(ctx, "Reading the thread"))
        self.assertFalse(ok)
        self.assertEqual(ctx.rt.slack.calls, [])

    def test_reassert_lifts_the_quiet(self) -> None:
        from threadharbor.statuses import reassert_status

        ctx = _ctx()
        ctx.job_payload["_status_quiet"] = True
        asyncio.run(reassert_status(ctx))  # the run just posted publicly
        self.assertNotIn("_status_quiet", ctx.job_payload)
        # Statuses flow again from here.
        asyncio.run(push_tool_status(ctx, "jira_search"))
        self.assertEqual(len(ctx.rt.slack.calls), 1)
