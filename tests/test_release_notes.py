"""Release-notes announcements: tag derivation, linting, and the manager loop."""

from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from threadharbor import db, release_notes as rn
from threadharbor.bus import Bus
from threadharbor.config import Config, DEFAULT_CONFIG_PATH, ReleaseNotesRule, RoleModel
from threadharbor.runtime import Runtime

from .test_manager import ENV, FakeSlack, RecordingManager


class BuildTagTests(unittest.TestCase):
    def test_matches_product_ci_recipe(self) -> None:
        # Real example: pipeline 44069964 on beta-latest.
        self.assertEqual(
            rn.build_tag("2026-07-07T20:03:54.161Z", "4d073bb9165dcafe"),
            "07072026-4d073bb9",
        )

    def test_lowercases_the_sha(self) -> None:
        self.assertEqual(
            rn.build_tag("2026-06-16T09:00:00.000Z", "C2B6F481AAAA"),
            "06162026-c2b6f481",
        )


class LintTests(unittest.TestCase):
    TAG = "07072026-4d073bb9"

    def good(self) -> str:
        return (
            f"New the configured service Beta build `{self.TAG}` is out! :rocket:\n"
            "1. :bug: Fixed the sidebar losing chats\n"
            "2. Faster startup\n"
        )

    def test_good_message_passes(self) -> None:
        self.assertEqual(rn.lint_announcement(self.good(), self.TAG), [])

    def test_empty_rejected(self) -> None:
        self.assertEqual(rn.lint_announcement("   ", self.TAG), ["message is empty"])

    def test_broadcast_mentions_rejected(self) -> None:
        for bad in ("<!here> new build", "hey @channel look", "<!channel|channel> hi",
                    "@everyone news"):
            problems = rn.lint_announcement(
                bad + f" `{self.TAG}`\n1. change", self.TAG)
            self.assertTrue(any("broadcast" in p for p in problems), bad)

    def test_missing_backticked_tag_rejected(self) -> None:
        problems = rn.lint_announcement("New build 07072026-4d073bb9 is out", self.TAG)
        self.assertTrue(any("build tag" in p for p in problems))

    def test_overlong_rejected(self) -> None:
        text = f"`{self.TAG}` " + "x" * 1600
        problems = rn.lint_announcement(text, self.TAG)
        self.assertTrue(any("too long" in p for p in problems))

    def test_unnumbered_list_markers_rejected(self) -> None:
        for marker in ("-", "*", "•"):
            text = f"New build `{self.TAG}`\n{marker} fixed a thing\n"
            problems = rn.lint_announcement(text, self.TAG)
            self.assertTrue(any("numbered" in p for p in problems), marker)

    def test_missing_numbered_list_rejected(self) -> None:
        problems = rn.lint_announcement(f"New build `{self.TAG}` with prose only", self.TAG)
        self.assertTrue(any("numbered list" in p for p in problems))


class ComposeInputTests(unittest.TestCase):
    def test_includes_tag_baseline_and_commits(self) -> None:
        text = rn.compose_input("07072026-4d073bb9", "07012026-aaaa1111",
                                ["Fix sidebar crash", "Speed up startup"])
        self.assertIn("`07072026-4d073bb9`", text)
        self.assertIn("`07012026-aaaa1111`", text)
        self.assertIn("- Fix sidebar crash", text)

    def test_no_baseline_and_no_commits(self) -> None:
        text = rn.compose_input("07072026-4d073bb9", None, [])
        self.assertIn("first build announced", text)
        self.assertIn("(no commit list available)", text)

    def test_label_flows_into_the_brief(self) -> None:
        text = rn.compose_input("07072026-32024760", None, [], "Incident pre-beta")
        self.assertIn("Incident pre-beta build", text)


class GitlabFetchTests(unittest.TestCase):
    def _cfg(self):
        return Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))

    RULE = ReleaseNotesRule(
        branch="beta-latest",
        jobs=("publish-cloudsmith", "publish-cloudsmith-beta"),
        channel_id="C0TMPHELP",
    )

    def test_fetch_recent_pipelines(self) -> None:
        with patch("threadharbor.tools.repo_tools._gitlab_api", return_value=[{"id": 1}]) as api:
            result = rn.fetch_recent_pipelines(self._cfg(), self.RULE)
        self.assertEqual(result, [{"id": 1}])
        self.assertIn("ref=beta-latest", api.call_args[0][3])

    def test_fetch_recent_pipelines_empty(self) -> None:
        with patch("threadharbor.tools.repo_tools._gitlab_api", return_value=None):
            self.assertEqual(rn.fetch_recent_pipelines(self._cfg(), self.RULE), [])

    def test_required_jobs_green(self) -> None:
        jobs = [{"name": "publish-cloudsmith", "status": "success"},
                {"name": "publish-cloudsmith-beta", "status": "success"},
                {"name": "publish-cloudsmith-beta-staging", "status": "manual"}]
        with patch("threadharbor.tools.repo_tools._gitlab_api", return_value=jobs):
            self.assertTrue(rn.required_jobs_green(self._cfg(), self.RULE, 9))
        jobs[1]["status"] = "manual"
        with patch("threadharbor.tools.repo_tools._gitlab_api", return_value=jobs):
            self.assertFalse(rn.required_jobs_green(self._cfg(), self.RULE, 9))
        with patch("threadharbor.tools.repo_tools._gitlab_api", return_value=None):
            self.assertFalse(rn.required_jobs_green(self._cfg(), self.RULE, 9))

    def test_compare_commit_titles(self) -> None:
        compare = {"commits": [{"title": "Fix a"}, {"title": ""}, {"title": "Add b"}]}
        with patch("threadharbor.tools.repo_tools._gitlab_api", return_value=compare):
            self.assertEqual(rn.compare_commit_titles(self._cfg(), "a", "b"),
                             ["Fix a", "Add b"])
        with patch("threadharbor.tools.repo_tools._gitlab_api", return_value=None):
            self.assertEqual(rn.compare_commit_titles(self._cfg(), "a", "b"), [])


