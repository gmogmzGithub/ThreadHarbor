"""Harness-owned CI watches: poll, keep status alive, post outcome, resume."""

from __future__ import annotations

import asyncio
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from threadharbor import db
from threadharbor.bus import Bus
from threadharbor.config import Config, DEFAULT_CONFIG_PATH
from threadharbor.convo import Conversation, insert_conversation
from threadharbor.runtime import Runtime

from .test_manager import ENV, FakeSlack, RecordingManager


class StatusFakeSlack(FakeSlack):
    def __init__(self) -> None:
        super().__init__()
        self.statuses: list[dict] = []

    async def set_thread_status(self, channel, thread_ts, status, *, card_text=None) -> None:
        self.statuses.append(
            {"channel": channel, "thread_ts": thread_ts, "status": status, "card_text": card_text}
        )


class CiWatchTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        cfg.state_db = Path(self.tmp.name) / "state.sqlite"
        cfg.sessions_db = Path(self.tmp.name) / "sessions.sqlite"
        self.conn = db.connect(cfg.state_db)
        db.init_schema(self.conn)
        self.slack = StatusFakeSlack()
        self.rt = Runtime(cfg=cfg, conn=self.conn, bus=Bus(), slack=self.slack)  # type: ignore[arg-type]
        self.manager = RecordingManager(self.rt)
        self.manager.ci_watch_interval = 0.01
        self.conv = insert_conversation(
            self.conn,
            Conversation(channel_id="C0ENG", root_ts="200.000", root_text="merge it"),
        )

    async def asyncTearDown(self) -> None:
        await self.manager.close()
        self.conn.close()
        self.tmp.cleanup()

    def _script_poll(self, statuses: list[dict]) -> None:
        feed = list(statuses)

        async def fake_poll(pipeline_id: int) -> dict:
            return feed.pop(0) if len(feed) > 1 else feed[0]

        self.manager._poll_release_pipeline = fake_poll  # type: ignore[method-assign]

    async def _wait_done(self) -> None:
        for _ in range(200):
            await asyncio.sleep(0.01)
            if not self.manager._ci_watches:
                return

    async def test_watch_polls_statuses_and_posts_success(self) -> None:
        self._script_poll([
            {"status": "running", "web_url": "https://x/-/pipelines/9"},
            {"status": "running", "web_url": "https://x/-/pipelines/9"},
            {"status": "success", "web_url": "https://x/-/pipelines/9", "failed_jobs": []},
        ])
        watch_id = await self.manager.register_ci_watch(
            self.conv, pipeline_id=9,
            success_note="<@U0NOOP> the fixed dev build is live.", requested_by="<@U0DION>",
        )
        await self._wait_done()
        row = self.conn.execute("SELECT * FROM ci_watches WHERE id = ?", (watch_id,)).fetchone()
        self.assertEqual(row["status"], "done")
        self.assertEqual(row["last_pipeline_status"], "success")
        # Working status maintained while polling, cleared at the end.
        working = [s for s in self.slack.statuses if s["status"] == "is working..."]
        self.assertGreaterEqual(len(working), 2)
        self.assertIn("Waiting on CI", working[0]["card_text"])
        self.assertEqual(self.slack.statuses[-1]["status"], "")
        # Outcome posted in-thread with the agent-authored note.
        self.assertEqual(len(self.slack.posted), 1)
        post = self.slack.posted[0]
        self.assertEqual(post["thread_ts"], "200.000")
        self.assertIn("Release pipeline green", post["text"])
        self.assertIn("pipeline #9", post["text"])
        self.assertIn("<@U0NOOP> the fixed dev build is live.", post["text"])

    async def test_watch_failure_lists_jobs_and_tags_asker(self) -> None:
        self._script_poll([
            {"status": "running", "web_url": "https://x/-/pipelines/7"},
            {"status": "failed", "web_url": "https://x/-/pipelines/7",
             "failed_jobs": ["signed-package (stage package)"]},
        ])
        await self.manager.register_ci_watch(
            self.conv, pipeline_id=7, success_note="never used", requested_by="<@U0DION>",
        )
        await self._wait_done()
        post = self.slack.posted[0]
        self.assertIn("Release pipeline failed", post["text"])
        self.assertIn("signed-package", post["text"])
        self.assertIn("<@U0DION>", post["text"])
        self.assertNotIn("never used", post["text"])

    async def test_manual_gate_notifies_once_then_reports_final_green(self) -> None:
        self._script_poll([
            {"status": "running", "web_url": "https://x/-/pipelines/15"},
            {"status": "manual", "web_url": "https://x/-/pipelines/15"},
            {"status": "manual", "web_url": "https://x/-/pipelines/15"},
            {"status": "success", "web_url": "https://x/-/pipelines/15", "failed_jobs": []},
        ])
        watch_id = await self.manager.register_ci_watch(
            self.conv, pipeline_id=15,
            success_note="build live", requested_by="<@U0DION>",
        )
        await self._wait_done()
        gate_posts = [p for p in self.slack.posted if "manual gate" in p["text"]]
        self.assertEqual(len(gate_posts), 1)  # notified exactly once, not per poll
        self.assertIn(":white_check_mark:", gate_posts[0]["text"])  # never a red X
        self.assertIn("<@U0DION>", gate_posts[0]["text"])
        green = [p for p in self.slack.posted if "Release pipeline green" in p["text"]]
        self.assertEqual(len(green), 1)  # kept watching through the gate to the end
        row = self.conn.execute("SELECT * FROM ci_watches WHERE id = ?", (watch_id,)).fetchone()
        self.assertEqual(row["status"], "done")

    async def test_optional_trailing_gates_do_not_hold_completion_hostage(self) -> None:
        # manual (pre-click) -> jobs fetch blip (unknown; must not move the
        # state machine) -> manual with active jobs (clicked, chain running)
        # -> manual with zero active jobs (chain done, optional gate unpressed)
        self._script_poll([
            {"status": "running", "web_url": "https://x/-/pipelines/30"},
            {"status": "manual", "web_url": "https://x/-/pipelines/30",
             "active_jobs": 0, "finished_jobs": 5, "manual_jobs": ["publish-gate"]},
            {"status": "manual", "web_url": "https://x/-/pipelines/30",
             "active_jobs": None, "finished_jobs": None, "manual_jobs": []},
            {"status": "manual", "web_url": "https://x/-/pipelines/30",
             "active_jobs": 2, "finished_jobs": 5, "manual_jobs": ["publish-cloudsmith"]},
            {"status": "manual", "web_url": "https://x/-/pipelines/30",
             "active_jobs": 0, "finished_jobs": 8, "manual_jobs": ["publish-cloudsmith"]},
        ])
        watch_id = await self.manager.register_ci_watch(
            self.conv, pipeline_id=30, success_note="build is live", requested_by="<@U0DION>",
        )
        await self._wait_done()
        gate_posts = [p for p in self.slack.posted if "manual gate" in p["text"]]
        self.assertEqual(len(gate_posts), 1)
        done_posts = [p for p in self.slack.posted if "Gated jobs finished" in p["text"]]
        self.assertEqual(len(done_posts), 1)
        self.assertIn("build is live", done_posts[0]["text"])
        self.assertIn("`publish-cloudsmith`", done_posts[0]["text"])
        row = self.conn.execute("SELECT status FROM ci_watches WHERE id = ?", (watch_id,)).fetchone()
        self.assertEqual(row["status"], "done")

    async def test_already_clicked_gate_never_prompts(self) -> None:
        # First observation of 'manual' finds the gated chain already running
        # (the human clicked before the watch looked, e.g. across a restart):
        # prompting would tell the clicker to click again — go straight to
        # gate_running and report only the completion.
        self._script_poll([
            {"status": "manual", "web_url": "https://x/-/pipelines/32",
             "active_jobs": 3, "finished_jobs": 4, "manual_jobs": []},
            {"status": "manual", "web_url": "https://x/-/pipelines/32",
             "active_jobs": 0, "finished_jobs": 7, "manual_jobs": []},
        ])
        watch_id = await self.manager.register_ci_watch(
            self.conv, pipeline_id=32, success_note="", requested_by="<@U0DION>",
        )
        await self._wait_done()
        self.assertFalse(any("manual gate" in p["text"] for p in self.slack.posted))
        self.assertTrue(any("Gated jobs finished" in p["text"] for p in self.slack.posted))
        row = self.conn.execute("SELECT status FROM ci_watches WHERE id = ?", (watch_id,)).fetchone()
        self.assertEqual(row["status"], "done")

    async def test_gate_prompt_names_available_gates(self) -> None:
        self._script_poll([
            {"status": "manual", "web_url": "https://x/-/pipelines/35",
             "active_jobs": 0, "finished_jobs": 4,
             "manual_jobs": ["publish-cloudsmith-beta-staging", "publish-cloudsmith"]},
            {"status": "success", "web_url": "https://x/-/pipelines/35", "failed_jobs": []},
        ])
        await self.manager.register_ci_watch(
            self.conv, pipeline_id=35, success_note="", requested_by="",
        )
        await self._wait_done()
        gate_post = next(p for p in self.slack.posted if "manual gate" in p["text"])
        self.assertIn("Manual gates available: `publish-cloudsmith-beta-staging`, `publish-cloudsmith`",
                      gate_post["text"])

    async def test_fast_gate_chain_detected_by_finished_count(self) -> None:
        # The clicked chain ran to completion entirely between two polls: the
        # watch never observes active jobs, only the finished count rising.
        self._script_poll([
            {"status": "manual", "web_url": "https://x/-/pipelines/33",
             "active_jobs": 0, "finished_jobs": 5, "manual_jobs": ["publish-gate"]},
            {"status": "manual", "web_url": "https://x/-/pipelines/33",
             "active_jobs": 0, "finished_jobs": 5, "manual_jobs": ["publish-gate"]},
            {"status": "manual", "web_url": "https://x/-/pipelines/33",
             "active_jobs": 0, "finished_jobs": 8, "manual_jobs": ["publish-gate"]},
        ])
        watch_id = await self.manager.register_ci_watch(
            self.conv, pipeline_id=33, success_note="", requested_by="",
        )
        await self._wait_done()
        done_posts = [p for p in self.slack.posted if "Gated jobs finished" in p["text"]]
        self.assertEqual(len(done_posts), 1)
        row = self.conn.execute("SELECT status FROM ci_watches WHERE id = ?", (watch_id,)).fetchone()
        self.assertEqual(row["status"], "done")

    async def test_gate_completion_status_clear_failure_is_cosmetic(self) -> None:
        original = self.slack.set_thread_status

        async def flaky_clear(channel, thread_ts, status, *, card_text=None):
            if status == "":
                raise RuntimeError("status clear failed")
            await original(channel, thread_ts, status, card_text=card_text)

        self.slack.set_thread_status = flaky_clear  # type: ignore[method-assign]
        self._script_poll([
            {"status": "manual", "web_url": "https://x/-/pipelines/34",
             "active_jobs": 0, "finished_jobs": 2, "manual_jobs": []},
            {"status": "manual", "web_url": "https://x/-/pipelines/34",
             "active_jobs": 1, "finished_jobs": 2, "manual_jobs": []},
            {"status": "manual", "web_url": "https://x/-/pipelines/34",
             "active_jobs": 0, "finished_jobs": 3, "manual_jobs": []},
        ])
        watch_id = await self.manager.register_ci_watch(
            self.conv, pipeline_id=34, success_note="", requested_by="",
        )
        await self._wait_done()
        # The failed clear never blocks the completion post.
        self.assertTrue(any("Gated jobs finished" in p["text"] for p in self.slack.posted))
        row = self.conn.execute("SELECT status FROM ci_watches WHERE id = ?", (watch_id,)).fetchone()
        self.assertEqual(row["status"], "done")

    async def test_gate_running_rows_resume(self) -> None:
        self.conn.execute(
            "INSERT INTO ci_watches (channel_id, root_ts, pipeline_id, success_note, "
            "requested_by, status, created_at, updated_at) "
            "VALUES ('C0ENG', '200.000', 31, 'shipped', '', 'gate_running', ?, ?)",
            (db.utcnow(), db.utcnow()),
        )
        self.conn.commit()
        self._script_poll([
            {"status": "manual", "web_url": "https://x/-/pipelines/31",
             "active_jobs": 0, "manual_jobs": []},
        ])
        self.assertEqual(await self.manager.resume_ci_watches(), 1)
        await self._wait_done()
        self.assertTrue(any("Gated jobs finished" in p["text"] for p in self.slack.posted))

    async def test_waiting_gate_rows_resume(self) -> None:
        self.conn.execute(
            "INSERT INTO ci_watches (channel_id, root_ts, pipeline_id, success_note, "
            "requested_by, status, created_at, updated_at) "
            "VALUES ('C0ENG', '200.000', 16, 'shipped', '', 'waiting_gate', ?, ?)",
            (db.utcnow(), db.utcnow()),
        )
        self.conn.commit()
        self._script_poll([{"status": "success", "web_url": "https://x/-/pipelines/16", "failed_jobs": []}])
        self.assertEqual(await self.manager.resume_ci_watches(), 1)
        await self._wait_done()
        self.assertIn("shipped", self.slack.posted[0]["text"])

    async def test_resume_restarts_watching_rows(self) -> None:
        self.conn.execute(
            "INSERT INTO ci_watches (channel_id, root_ts, pipeline_id, success_note, "
            "requested_by, status, created_at, updated_at) "
            "VALUES ('C0ENG', '200.000', 11, 'build live', '', 'watching', ?, ?)",
            (db.utcnow(), db.utcnow()),
        )
        self.conn.commit()
        self._script_poll([{"status": "success", "web_url": "https://x/-/pipelines/11", "failed_jobs": []}])
        resumed = await self.manager.resume_ci_watches()
        self.assertEqual(resumed, 1)
        await self._wait_done()
        row = self.conn.execute("SELECT status FROM ci_watches WHERE pipeline_id = 11").fetchone()
        self.assertEqual(row["status"], "done")
        self.assertIn("build live", self.slack.posted[0]["text"])

    async def test_run_end_clears_investigation_thread_status_too(self) -> None:
        from threadharbor.manager import Job

        self.conn.execute(
            "INSERT INTO debug_investigations (channel_id, root_ts, file_id, source_path, "
            "jira_issue_key, status, investigation_channel_id, investigation_root_ts, "
            "created_at, updated_at) "
            "VALUES ('C0ENG', '200.000', 'FX', '', 'ISSUE-9', 'fix_running', 'C0ENG', '901.0', ?, ?)",
            (db.utcnow(), db.utcnow()),
        )
        self.conn.commit()
        await self.manager._enqueue(Job(
            "followup", "C0ENG", "200.000",
            {"reply_ts": "2.0", "reply_user": "U1", "reply_text": "hi"},
        ))
        for _ in range(100):
            await asyncio.sleep(0.02)
            cleared = [s for s in self.slack.statuses if s["status"] == ""]
            if len(cleared) >= 2:
                break
        cleared_targets = {(s["channel"], s["thread_ts"]) for s in self.slack.statuses if s["status"] == ""}
        self.assertIn(("C0ENG", "200.000"), cleared_targets)  # conversation thread
        self.assertIn(("C0ENG", "901.0"), cleared_targets)  # investigation thread

    async def test_duplicate_registration_returns_existing_watch(self) -> None:
        self._script_poll([{"status": "running", "web_url": "https://x/-/pipelines/20"}])
        first = await self.manager.register_ci_watch(
            self.conv, pipeline_id=20, success_note="a", requested_by="",
        )
        second = await self.manager.register_ci_watch(
            self.conv, pipeline_id=20, success_note="b", requested_by="",
        )
        self.assertEqual(first, second)
        count = self.conn.execute(
            "SELECT COUNT(*) FROM ci_watches WHERE pipeline_id = 20"
        ).fetchone()[0]
        self.assertEqual(count, 1)

    async def test_finished_watch_is_not_resumed(self) -> None:
        self.conn.execute(
            "INSERT INTO ci_watches (channel_id, root_ts, pipeline_id, success_note, "
            "requested_by, status, created_at, updated_at) "
            "VALUES ('C0ENG', '200.000', 12, '', '', 'done', ?, ?)",
            (db.utcnow(), db.utcnow()),
        )
        self.conn.commit()
        self.assertEqual(await self.manager.resume_ci_watches(), 0)
        self.assertEqual(self.slack.posted, [])


if __name__ == "__main__":
    unittest.main()