PIPE_A = {"id": 100, "sha": "aaaa111122223333", "ref": "beta-latest",
          "created_at": "2026-07-01T10:00:00.000Z"}
PIPE_B = {"id": 200, "sha": "bbbb444455556666", "ref": "beta-latest",
          "created_at": "2026-07-07T20:03:54.161Z"}


class ReleaseLoopTests(unittest.IsolatedAsyncioTestCase):
    RULE = ReleaseNotesRule(
        branch="beta-latest",
        jobs=("publish-cloudsmith", "publish-cloudsmith-beta"),
        channel_id="C0TMPHELP",
    )

    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        cfg.state_db = Path(self.tmp.name) / "state.sqlite"
        cfg.sessions_db = Path(self.tmp.name) / "sessions.sqlite"
        cfg.release_notes = (self.RULE,)
        self.conn = db.connect(cfg.state_db)
        db.init_schema(self.conn)
        self.slack = FakeSlack()
        self.rt = Runtime(cfg=cfg, conn=self.conn, bus=Bus(), slack=self.slack)  # type: ignore[arg-type]
        self.manager = RecordingManager(self.rt)

    async def asyncTearDown(self) -> None:
        await self.manager.close()
        self.conn.close()
        self.tmp.cleanup()

    def _rows(self) -> dict[int, tuple]:
        return {
            row["pipeline_id"]: (row["status"], row["build_tag"])
            for row in self.conn.execute("SELECT * FROM release_announcements")
        }

    async def test_first_scan_seeds_without_announcing(self) -> None:
        with patch("threadharbor.release_notes.fetch_recent_pipelines",
                   return_value=[PIPE_B, PIPE_A]), \
             patch("threadharbor.release_notes.required_jobs_green",
                   side_effect=lambda cfg, rule, pid: pid == 200):
            await self.manager._release_notes_scan(self.RULE)
        rows = self._rows()
        self.assertEqual(rows[200], ("seeded", "07072026-bbbb4444"))
        self.assertEqual(rows[100][0], "skipped")
        self.assertEqual(self.slack.posted, [])

    async def test_seeding_and_baseline_are_branch_scoped(self) -> None:
        # Rows for another branch neither suppress this branch's seeding nor
        # serve as its diff baseline.
        self.conn.execute(
            "INSERT INTO release_announcements (pipeline_id, sha, build_tag, branch, "
            "status, created_at, updated_at) "
            "VALUES (999, 'ffff0000ffff0000', '07052026-ffff0000', 'pre-beta-tmp', "
            "'seeded', '2026-07-05T00:00:00+00:00', '2026-07-05T00:00:00+00:00')",
        )
        self.conn.commit()
        with patch("threadharbor.release_notes.fetch_recent_pipelines",
                   return_value=[PIPE_A]), \
             patch("threadharbor.release_notes.required_jobs_green", return_value=True):
            await self.manager._release_notes_scan(self.RULE)
        self.assertEqual(self._rows()[100][0], "seeded")  # seeded, not announced
        self.assertEqual(self.slack.posted, [])
        notes = "New Beta build `07072026-bbbb4444` :rocket:\n1. fixed"
        with patch("threadharbor.release_notes.fetch_recent_pipelines",
                   return_value=[PIPE_B, PIPE_A]), \
             patch("threadharbor.release_notes.required_jobs_green", return_value=True), \
             patch("threadharbor.release_notes.compare_commit_titles",
                   return_value=[]) as compare, \
             patch.object(self.manager, "_compose_release_notes",
                          new=AsyncMock(return_value=notes)):
            await self.manager._release_notes_scan(self.RULE)
        # Baseline is the beta pipeline (PIPE_A), never the pre-beta-tmp row.
        self.assertEqual(compare.call_args[0][1], "aaaa111122223333")

    async def test_new_released_pipeline_announces_with_diff(self) -> None:
        with patch("threadharbor.release_notes.fetch_recent_pipelines", return_value=[PIPE_A]), \
             patch("threadharbor.release_notes.required_jobs_green", return_value=True):
            await self.manager._release_notes_scan(self.RULE)  # seeds the baseline
        notes = ("New beta build `07072026-bbbb4444` :rocket:\n"
                 "• :bug: Fixed session drops (ISSUE-203)")
        with patch("threadharbor.release_notes.fetch_recent_pipelines",
                   return_value=[PIPE_B, PIPE_A]), \
             patch("threadharbor.release_notes.required_jobs_green", return_value=True), \
             patch("threadharbor.release_notes.compare_commit_titles",
                   return_value=["Fix things"]) as compare, \
             patch.object(self.manager, "_compose_release_notes",
                          new=AsyncMock(return_value=notes)) as compose:
            await self.manager._release_notes_scan(self.RULE)
        self.assertEqual(compare.call_args[0][1], "aaaa111122223333")  # prev sha
        self.assertIn("`07012026-aaaa1111`", compose.call_args[0][0])  # prev tag in input
        # Release notes never post unreviewed: the draft goes to the
        # engineering channel for the approver's word.
        self.assertEqual(len(self.slack.posted), 1)
        post = self.slack.posted[0]
        self.assertEqual(post["channel"], "C0ENG")
        self.assertIn("Release notes ready for <#C0TMPHELP>", post["text"])
        self.assertIn("`07072026-bbbb4444`", post["text"])
        # Bare Jira keys are hyperlinked at draft time.
        self.assertIn("example.atlassian.net/browse/ISSUE-203|ISSUE-203", post["text"])
        self.assertEqual(self._rows()[200][0], "awaiting_approval")

    async def test_not_ready_pipeline_is_left_for_next_scan(self) -> None:
        with patch("threadharbor.release_notes.fetch_recent_pipelines", return_value=[PIPE_A]), \
             patch("threadharbor.release_notes.required_jobs_green", return_value=True):
            await self.manager._release_notes_scan(self.RULE)
        with patch("threadharbor.release_notes.fetch_recent_pipelines",
                   return_value=[PIPE_B, PIPE_A]), \
             patch("threadharbor.release_notes.required_jobs_green", return_value=False):
            await self.manager._release_notes_scan(self.RULE)
        self.assertNotIn(200, self._rows())  # re-checked next poll
        self.assertEqual(self.slack.posted, [])

    async def test_compose_failure_records_error_and_posts_nothing(self) -> None:
        with patch("threadharbor.release_notes.fetch_recent_pipelines", return_value=[PIPE_A]), \
             patch("threadharbor.release_notes.required_jobs_green", return_value=True):
            await self.manager._release_notes_scan(self.RULE)
        with patch("threadharbor.release_notes.fetch_recent_pipelines",
                   return_value=[PIPE_B, PIPE_A]), \
             patch("threadharbor.release_notes.required_jobs_green", return_value=True), \
             patch("threadharbor.release_notes.compare_commit_titles", return_value=[]), \
             patch.object(self.manager, "_compose_release_notes",
                          new=AsyncMock(return_value=None)):
            await self.manager._release_notes_scan(self.RULE)
        self.assertEqual(self._rows()[200][0], "error")
        self.assertEqual(self.slack.posted, [])

    async def test_empty_pipeline_list_is_a_noop(self) -> None:
        with patch("threadharbor.release_notes.fetch_recent_pipelines", return_value=[]):
            await self.manager._release_notes_scan(self.RULE)
        self.assertEqual(self._rows(), {})

    async def test_watch_task_lifecycle_and_gating(self) -> None:
        self.rt.cfg.release_notes = ()
        self.manager.start_release_notes_watch()
        self.assertEqual(self.manager._release_notes_tasks, {})
        disabled = ReleaseNotesRule(
            branch="x", jobs=("j",), channel_id="C1", enabled=False,
        )
        self.rt.cfg.release_notes = (disabled, self.RULE)
        with patch.object(self.manager, "_release_notes_scan", new=AsyncMock()):
            self.manager.start_release_notes_watch()
            tasks = dict(self.manager._release_notes_tasks)
            self.assertEqual(list(tasks), ["beta-latest"])  # disabled rule skipped
            self.manager.start_release_notes_watch()  # idempotent
            self.assertIs(self.manager._release_notes_tasks["beta-latest"],
                          tasks["beta-latest"])
            for task in tasks.values():
                task.cancel()

    async def test_loop_survives_scan_errors(self) -> None:
        import asyncio

        rule = ReleaseNotesRule(
            branch="beta-latest", jobs=("j",), channel_id="C1", poll_seconds=0,
        )
        calls = [0]

        async def flaky_scan(r):
            calls[0] += 1
            if calls[0] == 1:
                raise RuntimeError("api down")

        with patch.object(self.manager, "_release_notes_scan", side_effect=flaky_scan):
            task = asyncio.create_task(self.manager._release_notes_loop(rule))
            for _ in range(100):
                await asyncio.sleep(0.005)
                if calls[0] >= 2:
                    break
            task.cancel()
        self.assertGreaterEqual(calls[0], 2)
        self.assertFalse(self.manager._gitlab_down)  # generic error: no flag

    async def test_loop_cancellation_inside_scan_propagates(self) -> None:
        # Deterministically cover the CancelledError re-raise: cancellation
        # must land while the loop is INSIDE the scan (a timing-lucky version
        # of this coverage flickered red on CI).
        import asyncio

        rule = ReleaseNotesRule(
            branch="beta-latest", jobs=("j",), channel_id="C1", poll_seconds=0,
        )
        entered = asyncio.Event()

        async def hanging_scan(r):
            entered.set()
            await asyncio.Event().wait()  # parked until cancelled

        with patch.object(self.manager, "_release_notes_scan", side_effect=hanging_scan):
            task = asyncio.create_task(self.manager._release_notes_loop(rule))
            await entered.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

    async def test_scans_double_as_gitlab_recovery_probe(self) -> None:
        # Connectivity-signature failure sets the flag; the first successful
        # scan afterwards clears it and resurrects parked fix runs.
        import asyncio

        rule = ReleaseNotesRule(
            branch="beta-latest", jobs=("j",), channel_id="C1", poll_seconds=0,
        )
        calls = [0]

        async def outage_then_recovery(r):
            calls[0] += 1
            if calls[0] == 1:
                raise RuntimeError("glab api failed: 403 Forbidden nginx")

        revived = []

        async def fake_resurrect():
            revived.append(True)
            return 1

        with patch.object(self.manager, "_release_notes_scan",
                          side_effect=outage_then_recovery), \
             patch.object(self.manager, "resurrect_dead_fixes",
                          side_effect=fake_resurrect):
            task = asyncio.create_task(self.manager._release_notes_loop(rule))
            for _ in range(200):
                await asyncio.sleep(0.005)
                if revived:
                    break
            task.cancel()
        self.assertTrue(revived)
        self.assertFalse(self.manager._gitlab_down)

    async def test_recovery_resurrection_failure_is_contained(self) -> None:
        import asyncio

        rule = ReleaseNotesRule(
            branch="beta-latest", jobs=("j",), channel_id="C1", poll_seconds=0,
        )
        calls = [0]

        async def outage_then_recovery(r):
            calls[0] += 1
            if calls[0] == 1:
                raise RuntimeError("Connection reset by peer")

        async def broken_resurrect():
            raise RuntimeError("db locked")

        with patch.object(self.manager, "_release_notes_scan",
                          side_effect=outage_then_recovery), \
             patch.object(self.manager, "resurrect_dead_fixes",
                          side_effect=broken_resurrect):
            task = asyncio.create_task(self.manager._release_notes_loop(rule))
            for _ in range(200):
                await asyncio.sleep(0.005)
                if not self.manager._gitlab_down and calls[0] >= 3:
                    break
            task.cancel()
        self.assertGreaterEqual(calls[0], 3)  # loop survived the broken hook

    async def test_recovery_triggers_message_sweep(self) -> None:
        # The outage that broke GitLab also broke Socket Mode; Slack never
        # replays missed messages, so recovery must sweep them immediately.
        import asyncio
        from types import SimpleNamespace

        rule = ReleaseNotesRule(
            branch="beta-latest", jobs=("j",), channel_id="C1", poll_seconds=0,
        )
        calls = [0]

        async def outage_then_recovery(r):
            calls[0] += 1
            if calls[0] == 1:
                raise RuntimeError("dial tcp: lookup github.com/example: no such host")

        swept = []

        async def fake_sweep(window_seconds=None):
            swept.append(True)
            return {"C1": 2}

        self.manager.rt.intake = SimpleNamespace(sweep_messages=fake_sweep)
        try:
            with patch.object(self.manager, "_release_notes_scan",
                              side_effect=outage_then_recovery), \
                 patch.object(self.manager, "resurrect_dead_fixes",
                              new=AsyncMock(return_value=0)):
                task = asyncio.create_task(self.manager._release_notes_loop(rule))
                for _ in range(200):
                    await asyncio.sleep(0.005)
                    if swept:
                        break
                task.cancel()
        finally:
            self.manager.rt.intake = None
        self.assertTrue(swept)

    async def test_recovery_sweep_failure_is_contained(self) -> None:
        import asyncio
        from types import SimpleNamespace

        rule = ReleaseNotesRule(
            branch="beta-latest", jobs=("j",), channel_id="C1", poll_seconds=0,
        )
        calls = [0]

        async def outage_then_recovery(r):
            calls[0] += 1
            if calls[0] == 1:
                raise RuntimeError("Connection reset by peer")

        async def broken_sweep(window_seconds=None):
            raise RuntimeError("slack unreachable")

        self.manager.rt.intake = SimpleNamespace(sweep_messages=broken_sweep)
        try:
            with patch.object(self.manager, "_release_notes_scan",
                              side_effect=outage_then_recovery), \
                 patch.object(self.manager, "resurrect_dead_fixes",
                              new=AsyncMock(return_value=0)):
                task = asyncio.create_task(self.manager._release_notes_loop(rule))
                for _ in range(200):
                    await asyncio.sleep(0.005)
                    if not self.manager._gitlab_down and calls[0] >= 3:
                        break
                task.cancel()
        finally:
            self.manager.rt.intake = None
        self.assertGreaterEqual(calls[0], 3)  # loop survived the broken sweep


class ApprovalGateTests(unittest.IsolatedAsyncioTestCase):
    RULE = ReleaseNotesRule(
        branch="beta-latest",
        jobs=("publish-cloudsmith", "publish-cloudsmith-beta"),
        channel_id="C0TARGET",
    )

    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        cfg.state_db = Path(self.tmp.name) / "state.sqlite"
        cfg.sessions_db = Path(self.tmp.name) / "sessions.sqlite"
        cfg.release_notes = (self.RULE,)
        self.conn = db.connect(cfg.state_db)
        db.init_schema(self.conn)
        self.slack = FakeSlack()
        self.rt = Runtime(cfg=cfg, conn=self.conn, bus=Bus(), slack=self.slack)  # type: ignore[arg-type]
        self.rt.bot_user_id = "U0BOT"
        self.manager = RecordingManager(self.rt)
        from threadharbor.manager import IntakeService

        self.intake = IntakeService(self.rt, self.manager)
        self.approver = self.rt.cfg.approver_user_id

    async def asyncTearDown(self) -> None:
        await self.manager.close()
        self.conn.close()
        self.tmp.cleanup()

    async def _announce(self) -> None:
        with patch("threadharbor.release_notes.fetch_recent_pipelines", return_value=[PIPE_A]), \
             patch("threadharbor.release_notes.required_jobs_green", return_value=True):
            await self.manager._release_notes_scan(self.RULE)  # seed baseline
        notes = "New Beta build `07072026-bbbb4444` :rocket:\n1. fixed things (ISSUE-1)"
        with patch("threadharbor.release_notes.fetch_recent_pipelines",
                   return_value=[PIPE_B, PIPE_A]), \
             patch("threadharbor.release_notes.required_jobs_green", return_value=True), \
             patch("threadharbor.release_notes.compare_commit_titles", return_value=[]), \
             patch.object(self.manager, "_compose_release_notes",
                          new=AsyncMock(return_value=notes)):
            await self.manager._release_notes_scan(self.RULE)

    _reply_seq = 0

    def _reply(self, text: str, user: str | None = None):
        from threadharbor.events import Inbound

        ApprovalGateTests._reply_seq += 1
        return Inbound.from_slack_event({
            "type": "message", "channel": "C0ENG",
            "ts": f"9999.{ApprovalGateTests._reply_seq}",
            "thread_ts": self._approval_ts(),
            "text": text, "user": user or self.approver,
        })

    def _approval_ts(self) -> str:
        row = self.conn.execute(
            "SELECT approval_ts FROM release_announcements WHERE pipeline_id = 200"
        ).fetchone()
        return row["approval_ts"]

    async def test_no_engineering_channel_posts_directly(self) -> None:
        # Without an approval venue the announcer keeps the original direct
        # behavior rather than silently dropping releases.
        self.rt.cfg.engineering_channel_id = None
        await self._announce()
        post = self.slack.posted[0]
        self.assertEqual(post["channel"], "C0TARGET")
        row = self.conn.execute(
            "SELECT status FROM release_announcements WHERE pipeline_id=200"
        ).fetchone()
        self.assertEqual(row["status"], "announced")

    async def test_draft_goes_to_engineering_not_the_channel(self) -> None:
        await self._announce()
        self.assertEqual(len(self.slack.posted), 1)
        post = self.slack.posted[0]
        self.assertEqual(post["channel"], "C0ENG")  # engineering, not C0TARGET
        self.assertIn("Release notes ready for <#C0TARGET>", post["text"])
        row = self.conn.execute(
            "SELECT status, draft_text FROM release_announcements WHERE pipeline_id=200"
        ).fetchone()
        self.assertEqual(row["status"], "awaiting_approval")
        self.assertIn("`07072026-bbbb4444`", row["draft_text"])

    async def test_approve_publishes_to_target(self) -> None:
        await self._announce()
        await self.intake.handle(self._reply("approve"))
        channels = [p["channel"] for p in self.slack.posted]
        self.assertIn("C0TARGET", channels)
        target_post = next(p for p in self.slack.posted if p["channel"] == "C0TARGET")
        self.assertIn("`07072026-bbbb4444`", target_post["text"])
        row = self.conn.execute(
            "SELECT status FROM release_announcements WHERE pipeline_id=200"
        ).fetchone()
        self.assertEqual(row["status"], "announced")

    async def test_rejection_drops_the_announcement(self) -> None:
        await self._announce()
        await self.intake.handle(self._reply("no, skip this one"))
        channels = [p["channel"] for p in self.slack.posted]
        self.assertNotIn("C0TARGET", channels)
        row = self.conn.execute(
            "SELECT status FROM release_announcements WHERE pipeline_id=200"
        ).fetchone()
        self.assertEqual(row["status"], "rejected")

    async def test_feedback_revises_the_draft(self) -> None:
        await self._announce()
        revised = "New Beta build `07072026-bbbb4444` :rocket:\n1. better wording (ISSUE-1)"
        with patch.object(self.manager, "_compose_release_notes",
                          new=AsyncMock(return_value=revised)) as compose:
            await self.intake.handle(self._reply("make item 1 clearer"))
        self.assertIn("make item 1 clearer", compose.call_args[0][0])
        row = self.conn.execute(
            "SELECT status, draft_text FROM release_announcements WHERE pipeline_id=200"
        ).fetchone()
        self.assertEqual(row["status"], "awaiting_approval")
        self.assertIn("better wording", row["draft_text"])
        channels = [p["channel"] for p in self.slack.posted]
        self.assertNotIn("C0TARGET", channels)
        # Approving after the revision posts the revised text.
        await self.intake.handle(self._reply("approve"))
        target_post = next(p for p in self.slack.posted if p["channel"] == "C0TARGET")
        self.assertIn("better wording", target_post["text"])

    async def test_non_approver_replies_are_ignored(self) -> None:
        await self._announce()
        await self.intake.handle(self._reply("approve", user="U0RANDO"))
        channels = [p["channel"] for p in self.slack.posted]
        self.assertNotIn("C0TARGET", channels)
        row = self.conn.execute(
            "SELECT status FROM release_announcements WHERE pipeline_id=200"
        ).fetchone()
        self.assertEqual(row["status"], "awaiting_approval")

    async def test_any_configured_release_approver_can_approve(self) -> None:
        # Release drafts tag the maintainer AND the co-maintainer; either one's word decides.
        self.rt.cfg.release_approver_ids = (self.approver, "U0APPROVER")
        await self._announce()
        draft_post = self.slack.posted[-1]
        self.assertIn(f"<@{self.approver}>", draft_post["text"])
        self.assertIn("<@U0APPROVER>", draft_post["text"])
        await self.intake.handle(self._reply("approve", user="U0APPROVER"))
        channels = [p["channel"] for p in self.slack.posted]
        self.assertIn("C0TARGET", channels)
        row = self.conn.execute(
            "SELECT status FROM release_announcements WHERE pipeline_id=200"
        ).fetchone()
        self.assertEqual(row["status"], "announced")

    async def test_failed_revision_keeps_waiting(self) -> None:
        await self._announce()
        with patch.object(self.manager, "_compose_release_notes",
                          new=AsyncMock(return_value=None)):
            await self.intake.handle(self._reply("do something impossible"))
        row = self.conn.execute(
            "SELECT status FROM release_announcements WHERE pipeline_id=200"
        ).fetchone()
        self.assertEqual(row["status"], "awaiting_approval")
        # The failure must own the fault, never blame the approver's phrasing.
        failure = next(p["text"] for p in self.slack.posted if "failed on my side" in p["text"])
        self.assertNotIn("rephrase", failure)
        self.assertNotIn("linked docs", failure)  # no link in feedback -> no doc caveat

    async def test_gdoc_feedback_is_fetched_and_inlined(self) -> None:
        # Docs the APPROVER links are fetched harness-side via the integration bridge
        # and inlined — the composer itself stays tool-less (a user-posted
        # link must never be able to pull the configured private material).
        await self._announce()
        revised = "New Beta build `07072026-bbbb4444` :rocket:\n1. official wording (ISSUE-1)"
        with patch.object(self.manager, "_fetch_linked_doc_text",
                          new=AsyncMock(return_value="OFFICIAL VERBIAGE HERE")) as fetch, \
             patch.object(self.manager, "_compose_release_notes",
                          new=AsyncMock(return_value=revised)) as compose:
            await self.intake.handle(self._reply(
                "borrow wording from https://docs.google.com/document/d/abc123XYZ/edit?tab=t.0"
            ))
        fetch.assert_awaited_once_with("abc123XYZ")
        self.assertIn("OFFICIAL VERBIAGE HERE", compose.call_args[0][0])
        self.assertIn("--- DOC ---", compose.call_args[0][0])
        revised_post = next(p["text"] for p in self.slack.posted if "Revised draft" in p["text"])
        self.assertNotIn("couldn't read the linked material", revised_post)

    async def test_failed_revision_with_unreadable_link_names_the_cause(self) -> None:
        # Feedback leaning on a doc once sent the composer chasing the URL
        # until its turn budget died, then the approver got a canned line
        # blaming his phrasing. The failure must name the real cause.
        await self._announce()
        with patch.object(self.manager, "_fetch_linked_doc_text",
                          new=AsyncMock(return_value=None)), \
             patch.object(self.manager, "_compose_release_notes",
                          new=AsyncMock(return_value=None)):
            await self.intake.handle(self._reply(
                "Use this doc: https://docs.google.com/document/d/abc123/edit"
            ))
        failure = next(p["text"] for p in self.slack.posted if "failed on my side" in p["text"])
        self.assertIn("couldn't read the linked material", failure)
        self.assertIn("paste the relevant text", failure)

    async def test_unreadable_link_gets_harness_note_and_heads_up(self) -> None:
        await self._announce()
        revised = "New Beta build `07072026-bbbb4444` :rocket:\n1. clearer (ISSUE-1)"
        with patch.object(self.manager, "_fetch_linked_doc_text",
                          new=AsyncMock(return_value=None)), \
             patch.object(self.manager, "_compose_release_notes",
                          new=AsyncMock(return_value=revised)) as compose:
            await self.intake.handle(self._reply(
                "borrow wording from https://docs.google.com/document/d/abc123/edit"
            ))
        self.assertIn("you cannot open links", compose.call_args[0][0])
        revised_post = next(p["text"] for p in self.slack.posted if "Revised draft" in p["text"])
        self.assertIn("couldn't read the linked material", revised_post)

    async def test_sequential_feedback_is_cumulative(self) -> None:
        # Every revision must satisfy ALL feedback given this cycle — a
        # revision once satisfied only the newest message and silently
        # reverted the previous one's changes.
        await self._announce()
        revised = "New Beta build `07072026-bbbb4444` :rocket:\n1. first change (ISSUE-1)"
        with patch.object(self.manager, "_compose_release_notes",
                          new=AsyncMock(return_value=revised)) as compose:
            await self.intake.handle(self._reply("use :sunny: emoji"))
            await self.intake.handle(self._reply("add the responses bullet"))
        second_input = compose.call_args[0][0]
        self.assertIn("REQUIREMENT 1", second_input)
        self.assertIn("use :sunny: emoji", second_input)
        self.assertIn("REQUIREMENT 2", second_input)
        self.assertIn("add the responses bullet", second_input)
        rows = self.conn.execute(
            "SELECT COUNT(*) AS n FROM release_feedback WHERE pipeline_id=200"
        ).fetchone()
        self.assertEqual(rows["n"], 2)

    async def test_concurrent_feedback_serializes_on_fresh_draft(self) -> None:
        # Two replies seconds apart once composed from the same stale draft
        # and the last writer reverted the first's changes. The lock forces
        # the second composition to see the first's revised draft.
        import asyncio as aio

        await self._announce()
        outputs = ["New Beta build `07072026-bbbb4444` :rocket:\n1. DRAFT A",
                   "New Beta build `07072026-bbbb4444` :rocket:\n1. DRAFT B"]
        inputs: list[str] = []

        async def slow_compose(revision_input, *a, **k):
            inputs.append(revision_input)
            await aio.sleep(0.05)
            return outputs[len(inputs) - 1]

        with patch.object(self.manager, "_compose_release_notes", new=slow_compose):
            await aio.gather(
                self.intake.handle(self._reply("first change")),
                self.intake.handle(self._reply("second change")),
            )
        self.assertEqual(len(inputs), 2)
        self.assertIn("DRAFT A", inputs[1])  # composed from the fresh draft
        self.assertIn("first change", inputs[1])
        self.assertIn("second change", inputs[1])
        row = self.conn.execute(
            "SELECT draft_text FROM release_announcements WHERE pipeline_id=200"
        ).fetchone()
        self.assertIn("DRAFT B", row["draft_text"])

    async def test_non_gdoc_link_gets_note_without_fetch(self) -> None:
        # Only Google Docs are fetchable; a wiki link still degrades honestly.
        await self._announce()
        revised = "New Beta build `07072026-bbbb4444` :rocket:\n1. clearer (ISSUE-1)"
        with patch.object(self.manager, "_fetch_linked_doc_text",
                          new=AsyncMock(return_value="SHOULD NOT BE CALLED")) as fetch, \
             patch.object(self.manager, "_compose_release_notes",
                          new=AsyncMock(return_value=revised)) as compose:
            await self.intake.handle(self._reply(
                "match the tone of https://wiki.example.com/style-guide"
            ))
        fetch.assert_not_awaited()
        self.assertIn("you cannot open links", compose.call_args[0][0])

    async def test_feedback_without_link_gets_no_link_caveats(self) -> None:
        await self._announce()
        revised = "New Beta build `07072026-bbbb4444` :rocket:\n1. clearer (ISSUE-1)"
        with patch.object(self.manager, "_compose_release_notes",
                          new=AsyncMock(return_value=revised)) as compose:
            await self.intake.handle(self._reply("make item 1 clearer"))
        self.assertNotIn("you cannot open links", compose.call_args[0][0])
        revised_post = next(p["text"] for p in self.slack.posted if "Revised draft" in p["text"])
        self.assertNotIn("I can't open links", revised_post)


class ApplyEditScriptTests(unittest.TestCase):
    DRAFT = "line one\nline two\nline three\nline 2-ish"

    def _apply(self, ops):
        from threadharbor.manager import AgentManager
        return AgentManager._apply_edit_script(self.DRAFT, ops)

    def test_single_replace(self) -> None:
        result, err = self._apply("<<<FIND\nline two\n===REPLACE\nLINE 2\n>>>")
        self.assertEqual(err, "")
        self.assertEqual(result, "line one\nLINE 2\nline three\nline 2-ish")

    def test_delete_with_empty_replace(self) -> None:
        result, err = self._apply("<<<FIND\nline three\n===REPLACE\n\n>>>")
        self.assertEqual(err, "")
        self.assertNotIn("line three", result)

    def test_multiple_ops_apply_in_order(self) -> None:
        ops = ("<<<FIND\nline one\n===REPLACE\nfirst\n>>>\n"
               "<<<FIND\nline three\n===REPLACE\nthird\n>>>")
        result, err = self._apply(ops)
        self.assertEqual(err, "")
        self.assertIn("first", result)
        self.assertIn("third", result)

    def test_zero_match_names_the_operation(self) -> None:
        result, err = self._apply("<<<FIND\nnot in draft\n===REPLACE\nx\n>>>")
        self.assertIsNone(result)
        self.assertIn("matches the draft 0 times", err)

    def test_ambiguous_match_rejected(self) -> None:
        # "line two" also prefixes "line two-ish" -> 2 matches
        result, err = self._apply("<<<FIND\nline t\n===REPLACE\nx\n>>>")
        self.assertIsNone(result)
        self.assertIn("must match exactly once", err)

    def test_malformed_ops_rejected(self) -> None:
        self.assertIn("no <<<FIND", self._apply("just some text")[1])
        self.assertIn("missing its closing", self._apply("<<<FIND\nline one\n===REPLACE\nx")[1])
        self.assertIn("missing ===REPLACE", self._apply("<<<FIND\nline one\n>>>")[1])
        self.assertIn("empty FIND", self._apply("<<<FIND\n\n===REPLACE\nx\n>>>")[1])


class RevisionUsesEditScriptTests(unittest.IsolatedAsyncioTestCase):
    # Reuses the ApprovalGateTests harness pieces via a minimal setup.
    async def asyncSetUp(self) -> None:
        from threadharbor.manager import IntakeService

        self.tmp = TemporaryDirectory()
        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        cfg.state_db = Path(self.tmp.name) / "state.sqlite"
        cfg.sessions_db = Path(self.tmp.name) / "sessions.sqlite"
        cfg.release_approver_ids = ("U0BOSS",)
        self.conn = db.connect(cfg.state_db)
        db.init_schema(self.conn)
        self.slack = FakeSlack()
        self.rt = Runtime(cfg=cfg, conn=self.conn, bus=Bus(), slack=self.slack)  # type: ignore[arg-type]
        self.manager = RecordingManager(self.rt)
        self.intake = IntakeService(self.rt, self.manager)
        now = db.utcnow()
        self.conn.execute(
            """INSERT INTO release_announcements (pipeline_id, sha, build_tag, branch, status,
               draft_text, approval_channel_id, approval_ts, created_at, updated_at)
               VALUES (300, 'sha', '07072026-cccc5555', 'beta-latest', 'awaiting_approval',
               'New Beta build `07072026-cccc5555` :rocket:\n1. old line (ISSUE-1)', 'C0ENG', '500.000', ?, ?)""",
            (now, now),
        )
        self.conn.commit()

    async def asyncTearDown(self) -> None:
        await self.manager.close()
        self.conn.close()
        self.tmp.cleanup()

    def _reply(self, text):
        from threadharbor.events import Inbound

        return Inbound.from_slack_event({
            "type": "message", "channel": "C0ENG", "ts": "501.000",
            "thread_ts": "500.000", "user": "U0BOSS", "text": text,
        })

    async def test_revision_requests_ops_and_applies_mechanically(self) -> None:
        captured = {}

        async def fake_compose(revision_input, tag, pipeline_id, channel_id, postprocess=None):
            captured["input"] = revision_input
            captured["postprocess"] = postprocess
            # Simulate the model returning ops; the postprocess must apply them.
            ops = "<<<FIND\nold line\n===REPLACE\nnew line\n>>>"
            result, err = postprocess(ops)
            assert err == "", err
            return result

        with patch.object(self.manager, "_compose_release_notes", new=fake_compose):
            await self.intake.handle(self._reply("change old line to new line"))
        self.assertIn("<<<FIND", captured["input"])
        self.assertIsNotNone(captured["postprocess"])
        row = self.conn.execute(
            "SELECT draft_text FROM release_announcements WHERE pipeline_id=300"
        ).fetchone()
        self.assertIn("new line", row["draft_text"])
        self.assertIn(":rocket:", row["draft_text"])  # untouched text preserved


class FetchLinkedDocTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        cfg.state_db = Path(self.tmp.name) / "state.sqlite"
        cfg.sessions_db = Path(self.tmp.name) / "sessions.sqlite"
        self.conn = db.connect(cfg.state_db)
        db.init_schema(self.conn)
        self.rt = Runtime(cfg=cfg, conn=self.conn, bus=Bus(), slack=FakeSlack())  # type: ignore[arg-type]
        self.manager = RecordingManager(self.rt)

    async def asyncTearDown(self) -> None:
        await self.manager.close()
        self.conn.close()
        self.tmp.cleanup()

    def _client(self, response=None, error=None):
        import httpx

        class FakeResponse:
            def __init__(self, payload):
                self._payload = payload
            def raise_for_status(self):
                return None
            def json(self):
                return self._payload

        class FakeClient:
            def __init__(self, *a, **k):
                pass
            async def __aenter__(self):
                return self
            async def __aexit__(self, *a):
                return False
            async def post(self, url, json=None):
                if error is not None:
                    raise error
                return FakeResponse(response)

        return patch("httpx.AsyncClient", FakeClient)

    async def test_fetch_parses_bridge_result_dict(self) -> None:
        with self._client(response={"result": "Doc title\n\nOfficial verbiage."}):
            text = await self.manager._fetch_linked_doc_text("abc123")
        self.assertEqual(text, "Doc title\n\nOfficial verbiage.")

    async def test_fetch_accepts_plain_string_payload(self) -> None:
        with self._client(response="plain text body"):
            text = await self.manager._fetch_linked_doc_text("abc123")
        self.assertEqual(text, "plain text body")

    async def test_fetch_truncates_huge_docs(self) -> None:
        with self._client(response={"result": "x" * 50_000}):
            text = await self.manager._fetch_linked_doc_text("abc123")
        self.assertEqual(len(text), self.manager._GDOC_TEXT_CAP)

    async def test_fetch_empty_and_error_return_none(self) -> None:
        with self._client(response={"result": ""}):
            self.assertIsNone(await self.manager._fetch_linked_doc_text("abc123"))
        with self._client(error=RuntimeError("bridge down")):
            self.assertIsNone(await self.manager._fetch_linked_doc_text("abc123"))


class ComposeReleaseNotesTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        cfg.state_db = Path(self.tmp.name) / "state.sqlite"
        cfg.sessions_db = Path(self.tmp.name) / "sessions.sqlite"
        self.conn = db.connect(cfg.state_db)
        db.init_schema(self.conn)
        # These tests patch the Claude runner; select that backend explicitly
        # rather than depending on the repository's public default model.
        cfg.role_models["release_notes"] = RoleModel(
            model="claude-cli/claude-sonnet", reasoning_effort="high"
        )
        self.slack = FakeSlack()
        self.rt = Runtime(cfg=cfg, conn=self.conn, bus=Bus(), slack=self.slack)  # type: ignore[arg-type]
        self.manager = RecordingManager(self.rt)
        self.tag = "07072026-bbbb4444"

    async def asyncTearDown(self) -> None:
        await self.manager.close()
        self.conn.close()
        self.tmp.cleanup()

    class _Result:
        def __init__(self, text: str) -> None:
            self.final_text = text
            self.turns = 1
            self.input_tokens = 10
            self.output_tokens = 20

    async def test_good_first_draft_is_returned(self) -> None:
        good = f"Build `{self.tag}` :rocket:\n1. fixed stuff"
        with patch("threadharbor.executors.claude_cli.run",
                   new=AsyncMock(return_value=self._Result(good))):
            text = await self.manager._compose_release_notes(
                "input", self.tag, 200, "C0TMPHELP")
        self.assertEqual(text, good)
        run = self.conn.execute(
            "SELECT role, status, channel_id FROM agent_runs ORDER BY id DESC LIMIT 1"
        ).fetchone()
        self.assertEqual((run["role"], run["status"], run["channel_id"]),
                         ("release_notes", "succeeded", "C0TMPHELP"))

    async def test_postprocess_applies_ops_then_lints(self) -> None:
        # Revision mode: the model returns edit OPERATIONS; compose applies
        # them via postprocess and lints the RESULT, not the ops text.
        draft = f"Build `{self.tag}` :rocket:\n1. old wording"
        ops = "<<<FIND\nold wording\n===REPLACE\nnew wording\n>>>"
        from threadharbor.manager import AgentManager
        with patch("threadharbor.executors.claude_cli.run",
                   new=AsyncMock(return_value=self._Result(ops))):
            text = await self.manager._compose_release_notes(
                "input", self.tag, 200, "C0TMPHELP",
                postprocess=lambda o: AgentManager._apply_edit_script(draft, o))
        self.assertEqual(text, f"Build `{self.tag}` :rocket:\n1. new wording")

    async def test_postprocess_problem_feeds_retry(self) -> None:
        draft = f"Build `{self.tag}` :rocket:\n1. old wording"
        bad_ops = "<<<FIND\nnot present\n===REPLACE\nx\n>>>"
        good_ops = "<<<FIND\nold wording\n===REPLACE\nnew wording\n>>>"
        results = [self._Result(bad_ops), self._Result(good_ops)]
        calls: list[str] = []

        async def fake_run(rt, spec, role, ctx, recorder, input_text, **kwargs):
            calls.append(input_text)
            return results[len(calls) - 1]

        from threadharbor.manager import AgentManager
        with patch("threadharbor.executors.claude_cli.run", side_effect=fake_run):
            text = await self.manager._compose_release_notes(
                "input", self.tag, 200, "C0TMPHELP",
                postprocess=lambda o: AgentManager._apply_edit_script(draft, o))
        self.assertIn("new wording", text)
        self.assertIn("matches the draft 0 times", calls[1])

    async def test_lint_failure_retries_once_with_feedback(self) -> None:
        good = f"Build `{self.tag}` :rocket:\n1. fixed stuff"
        results = [self._Result("hey @channel new build!"), self._Result(good)]
        calls: list[str] = []

        async def fake_run(rt, spec, role, ctx, recorder, input_text, **kwargs):
            calls.append(input_text)
            return results[len(calls) - 1]

        with patch("threadharbor.executors.claude_cli.run", side_effect=fake_run):
            text = await self.manager._compose_release_notes(
                "input", self.tag, 200, "C0TMPHELP")
        self.assertEqual(text, good)
        self.assertEqual(len(calls), 2)
        self.assertIn("broadcast", calls[1])

    async def test_two_bad_drafts_fail_the_composition(self) -> None:
        bad = self._Result("no tag here")
        with patch("threadharbor.executors.claude_cli.run", new=AsyncMock(return_value=bad)):
            text = await self.manager._compose_release_notes(
                "input", self.tag, 200, "C0TMPHELP")
        self.assertIsNone(text)
        run = self.conn.execute(
            "SELECT status FROM agent_runs ORDER BY id DESC LIMIT 1"
        ).fetchone()
        self.assertEqual(run["status"], "failed")

    async def test_executor_exception_is_contained(self) -> None:
        with patch("threadharbor.executors.claude_cli.run",
                   new=AsyncMock(side_effect=RuntimeError("cli died"))):
            text = await self.manager._compose_release_notes(
                "input", self.tag, 200, "C0TMPHELP")
        self.assertIsNone(text)


if __name__ == "__main__":
    unittest.main()
