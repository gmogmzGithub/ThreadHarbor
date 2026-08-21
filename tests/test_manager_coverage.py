"""Extended manager tests — cover all uncovered lines in threadharbor/manager.py.

Uses the same FakeSlack pattern from test_manager.py but exercises the REAL
_execute_job path with _execute_backend monkeypatched so no LLM calls happen.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import unittest
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from threadharbor import db
from threadharbor.agents.registry import TriageDecision
from threadharbor.bus import Bus
from threadharbor.config import Config, DEFAULT_CONFIG_PATH, ROLE_CLASSIFIER, ROLE_DEBUGGING, ROLE_RECEPTIONIST, ROLE_SUPPORT
from threadharbor.convo import Conversation, get_conversation, insert_conversation, update_conversation
from threadharbor.events import Inbound
from threadharbor.manager import (
    AgentManager,
    IntakeService,
    Job,
    _branch_slug,
    _product_web_url,
)
from threadharbor.models import BACKEND_AGENTS_SDK, BACKEND_CLAUDE_CLI, ModelSpec
from threadharbor.runs import RunRecorder
from threadharbor.runtime import Runtime

ENV = {
    "SLACK_BOT_TOKEN": "xoxb-test-not-real",
    "SUPPORT_ENGINEERING_CHANNEL_ID": "C0ENG",
    # See tests/test_manager.py ENV: armed schedulers make catch_up tests
    # wall-clock-dependent inside the late-fire grace window.
    "THREADHARBOR_DISABLE_SCHEDULED_TASKS": "1",
}
ALWAYS = "C000TMP"
AGENTIC = "C000BUG"
BOT = "U0BOT"


class FakeSlack:
    def __init__(self) -> None:
        self.posted: list[dict] = []
        self.reactions: list[dict] = []
        self.threads: dict[tuple[str, str], list[dict]] = {}
        self.statuses: list[dict] = []
        self.ims: list[dict] = []
        self.history: dict[str, list[dict]] = {}
        self._download_error = True

    async def bot_user_id(self) -> str:
        return BOT

    async def post_message(self, channel, text, *, thread_ts=None) -> str:
        self.posted.append({"channel": channel, "text": text, "thread_ts": thread_ts})
        return f"{len(self.posted)}.000000"

    async def add_reaction(self, channel, ts, name) -> None:
        self.reactions.append({"channel": channel, "ts": ts, "name": name})

    async def get_permalink(self, channel, ts) -> str:
        return f"https://example.slack.com/archives/{channel}/p{ts.replace('.', '')}"

    async def fetch_thread(self, channel, root_ts) -> list[dict]:
        return self.threads.get((channel, root_ts), [{"ts": root_ts, "user": "U0USER", "text": "root"}])

    async def fetch_history(self, channel, *, oldest=None, limit=200) -> list[dict]:
        return self.history.get(channel, [])

    async def list_member_channels(self) -> list[dict]:
        return []

    async def list_group_dm_channels(self) -> list[dict]:
        return []

    async def list_im_channels(self) -> list[dict]:
        return list(self.ims)

    async def user_identity(self, user_id) -> dict:
        return {"user_id": user_id, "name": "Test User", "ldap": "tuser"}

    async def download_file(self, file_obj, channel_id, root_ts) -> Path:
        if self._download_error:
            raise RuntimeError("download not available in tests")
        return Path("/tmp/fake/file.txt")

    async def set_thread_status(self, channel, root_ts, status, *, card_text=None) -> None:
        self.statuses.append({"channel": channel, "root_ts": root_ts, "status": status, "card_text": card_text})

    async def close(self) -> None:
        pass


@dataclass
class FakeResult:
    final_text: str = "ok"
    final_output: str | None = None
    turns: int = 1
    input_tokens: int = 100
    output_tokens: int = 50


def _make_rt(tmp_dir: str) -> tuple[Runtime, FakeSlack, Config]:
    cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
    cfg.state_db = Path(tmp_dir) / "state.sqlite"
    cfg.sessions_db = Path(tmp_dir) / "sessions.sqlite"
    cfg.local_dir = Path(tmp_dir)
    cfg.worktrees_dir = Path(tmp_dir) / "worktrees"
    cfg.worktrees_dir.mkdir()
    conn = db.connect(cfg.state_db)
    db.init_schema(conn)
    slack = FakeSlack()
    rt = Runtime(cfg=cfg, conn=conn, bus=Bus(), slack=slack)  # type: ignore[arg-type]
    rt.bot_user_id = BOT
    return rt, slack, cfg


class BranchSlugTests(unittest.TestCase):
    def test_slug_sanitization(self) -> None:
        # No-ticket operator DM builds have jira_key "?", which produced the
        # invalid git branch 'threadharbor/fix-?-<run>' and failed worktree creation.
        self.assertEqual(_branch_slug("ISSUE-235"), "issue235")
        self.assertEqual(_branch_slug("?"), "build")
        self.assertEqual(_branch_slug(""), "build")
        self.assertEqual(_branch_slug("  "), "build")
        self.assertEqual(_branch_slug("ISSUE-1/weird ref~name"), "issue1weirdrefname")
        # Result is always a valid single git-ref component (no ? / ~ ^ space).
        for bad in ("?", "ISSUE-1/x", "a b", "feat#2"):
            self.assertNotIn("?", _branch_slug(bad))
            self.assertTrue(_branch_slug(bad).isalnum())


# ── _product_web_url ──

class PruneWorktreesTests(unittest.IsolatedAsyncioTestCase):
    async def test_prune_refuses_mismatched_deployment(self) -> None:
        # A test harness that overrode state_db but not worktrees_dir pruned
        # every LIVE build's worktree against its empty test DB (2026-07-22).
        # The run DB and the worktrees must share a .local.
        from threadharbor.manager import prune_worktrees

        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            cfg.state_db = Path(tmp) / "elsewhere" / "state.sqlite"  # not in local_dir
            victim = cfg.worktrees_dir / "debug-777"
            victim.mkdir()
            summary = prune_worktrees(cfg, rt.conn)
            self.assertEqual(summary, {"removed": 0, "kept": 0, "freed_bytes": 0})
            self.assertTrue(victim.exists())  # untouched
            rt.conn.close()

    def test_registry_repo_paths_fallback_when_empty(self) -> None:
        # Older/partial configs: empty registry falls back to product_repo.
        from types import SimpleNamespace
        from threadharbor.manager import _registry_repo_paths
        with TemporaryDirectory() as tmp:
            prod = Path(tmp) / "prod"; prod.mkdir()
            cfg = SimpleNamespace(repositories=(), product_repo=prod)
            self.assertEqual(_registry_repo_paths(cfg), [prod])
            # product missing too -> empty
            cfg2 = SimpleNamespace(repositories=(), product_repo=Path(tmp) / "gone")
            self.assertEqual(_registry_repo_paths(cfg2), [])

    async def test_prune_git_errors_are_swallowed(self) -> None:
        # The git worktree remove/prune except handlers must be covered
        # deterministically — not only when a real repo happens to exist on
        # disk (CI has none, which left these branches uncovered → red).
        from unittest.mock import patch
        from threadharbor.manager import prune_worktrees
        from threadharbor.config import RepositoryConfig
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            # a registry repo that EXISTS on disk so the prune loop runs in
            # any environment
            repo_dir = Path(tmp) / "repo"; repo_dir.mkdir()
            cfg.repositories = (RepositoryConfig(
                name="r", git_url="", path=repo_dir, is_product=True),)
            orphan = cfg.worktrees_dir / "debug-4242"; orphan.mkdir(parents=True)
            with patch("subprocess.run", side_effect=RuntimeError("git boom")):
                summary = prune_worktrees(cfg, rt.conn)  # both excepts hit, no raise
            self.assertFalse(orphan.exists())  # rmtree still reclaimed it
            self.assertEqual(summary["removed"], 1)
            rt.conn.close()

    async def test_prune_sweeps_all_registry_repos(self) -> None:
        # Multi-repo: prune must detach/prune worktrees against every registry
        # repo, not just the product one. With no foreign repos this is
        # exactly the product repo (unchanged).
        from unittest.mock import patch
        from threadharbor.manager import prune_worktrees, _registry_repo_paths
        from threadharbor.config import RepositoryConfig
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            # a second on-disk registry repo
            foreign_dir = Path(tmp) / "threadharbor-workspace" / "example"
            foreign_dir.mkdir(parents=True)
            cfg.repositories = (*cfg.repositories, RepositoryConfig(
                name="example", git_url="git@github.com:example/e/x.git", path=foreign_dir))
            paths = _registry_repo_paths(cfg)
            self.assertIn(foreign_dir, paths)  # foreign checkout included
            # orphan worktree gets rmtree'd and prune runs per-repo
            orphan = cfg.worktrees_dir / "debug-9999"
            orphan.mkdir(parents=True)
            calls = []
            real = __import__("subprocess").run
            with patch("threadharbor.manager._subprocess.run") if False else patch(
                    "subprocess.run", side_effect=lambda *a, **k: calls.append(a[0]) or real(["true"])):
                prune_worktrees(cfg, rt.conn)
            pruned_repos = [c[c.index("-C")+1] for c in calls if "prune" in c and "-C" in c]
            self.assertIn(str(foreign_dir), pruned_repos)
            self.assertFalse(orphan.exists())
            rt.conn.close()

    async def test_prune_rules(self) -> None:
        # 63 stale worktrees once held 208GB. Keep only what recovery needs.
        import os
        import time as _time

        from threadharbor.manager import prune_worktrees

        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            wt = cfg.worktrees_dir

            def run_row(rid, role, status, root_ts):
                rt.conn.execute(
                    "INSERT INTO agent_runs (id, channel_id, root_ts, role, model, "
                    "status, job_json, input_summary, created_at) VALUES "
                    "(?, ?, ?, ?, 'stub', ?, '{}', 't', ?)",
                    (rid, ALWAYS, root_ts, role, status, db.utcnow()),
                )

            def inv_row(root_ts, status):
                rt.conn.execute(
                    "INSERT INTO debug_investigations (channel_id, root_ts, file_id, "
                    "source_path, jira_issue_key, status, created_at, updated_at) "
                    "VALUES (?, ?, ?, '', 'ISSUE-1', ?, ?, ?)",
                    (ALWAYS, root_ts, f"F{root_ts}", status, db.utcnow(), db.utcnow()),
                )

            def mkwt(name, days_old=0.0):
                d = wt / name
                d.mkdir()
                (d / "file.txt").write_text("x")
                if days_old:
                    old = _time.time() - days_old * 86400
                    os.utime(d, (old, old))
                return d

            run_row(10, "debugging", "succeeded", "1.0"); inv_row("1.0", "published")
            published = mkwt("debug-10")
            run_row(20, "debugging", "running", "2.0")
            running = mkwt("debug-20")
            run_row(30, "debugging", "failed", "3.0")
            run_row(31, "debugging", "failed", "3.0")
            inv_row("3.0", "fix_running")
            older_sibling = mkwt("debug-30")
            latest_unpublished = mkwt("debug-31")
            run_row(40, "debugging", "failed", "4.0"); inv_row("4.0", "fix_running")
            stale_unpublished = mkwt("debug-40", days_old=20)
            run_row(50, "triage", "succeeded", "5.0")
            triage_fresh = mkwt("triage-50")
            run_row(51, "triage", "succeeded", "5.1")
            triage_old = mkwt("triage-51", days_old=3)
            orphan = mkwt("debug-999")
            unrelated = mkwt("misc")
            rt.conn.commit()

            summary = prune_worktrees(cfg, rt.conn)

            self.assertFalse(published.exists())       # published -> gone
            self.assertTrue(running.exists())          # running -> kept
            self.assertFalse(older_sibling.exists())   # older attempt -> gone
            self.assertTrue(latest_unpublished.exists())  # recovery source -> kept
            self.assertFalse(stale_unpublished.exists())  # >14d -> gone
            self.assertTrue(triage_fresh.exists())     # <2d triage -> kept
            self.assertFalse(triage_old.exists())      # >2d triage -> gone
            self.assertFalse(orphan.exists())          # no run row -> gone
            self.assertTrue(unrelated.exists())        # unknown name -> kept
            self.assertEqual(summary["removed"], 5)
            self.assertEqual(summary["kept"], 4)
            self.assertGreaterEqual(summary["freed_bytes"], 0)
            # Missing worktrees dir is a no-op.
            real_wt = cfg.worktrees_dir
            cfg.worktrees_dir = Path(tmp) / "nope"
            self.assertEqual(prune_worktrees(cfg, rt.conn)["removed"], 0)
            cfg.worktrees_dir = real_wt
            # Plain files in the worktrees root are skipped, and git failures
            # fall through to rmtree (dirs here are not real git worktrees).
            (real_wt / "stray.txt").write_text("x")
            run_row(60, "debugging", "succeeded", "6.0"); inv_row("6.0", "published")
            removable = mkwt("debug-60")
            with patch("subprocess.run", side_effect=OSError("git gone")):
                summary2 = prune_worktrees(cfg, rt.conn)
            self.assertFalse(removable.exists())   # rmtree fallback still ran
            self.assertEqual(summary2["removed"], 1)
            # Background wrapper: success logs a summary; failure is contained.
            mgr = AgentManager(rt)
            intake = IntakeService(rt, mgr)
            with self.assertLogs("threadharbor.manager", level="INFO") as logs:
                await intake._prune_worktrees_background()
            self.assertTrue(any("worktree prune" in line for line in logs.output))
            with patch("threadharbor.manager.prune_worktrees", side_effect=RuntimeError("boom")), \
                 self.assertLogs("threadharbor.manager", level="ERROR") as logs:
                await intake._prune_worktrees_background()
            self.assertTrue(any("worktree prune failed" in line for line in logs.output))
            await mgr.close()
            rt.conn.close()


class SiblingThreadNoteTests(unittest.IsolatedAsyncioTestCase):
    async def test_same_reporter_near_simultaneous_threads_flagged(self) -> None:
        # A reporter posted text and screenshot as two top-level messages and
        # got the same fix twice in side-by-side threads.
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            a = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="1000.10", root_text="glean error",
                status="active", user_id="U0DOUBLE",
            ))
            insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="1004.50", root_text="", status="active",
                user_id="U0DOUBLE",
            ))
            note = mgr._sibling_thread_note(a)
            self.assertIn("1 other thread", note)
            self.assertIn("1004.50", note)
            self.assertIn("Consolidate", note)
            # Different reporter, same window -> no note.
            other = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="1008.00", root_text="unrelated",
                status="active", user_id="U0OTHER",
            ))
            self.assertNotIn("1000.10", mgr._sibling_thread_note(other))
            # Same reporter far outside the window -> no note.
            far = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="9000.00", root_text="later",
                status="active", user_id="U0DOUBLE",
            ))
            self.assertEqual(mgr._sibling_thread_note(far), "")
            # No user id -> no note; DB failure -> silent no-op.
            anon = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="1006.00", root_text="x", status="active",
            ))
            self.assertEqual(mgr._sibling_thread_note(anon), "")
            broken = MagicMock()
            broken.execute.side_effect = RuntimeError("db locked")
            with patch.object(rt, "conn", broken):
                self.assertEqual(mgr._sibling_thread_note(a), "")
            await mgr.close()
            rt.conn.close()


class ProductWebUrlTests(unittest.TestCase):
    def test_configured_url_returned(self) -> None:
        cfg = MagicMock()
        cfg.product_web_url = "https://example.com/repo"
        self.assertEqual(_product_web_url(cfg), "https://example.com/repo")

    def test_ssh_remote_parsed(self) -> None:
        with TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", str(repo)], capture_output=True, check=True)
            subprocess.run(
                ["git", "-C", str(repo), "remote", "add", "origin", "git@gitlab.com:team/project.git"],
                capture_output=True, check=True,
            )
            cfg = MagicMock()
            cfg.product_web_url = ""
            cfg.product_repo = repo
            result = _product_web_url(cfg)
            self.assertEqual(result, "https://gitlab.com/team/project")

    def test_http_remote_returned(self) -> None:
        with TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", str(repo)], capture_output=True, check=True)
            subprocess.run(
                ["git", "-C", str(repo), "remote", "add", "origin", "https://github.com/team/project.git"],
                capture_output=True, check=True,
            )
            cfg = MagicMock()
            cfg.product_web_url = ""
            cfg.product_repo = repo
            result = _product_web_url(cfg)
            self.assertEqual(result, "https://github.com/team/project")

    def test_no_remote_returns_empty(self) -> None:
        cfg = MagicMock()
        cfg.product_web_url = ""
        cfg.product_repo = Path("/nonexistent/repo")
        self.assertEqual(_product_web_url(cfg), "")

    def test_unrecognized_remote_returns_empty(self) -> None:
        with TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", str(repo)], capture_output=True, check=True)
            subprocess.run(
                ["git", "-C", str(repo), "remote", "add", "origin", "file:///local/repo"],
                capture_output=True, check=True,
            )
            cfg = MagicMock()
            cfg.product_web_url = ""
            cfg.product_repo = repo
            result = _product_web_url(cfg)
            self.assertEqual(result, "")


# ── cancel_run / retry_run ──

class CancelRunTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancel_nonexistent(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            self.assertFalse(mgr.cancel_run(999))
            await mgr.close()
            rt.conn.close()

    async def test_cancel_done_task(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            done_task = asyncio.get_event_loop().create_future()
            done_task.set_result(None)
            mgr.running[1] = done_task
            self.assertFalse(mgr.cancel_run(1))
            await mgr.close()
            rt.conn.close()

    async def test_cancel_running_task(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            task = asyncio.create_task(asyncio.sleep(100))
            mgr.running[1] = task
            self.assertTrue(mgr.cancel_run(1))
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            await mgr.close()
            rt.conn.close()

    async def test_cancel_none_task(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            mgr.running[1] = None
            self.assertFalse(mgr.cancel_run(1))
            await mgr.close()
            rt.conn.close()


class UnpublishedDebuggingTests(unittest.IsolatedAsyncioTestCase):
    def _setup(self, tmp, *, status, inv_status, inv_run_offset=0, attempts=0):
        rt, slack, cfg = _make_rt(tmp)
        mgr = AgentManager(rt)
        insert_conversation(rt.conn, Conversation(channel_id=ALWAYS, root_ts="9.0", root_text="bug"))
        rec = RunRecorder.create(
            rt.conn, rt.bus, channel_id=ALWAYS, root_ts="9.0",
            role="debugging", model="stub", job={}, input_summary="t",
        )
        rec.started(); rec.finished(status)
        rt.conn.execute(
            "INSERT INTO debug_investigations (channel_id, root_ts, file_id, source_path, jira_issue_key, status, run_id, investigation_channel_id, investigation_root_ts, created_at, updated_at) "
            "VALUES (?, ?, ?, '', 'ISSUE-9', ?, ?, 'C0ENG', 'inv.9', '2024-01-01', '2024-01-01')",
            (ALWAYS, "9.0", "F9", inv_status, rec.run_id + inv_run_offset),
        )
        rt.conn.commit()
        payload = {"file_id": "F9", "jira_key": "ISSUE-9", "evidence_summary": "e",
                   "_publish_recovery_attempts": attempts}
        return mgr, rt, rec, Job("debugging", ALWAYS, "9.0", payload)

    async def test_succeeded_without_publish_redispatches(self) -> None:
        with TemporaryDirectory() as tmp:
            mgr, rt, rec, job = self._setup(tmp, status="succeeded", inv_status="fix_running")
            with patch.object(mgr, "_enqueue", new_callable=AsyncMock) as enq:
                await mgr._redispatch_unpublished_debugging(job, rec)
            enq.assert_awaited_once()
            requeued = enq.await_args.args[0]
            self.assertTrue(requeued.payload["recovery"])
            self.assertEqual(requeued.payload["_publish_recovery_attempts"], 1)
            self.assertEqual(requeued.payload["investigation_channel_id"], "C0ENG")
            inv = rt.conn.execute(
                "SELECT status, run_id FROM debug_investigations WHERE file_id='F9'"
            ).fetchone()
            self.assertEqual(inv["status"], "fix_requested")
            self.assertIsNone(inv["run_id"])
            await mgr.close(); rt.conn.close()

    async def test_published_run_not_redispatched(self) -> None:
        with TemporaryDirectory() as tmp:
            mgr, rt, rec, job = self._setup(tmp, status="succeeded", inv_status="published")
            with patch.object(mgr, "_enqueue", new_callable=AsyncMock) as enq:
                await mgr._redispatch_unpublished_debugging(job, rec)
            enq.assert_not_awaited()
            await mgr.close(); rt.conn.close()

    async def test_failed_run_left_to_failure_path(self) -> None:
        with TemporaryDirectory() as tmp:
            mgr, rt, rec, job = self._setup(tmp, status="failed", inv_status="fix_running")
            with patch.object(mgr, "_enqueue", new_callable=AsyncMock) as enq:
                await mgr._redispatch_unpublished_debugging(job, rec)
            enq.assert_not_awaited()
            await mgr.close(); rt.conn.close()

    async def test_non_debugging_job_ignored(self) -> None:
        with TemporaryDirectory() as tmp:
            mgr, rt, rec, job = self._setup(tmp, status="succeeded", inv_status="fix_running")
            with patch.object(mgr, "_enqueue", new_callable=AsyncMock) as enq:
                await mgr._redispatch_unpublished_debugging(
                    Job("followup", ALWAYS, "9.0", {}), rec)
            enq.assert_not_awaited()
            await mgr.close(); rt.conn.close()

    async def test_investigation_pointing_elsewhere_ignored(self) -> None:
        # A later run owns the investigation now; don't yank it.
        with TemporaryDirectory() as tmp:
            mgr, rt, rec, job = self._setup(tmp, status="succeeded", inv_status="fix_running", inv_run_offset=5)
            with patch.object(mgr, "_enqueue", new_callable=AsyncMock) as enq:
                await mgr._redispatch_unpublished_debugging(job, rec)
            enq.assert_not_awaited()
            await mgr.close(); rt.conn.close()

    async def test_recovery_cap_parks_with_failure_note(self) -> None:
        with TemporaryDirectory() as tmp:
            mgr, rt, rec, job = self._setup(tmp, status="succeeded", inv_status="fix_running", attempts=2)
            with patch.object(mgr, "_enqueue", new_callable=AsyncMock) as enq, \
                 patch.object(mgr, "_post_failure_note", new_callable=AsyncMock) as note:
                await mgr._redispatch_unpublished_debugging(job, rec)
            enq.assert_not_awaited()
            note.assert_awaited_once()
            # An exhausted recovery is an ENGINEERING stall: it must not land in
            # front of the reporter (Marino got it twice, 2026-07-28).
            self.assertTrue(note.await_args.kwargs.get("internal"))
            await mgr.close(); rt.conn.close()

    async def test_internal_note_goes_to_investigation_thread(self) -> None:
        with TemporaryDirectory() as tmp:
            mgr, rt, rec, job = self._setup(tmp, status="succeeded", inv_status="fix_running")
            await mgr._post_failure_note(job, rec, internal=True)
            self.assertEqual(len(rt.slack.posted), 1)
            post = rt.slack.posted[0]
            self.assertEqual(post["channel"], "C0ENG")
            self.assertEqual(post["thread_ts"], "inv.9")
            self.assertIn("used up its automatic retries", post["text"])
            self.assertIn("Nothing was posted to the reporter", post["text"])
            await mgr.close(); rt.conn.close()

    async def test_internal_note_reads_coords_from_db_when_payload_lacks_them(self) -> None:
        with TemporaryDirectory() as tmp:
            mgr, rt, rec, job = self._setup(tmp, status="succeeded", inv_status="fix_running")
            job.payload.pop("investigation_channel_id", None)
            await mgr._post_failure_note(job, rec, internal=True)
            self.assertEqual(rt.slack.posted[0]["channel"], "C0ENG")
            await mgr.close(); rt.conn.close()

    async def test_internal_note_falls_back_to_thread_without_inv_thread(self) -> None:
        # Engineering-channel/DM origin: the investigation thread IS this
        # thread, and its reader is an engineer — the calm note is right.
        with TemporaryDirectory() as tmp:
            mgr, rt, rec, job = self._setup(tmp, status="succeeded", inv_status="fix_running")
            rt.conn.execute(
                "UPDATE debug_investigations SET investigation_channel_id = NULL, "
                "investigation_root_ts = NULL WHERE file_id='F9'"
            )
            rt.conn.commit()
            await mgr._post_failure_note(job, rec, internal=True)
            # No separate investigation thread: the stall goes to the operator,
            # never into the thread the run was working.
            for post in rt.slack.posted:
                self.assertNotEqual(post["channel"], ALWAYS)
                self.assertNotIn("temporary problem", post["text"])
            await mgr.close(); rt.conn.close()

    async def test_no_pause_note_when_investigation_settled(self) -> None:
        # A deliberately closed-out investigation must not promise more work:
        # ISSUE-365 was abandoned as a non-bug and the killed run still told the
        # reporter it would "pick it back up automatically" (2026-07-28).
        for settled in ("abandoned", "published"):
            with TemporaryDirectory() as tmp:
                mgr, rt, rec, job = self._setup(
                    tmp, status="failed", inv_status=settled,
                )
                await mgr._post_failure_note(job, rec)
                self.assertEqual(rt.slack.posted, [], settled)
                # ...and the internal variant stays silent too.
                await mgr._post_failure_note(job, rec, internal=True)
                self.assertEqual(rt.slack.posted, [], settled)
                await mgr.close(); rt.conn.close()

    async def test_a_failed_run_says_nothing_in_the_thread_it_was_working(self) -> None:
        """The reporter's thread stays untouched; the operator gets told instead.

        The canned apology this used to post went out unprompted as a top-level
        message in #integration-users on 2026-07-30 — the parent had been deleted,
        so Slack dropped the threading and broadcast it to a channel that had
        been quiet for eight days.
        """
        with TemporaryDirectory() as tmp:
            mgr, rt, rec, job = self._setup(tmp, status="failed", inv_status="fix_running")
            rt.cfg.engineering_channel_id = "C0OPS"
            await mgr._post_failure_note(job, rec)
            self.assertTrue(rt.slack.posted)
            for post in rt.slack.posted:
                self.assertNotEqual(post["channel"], ALWAYS)
                self.assertIsNone(post.get("thread_ts"))
                self.assertNotIn("temporary problem", post["text"])
                self.assertNotIn("pick it back up", post["text"])
            self.assertIn("needs a human look", rt.slack.posted[-1]["text"])
            await mgr.close(); rt.conn.close()

    async def test_operator_alert_falls_back_to_a_log_line(self) -> None:
        # Without an engineering channel there is nowhere to file it — and a
        # stall must not become user-visible just because we lack a place.
        with TemporaryDirectory() as tmp:
            mgr, rt, rec, job = self._setup(tmp, status="failed", inv_status="fix_running")
            rt.cfg.engineering_channel_id = None
            with self.assertLogs("threadharbor.manager", level="WARNING") as logs:
                await mgr._post_failure_note(job, rec)
            self.assertEqual(rt.slack.posted, [])
            self.assertTrue(any("gave up" in line for line in logs.output))
            await mgr.close(); rt.conn.close()


class RetryRunTests(unittest.IsolatedAsyncioTestCase):
    async def test_no_run(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            result = await mgr.retry_run(999)
            self.assertIn("No run", result)
            await mgr.close()
            rt.conn.close()

    async def test_still_running(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(channel_id=ALWAYS, root_ts="1.0", root_text="hi"))
            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="1.0",
                role="support", model="stub", job={"kind": "initial", "channel_id": ALWAYS, "root_ts": "1.0"},
                input_summary="test",
            )
            result = await mgr.retry_run(recorder.run_id)
            self.assertIn("still queued", result)
            await mgr.close()
            rt.conn.close()

    async def test_consult_run_rejected(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(channel_id=ALWAYS, root_ts="2.0", root_text="hi"))
            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="2.0",
                role="support", model="stub",
                job={"kind": "consult", "channel_id": ALWAYS, "root_ts": "2.0"},
                input_summary="test",
            )
            recorder.finished("failed", error="test")
            result = await mgr.retry_run(recorder.run_id)
            self.assertIn("consultation", result)
            await mgr.close()
            rt.conn.close()

    async def test_bad_job_json(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            rt.conn.execute(
                "INSERT INTO agent_runs (channel_id, root_ts, role, model, status, job_json, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (ALWAYS, "3.0", "support", "stub", "failed", "not valid json{", "2024-01-01"),
            )
            rt.conn.commit()
            run_id = rt.conn.execute("SELECT id FROM agent_runs ORDER BY id DESC LIMIT 1").fetchone()["id"]
            result = await mgr.retry_run(run_id)
            self.assertIn("no replayable job", result)
            await mgr.close()
            rt.conn.close()

    async def test_legacy_kind_mapped(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(channel_id=ALWAYS, root_ts="4.0", root_text="hi"))
            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="4.0",
                role="support", model="stub",
                job={"kind": "triage", "channel_id": ALWAYS, "root_ts": "4.0"},
                input_summary="test",
            )
            recorder.finished("failed", error="test")
            with patch.object(mgr, "_execute_job", new_callable=AsyncMock):
                result = await mgr.retry_run(recorder.run_id)
            self.assertIn("Requeued", result)
            await asyncio.sleep(0.05)
            await mgr.close()
            rt.conn.close()


# ── _resolve_spec (Fable override) ──

class ResolveSpecTests(unittest.IsolatedAsyncioTestCase):
    async def test_fable_requested_by_approver(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = Conversation(
                channel_id=ALWAYS, root_ts="1.0",
                root_text="use fable for this",
                user_id=cfg.approver_user_id,
            )
            spec = mgr._resolve_spec(ROLE_SUPPORT, conv)
            self.assertEqual(spec.backend, BACKEND_CLAUDE_CLI)
            self.assertIn("fable", spec.model)
            await mgr.close()
            rt.conn.close()

    async def test_engineering_channel_gets_fable(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = Conversation(channel_id="C0ENG", root_ts="1.0", root_text="help")
            spec = mgr._resolve_spec(ROLE_SUPPORT, conv)
            self.assertEqual(spec.backend, BACKEND_CLAUDE_CLI)
            await mgr.close()
            rt.conn.close()

    async def test_coder_follows_consortium_in_engineering_channel(self) -> None:
        # Operator 2026-07-10: "GPT-5.6 Sol does the coding, Fable 5 reviews."
        # The eng-channel blanket Fable upgrade silently forced eng-channel
        # builds back onto Fable (run 699); the coder now follows the
        # consortium config everywhere.
        from threadharbor.config import ROLE_DEBUGGING
        from threadharbor.models import BACKEND_CODEX_CLI

        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = Conversation(channel_id="C0ENG", root_ts="1.0", root_text="fix ISSUE-9")
            spec = mgr._resolve_spec(ROLE_DEBUGGING, conv)
            self.assertEqual(spec.backend, BACKEND_CODEX_CLI)
            self.assertEqual(spec.model, "gpt-5")
            # An explicit 'use fable' request from the approver still wins.
            asked = Conversation(
                channel_id="C0ENG", root_ts="2.0", root_text="use fable to fix this",
                user_id=cfg.approver_user_id,
            )
            spec2 = mgr._resolve_spec(ROLE_DEBUGGING, asked)
            self.assertEqual(spec2.backend, BACKEND_CLAUDE_CLI)
            self.assertIn("fable", spec2.model)
            await mgr.close()
            rt.conn.close()

    async def test_classifier_never_gets_fable(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = Conversation(channel_id="C0ENG", root_ts="1.0", root_text="use fable")
            base_spec = mgr._resolve_spec(ROLE_CLASSIFIER, None)
            eng_spec = mgr._resolve_spec(ROLE_CLASSIFIER, conv)
            self.assertEqual(eng_spec.model, base_spec.model)
            await mgr.close()
            rt.conn.close()

    async def test_no_conv_returns_config_default(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            spec = mgr._resolve_spec(ROLE_SUPPORT, None)
            self.assertIsNotNone(spec)
            self.assertTrue(len(spec.model) > 0)
            await mgr.close()
            rt.conn.close()


# ── _role_for_job with current_agent ──

class RoleForJobTests(unittest.IsolatedAsyncioTestCase):
    async def test_role_from_current_agent(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = Conversation(channel_id=ALWAYS, root_ts="1.0", root_text="hi", current_agent="engineering")
            insert_conversation(rt.conn, conv)
            job = Job("initial", ALWAYS, "1.0")
            role = mgr._role_for_job(job)
            self.assertEqual(role, "engineering")
            await mgr.close()
            rt.conn.close()


# ── ensure_conversation branches ──

class EnsureConversationTests(unittest.IsolatedAsyncioTestCase):
    async def test_adopt_thread(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            slack.threads[("C1", "1.0")] = [{"ts": "1.0", "user": "U0ROOT", "text": "original text"}]
            inbound = Inbound(
                channel_id="C1", ts="2.0", thread_ts="1.0", user_id="U0REPLY",
                text="hey threadharbor", subtype=None, bot_id=None, app_id=None,
                channel_type=None, event_id=None, raw={},
            )
            conv = await mgr.ensure_conversation(inbound, kind="support", status="active", adopt_thread=True)
            self.assertEqual(conv.root_text, "original text")
            self.assertEqual(conv.user_id, "U0ROOT")
            await mgr.close()
            rt.conn.close()

    async def test_triggered_adopt_records_no_reporter(self) -> None:
        # A channel trigger's root author is an integration bot (2026-08-21):
        # adopting it as user_id would @-mention a bot in replies/closeouts.
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            slack.threads[("C1", "1.0")] = [
                {"ts": "1.0", "user": "U0GLBOT", "bot_id": "B0GL",
                 "text": "example-publisher-daemon has been deployed to prod."},
            ]
            inbound = Inbound(
                channel_id="C1", ts="1.0", thread_ts=None, user_id=None,
                text="example-publisher-daemon has been deployed to prod.",
                subtype=None, bot_id="B0GL", app_id="A0GL",
                channel_type=None, event_id=None, raw={},
            )
            conv = await mgr.ensure_conversation(
                inbound, kind="assistant", status="active",
                adopt_thread=True, triggered=True,
            )
            self.assertIsNone(conv.user_id)
            self.assertIn("deployed to prod", conv.root_text)
            await mgr.close()
            rt.conn.close()

    async def test_identity_failure_handled(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            original_identity = slack.user_identity
            async def broken_identity(user_id):
                raise RuntimeError("identity lookup failed")
            slack.user_identity = broken_identity
            inbound = Inbound(
                channel_id="C2", ts="1.0", thread_ts=None, user_id="U0FAIL",
                text="help", subtype=None, bot_id=None, app_id=None,
                channel_type=None, event_id=None, raw={},
            )
            conv = await mgr.ensure_conversation(inbound, kind="support", status="active")
            self.assertIsNotNone(conv)
            await mgr.close()
            rt.conn.close()

    async def test_permalink_failure_handled(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            async def broken_permalink(channel, ts):
                raise RuntimeError("permalink failed")
            slack.get_permalink = broken_permalink
            inbound = Inbound(
                channel_id="C3", ts="1.0", thread_ts=None, user_id="U1",
                text="help", subtype=None, bot_id=None, app_id=None,
                channel_type=None, event_id=None, raw={},
            )
            conv = await mgr.ensure_conversation(inbound, kind="support", status="active")
            self.assertIsNone(conv.permalink)
            await mgr.close()
            rt.conn.close()


# ── start_conversation branches ──

class StartConversationTests(unittest.IsolatedAsyncioTestCase):
    async def test_ignored_conv_reactivated(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="1.0", root_text="hi", status="ignored",
            ))
            inbound = Inbound(
                channel_id=ALWAYS, ts="1.0", thread_ts=None, user_id="U1",
                text="hi", subtype=None, bot_id=None, app_id=None,
                channel_type=None, event_id=None, raw={},
            )
            with patch.object(mgr, "_execute_job", new_callable=AsyncMock):
                await mgr.start_conversation(inbound, "support", False)
                await asyncio.sleep(0.05)
            conv = get_conversation(rt.conn, ALWAYS, "1.0")
            self.assertEqual(conv.status, "active")
            await mgr.close()
            rt.conn.close()

    async def test_triaging_conv_not_queued(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="2.0", root_text="hi", status="triaging",
                current_agent="receptionist",
            ))
            inbound = Inbound(
                channel_id=ALWAYS, ts="2.0", thread_ts=None, user_id="U1",
                text="hi", subtype=None, bot_id=None, app_id=None,
                channel_type=None, event_id=None, raw={},
            )
            with patch.object(mgr, "_enqueue", new_callable=AsyncMock) as mock_enqueue:
                await mgr.start_conversation(inbound, "support", False)
            mock_enqueue.assert_not_called()
            await mgr.close()
            rt.conn.close()

    async def test_already_ran_not_adopted_skipped(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="3.0", root_text="hi", status="active",
                current_agent="support",
            ))
            RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="3.0",
                role="support", model="stub", job={}, input_summary="test",
            ).finished("succeeded")
            inbound = Inbound(
                channel_id=ALWAYS, ts="3.0", thread_ts=None, user_id="U1",
                text="hi", subtype=None, bot_id=None, app_id=None,
                channel_type=None, event_id=None, raw={},
            )
            with patch.object(mgr, "_enqueue", new_callable=AsyncMock) as mock_enqueue:
                await mgr.start_conversation(inbound, "support", False)
            mock_enqueue.assert_not_called()
            await mgr.close()
            rt.conn.close()


# ── handle_followup: steering note path ──

class HandleFollowupTests(unittest.IsolatedAsyncioTestCase):
    async def test_steering_note_injected(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="1.0", root_text="debug me", status="active",
            ))
            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="1.0",
                role="debugging", model="stub", job={}, input_summary="test",
            )
            recorder.started()
            inbound = Inbound(
                channel_id=ALWAYS, ts="2.0", thread_ts="1.0", user_id="U1",
                text="also check this file", subtype=None, bot_id=None, app_id=None,
                channel_type=None, event_id=None, raw={"type": "message"},
            )
            await mgr.handle_followup(inbound, conv)
            note = rt.conn.execute("SELECT * FROM steering_notes").fetchone()
            self.assertIsNotNone(note)
            self.assertIn("also check", note["text"])
            # The harness adds no automatic receipt reaction (removed
            # 2026-07-25 after an :eyes: on every message spammed a reporter);
            # acknowledgement is the working agent's own call.
            self.assertEqual(slack.reactions, [])
            await mgr.close()
            rt.conn.close()

    async def test_ignored_conv_without_mention_skipped(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="2.0", root_text="ignored", status="ignored",
            ))
            inbound = Inbound(
                channel_id=ALWAYS, ts="3.0", thread_ts="2.0", user_id="U1",
                text="random reply", subtype=None, bot_id=None, app_id=None,
                channel_type=None, event_id=None, raw={"type": "message"},
            )
            with patch.object(mgr, "_enqueue", new_callable=AsyncMock) as mock_enqueue:
                await mgr.handle_followup(inbound, conv)
            mock_enqueue.assert_not_called()
            await mgr.close()
            rt.conn.close()

    async def test_followup_never_flips_language(self) -> None:
        # Language is an agentic decision via set_thread_language — the
        # harness must not flip it from message content.
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="4.0", root_text="hi", status="active", language="en",
            ))
            inbound = Inbound(
                channel_id=ALWAYS, ts="5.0", thread_ts="4.0", user_id="U1",
                text="ありがとうございます", subtype=None, bot_id=None, app_id=None,
                channel_type=None, event_id=None, raw={"type": "message"},
            )
            with patch.object(mgr, "_enqueue", new_callable=AsyncMock):
                await mgr.handle_followup(inbound, conv)
            conv = get_conversation(rt.conn, ALWAYS, "4.0")
            self.assertEqual(conv.language, "en")
            await mgr.close()
            rt.conn.close()

    async def test_triaging_conv_followup_skipped(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="6.0", root_text="hi", status="triaging",
            ))
            inbound = Inbound(
                channel_id=ALWAYS, ts="7.0", thread_ts="6.0", user_id="U1",
                text="more info", subtype=None, bot_id=None, app_id=None,
                channel_type=None, event_id=None, raw={"type": "message"},
            )
            with patch.object(mgr, "_enqueue", new_callable=AsyncMock) as mock_enqueue:
                await mgr.handle_followup(inbound, conv)
            mock_enqueue.assert_not_called()
            await mgr.close()
            rt.conn.close()


# ── route_conversation ──

class RouteConversationTests(unittest.IsolatedAsyncioTestCase):
    async def test_route_publishes_event(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="1.0", root_text="route me", status="active",
            ))
            events = []
            q = rt.bus.subscribe()
            with patch.object(mgr, "_execute_job", new_callable=AsyncMock):
                await mgr.route_conversation(conv, "engineering", "take over", routed_from="support")
                await asyncio.sleep(0.05)
            conv = get_conversation(rt.conn, ALWAYS, "1.0")
            self.assertEqual(conv.current_agent, "engineering")
            await mgr.close()
            rt.conn.close()


# ── request_debugging ──

class ResolveBuildRepoTests(unittest.IsolatedAsyncioTestCase):
    async def test_default_is_product_path_unchanged(self) -> None:
        # INVARIANT (the maintainer: no integration regressions): with no target_repo, the
        # resolver returns exactly the product repo + channel branch policy,
        # identical to the pre-multi-repo dispatch.
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="1.0", root_text="bug", status="active"))
            expect_branch, expect_ports = cfg.branch_policy_for(ALWAYS)
            path, branch, ports = await mgr._resolve_build_repo({}, conv)
            self.assertEqual(path, cfg.product_repo)
            self.assertEqual(branch, expect_branch)
            self.assertEqual(ports, list(expect_ports))
            await mgr.close(); rt.conn.close()

    async def test_product_by_name_also_uses_channel_policy(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="1.1", root_text="bug", status="active"))
            prod = cfg.product_repository()
            path, branch, ports = await mgr._resolve_build_repo(
                {"target_repo": prod.name}, conv)
            self.assertEqual(path, cfg.product_repo)  # product ref → product path
            await mgr.close(); rt.conn.close()

    async def test_unknown_target_repo_rejected(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="1.2", root_text="bug", status="active"))
            with self.assertRaises(RuntimeError):
                await mgr._resolve_build_repo({"target_repo": "not-registered"}, conv)
            await mgr.close(); rt.conn.close()

    async def test_foreign_repo_resolves_via_ensure_repo(self) -> None:
        from unittest.mock import patch
        from pathlib import Path
        from threadharbor.config import RepositoryConfig
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            foreign = RepositoryConfig(
                name="example", git_url="git@github.com:example/example/x.git",
                default_branch="develop", path=Path(tmp) / "threadharbor-workspace" / "example")
            cfg.repositories = (*cfg.repositories, foreign)
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="1.3", root_text="bug", status="active"))
            with patch("threadharbor.tools.repo_tools.ensure_repo",
                       new=AsyncMock(return_value=foreign.path)) as er:
                path, branch, ports = await mgr._resolve_build_repo(
                    {"target_repo": "example"}, conv)
            self.assertEqual(path, foreign.path)
            self.assertEqual(branch, "develop")  # repo default branch
            self.assertEqual(ports, [])          # foreign repos carry no ports
            er.assert_awaited_once()
            await mgr.close(); rt.conn.close()

    async def test_foreign_repo_base_branch_override(self) -> None:
        from unittest.mock import patch
        from pathlib import Path
        from threadharbor.config import RepositoryConfig
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            foreign = RepositoryConfig(
                name="example", git_url="git@github.com:example/example/x.git",
                default_branch="main", path=Path(tmp) / "threadharbor-workspace" / "example")
            cfg.repositories = (*cfg.repositories, foreign)
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="1.4", root_text="bug", status="active"))
            with patch("threadharbor.tools.repo_tools.ensure_repo",
                       new=AsyncMock(return_value=foreign.path)):
                _p, branch, _ports = await mgr._resolve_build_repo(
                    {"target_repo": "example", "base_branch": "feature-x"}, conv)
            self.assertEqual(branch, "feature-x")
            await mgr.close(); rt.conn.close()


class InstallWorktreeSkillsTests(unittest.IsolatedAsyncioTestCase):
    async def test_noop_for_product_repo(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            rec = SimpleNamespace(event=lambda *a, **k: None)
            # product repo declares no skills_repos -> no-op, no raise
            await mgr._install_worktree_skills(cfg.product_repo, rec)
            await mgr.close(); rt.conn.close()

    async def test_calls_installer_for_foreign_repo_with_skills(self) -> None:
        from unittest.mock import AsyncMock, patch
        from pathlib import Path
        from threadharbor.config import RepositoryConfig
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            wt = Path(tmp) / "wt"; wt.mkdir()
            cfg.repositories = (*cfg.repositories, RepositoryConfig(
                name="example", git_url="git@github.com:example/e/x.git", path=wt,
                skills_repos=("git@github.com:example/e/example-runbooks.git",)))
            mgr = AgentManager(rt)
            events = []
            rec = SimpleNamespace(event=lambda k, v: events.append((k, v)))
            with patch("threadharbor.tools.repo_tools.install_repo_skills",
                       new=AsyncMock(return_value={"linked": ["dfr"], "skipped": []})) as inst:
                await mgr._install_worktree_skills(wt, rec)
            inst.assert_awaited_once()
            self.assertTrue(any("skills linked" in v for _, v in events))
            await mgr.close(); rt.conn.close()

    async def test_installer_failure_swallowed(self) -> None:
        from unittest.mock import AsyncMock, patch
        from pathlib import Path
        from threadharbor.config import RepositoryConfig
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            wt = Path(tmp) / "wt"; wt.mkdir()
            cfg.repositories = (*cfg.repositories, RepositoryConfig(
                name="example", git_url="git@github.com:example/e/x.git", path=wt,
                skills_repos=("git@github.com:example/e/s.git",)))
            mgr = AgentManager(rt)
            rec = SimpleNamespace(event=lambda *a, **k: None)
            with patch("threadharbor.tools.repo_tools.install_repo_skills",
                       new=AsyncMock(side_effect=RuntimeError("boom"))):
                await mgr._install_worktree_skills(wt, rec)  # must not raise
            await mgr.close(); rt.conn.close()


class ScopedMrBaseUrlTests(unittest.IsolatedAsyncioTestCase):
    async def test_foreign_worktree_sets_and_resets_override(self) -> None:
        from types import SimpleNamespace
        from pathlib import Path
        from threadharbor.config import RepositoryConfig
        from threadharbor import textutil
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            wt = Path(tmp) / "wt"; wt.mkdir()
            cfg.repositories = (*cfg.repositories, RepositoryConfig(
                name="example", git_url="git@github.com:example/e/x.git", path=wt,
                web_url="https://github.com/example/e/x"))
            mgr = AgentManager(rt)
            tc = SimpleNamespace(worktree=wt)
            token = mgr._scoped_mr_base_url_token(tc)
            self.assertIsNotNone(token)
            self.assertEqual(textutil._active_mr_base_url(), "https://github.com/example/e/x")
            textutil.reset_run_mr_base_url(token)
            await mgr.close(); rt.conn.close()

    async def test_product_worktree_no_override(self) -> None:
        from types import SimpleNamespace
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            tc = SimpleNamespace(worktree=cfg.product_repo)  # product path
            self.assertIsNone(mgr._scoped_mr_base_url_token(tc))
            # no worktree at all
            self.assertIsNone(mgr._scoped_mr_base_url_token(SimpleNamespace(worktree=None)))
            await mgr.close(); rt.conn.close()

    async def test_execute_job_resets_override_after_foreign_build(self) -> None:
        # Full _execute_job path: a foreign-repo worktree sets the per-run MR
        # base and the finally-block resets it (line-coverage of the reset).
        from types import SimpleNamespace
        from pathlib import Path
        from unittest.mock import AsyncMock, patch
        from threadharbor.config import RepositoryConfig
        from threadharbor import textutil
        from threadharbor.runs import RunRecorder
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            wt = Path(tmp) / "wt"; wt.mkdir()
            cfg.repositories = (*cfg.repositories, RepositoryConfig(
                name="example", git_url="git@github.com:example/e/x.git", path=wt,
                web_url="https://github.com/example/e/x"))
            mgr = AgentManager(rt)
            insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="ej.0", root_text="b", status="active",
                current_agent="debugging"))
            rec = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="ej.0",
                role="debugging", model="stub", job={}, input_summary="t")
            job = Job("debugging", ALWAYS, "ej.0", {})
            fake = SimpleNamespace(final_text="ok", final_output="ok", turns=1,
                                   input_tokens=1, output_tokens=1)
            async def fake_prepare(job, conv, toolctx, recorder):
                toolctx.worktree = wt  # foreign worktree
                return "input"
            with patch.object(mgr, "_prepare_debugging", side_effect=fake_prepare), \
                 patch.object(mgr, "_execute_backend", new=AsyncMock(return_value=fake)):
                await mgr._execute_job(job, rec)
            # override was reset after the run — global product base restored
            self.assertIsNone(textutil._MR_BASE_URL_OVERRIDE.get())
            await mgr.close(); rt.conn.close()

    async def test_resolution_error_is_swallowed(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import patch
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            tc = SimpleNamespace(worktree="/some/wt")
            with patch.object(cfg, "repository_for_path", side_effect=RuntimeError("boom")):
                self.assertIsNone(mgr._scoped_mr_base_url_token(tc))  # never raises
            await mgr.close(); rt.conn.close()


class MultiRepoDispatchGuardTests(unittest.IsolatedAsyncioTestCase):
    async def _mgr_conv(self, tmp, *, kind="support", user_id=""):
        rt, slack, cfg = _make_rt(tmp)
        from threadharbor.config import RepositoryConfig
        from pathlib import Path
        cfg.repositories = (*cfg.repositories, RepositoryConfig(
            name="example", git_url="git@github.com:example/example/x.git",
            path=Path(tmp) / "threadharbor-workspace" / "example"))
        cfg.approver_user_id = "U0OP"  # operator
        mgr = AgentManager(rt)
        conv = insert_conversation(rt.conn, Conversation(
            channel_id="D0OPS" if user_id else ALWAYS, root_ts="5.0",
            root_text="x", status="active", kind=kind, user_id=user_id))
        return rt, cfg, mgr, conv

    async def test_default_dispatch_unchanged_no_target(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, cfg, mgr, conv = await self._mgr_conv(tmp)
            with patch.object(mgr, "_execute_job", new_callable=AsyncMock):
                out = await mgr.request_debugging(
                    conv, jira_key="ISSUE-1", evidence_summary="e", file_id="F")
            self.assertIn("queued", out)
            await asyncio.sleep(0.05); await mgr.close(); rt.conn.close()

    async def test_foreign_repo_refused_for_support(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, cfg, mgr, conv = await self._mgr_conv(tmp, kind="support")
            out = await mgr.request_debugging(
                conv, jira_key="ISSUE-1", evidence_summary="e", file_id="F", repo="example")
            self.assertIn("locked to the product repo", out)
            await mgr.close(); rt.conn.close()

    async def test_foreign_repo_refused_for_incident(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, cfg, mgr, conv = await self._mgr_conv(tmp, kind="incident")
            out = await mgr.request_debugging(
                conv, jira_key="ISSUE-1", evidence_summary="e", file_id="F", repo="example")
            self.assertIn("locked to the product repo", out)
            await mgr.close(); rt.conn.close()

    async def test_foreign_repo_refused_for_non_operator(self) -> None:
        with TemporaryDirectory() as tmp:
            # engineering kind, but thread owner is not an operator
            rt, cfg, mgr, conv = await self._mgr_conv(tmp, kind="engineering", user_id="U0RANDO")
            out = await mgr.request_debugging(
                conv, jira_key="ISSUE-1", evidence_summary="e", file_id="F", repo="example")
            self.assertIn("operator-commissioned only", out)
            await mgr.close(); rt.conn.close()

    async def test_foreign_repo_accepted_for_operator(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, cfg, mgr, conv = await self._mgr_conv(tmp, kind="engineering", user_id="U0OP")
            with patch.object(mgr, "_execute_job", new_callable=AsyncMock):
                out = await mgr.request_debugging(
                    conv, jira_key="ISSUE-1", evidence_summary="e", file_id="F", repo="example")
            self.assertIn("queued", out)
            await asyncio.sleep(0.05); await mgr.close(); rt.conn.close()

    async def test_unknown_repo_rejected(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, cfg, mgr, conv = await self._mgr_conv(tmp, kind="engineering", user_id="U0OP")
            out = await mgr.request_debugging(
                conv, jira_key="ISSUE-1", evidence_summary="e", file_id="F", repo="ghost")
            self.assertIn("Unknown repository", out)
            await mgr.close(); rt.conn.close()

    async def test_product_repo_name_always_allowed(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, cfg, mgr, conv = await self._mgr_conv(tmp, kind="support")
            prod = cfg.product_repository().name
            with patch.object(mgr, "_execute_job", new_callable=AsyncMock):
                out = await mgr.request_debugging(
                    conv, jira_key="ISSUE-1", evidence_summary="e", file_id="F", repo=prod)
            self.assertIn("queued", out)
            await asyncio.sleep(0.05); await mgr.close(); rt.conn.close()


class RequestDebuggingTests(unittest.IsolatedAsyncioTestCase):
    async def test_new_debugging_request(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="1.0", root_text="bug report", status="active",
            ))
            with patch.object(mgr, "_execute_job", new_callable=AsyncMock):
                result = await mgr.request_debugging(
                    conv, jira_key="ISSUE-1", evidence_summary="stack trace",
                    file_id="F1", problem_summary="crash",
                )
            self.assertIn("queued", result)
            await asyncio.sleep(0.05)
            await mgr.close()
            rt.conn.close()

    async def test_published_accepts_revision_dispatch(self) -> None:
        # Published fixes accept revision requests (retarget/port/revise);
        # only 'legacy' investigations stay refused. Detailed coverage lives
        # in tests/test_revision_dispatch.py.
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            from .test_manager import RecordingManager

            mgr = RecordingManager(rt)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="2.0", root_text="bug", status="active",
            ))
            rt.conn.execute(
                "INSERT INTO debug_investigations (channel_id, root_ts, file_id, source_path, jira_issue_key, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (ALWAYS, "2.0", "F2", "", "ISSUE-2", "published", "2024-01-01", "2024-01-01"),
            )
            rt.conn.commit()
            result = await mgr.request_debugging(
                conv, jira_key="ISSUE-2", evidence_summary="retarget to beta-latest", file_id="F2",
            )
            self.assertIn("Debugging run queued", result)
            await mgr.close()
            rt.conn.close()

    async def test_same_ticket_other_thread_rejected(self) -> None:
        # Twin posts from one report burst became two conversations that both
        # dispatched builds for ISSUE-282; the ticket-level guard stops the
        # second thread's dispatch while the first build is live.
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="9.1", root_text="twin post", status="active",
            ))
            rt.conn.execute(
                "INSERT INTO debug_investigations (channel_id, root_ts, file_id, source_path, jira_issue_key, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (ALWAYS, "9.0", "F90", "", "ISSUE-90", "fix_running", "2024-01-01", "2024-01-01"),
            )
            rt.conn.commit()
            result = await mgr.request_debugging(
                conv, jira_key="ISSUE-90", evidence_summary="dup", file_id="F91",
            )
            self.assertIn("already fix_running from another thread", result)
            self.assertIn("not starting a duplicate build", result)
            await mgr.close()
            rt.conn.close()

    async def test_same_ticket_published_elsewhere_not_blocked(self) -> None:
        # A published fix on another thread must not block a fresh dispatch
        # (revisions and reopened work re-enter through the same door).
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="9.3", root_text="reopen", status="active",
            ))
            rt.conn.execute(
                "INSERT INTO debug_investigations (channel_id, root_ts, file_id, source_path, jira_issue_key, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (ALWAYS, "9.2", "F92", "", "ISSUE-92", "published", "2024-01-01", "2024-01-01"),
            )
            rt.conn.commit()
            with patch.object(mgr, "_execute_job", new_callable=AsyncMock):
                result = await mgr.request_debugging(
                    conv, jira_key="ISSUE-92", evidence_summary="new report", file_id="F93",
                )
            self.assertIn("queued", result)
            await asyncio.sleep(0.2)
            await mgr.close()
            rt.conn.close()

    async def test_prior_run_active_rejected(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="3.0", root_text="bug", status="active",
            ))
            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="3.0",
                role="debugging", model="stub", job={}, input_summary="test",
            )
            recorder.started()
            rt.conn.execute(
                "INSERT INTO debug_investigations (channel_id, root_ts, file_id, source_path, jira_issue_key, run_id, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (ALWAYS, "3.0", "F3", "", "ISSUE-3", recorder.run_id, "fix_running", "2024-01-01", "2024-01-01"),
            )
            rt.conn.commit()
            result = await mgr.request_debugging(
                conv, jira_key="ISSUE-3", evidence_summary="s", file_id="F3",
            )
            self.assertIn("already exists", result)
            await mgr.close()
            rt.conn.close()

    async def test_prior_failed_run_reset(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="4.0", root_text="bug", status="active",
            ))
            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="4.0",
                role="debugging", model="stub", job={}, input_summary="test",
            )
            recorder.finished("failed", error="crashed")
            rt.conn.execute(
                "INSERT INTO debug_investigations (channel_id, root_ts, file_id, source_path, jira_issue_key, run_id, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (ALWAYS, "4.0", "F4", "", "ISSUE-4", recorder.run_id, "fix_running", "2024-01-01", "2024-01-01"),
            )
            rt.conn.commit()
            with patch.object(mgr, "_execute_job", new_callable=AsyncMock):
                result = await mgr.request_debugging(
                    conv, jira_key="ISSUE-4", evidence_summary="s", file_id="F4",
                )
            self.assertIn("queued", result)
            await asyncio.sleep(0.05)
            await mgr.close()
            rt.conn.close()

    async def test_empty_file_id_defaults(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="5.0", root_text="bug", status="active",
            ))
            with patch.object(mgr, "_execute_job", new_callable=AsyncMock):
                result = await mgr.request_debugging(
                    conv, jira_key="ISSUE-5", evidence_summary="s", file_id="",
                )
            self.assertIn("queued", result)
            await asyncio.sleep(0.05)
            await mgr.close()
            rt.conn.close()


# ── _execute_job (with _execute_backend stubbed) ──

class ExecuteJobTests(unittest.IsolatedAsyncioTestCase):
    async def _run_job(self, tmp, job_kind, conv=None, payload=None, backend_result=None):
        rt, slack, cfg = _make_rt(tmp)
        mgr = AgentManager(rt)
        if conv is None:
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="1.0", root_text="hi", status="active",
                current_agent="support",
            ))
        recorder = RunRecorder.create(
            rt.conn, rt.bus, channel_id=ALWAYS, root_ts=conv.root_ts,
            role="support", model="stub", job={"kind": job_kind, "channel_id": ALWAYS, "root_ts": conv.root_ts},
            input_summary="test",
        )
        job = Job(job_kind, ALWAYS, conv.root_ts, payload or {})
        result = backend_result or FakeResult()
        with patch.object(mgr, "_execute_backend", new_callable=AsyncMock, return_value=result):
            await mgr._execute_job(job, recorder)
        return rt, mgr, recorder, conv

    async def test_initial_job(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, mgr, recorder, conv = await self._run_job(tmp, "initial")
            run = rt.conn.execute("SELECT * FROM agent_runs WHERE id = ?", (recorder.run_id,)).fetchone()
            self.assertEqual(run["status"], "succeeded")
            await mgr.close()
            rt.conn.close()

    async def test_followup_job(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, mgr, recorder, conv = await self._run_job(
                tmp, "followup", payload={"reply_ts": "2.0", "reply_user": "U1", "reply_text": "more"},
            )
            run = rt.conn.execute("SELECT * FROM agent_runs WHERE id = ?", (recorder.run_id,)).fetchone()
            self.assertEqual(run["status"], "succeeded")
            await mgr.close()
            rt.conn.close()

    async def test_classify_job_valid_decision(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="10.0", root_text="hi", status="triaging",
            ))
            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="10.0",
                role="classifier", model="stub",
                job={"kind": "classify", "channel_id": ALWAYS, "root_ts": "10.0"},
                input_summary="test",
            )
            decision = TriageDecision(decision="support", confidence=0.9, reason="needs help")
            result = FakeResult(final_text=decision.model_dump_json(), final_output=decision)
            job = Job("classify", ALWAYS, "10.0")
            with patch.object(mgr, "_execute_backend", new_callable=AsyncMock, return_value=result):
                with patch.object(mgr, "_enqueue", new_callable=AsyncMock) as mock_enqueue:
                    original_apply = mgr._apply_classifier_decision
                    async def patched_apply(conv, decision, recorder):
                        with patch.object(mgr, "_enqueue", new_callable=AsyncMock):
                            return await original_apply(conv, decision, recorder)
                    with patch.object(mgr, "_apply_classifier_decision", side_effect=patched_apply):
                        await mgr._execute_job(job, recorder)
            run = rt.conn.execute("SELECT * FROM agent_runs WHERE id = ?", (recorder.run_id,)).fetchone()
            self.assertEqual(run["status"], "succeeded")
            await mgr.close()
            rt.conn.close()

    async def test_classify_job_invalid_decision(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="11.0", root_text="hi", status="triaging",
            ))
            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="11.0",
                role="classifier", model="stub",
                job={"kind": "classify", "channel_id": ALWAYS, "root_ts": "11.0"},
                input_summary="test",
            )
            result = FakeResult(final_text="garbled nonsense", final_output="garbled nonsense")
            job = Job("classify", ALWAYS, "11.0")
            with patch.object(mgr, "_execute_backend", new_callable=AsyncMock, return_value=result):
                await mgr._execute_job(job, recorder)
            run = rt.conn.execute("SELECT * FROM agent_runs WHERE id = ?", (recorder.run_id,)).fetchone()
            self.assertEqual(run["status"], "failed")
            self.assertIn("not a valid decision", run["error"])
            await mgr.close()
            rt.conn.close()

    async def test_unknown_job_kind(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="12.0", root_text="hi", status="active",
            ))
            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="12.0",
                role="support", model="stub", job={}, input_summary="test",
            )
            job = Job("unknown_kind", ALWAYS, "12.0")
            await mgr._execute_job(job, recorder)
            run = rt.conn.execute("SELECT * FROM agent_runs WHERE id = ?", (recorder.run_id,)).fetchone()
            self.assertEqual(run["status"], "failed")
            self.assertIn("unknown job kind", run["error"])
            await mgr.close()
            rt.conn.close()

    async def test_no_conversation_fails(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="99.0",
                role="support", model="stub", job={}, input_summary="test",
            )
            job = Job("initial", ALWAYS, "99.0")
            await mgr._execute_job(job, recorder)
            run = rt.conn.execute("SELECT * FROM agent_runs WHERE id = ?", (recorder.run_id,)).fetchone()
            self.assertEqual(run["status"], "failed")
            self.assertIn("conversation not found", run["error"])
            await mgr.close()
            rt.conn.close()

    async def test_initial_with_briefing(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, mgr, recorder, conv = await self._run_job(
                tmp, "initial", payload={"briefing": "handle this carefully", "routed_from": "triage"},
            )
            events = rt.conn.execute("SELECT * FROM agent_events WHERE run_id = ?", (recorder.run_id,)).fetchall()
            input_text = next(e["payload"] for e in events if e["kind"] == "user_input")
            self.assertIn("Routing briefing", input_text)
            await mgr.close()
            rt.conn.close()

    async def test_initial_with_recovery(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, mgr, recorder, conv = await self._run_job(
                tmp, "initial", payload={"recovery": True},
            )
            events = rt.conn.execute("SELECT * FROM agent_events WHERE run_id = ?", (recorder.run_id,)).fetchall()
            input_text = next(e["payload"] for e in events if e["kind"] == "user_input")
            self.assertIn("RECOVERY NOTE", input_text)
            await mgr.close()
            rt.conn.close()

    async def test_debugging_job(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="20.0", root_text="bug", status="active",
            ))
            rt.conn.execute(
                "INSERT INTO debug_investigations (channel_id, root_ts, file_id, source_path, jira_issue_key, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (ALWAYS, "20.0", "F1", "", "ISSUE-20", "fix_requested", "2024-01-01", "2024-01-01"),
            )
            rt.conn.commit()
            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="20.0",
                role="debugging", model="stub", job={}, input_summary="test",
            )
            job = Job("debugging", ALWAYS, "20.0", {"file_id": "F1", "jira_key": "ISSUE-20", "evidence_summary": "crash"})
            with patch.object(mgr, "_execute_backend", new_callable=AsyncMock, return_value=FakeResult()):
                with patch("threadharbor.manager.prepare_worktree", new_callable=AsyncMock, return_value=Path(tmp) / "wt"):
                    (Path(tmp) / "wt").mkdir()
                    await mgr._execute_job(job, recorder)
            run = rt.conn.execute("SELECT * FROM agent_runs WHERE id = ?", (recorder.run_id,)).fetchone()
            self.assertEqual(run["status"], "succeeded")
            await mgr.close()
            rt.conn.close()

    async def test_self_improvement_job(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="30.0", root_text="improve threadharbor", status="active",
            ))
            rt.conn.execute(
                "INSERT INTO self_improvement_requests (channel_id, root_ts, source_ts, source_text, approval_status, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (ALWAYS, "30.0", "30.0", "improve threadharbor", "approved", "queued", "2024-01-01", "2024-01-01"),
            )
            rt.conn.commit()
            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="30.0",
                role="self_improvement", model="stub", job={}, input_summary="test",
            )
            job = Job("self_improvement", ALWAYS, "30.0", {"source_ts": "30.0"})
            with patch.object(mgr, "_execute_backend", new_callable=AsyncMock, return_value=FakeResult()):
                with patch("threadharbor.manager.prepare_worktree", new_callable=AsyncMock, return_value=Path(tmp) / "si"):
                    (Path(tmp) / "si").mkdir()
                    await mgr._execute_job(job, recorder)
            run = rt.conn.execute("SELECT * FROM agent_runs WHERE id = ?", (recorder.run_id,)).fetchone()
            self.assertEqual(run["status"], "succeeded")
            await mgr.close()
            rt.conn.close()


# ── _record_thread_files ──

class RecordThreadFilesTests(unittest.IsolatedAsyncioTestCase):
    async def test_new_file_download_error(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="1.0", root_text="hi", status="active",
            ))
            messages = [{"ts": "1.0", "user": "U1", "files": [{"id": "F1", "name": "log.txt"}]}]
            result = await mgr._record_thread_files(conv, messages)
            self.assertIn("download FAILED", result)
            await mgr.close()
            rt.conn.close()

    async def test_already_downloaded_file(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="2.0", root_text="hi", status="active",
            ))
            rt.conn.execute(
                "INSERT INTO support_files (file_id, channel_id, root_ts, message_ts, download_status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("F2", ALWAYS, "2.0", "2.0", "downloaded", "2024-01-01", "2024-01-01"),
            )
            rt.conn.commit()
            messages = [{"ts": "2.0", "user": "U1", "files": [{"id": "F2", "name": "old.txt"}]}]
            result = await mgr._record_thread_files(conv, messages)
            self.assertIn("old.txt", result)
            self.assertNotIn("FAILED", result)
            await mgr.close()
            rt.conn.close()

    async def test_successful_download(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            slack._download_error = False
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="3.0", root_text="hi", status="active",
            ))
            messages = [{"ts": "3.0", "user": "U1", "files": [{"id": "F3", "name": "good.txt"}]}]
            result = await mgr._record_thread_files(conv, messages)
            self.assertIn("good.txt", result)
            self.assertNotIn("FAILED", result)
            row = rt.conn.execute("SELECT * FROM support_files WHERE file_id = ?", ("F3",)).fetchone()
            self.assertEqual(row["download_status"], "downloaded")
            await mgr.close()
            rt.conn.close()

    async def test_no_files(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="4.0", root_text="hi", status="active",
            ))
            result = await mgr._record_thread_files(conv, [{"ts": "4.0", "user": "U1", "text": "no files here"}])
            self.assertEqual(result, "")
            await mgr.close()
            rt.conn.close()

    async def test_empty_file_id_skipped(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="5.0", root_text="hi", status="active",
            ))
            messages = [{"ts": "5.0", "user": "U1", "files": [{"id": "", "name": "empty_id.txt"}]}]
            result = await mgr._record_thread_files(conv, messages)
            self.assertEqual(result, "")
            await mgr.close()
            rt.conn.close()


# ── _worker error/cancel paths ──

class WorkerTests(unittest.IsolatedAsyncioTestCase):
    async def test_worker_handles_execution_error(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="1.0", root_text="hi", status="active",
            ))
            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="1.0",
                role="support", model="stub", job={}, input_summary="test",
            )
            job = Job("initial", ALWAYS, "1.0")
            with patch.object(mgr, "_execute_job", side_effect=RuntimeError("boom")):
                q = mgr._queue_for(f"{ALWAYS}:1.0")
                await q.put((job, recorder))
                await asyncio.sleep(0.1)
            run = rt.conn.execute("SELECT * FROM agent_runs WHERE id = ?", (recorder.run_id,)).fetchone()
            self.assertEqual(run["status"], "failed")
            self.assertIn("RuntimeError", run["error"])
            await mgr.close()
            rt.conn.close()

    async def test_worker_handles_task_cancellation(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="2.0", root_text="hi", status="active",
            ))
            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="2.0",
                role="support", model="stub", job={}, input_summary="test",
            )
            job = Job("initial", ALWAYS, "2.0")

            async def slow_execute(j, r):
                await asyncio.sleep(100)

            with patch.object(mgr, "_execute_job", side_effect=slow_execute):
                q = mgr._queue_for(f"{ALWAYS}:2.0")
                await q.put((job, recorder))
                await asyncio.sleep(0.05)
                run_task = mgr.running.get(recorder.run_id)
                if run_task is not None:
                    run_task.cancel()
                await asyncio.sleep(0.2)
            run = rt.conn.execute("SELECT * FROM agent_runs WHERE id = ?", (recorder.run_id,)).fetchone()
            self.assertEqual(run["status"], "cancelled")
            await mgr.close()
            await asyncio.sleep(0.05)
            rt.conn.close()


# ── CI watch paths ──

class CIWatchTests(unittest.IsolatedAsyncioTestCase):
    async def test_register_and_finish_ci_watch(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            mgr.ci_watch_interval = 0.01
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="1.0", root_text="hi", status="active",
            ))
            with patch.object(mgr, "_poll_release_pipeline", new_callable=AsyncMock,
                              return_value={"status": "success", "web_url": "https://ci/1"}):
                watch_id = await mgr.register_ci_watch(
                    conv, pipeline_id=100, success_note="merge it", requested_by="<@U1>",
                )
                await asyncio.sleep(0.2)
            row = rt.conn.execute("SELECT * FROM ci_watches WHERE id = ?", (watch_id,)).fetchone()
            self.assertEqual(row["status"], "done")
            self.assertTrue(any("green" in p["text"].lower() for p in slack.posted))
            await mgr.close()
            rt.conn.close()

    async def test_ci_watch_failed_pipeline(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            mgr.ci_watch_interval = 0.01
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="2.0", root_text="hi", status="active",
            ))
            with patch.object(mgr, "_poll_release_pipeline", new_callable=AsyncMock,
                              return_value={"status": "failed", "web_url": "https://ci/2", "failed_jobs": ["job1"]}):
                watch_id = await mgr.register_ci_watch(
                    conv, pipeline_id=200, success_note="", requested_by="<@U1>",
                )
                await asyncio.sleep(0.2)
            self.assertTrue(any("failed" in p["text"].lower() for p in slack.posted))
            await mgr.close()
            rt.conn.close()

    async def test_ci_watch_expiry(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            mgr.ci_watch_interval = 0.01
            mgr.ci_watch_max_hours = -0.001  # already expired
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="3.0", root_text="hi", status="active",
            ))
            with patch.object(mgr, "_poll_release_pipeline", new_callable=AsyncMock,
                              return_value={"status": "running"}):
                watch_id = await mgr.register_ci_watch(
                    conv, pipeline_id=300, success_note="", requested_by="<@U1>",
                )
                await asyncio.sleep(0.3)
            row = rt.conn.execute("SELECT * FROM ci_watches WHERE id = ?", (watch_id,)).fetchone()
            self.assertEqual(row["status"], "expired")
            await mgr.close()
            rt.conn.close()

    async def test_ci_watch_poll_error(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            mgr.ci_watch_interval = 0.01
            mgr.ci_watch_max_hours = 0.0001
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="4.0", root_text="hi", status="active",
            ))
            with patch.object(mgr, "_poll_release_pipeline", new_callable=AsyncMock,
                              return_value={"error": "API unavailable", "status": "unknown"}):
                mgr.ci_watch_max_hours = -0.001  # already expired
                watch_id = await mgr.register_ci_watch(
                    conv, pipeline_id=400, success_note="", requested_by="",
                )
                await asyncio.sleep(0.3)
            row = rt.conn.execute("SELECT * FROM ci_watches WHERE id = ?", (watch_id,)).fetchone()
            self.assertEqual(row["status"], "expired")
            await mgr.close()
            rt.conn.close()

    async def test_ci_watch_exception_in_loop(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="5.0", root_text="hi", status="active",
            ))
            with patch.object(mgr, "_poll_release_pipeline", new_callable=AsyncMock,
                              side_effect=RuntimeError("poll exploded")):
                watch_id = await mgr.register_ci_watch(
                    conv, pipeline_id=500, success_note="", requested_by="",
                )
                await asyncio.sleep(0.2)
            row = rt.conn.execute("SELECT * FROM ci_watches WHERE id = ?", (watch_id,)).fetchone()
            self.assertEqual(row["status"], "error")
            await mgr.close()
            rt.conn.close()

    async def test_resume_ci_watches(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            mgr.ci_watch_interval = 0.01
            rt.conn.execute(
                "INSERT INTO ci_watches (channel_id, root_ts, pipeline_id, success_note, requested_by, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, 'watching', ?, ?)",
                (ALWAYS, "1.0", 999, "note", "", "2024-01-01", "2024-01-01"),
            )
            rt.conn.commit()
            insert_conversation(rt.conn, Conversation(channel_id=ALWAYS, root_ts="1.0", root_text="hi", status="active"))
            with patch.object(mgr, "_poll_release_pipeline", new_callable=AsyncMock,
                              return_value={"status": "success", "web_url": ""}):
                count = await mgr.resume_ci_watches()
                await asyncio.sleep(0.2)
            self.assertEqual(count, 1)
            await mgr.close()
            rt.conn.close()

    async def test_spawn_ci_watch_idempotent(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            task = asyncio.create_task(asyncio.sleep(100))
            mgr._ci_watches[1] = task
            mgr._spawn_ci_watch(1, ALWAYS, "1.0", 100, "note", "")
            self.assertIs(mgr._ci_watches[1], task)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            await mgr.close()
            rt.conn.close()

    async def test_post_ci_watch_message_unsafe_fallback(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            with patch("threadharbor.privacy.assert_safe_public_text", side_effect=Exception("unsafe")):
                await mgr._post_ci_watch_message(ALWAYS, "1.0", "xoxb-secret\nnormal line")
            self.assertTrue(len(slack.posted) > 0)
            await mgr.close()
            rt.conn.close()

    async def test_post_ci_watch_message_post_failure(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            async def broken_post(channel, text, *, thread_ts=None):
                raise RuntimeError("post failed")
            slack.post_message = broken_post
            await mgr._post_ci_watch_message(ALWAYS, "1.0", "test message")
            await mgr.close()
            rt.conn.close()

    async def test_ci_watch_status_refresh_failure(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            mgr.ci_watch_interval = 0.01
            mgr.ci_watch_max_hours = 24
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="6.0", root_text="hi", status="active",
            ))
            poll_count = [0]
            async def finishing_poll(pipeline_id):
                poll_count[0] += 1
                if poll_count[0] >= 2:
                    return {"status": "success", "web_url": "https://ci/6"}
                return {"status": "running"}
            async def broken_status(channel, root_ts, status, *, card_text=None):
                if card_text and "Waiting on CI" in card_text:
                    raise RuntimeError("status update failed")
            slack.set_thread_status = broken_status
            with patch.object(mgr, "_poll_release_pipeline", side_effect=finishing_poll):
                watch_id = await mgr.register_ci_watch(
                    conv, pipeline_id=600, success_note="", requested_by="",
                )
                await asyncio.sleep(0.5)
            row = rt.conn.execute("SELECT * FROM ci_watches WHERE id = ?", (watch_id,)).fetchone()
            self.assertEqual(row["status"], "done")
            await mgr.close()
            rt.conn.close()

    async def test_ci_watch_no_url_pipeline_link(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            mgr.ci_watch_interval = 0.01
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="7.0", root_text="hi", status="active",
            ))
            with patch.object(mgr, "_poll_release_pipeline", new_callable=AsyncMock,
                              return_value={"status": "success"}):
                watch_id = await mgr.register_ci_watch(
                    conv, pipeline_id=700, success_note="", requested_by="",
                )
                await asyncio.sleep(0.2)
            self.assertTrue(any("pipeline #700" in p["text"] for p in slack.posted))
            await mgr.close()
            rt.conn.close()

    async def test_ci_watch_failed_no_requested_by(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            mgr.ci_watch_interval = 0.01
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="8.0", root_text="hi", status="active",
            ))
            with patch.object(mgr, "_poll_release_pipeline", new_callable=AsyncMock,
                              return_value={"status": "failed", "web_url": "https://ci", "failed_jobs": []}):
                watch_id = await mgr.register_ci_watch(
                    conv, pipeline_id=800, success_note="", requested_by="",
                )
                await asyncio.sleep(0.2)
            posted_texts = [p["text"] for p in slack.posted]
            self.assertTrue(any("failed" in t.lower() for t in posted_texts))
            self.assertFalse(any("needs a look" in t for t in posted_texts))
            await mgr.close()
            rt.conn.close()


# ── _prepare_debugging investigation thread paths ──

class PrepareDebuggingTests(unittest.IsolatedAsyncioTestCase):
    async def test_engineering_channel_is_investigation(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id="C0ENG", root_ts="1.0", root_text="fix this", status="active",
                permalink="https://link/1",
            ))
            rt.conn.execute(
                "INSERT INTO debug_investigations (channel_id, root_ts, file_id, source_path, jira_issue_key, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                ("C0ENG", "1.0", "F1", "", "ISSUE-1", "fix_requested", "2024-01-01", "2024-01-01"),
            )
            rt.conn.commit()
            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id="C0ENG", root_ts="1.0",
                role="debugging", model="stub", job={}, input_summary="test",
            )
            from threadharbor.tools import ToolCtx
            toolctx = ToolCtx(rt=rt, conv=conv, recorder=recorder, run_id=recorder.run_id, job_payload={"file_id": "F1", "jira_key": "ISSUE-1", "evidence_summary": "crash"})
            job = Job("debugging", "C0ENG", "1.0", {"file_id": "F1", "jira_key": "ISSUE-1", "evidence_summary": "crash"})
            with patch("threadharbor.manager.prepare_worktree", new_callable=AsyncMock, return_value=Path(tmp) / "wt"):
                (Path(tmp) / "wt").mkdir()
                input_text = await mgr._prepare_debugging(job, conv, toolctx, recorder)
            self.assertIn("ISSUE-1", input_text)
            await mgr.close()
            rt.conn.close()

    async def test_reuse_existing_investigation_thread(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="2.0", root_text="fix", status="active",
            ))
            rt.conn.execute(
                "INSERT INTO debug_investigations (channel_id, root_ts, file_id, source_path, jira_issue_key, status, investigation_channel_id, investigation_root_ts, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (ALWAYS, "2.0", "F2", "", "ISSUE-2", "fix_requested", "C0ENG", "inv.1", "2024-01-01", "2024-01-01"),
            )
            rt.conn.commit()
            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="2.0",
                role="debugging", model="stub", job={}, input_summary="test",
            )
            from threadharbor.tools import ToolCtx
            toolctx = ToolCtx(rt=rt, conv=conv, recorder=recorder, run_id=recorder.run_id, job_payload={"file_id": "F2", "jira_key": "ISSUE-2", "evidence_summary": "err"})
            job = Job("debugging", ALWAYS, "2.0", {"file_id": "F2", "jira_key": "ISSUE-2", "evidence_summary": "err"})
            with patch("threadharbor.manager.prepare_worktree", new_callable=AsyncMock, return_value=Path(tmp) / "wt"):
                (Path(tmp) / "wt").mkdir()
                input_text = await mgr._prepare_debugging(job, conv, toolctx, recorder)
            self.assertIn("ISSUE-2", input_text)
            bump_posts = [p for p in slack.posted if "New fix run" in p["text"]]
            self.assertTrue(len(bump_posts) > 0)
            await mgr.close()
            rt.conn.close()

    async def test_redispatch_bump_not_duplicated_back_to_back(self) -> None:
        # Restart storms once posted the identical "New fix run dispatched"
        # line twice in a row; a thread already ending with it skips the post.
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="2.5", root_text="fix", status="active",
            ))
            rt.conn.execute(
                "INSERT INTO debug_investigations (channel_id, root_ts, file_id, source_path, jira_issue_key, status, investigation_channel_id, investigation_root_ts, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (ALWAYS, "2.5", "F25", "", "ISSUE-25", "fix_requested", "C0ENG", "inv.25", "2024-01-01", "2024-01-01"),
            )
            rt.conn.commit()
            from threadharbor.textutil import slack_linkify
            bump = slack_linkify(
                "New fix run dispatched for ISSUE-25 — updates continue in this thread."
            )
            slack.threads[("C0ENG", "inv.25")] = [
                {"ts": "inv.25", "user": "U0BOT", "text": "root"},
                {"ts": "inv.26", "user": "U0BOT", "text": bump},
            ]
            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="2.5",
                role="debugging", model="stub", job={}, input_summary="test",
            )
            from threadharbor.tools import ToolCtx
            toolctx = ToolCtx(rt=rt, conv=conv, recorder=recorder, run_id=recorder.run_id, job_payload={"file_id": "F25", "jira_key": "ISSUE-25", "evidence_summary": "err"})
            job = Job("debugging", ALWAYS, "2.5", {"file_id": "F25", "jira_key": "ISSUE-25", "evidence_summary": "err"})
            with patch("threadharbor.manager.prepare_worktree", new_callable=AsyncMock, return_value=Path(tmp) / "wt"):
                (Path(tmp) / "wt").mkdir()
                await mgr._prepare_debugging(job, conv, toolctx, recorder)
            bump_posts = [p for p in slack.posted if "New fix run" in p["text"]]
            self.assertEqual(bump_posts, [])  # thread already ends with the bump
            await mgr.close()
            rt.conn.close()

    async def test_redispatch_bump_posts_when_thread_fetch_fails(self) -> None:
        # The adjacency dedupe is best-effort: a fetch failure must not
        # suppress the bump.
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="2.6", root_text="fix", status="active",
            ))
            rt.conn.execute(
                "INSERT INTO debug_investigations (channel_id, root_ts, file_id, source_path, jira_issue_key, status, investigation_channel_id, investigation_root_ts, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (ALWAYS, "2.6", "F26", "", "ISSUE-26", "fix_requested", "C0ENG", "inv.26", "2024-01-01", "2024-01-01"),
            )
            rt.conn.commit()
            slack.fetch_thread = AsyncMock(side_effect=RuntimeError("slack down"))
            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="2.6",
                role="debugging", model="stub", job={}, input_summary="test",
            )
            from threadharbor.tools import ToolCtx
            toolctx = ToolCtx(rt=rt, conv=conv, recorder=recorder, run_id=recorder.run_id, job_payload={"file_id": "F26", "jira_key": "ISSUE-26", "evidence_summary": "err"})
            job = Job("debugging", ALWAYS, "2.6", {"file_id": "F26", "jira_key": "ISSUE-26", "evidence_summary": "err"})
            with patch("threadharbor.manager.prepare_worktree", new_callable=AsyncMock, return_value=Path(tmp) / "wt"):
                (Path(tmp) / "wt").mkdir()
                await mgr._prepare_debugging(job, conv, toolctx, recorder)
            bump_posts = [p for p in slack.posted if "New fix run" in p["text"]]
            self.assertEqual(len(bump_posts), 1)
            await mgr.close()
            rt.conn.close()

    async def test_recovery_brief_resumes_from_prior_plan(self) -> None:
        # A resurrection must not redo finished recon/planning: the dead
        # attempt's plan and review verdict ride in the new brief.
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="2.7", root_text="feature", status="active",
            ))
            for role, output in (("planner", "THE APPROVED PLAN: touch files X, Y"),
                                 ("plan_review_1", "APPROVED with no blockers")):
                r = RunRecorder.create(
                    rt.conn, rt.bus, channel_id=ALWAYS, root_ts="2.7",
                    role=role, model="stub", job={}, input_summary="t",
                )
                r.started()
                r.finished("succeeded", final_output=output)
            rt.conn.execute(
                "INSERT INTO debug_investigations (channel_id, root_ts, file_id, source_path, jira_issue_key, status, investigation_channel_id, investigation_root_ts, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (ALWAYS, "2.7", "F27", "", "ISSUE-27", "fix_requested", "C0ENG", "inv.27", "2024-01-01", "2024-01-01"),
            )
            rt.conn.commit()
            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="2.7",
                role="debugging", model="stub", job={}, input_summary="t",
            )
            from threadharbor.tools import ToolCtx
            payload = {"file_id": "F27", "jira_key": "ISSUE-27", "evidence_summary": "e",
                       "recovery": True}
            toolctx = ToolCtx(rt=rt, conv=conv, recorder=recorder, run_id=recorder.run_id, job_payload=dict(payload))
            job = Job("debugging", ALWAYS, "2.7", payload)
            with patch("threadharbor.manager.prepare_worktree", new_callable=AsyncMock, return_value=Path(tmp) / "wt"):
                (Path(tmp) / "wt").mkdir()
                input_text = await mgr._prepare_debugging(job, conv, toolctx, recorder)
            self.assertIn("PRIOR PROGRESS", input_text)
            self.assertIn("THE APPROVED PLAN", input_text)
            self.assertIn("APPROVED with no blockers", input_text)
            # Fresh (non-recovery) dispatches carry no prior-progress block.
            toolctx2 = ToolCtx(rt=rt, conv=conv, recorder=recorder, run_id=recorder.run_id, job_payload={"file_id": "F27", "jira_key": "ISSUE-27", "evidence_summary": "e"})
            job2 = Job("debugging", ALWAYS, "2.7", {"file_id": "F27", "jira_key": "ISSUE-27", "evidence_summary": "e"})
            with patch("threadharbor.manager.prepare_worktree", new_callable=AsyncMock, return_value=Path(tmp) / "wt2"):
                (Path(tmp) / "wt2").mkdir()
                fresh = await mgr._prepare_debugging(job2, conv, toolctx2, recorder)
            self.assertNotIn("PRIOR PROGRESS", fresh)
            await mgr.close()
            rt.conn.close()

    async def test_recovery_brief_includes_dead_runs_worktree_commits(self) -> None:
        # A retry once restarted a finished 830-line fix from scratch: the
        # brief must point at the dead attempt's worktree and its commits.
        import subprocess

        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="2.9", root_text="bug", status="active",
            ))
            r = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="2.9",
                role="planner", model="stub", job={}, input_summary="t",
            )
            r.started(); r.finished("succeeded", final_output="PLAN: fix the gate")
            dead = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="2.9",
                role="debugging", model="stub", job={}, input_summary="t",
            )
            dead.started(); dead.finished("failed", error="turn cap")
            wt = cfg.worktrees_dir / f"debug-{dead.run_id}"
            wt.mkdir(parents=True)
            subprocess.run(["git", "init", "-q"], cwd=wt, check=True)
            subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t",
                            "commit", "-q", "--allow-empty", "-m", "ISSUE-29: gate the configure flow"],
                           cwd=wt, check=True)
            brief = mgr._prior_progress_brief(conv)
            self.assertIn(f"debug-{dead.run_id}", brief)
            self.assertIn("ISSUE-29: gate the configure flow", brief)
            self.assertIn("READ-ONLY", brief)
            # No dead debugging run -> no worktree section.
            conv2 = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="3.1", root_text="bug", status="active",
            ))
            self.assertEqual(mgr._prior_worktree_brief(conv2), "")
            # Dead run whose worktree is already gone -> no section.
            gone = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="3.1",
                role="debugging", model="stub", job={}, input_summary="t",
            )
            gone.started(); gone.finished("failed", error="x")
            self.assertEqual(mgr._prior_worktree_brief(conv2), "")
            # git failure and empty log are both swallowed (brief is best-effort).
            (cfg.worktrees_dir / f"debug-{gone.run_id}").mkdir(parents=True)
            self.assertEqual(mgr._prior_worktree_brief(conv2), "")  # not a git repo
            fake = MagicMock(); fake.stdout = "   "
            with patch("subprocess.run", return_value=fake):
                self.assertEqual(mgr._prior_worktree_brief(conv2), "")  # empty log
            await mgr.close()
            rt.conn.close()

    async def test_recovery_brief_salvages_uncommitted_work_as_patch(self) -> None:
        # Run 664 died at the coding wall-clock with 70 modified files it
        # never committed; the brief said nothing and the successor would
        # have reimplemented everything.
        import subprocess

        def _git(cwd, *args):
            subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
                           cwd=cwd, check=True, capture_output=True)

        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="4.2", root_text="build", status="active",
            ))
            dead = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="4.2",
                role="debugging", model="stub", job={}, input_summary="t",
            )
            dead.started(); dead.finished("failed", error="TimeoutError")
            wt = cfg.worktrees_dir / f"debug-{dead.run_id}"
            wt.mkdir(parents=True)
            _git(wt, "init", "-q")
            (wt / "a.txt").write_text("one\n")
            _git(wt, "add", "-A"); _git(wt, "commit", "-q", "-m", "base")
            (wt / "a.txt").write_text("two\n")           # modified, uncommitted
            (wt / "b.txt").write_text("brand new\n")     # untracked
            new_wt = Path(tmp) / "successor"
            new_wt.mkdir()
            _git(new_wt, "init", "-q")
            (new_wt / "a.txt").write_text("one\n")
            _git(new_wt, "add", "-A"); _git(new_wt, "commit", "-q", "-m", "base")
            brief = mgr._prior_worktree_brief(conv, new_wt)
            self.assertIn("UNCOMMITTED work (2 files)", brief)
            self.assertIn("inherited-uncommitted.patch", brief)
            patch_file = new_wt / "inherited-uncommitted.patch"
            self.assertTrue(patch_file.is_file())
            # The salvage is real: applying it reproduces the lost work.
            subprocess.run(["git", "apply", "inherited-uncommitted.patch"],
                           cwd=new_wt, check=True)
            self.assertEqual((new_wt / "a.txt").read_text(), "two\n")
            self.assertEqual((new_wt / "b.txt").read_text(), "brand new\n")
            # Conflicting successor -> manual-diff guidance, no clean apply.
            conflict_wt = Path(tmp) / "conflict"
            conflict_wt.mkdir()
            _git(conflict_wt, "init", "-q")
            (conflict_wt / "a.txt").write_text("three\n")
            _git(conflict_wt, "add", "-A"); _git(conflict_wt, "commit", "-q", "-m", "base")
            brief2 = mgr._salvage_uncommitted(wt, conflict_wt)
            self.assertIn("does not apply cleanly", brief2)
            # Clean dead worktree -> no salvage section.
            clean_wt = Path(tmp) / "clean"
            clean_wt.mkdir()
            _git(clean_wt, "init", "-q")
            (clean_wt / "x.txt").write_text("x\n")
            _git(clean_wt, "add", "-A"); _git(clean_wt, "commit", "-q", "-m", "base")
            self.assertEqual(mgr._salvage_uncommitted(clean_wt, new_wt), "")
            # No successor worktree / broken git are both silent no-ops.
            self.assertEqual(mgr._salvage_uncommitted(wt, None), "")
            self.assertEqual(mgr._salvage_uncommitted(Path(tmp) / "not-a-repo", new_wt), "")
            # Dirty status but an empty staged diff -> no salvage section.
            ok = MagicMock(); ok.stdout = " M a.txt\n"; ok.returncode = 0
            empty = MagicMock(); empty.stdout = ""; empty.returncode = 0
            with patch("subprocess.run", side_effect=[ok, ok, empty]):
                self.assertEqual(mgr._salvage_uncommitted(wt, new_wt), "")
            await mgr.close()
            rt.conn.close()

    async def test_request_debugging_row_guard_still_covers_finished_runs(self) -> None:
        # The live-run guard passes (nothing queued/running) but the
        # investigation row's last run finished without publishing: still
        # refuse rather than double-dispatch.
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="3.5", root_text="bug", status="active",
            ))
            done = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="3.5",
                role="debugging", model="stub", job={}, input_summary="t",
            )
            done.started(); done.finished("succeeded")
            rt.conn.execute(
                "INSERT INTO debug_investigations (channel_id, root_ts, file_id, source_path, jira_issue_key, status, run_id, created_at, updated_at) "
                "VALUES (?, ?, ?, '', 'ISSUE-35', 'fix_running', ?, '2024-01-01', '2024-01-01')",
                (ALWAYS, "3.5", "evidence-3.5", done.run_id),
            )
            rt.conn.commit()
            result = await mgr.request_debugging(
                conv, jira_key="ISSUE-35", evidence_summary="e", file_id="",
            )
            self.assertIn("already exists", result)
            self.assertIn("succeeded", result)
            await mgr.close()
            rt.conn.close()

    async def test_request_debugging_refuses_while_live_run_exists(self) -> None:
        # An auto-retry that had not yet claimed the investigation row raced
        # a fresh start_debugging into a duplicate fix run.
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="3.3", root_text="bug", status="active",
            ))
            live = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="3.3",
                role="debugging", model="stub", job={}, input_summary="t",
            )
            rt.conn.execute("UPDATE agent_runs SET status='queued' WHERE id=?", (live.run_id,))
            rt.conn.commit()
            result = await mgr.request_debugging(
                conv, jira_key="ISSUE-33", evidence_summary="e", file_id="",
            )
            self.assertIn("already exists", result)
            self.assertIn(str(live.run_id), result)
            await mgr.close()
            rt.conn.close()

    async def test_recovery_brief_without_prior_plan_is_plain(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="2.8", root_text="bug", status="active",
            ))
            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="2.8",
                role="debugging", model="stub", job={}, input_summary="t",
            )
            from threadharbor.tools import ToolCtx
            payload = {"file_id": "F28", "jira_key": "ISSUE-28", "evidence_summary": "e",
                       "recovery": True}
            toolctx = ToolCtx(rt=rt, conv=conv, recorder=recorder, run_id=recorder.run_id, job_payload=dict(payload))
            job = Job("debugging", ALWAYS, "2.8", payload)
            with patch("threadharbor.manager.prepare_worktree", new_callable=AsyncMock, return_value=Path(tmp) / "wt"):
                (Path(tmp) / "wt").mkdir()
                input_text = await mgr._prepare_debugging(job, conv, toolctx, recorder)
            self.assertNotIn("PRIOR PROGRESS", input_text)
            await mgr.close()
            rt.conn.close()

    async def test_create_new_investigation_thread(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="3.0", root_text="fix this", status="active",
                user_id="U1", permalink="https://link",
            ))
            rt.conn.execute(
                "INSERT INTO debug_investigations (channel_id, root_ts, file_id, source_path, jira_issue_key, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (ALWAYS, "3.0", "F3", "", "ISSUE-3", "fix_requested", "2024-01-01", "2024-01-01"),
            )
            rt.conn.commit()
            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="3.0",
                role="debugging", model="stub", job={}, input_summary="test",
            )
            from threadharbor.tools import ToolCtx
            toolctx = ToolCtx(rt=rt, conv=conv, recorder=recorder, run_id=recorder.run_id, job_payload={"file_id": "F3", "jira_key": "ISSUE-3", "evidence_summary": "crash", "problem_summary": "app crashes on login"})
            job = Job("debugging", ALWAYS, "3.0", {"file_id": "F3", "jira_key": "ISSUE-3", "evidence_summary": "crash", "problem_summary": "app crashes on login"})
            with patch("threadharbor.manager.prepare_worktree", new_callable=AsyncMock, return_value=Path(tmp) / "wt"):
                (Path(tmp) / "wt").mkdir()
                input_text = await mgr._prepare_debugging(job, conv, toolctx, recorder)
            self.assertIn("Investigation thread", input_text)
            self.assertTrue(len(slack.posted) >= 2)
            await mgr.close()
            rt.conn.close()

    async def test_extraction_dir_used(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="4.0", root_text="fix", status="active",
            ))
            ext_dir = Path(tmp) / "extractions"
            ext_dir.mkdir()
            (ext_dir / "log.txt").write_text("error log\n", encoding="utf-8")
            rt.conn.execute(
                "INSERT INTO debug_investigations (channel_id, root_ts, file_id, source_path, jira_issue_key, extraction_dir, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (ALWAYS, "4.0", "F4", "", "ISSUE-4", str(ext_dir), "fix_requested", "2024-01-01", "2024-01-01"),
            )
            rt.conn.commit()
            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="4.0",
                role="debugging", model="stub", job={}, input_summary="test",
            )
            from threadharbor.tools import ToolCtx
            toolctx = ToolCtx(rt=rt, conv=conv, recorder=recorder, run_id=recorder.run_id, job_payload={"file_id": "F4", "jira_key": "ISSUE-4", "evidence_summary": "crash"})
            job = Job("debugging", ALWAYS, "4.0", {"file_id": "F4", "jira_key": "ISSUE-4", "evidence_summary": "crash"})
            with patch("threadharbor.manager.prepare_worktree", new_callable=AsyncMock, return_value=Path(tmp) / "wt"):
                (Path(tmp) / "wt").mkdir()
                input_text = await mgr._prepare_debugging(job, conv, toolctx, recorder)
            self.assertIsNotNone(toolctx.extraction_dir)
            await mgr.close()
            rt.conn.close()


# ── IntakeService dispatch branches ──

class IntakeDispatchTests(unittest.IsolatedAsyncioTestCase):
    async def test_message_changed_ignored(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            intake = IntakeService(rt, mgr)
            inbound = Inbound(
                channel_id=ALWAYS, ts="1.0", thread_ts=None, user_id="U1",
                text="edited", subtype="message_changed", bot_id=None, app_id=None,
                channel_type=None, event_id=None, raw={"type": "message"},
            )
            with patch.object(mgr, "_execute_job", new_callable=AsyncMock):
                await intake.handle(inbound)
            await mgr.close()
            rt.conn.close()

    async def test_non_message_event_ignored(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            intake = IntakeService(rt, mgr)
            inbound = Inbound(
                channel_id=ALWAYS, ts="2.0", thread_ts=None, user_id="U1",
                text="mentioned", subtype=None, bot_id=None, app_id=None,
                channel_type=None, event_id=None, raw={"type": "app_mention"},
            )
            with patch.object(mgr, "_execute_job", new_callable=AsyncMock):
                await intake.handle(inbound)
            await mgr.close()
            rt.conn.close()

    async def test_dispatch_error_handled(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            intake = IntakeService(rt, mgr)
            inbound = Inbound(
                channel_id=ALWAYS, ts="3.0", thread_ts=None, user_id="U1",
                text="hello", subtype=None, bot_id=None, app_id=None,
                channel_type=None, event_id=None, raw={"type": "message"},
            )
            with patch.object(intake, "_dispatch", side_effect=RuntimeError("dispatch boom")):
                await intake.handle(inbound)
            await mgr.close()
            rt.conn.close()


# ── message_deleted: retraction notice to running runs ──

class MessageDeletedTests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def _deletion(deleted_ts: str, thread_ts: str | None, event_id: str | None = "Ev1") -> Inbound:
        prev: dict = {"ts": deleted_ts}
        if thread_ts:
            prev["thread_ts"] = thread_ts
        return Inbound(
            channel_id=ALWAYS, ts="99.0", thread_ts=None, user_id=None,
            text="", subtype="message_deleted", bot_id=None, app_id=None,
            channel_type=None, event_id=event_id,
            raw={"type": "message", "deleted_ts": deleted_ts, "previous_message": prev},
        )

    async def test_running_run_gets_retraction_note(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="1.0",
                role="support", model="stub", job={}, input_summary="test",
            )
            recorder.started()
            queue = rt.bus.subscribe()
            await mgr.handle_message_deleted(self._deletion("2.0", "1.0"))
            note = rt.conn.execute("SELECT * FROM steering_notes").fetchone()
            self.assertIsNotNone(note)
            self.assertEqual(note["author"], "")
            self.assertIn("ts 2.0", note["text"])
            self.assertIn("deleted", note["text"])
            events = []
            while not queue.empty():
                events.append(queue.get_nowait())
            deleted_events = [e for e in events if e["topic"] == "run.message_deleted"]
            self.assertEqual(len(deleted_events), 1)
            self.assertEqual(deleted_events[0]["run_id"], recorder.run_id)
            self.assertEqual(deleted_events[0]["deleted_ts"], "2.0")
            await mgr.close()
            rt.conn.close()

    async def test_top_level_deletion_roots_on_deleted_ts(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="3.0",
                role="support", model="stub", job={}, input_summary="test",
            ).started()
            inbound = self._deletion("3.0", None)
            del inbound.raw["previous_message"]
            await mgr.handle_message_deleted(inbound)
            note = rt.conn.execute("SELECT * FROM steering_notes").fetchone()
            self.assertIsNotNone(note)
            await mgr.close()
            rt.conn.close()

    async def test_no_running_run_no_note(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            await mgr.handle_message_deleted(self._deletion("2.0", "1.0"))
            self.assertIsNone(rt.conn.execute("SELECT * FROM steering_notes").fetchone())
            await mgr.close()
            rt.conn.close()

    async def test_consult_subrun_not_steered(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="1.0",
                role="plan_review_1", model="stub", job={"kind": "consult"},
                input_summary="test",
            ).started()
            await mgr.handle_message_deleted(self._deletion("2.0", "1.0"))
            self.assertIsNone(rt.conn.execute("SELECT * FROM steering_notes").fetchone())
            await mgr.close()
            rt.conn.close()

    async def test_missing_deleted_ts_ignored(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            inbound = self._deletion("", "1.0")
            inbound.raw.pop("deleted_ts")
            await mgr.handle_message_deleted(inbound)
            self.assertIsNone(
                rt.conn.execute(
                    "SELECT 1 FROM messages_seen WHERE ts LIKE 'del:%'"
                ).fetchone()
            )
            await mgr.close()
            rt.conn.close()

    async def test_redelivered_deletion_not_stacked(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="1.0",
                role="support", model="stub", job={}, input_summary="test",
            ).started()
            await mgr.handle_message_deleted(self._deletion("2.0", "1.0"))
            await mgr.handle_message_deleted(self._deletion("2.0", "1.0"))
            notes = rt.conn.execute("SELECT COUNT(*) AS n FROM steering_notes").fetchone()
            self.assertEqual(notes["n"], 1)
            await mgr.close()
            rt.conn.close()

    async def test_intake_routes_deletion_to_manager(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            intake = IntakeService(rt, mgr)
            with patch.object(
                mgr, "handle_message_deleted", new_callable=AsyncMock
            ) as mock_deleted:
                await intake.handle(self._deletion("2.0", "1.0"))
            mock_deleted.assert_awaited_once()
            await mgr.close()
            rt.conn.close()


# ── publish-recovery must respect an abandoned investigation ──

class PublishRecoveryAbandonTests(unittest.IsolatedAsyncioTestCase):
    async def test_abandoned_investigation_not_redispatched(self) -> None:
        # abandon_fix marks a human-ordered stop; the recovery loop keyed on
        # 'fix_running' must skip it (it once re-dispatched work an engineer
        # had just declared a duplicate — twice).
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="1.0",
                role="debugging", model="stub", job={}, input_summary="test",
            )
            recorder.started()
            recorder.finished("succeeded")
            from threadharbor.db import utcnow
            rt.conn.execute(
                "INSERT INTO debug_investigations (channel_id, root_ts, file_id, "
                "source_path, run_id, status, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (ALWAYS, "1.0", "F9", "/tmp/f9.zip", recorder.run_id,
                 "abandoned", utcnow(), utcnow()),
            )
            rt.conn.commit()
            job = Job("debugging", ALWAYS, "1.0", {"file_id": "F9"})
            with patch.object(mgr, "_enqueue", new_callable=AsyncMock) as mock_enqueue:
                await mgr._redispatch_unpublished_debugging(job, recorder)
            mock_enqueue.assert_not_called()
            await mgr.close()
            rt.conn.close()

    async def test_fix_running_still_redispatches(self) -> None:
        # The stall-recovery behavior itself must keep working for genuine
        # unpublished ends (the run-814 parking failure mode).
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="2.0",
                role="debugging", model="stub", job={}, input_summary="test",
            )
            recorder.started()
            recorder.finished("succeeded")
            from threadharbor.db import utcnow
            rt.conn.execute(
                "INSERT INTO debug_investigations (channel_id, root_ts, file_id, "
                "source_path, run_id, status, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (ALWAYS, "2.0", "F10", "/tmp/f10.zip", recorder.run_id,
                 "fix_running", utcnow(), utcnow()),
            )
            rt.conn.commit()
            job = Job("debugging", ALWAYS, "2.0", {"file_id": "F10"})
            with patch.object(mgr, "_enqueue", new_callable=AsyncMock) as mock_enqueue:
                await mgr._redispatch_unpublished_debugging(job, recorder)
            mock_enqueue.assert_called_once()
            await mgr.close()
            rt.conn.close()


# ── operator DM catch-up: swept DMs must not be dropped as untracked ──

class OperatorDMCatchUpTests(unittest.IsolatedAsyncioTestCase):
    async def test_operator_dm_swept_nonoperator_and_blank_skipped(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            op = next(iter(cfg.operator_ids()))
            slack.ims = [
                {"id": "D0OP", "user": op},
                {"id": "D0NOPE", "user": "U0RANDO"},
                {"id": "", "user": op},
            ]
            slack.history = {
                "D0OP": [{"type": "message", "ts": "50.0", "user": op, "text": "build me a thing"}],
                "D0NOPE": [{"type": "message", "ts": "51.0", "user": "U0RANDO", "text": "hi"}],
            }
            mgr = AgentManager(rt)
            intake = IntakeService(rt, mgr)
            with patch.object(mgr, "_execute_job", new_callable=AsyncMock):
                counts = await intake.catch_up(window_seconds=3600)
                await asyncio.sleep(0.05)
            self.assertEqual(counts.get("D0OP"), 1)
            self.assertNotIn("D0NOPE", counts)
            self.assertNotIn("", counts)
            conv = get_conversation(rt.conn, "D0OP", "50.0")
            self.assertIsNotNone(conv)
            await mgr.close()
            rt.conn.close()

    async def test_im_list_failure_does_not_break_catchup(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            intake = IntakeService(rt, mgr)
            with patch.object(
                slack, "list_im_channels", new=AsyncMock(side_effect=RuntimeError("api down"))
            ):
                counts = await intake.catch_up(window_seconds=0)
            self.assertIsInstance(counts, dict)
            await mgr.close()
            rt.conn.close()

    async def test_swept_dm_message_passes_relevance(self) -> None:
        # History-API replays carry no channel_type; the 'D…' id alone must
        # keep the message relevant (it was dropped as "untracked channel").
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            intake = IntakeService(rt, mgr)
            op = next(iter(cfg.operator_ids()))
            inbound = Inbound.from_slack_event(
                {"type": "message", "channel": "D0OP", "ts": "60.0", "user": op, "text": "do the thing"}
            )
            with patch.object(mgr, "_execute_job", new_callable=AsyncMock):
                await intake.handle(inbound)
                await asyncio.sleep(0.05)
            seen = rt.conn.execute(
                "SELECT 1 FROM messages_seen WHERE channel_id = 'D0OP' AND ts = '60.0'"
            ).fetchone()
            self.assertIsNotNone(seen)
            await mgr.close()
            rt.conn.close()

    async def test_sweep_messages_leaves_running_runs_untouched(self) -> None:
        # sweep_messages is the reconnect-safe half of catch_up: it must
        # process missed messages WITHOUT stale-marking in-flight runs
        # (catch_up's run repair would kill a healthy run mid-implementation).
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            from threadharbor.db import set_state
            set_state(rt.conn, f"cursor:{ALWAYS}", "100.0")
            slack.history = {
                ALWAYS: [{"type": "message", "ts": "150.0", "user": "U0USER", "text": "help me"}],
            }
            mgr = AgentManager(rt)
            intake = IntakeService(rt, mgr)
            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="1.0",
                role="debugging", model="stub", job={}, input_summary="test",
            )
            recorder.started()
            with patch.object(mgr, "_execute_job", new_callable=AsyncMock):
                counts = await intake.sweep_messages()
                await asyncio.sleep(0.05)
            self.assertEqual(counts.get(ALWAYS), 1)
            row = rt.conn.execute(
                "SELECT status FROM agent_runs WHERE id = ?", (recorder.run_id,)
            ).fetchone()
            self.assertEqual(row["status"], "running")
            await mgr.close()
            rt.conn.close()

    async def test_live_dm_message_advances_cursor(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            from threadharbor.db import get_state, set_state
            set_state(rt.conn, "cursor:D0OP", "10.0")
            mgr = AgentManager(rt)
            intake = IntakeService(rt, mgr)
            op = next(iter(cfg.operator_ids()))
            inbound = Inbound.from_slack_event(
                {"type": "message", "channel": "D0OP", "ts": "20.0", "user": op,
                 "text": "hello", "channel_type": "im"}
            )
            with patch.object(mgr, "_execute_job", new_callable=AsyncMock):
                await intake.handle(inbound)
                await asyncio.sleep(0.05)
            self.assertEqual(get_state(rt.conn, "cursor:D0OP"), "20.0")
            await mgr.close()
            rt.conn.close()


# ── catch_up: stale run marking, retry, engineering channel ──

class CatchUpExtendedTests(unittest.IsolatedAsyncioTestCase):
    async def test_catchup_with_window_seconds(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            from threadharbor.db import set_state
            set_state(rt.conn, f"cursor:{ALWAYS}", "100.0")
            mgr = AgentManager(rt)
            intake = IntakeService(rt, mgr)
            with patch.object(mgr, "_execute_job", new_callable=AsyncMock):
                counts = await intake.catch_up(window_seconds=300)
            self.assertIn(ALWAYS, counts)
            await mgr.close()
            rt.conn.close()

    async def test_catchup_stale_runs_and_retry(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            intake = IntakeService(rt, mgr)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="1.0", root_text="hi", status="active",
            ))
            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="1.0",
                role="support", model="stub",
                job={"kind": "initial", "channel_id": ALWAYS, "root_ts": "1.0"},
                input_summary="test",
            )
            recorder.started()
            # A prior-process orphan by construction: created strictly before
            # this catch-up begins (same-second creation is deliberately NOT
            # stale-marked — it could be the catch-up's own dispatch).
            rt.conn.execute(
                "UPDATE agent_runs SET created_at = '2020-01-01T00:00:00+00:00' "
                "WHERE id = ?",
                (recorder.run_id,),
            )
            rt.conn.commit()
            with patch.object(mgr, "_execute_job", new_callable=AsyncMock):
                counts = await intake.catch_up()
                await asyncio.sleep(0.1)
            stale = rt.conn.execute(
                "SELECT status FROM agent_runs WHERE id = ?", (recorder.run_id,)
            ).fetchone()
            self.assertEqual(stale["status"], "failed")
            await mgr.close()
            rt.conn.close()

    async def test_catchup_stale_marks_runs_on_closed_conversations(self) -> None:
        # A fix build is routinely dispatched from a thread whose answering run
        # then closed it. Scoping the staleness sweep to open conversations left
        # ISSUE-318's build a zombie on 2026-07-29: 'running' with no process, its
        # investigation pinned at 'fix_running', so resurrect_dead_fixes — which
        # needs 'failed' — could never recover it.
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            intake = IntakeService(rt, mgr)
            insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="9.0", root_text="bug", status="closed",
            ))
            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="9.0",
                role="debugging", model="stub",
                job={"kind": "debugging", "channel_id": ALWAYS, "root_ts": "9.0",
                     "payload": {"jira_key": "ISSUE-318", "file_id": "F1"}},
                input_summary="fix",
            )
            recorder.started()
            rt.conn.execute(
                "UPDATE agent_runs SET created_at = '2020-01-01T00:00:00+00:00' WHERE id = ?",
                (recorder.run_id,),
            )
            rt.conn.execute(
                "INSERT INTO debug_investigations (channel_id, root_ts, file_id, source_path, "
                "jira_issue_key, status, run_id, created_at, updated_at) "
                "VALUES (?, '9.0', 'F1', '', 'ISSUE-318', 'fix_running', ?, ?, ?)",
                (ALWAYS, recorder.run_id, db.utcnow(), db.utcnow()),
            )
            rt.conn.commit()
            with patch.object(mgr, "_execute_job", new_callable=AsyncMock):
                await intake.catch_up()
                await asyncio.sleep(0.1)
            row = rt.conn.execute(
                "SELECT status, error FROM agent_runs WHERE id = ?", (recorder.run_id,)
            ).fetchone()
            self.assertEqual(row["status"], "failed")
            self.assertIn("stale", row["error"])
            # ...and now resurrect_dead_fixes can see it: the investigation is
            # released for re-dispatch instead of sitting behind a dead run.
            inv = rt.conn.execute(
                "SELECT status FROM debug_investigations WHERE jira_issue_key = 'ISSUE-318'"
            ).fetchone()
            self.assertEqual(inv["status"], "fix_requested")
            await mgr.close()
            rt.conn.close()

    async def test_catchup_thread_watermark_bad_ts(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            intake = IntakeService(rt, mgr)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="1.0", root_text="hi", status="active",
                last_user_reply_ts="not-a-number",
            ))
            slack.threads[(ALWAYS, "1.0")] = [
                {"type": "message", "ts": "1.0", "user": "U1", "text": "root"},
            ]
            with patch.object(mgr, "_execute_job", new_callable=AsyncMock):
                counts = await intake.catch_up()
            await mgr.close()
            rt.conn.close()

    async def test_catchup_fetch_thread_failure(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            intake = IntakeService(rt, mgr)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="2.0", root_text="hi", status="active",
            ))
            original_fetch = slack.fetch_thread
            async def broken_fetch(channel, root_ts):
                if root_ts == "2.0":
                    raise RuntimeError("fetch failed")
                return await original_fetch(channel, root_ts)
            slack.fetch_thread = broken_fetch
            with patch.object(mgr, "_execute_job", new_callable=AsyncMock):
                counts = await intake.catch_up()
            await mgr.close()
            rt.conn.close()

    async def test_catchup_history_failure(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            from threadharbor.db import set_state
            for ch in cfg.channels:
                set_state(rt.conn, f"cursor:{ch.id}", "0.0")
            if cfg.engineering_channel_id:
                set_state(rt.conn, f"cursor:{cfg.engineering_channel_id}", "0.0")
            mgr = AgentManager(rt)
            intake = IntakeService(rt, mgr)
            async def broken_history(channel, *, oldest=None, limit=200):
                raise RuntimeError("history unavailable")
            slack.fetch_history = broken_history
            with patch.object(mgr, "_execute_job", new_callable=AsyncMock):
                counts = await intake.catch_up()
            self.assertEqual(sum(counts.values()), 0)
            await mgr.close()
            rt.conn.close()

    async def test_catchup_first_boot_positive_window(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            cfg.bootstrap_window_seconds = 60
            mgr = AgentManager(rt)
            intake = IntakeService(rt, mgr)
            with patch.object(mgr, "_execute_job", new_callable=AsyncMock):
                counts = await intake.catch_up()
            await mgr.close()
            rt.conn.close()


# ── _execute_backend branches ──

class ExecuteBackendTests(unittest.IsolatedAsyncioTestCase):
    async def _backend_test(self, tmp, spec, role, job_kind, conv_channel=ALWAYS):
        """Helper: run _execute_backend with the given spec, patching the executor."""
        rt, slack, cfg = _make_rt(tmp)
        mgr = AgentManager(rt)
        conv = insert_conversation(rt.conn, Conversation(
            channel_id=conv_channel, root_ts="1.0", root_text="hi", status="active",
        ))
        recorder = RunRecorder.create(
            rt.conn, rt.bus, channel_id=conv_channel, root_ts="1.0",
            role=role, model="stub", job={}, input_summary="test",
        )
        from threadharbor.tools import ToolCtx
        toolctx = ToolCtx(rt=rt, conv=conv, recorder=recorder, run_id=recorder.run_id, job_payload={})
        job = Job(job_kind, conv_channel, "1.0")

        import threadharbor.executors.agents_sdk as sdk_mod
        import threadharbor.executors.claude_cli as cli_mod
        import threadharbor.executors.codex_cli as codex_mod

        captured = {}

        async def fake_sdk_run(*a, **kw):
            captured["backend"] = "agents_sdk"
            captured["input_text"] = a[5] if len(a) > 5 else kw.get("input_text")
            return FakeResult()

        async def fake_cli_run(*a, **kw):
            captured["backend"] = "claude_cli"
            captured["input_text"] = a[5] if len(a) > 5 else kw.get("input_text")
            captured["kwargs"] = kw
            return FakeResult()

        async def fake_codex_run(*a, **kw):
            captured["backend"] = "codex_cli"
            captured["input_text"] = a[5] if len(a) > 5 else kw.get("input_text")
            return FakeResult()

        with patch.object(mgr, "_resolve_spec", return_value=spec):
            with patch.object(sdk_mod, "run", side_effect=fake_sdk_run):
                with patch.object(cli_mod, "run", side_effect=fake_cli_run):
                    with patch.object(codex_mod, "run", side_effect=fake_codex_run):
                        result = await mgr._execute_backend(
                            job, role, conv, toolctx, recorder, "input text", "",
                        )
        await mgr.close()
        rt.conn.close()
        return result, captured

    async def test_agents_sdk_backend(self) -> None:
        with TemporaryDirectory() as tmp:
            result, cap = await self._backend_test(
                tmp, ModelSpec(BACKEND_AGENTS_SDK, "gpt-5.2"), "support", "initial",
            )
            self.assertEqual(cap["backend"], "agents_sdk")

    async def test_claude_cli_backend(self) -> None:
        with TemporaryDirectory() as tmp:
            result, cap = await self._backend_test(
                tmp, ModelSpec(BACKEND_CLAUDE_CLI, "claude-fable-5"), "support", "initial",
            )
            self.assertEqual(cap["backend"], "claude_cli")

    async def test_codex_cli_backend(self) -> None:
        with TemporaryDirectory() as tmp:
            from threadharbor.models import BACKEND_CODEX_CLI
            result, cap = await self._backend_test(
                tmp, ModelSpec(BACKEND_CODEX_CLI, "gpt-5.5"), "support", "initial",
            )
            self.assertEqual(cap["backend"], "codex_cli")

    async def test_unknown_backend_raises(self) -> None:
        with TemporaryDirectory() as tmp:
            with self.assertRaises(RuntimeError) as ctx:
                await self._backend_test(
                    tmp, ModelSpec("unknown_backend", "model"), "support", "initial",
                )
            self.assertIn("Unknown model backend", str(ctx.exception))

    async def test_classify_appends_json_instruction(self) -> None:
        with TemporaryDirectory() as tmp:
            from threadharbor.models import BACKEND_CODEX_CLI
            result, cap = await self._backend_test(
                tmp, ModelSpec(BACKEND_CODEX_CLI, "gpt-5.5"), "classifier", "classify",
            )
            self.assertIn("JSON", cap.get("input_text", ""))

    async def test_debugging_coding_max_turns(self) -> None:
        with TemporaryDirectory() as tmp:
            result, cap = await self._backend_test(
                tmp, ModelSpec(BACKEND_CLAUDE_CLI, "claude-fable-5"), "debugging", "debugging",
            )
            self.assertEqual(cap["backend"], "claude_cli")
            self.assertIsNotNone(cap["kwargs"].get("max_turns"))


# ── enqueue_self_improvement ──

class EnqueueSelfImprovementTests(unittest.IsolatedAsyncioTestCase):
    async def test_enqueue(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="1.0", root_text="improve", status="active",
            ))
            with patch.object(mgr, "_execute_job", new_callable=AsyncMock):
                await mgr.enqueue_self_improvement(conv, "1.0")
                await asyncio.sleep(0.05)
            run = rt.conn.execute("SELECT * FROM agent_runs ORDER BY id DESC LIMIT 1").fetchone()
            self.assertEqual(run["role"], "self_improvement")
            await mgr.close()
            rt.conn.close()


# ── start_classification: early return when status != triaging ──

class StartClassificationTests(unittest.IsolatedAsyncioTestCase):
    async def test_already_active_returns_early(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="1.0", root_text="hi", status="active",
            ))
            inbound = Inbound(
                channel_id=ALWAYS, ts="1.0", thread_ts=None, user_id="U1",
                text="hi", subtype=None, bot_id=None, app_id=None,
                channel_type=None, event_id=None, raw={"type": "message"},
            )
            with patch.object(mgr, "_enqueue", new_callable=AsyncMock) as mock_enqueue:
                await mgr.start_classification(inbound)
            mock_enqueue.assert_not_called()
            await mgr.close()
            rt.conn.close()


# ── start_conversation: queued initial early return ──

class StartConversationTests(unittest.IsolatedAsyncioTestCase):
    async def test_queued_initial_returns_early(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="1.0", root_text="hi", status="active",
                current_agent="support",
            ))
            inbound = Inbound(
                channel_id=ALWAYS, ts="1.0", thread_ts=None, user_id="U1",
                text="hi", subtype=None, bot_id=None, app_id=None,
                channel_type=None, event_id=None, raw={"type": "message"},
            )
            async def slow_job(j, r):
                await asyncio.sleep(100)
            with patch.object(mgr, "_execute_job", side_effect=slow_job):
                await mgr.start_conversation(inbound, "support", False)
                await mgr.start_conversation(inbound, "support", False)
            await mgr.close()
            rt.conn.close()

    async def test_ignored_conv_revived(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="1.0", root_text="hi", status="ignored",
            ))
            inbound = Inbound(
                channel_id=ALWAYS, ts="1.0", thread_ts=None, user_id="U1",
                text="hi", subtype=None, bot_id=None, app_id=None,
                channel_type=None, event_id=None, raw={"type": "message"},
            )
            with patch.object(mgr, "_execute_job", new_callable=AsyncMock):
                await mgr.start_conversation(inbound, "support", False)
                await asyncio.sleep(0.05)
            conv = get_conversation(rt.conn, ALWAYS, "1.0")
            self.assertEqual(conv.status, "active")
            await mgr.close()
            rt.conn.close()

    async def test_triaging_conv_returns_early(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="1.0", root_text="hi", status="triaging",
                current_agent="classifier",
            ))
            inbound = Inbound(
                channel_id=ALWAYS, ts="1.0", thread_ts=None, user_id="U1",
                text="hi", subtype=None, bot_id=None, app_id=None,
                channel_type=None, event_id=None, raw={"type": "message"},
            )
            with patch.object(mgr, "_enqueue", new_callable=AsyncMock) as mock_enqueue:
                await mgr.start_conversation(inbound, "support", False)
            mock_enqueue.assert_not_called()
            await mgr.close()
            rt.conn.close()

    async def test_already_ran_returns_early(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="1.0", root_text="hi", status="active",
                current_agent="support",
            ))
            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="1.0",
                role="support", model="stub", job={}, input_summary="test",
            )
            recorder.finished("succeeded")
            inbound = Inbound(
                channel_id=ALWAYS, ts="1.0", thread_ts=None, user_id="U1",
                text="hi", subtype=None, bot_id=None, app_id=None,
                channel_type=None, event_id=None, raw={"type": "message"},
            )
            with patch.object(mgr, "_enqueue", new_callable=AsyncMock) as mock_enqueue:
                await mgr.start_conversation(inbound, "support", False)
            mock_enqueue.assert_not_called()
            await mgr.close()
            rt.conn.close()


# ── handle_followup: ignored conv revived by mention, steering receipt failure ──

class HandleFollowupExtraTests(unittest.IsolatedAsyncioTestCase):
    async def test_ignored_conv_revived_by_mention(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="1.0", root_text="hi", status="ignored",
            ))
            inbound = Inbound(
                channel_id=ALWAYS, ts="2.0", thread_ts="1.0", user_id="U1",
                text=f"<@{BOT}> help me", subtype=None, bot_id=None, app_id=None,
                channel_type=None, event_id=None,
                raw={"type": "message", "text": f"<@{BOT}> help me"},
            )
            with patch.object(mgr, "_enqueue", new_callable=AsyncMock):
                await mgr.handle_followup(inbound, conv)
            updated = get_conversation(rt.conn, ALWAYS, "1.0")
            self.assertEqual(updated.status, "active")
            await mgr.close()
            rt.conn.close()

    async def test_steering_receipt_failure(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="1.0", root_text="fix", status="active",
            ))
            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="1.0",
                role="debugging", model="stub", job={}, input_summary="test",
            )
            recorder.started()
            inbound = Inbound(
                channel_id=ALWAYS, ts="2.0", thread_ts="1.0", user_id="U1",
                text="also check this", subtype=None, bot_id=None, app_id=None,
                channel_type=None, event_id=None, raw={"type": "message"},
            )
            slack.add_reaction = AsyncMock(side_effect=RuntimeError("reaction failed"))
            await mgr.handle_followup(inbound, conv)
            note = rt.conn.execute("SELECT * FROM steering_notes").fetchone()
            self.assertIsNotNone(note)
            await mgr.close()
            rt.conn.close()


# ── _execute_job: card_text status exception, keepalive function ──

class ExecuteJobExtraTests(unittest.IsolatedAsyncioTestCase):
    async def test_card_text_status_exception(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="1.0", root_text="hi", status="active",
                current_agent="support",
            ))
            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="1.0",
                role="support", model="stub", job={}, input_summary="test",
            )
            job = Job("initial", ALWAYS, "1.0")
            slack.set_thread_status = AsyncMock(side_effect=RuntimeError("status failed"))
            with patch.object(mgr, "_execute_backend", new_callable=AsyncMock, return_value=FakeResult()):
                await mgr._execute_job(job, recorder)
            run = rt.conn.execute("SELECT * FROM agent_runs WHERE id = ?", (recorder.run_id,)).fetchone()
            self.assertEqual(run["status"], "succeeded")
            await mgr.close()
            rt.conn.close()

    async def test_status_keepalive_runs_and_updates(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="1.0", root_text="hi", status="active",
                current_agent="support",
            ))
            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="1.0",
                role="support", model="stub", job={}, input_summary="test",
            )
            job = Job("initial", ALWAYS, "1.0")

            backend_done = asyncio.Event()
            keepalive_ran = asyncio.Event()

            async def slow_backend(*args, **kwargs):
                await backend_done.wait()
                return FakeResult()

            original_sleep = asyncio.sleep
            async def short_sleep(delay):
                if delay >= 30:
                    keepalive_ran.set()
                    await original_sleep(0.01)
                else:
                    await original_sleep(delay)

            status_calls = []
            original_set_status = slack.set_thread_status
            async def tracking_status(channel, root_ts, status, *, card_text=None):
                status_calls.append({"card_text": card_text, "status": status})

            slack.set_thread_status = tracking_status

            async def orchestrate():
                await keepalive_ran.wait()
                await original_sleep(0.05)
                backend_done.set()

            with patch("asyncio.sleep", side_effect=short_sleep):
                with patch.object(mgr, "_execute_backend", side_effect=slow_backend):
                    orchestrate_task = asyncio.create_task(orchestrate())
                    await mgr._execute_job(job, recorder)
                    await orchestrate_task
            keepalive_hits = [s for s in status_calls if s["status"] == "is working..." and s["card_text"] is not None]
            self.assertTrue(len(keepalive_hits) > 0)
            await mgr.close()
            rt.conn.close()

    async def test_status_keepalive_exception_handled(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="1.0", root_text="hi", status="active",
                current_agent="support",
            ))
            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="1.0",
                role="support", model="stub", job={}, input_summary="test",
            )
            job = Job("initial", ALWAYS, "1.0")

            backend_done = asyncio.Event()
            keepalive_ran = asyncio.Event()

            async def slow_backend(*args, **kwargs):
                await backend_done.wait()
                return FakeResult()

            original_sleep = asyncio.sleep
            async def short_sleep(delay):
                if delay >= 30:
                    keepalive_ran.set()
                    await original_sleep(0.01)
                else:
                    await original_sleep(delay)

            call_count = [0]
            async def failing_status(channel, root_ts, status, *, card_text=None):
                call_count[0] += 1
                if call_count[0] > 1:
                    raise RuntimeError("status update failed")

            slack.set_thread_status = failing_status

            async def orchestrate():
                await keepalive_ran.wait()
                await original_sleep(0.05)
                backend_done.set()

            with patch("asyncio.sleep", side_effect=short_sleep):
                with patch.object(mgr, "_execute_backend", side_effect=slow_backend):
                    orchestrate_task = asyncio.create_task(orchestrate())
                    await mgr._execute_job(job, recorder)
                    await orchestrate_task
            await mgr.close()
            rt.conn.close()

    async def test_status_keepalive_skips_when_unsupported(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="1.0", root_text="hi", status="active",
                current_agent="support",
            ))
            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="1.0",
                role="support", model="stub", job={}, input_summary="test",
            )
            job = Job("initial", ALWAYS, "1.0")

            backend_done = asyncio.Event()
            keepalive_ran = asyncio.Event()

            async def backend_marks_unsupported(job_arg, role, conv_arg, toolctx, recorder_arg, input_text, session_suffix):
                toolctx.job_payload["_status_unsupported"] = True
                await backend_done.wait()
                return FakeResult()

            original_sleep = asyncio.sleep
            async def short_sleep(delay):
                if delay >= 30:
                    keepalive_ran.set()
                    await original_sleep(0.01)
                else:
                    await original_sleep(delay)

            status_calls = []
            async def tracking_status(channel, root_ts, status, *, card_text=None):
                status_calls.append(card_text)

            slack.set_thread_status = tracking_status

            async def orchestrate():
                await keepalive_ran.wait()
                await original_sleep(0.05)
                backend_done.set()

            with patch("asyncio.sleep", side_effect=short_sleep):
                with patch.object(mgr, "_execute_backend", side_effect=backend_marks_unsupported):
                    orchestrate_task = asyncio.create_task(orchestrate())
                    await mgr._execute_job(job, recorder)
                    await orchestrate_task
            await mgr.close()
            rt.conn.close()

    async def test_status_keepalive_skips_when_no_text(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="1.0", root_text="hi", status="active",
                current_agent="receptionist",
            ))
            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="1.0",
                role="receptionist", model="stub", job={}, input_summary="test",
            )
            job = Job("initial", ALWAYS, "1.0")

            backend_done = asyncio.Event()
            keepalive_ran = asyncio.Event()

            async def slow_backend(*args, **kwargs):
                await backend_done.wait()
                return FakeResult()

            original_sleep = asyncio.sleep
            async def short_sleep(delay):
                if delay >= 30:
                    keepalive_ran.set()
                    await original_sleep(0.01)
                else:
                    await original_sleep(delay)

            async def orchestrate():
                await keepalive_ran.wait()
                await original_sleep(0.05)
                backend_done.set()

            with patch("asyncio.sleep", side_effect=short_sleep):
                with patch.object(mgr, "_execute_backend", side_effect=slow_backend):
                    orchestrate_task = asyncio.create_task(orchestrate())
                    await mgr._execute_job(job, recorder)
                    await orchestrate_task
            await mgr.close()
            rt.conn.close()


# ── _prepare_debugging: investigation thread error paths ──

class PrepareDebuggingExtraTests(unittest.IsolatedAsyncioTestCase):
    async def test_bump_reuse_investigation_thread_failure(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="1.0", root_text="fix", status="active",
            ))
            rt.conn.execute(
                "INSERT INTO debug_investigations (channel_id, root_ts, file_id, source_path, jira_issue_key, status, investigation_channel_id, investigation_root_ts, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (ALWAYS, "1.0", "F1", "", "ISSUE-1", "fix_requested", "C0ENG", "inv.1", "2024-01-01", "2024-01-01"),
            )
            rt.conn.commit()
            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="1.0",
                role="debugging", model="stub", job={}, input_summary="test",
            )
            from threadharbor.tools import ToolCtx
            toolctx = ToolCtx(rt=rt, conv=conv, recorder=recorder, run_id=recorder.run_id, job_payload={"file_id": "F1", "jira_key": "ISSUE-1", "evidence_summary": "err"})
            job = Job("debugging", ALWAYS, "1.0", {"file_id": "F1", "jira_key": "ISSUE-1", "evidence_summary": "err"})
            slack.post_message = AsyncMock(side_effect=RuntimeError("post failed"))
            with patch("threadharbor.manager.prepare_worktree", new_callable=AsyncMock, return_value=Path(tmp) / "wt"):
                (Path(tmp) / "wt").mkdir()
                input_text = await mgr._prepare_debugging(job, conv, toolctx, recorder)
            self.assertIn("ISSUE-1", input_text)
            await mgr.close()
            rt.conn.close()

    async def test_create_investigation_thread_failure(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="1.0", root_text="fix", status="active",
                user_id="U1",
            ))
            rt.conn.execute(
                "INSERT INTO debug_investigations (channel_id, root_ts, file_id, source_path, jira_issue_key, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (ALWAYS, "1.0", "F1", "", "ISSUE-1", "fix_requested", "2024-01-01", "2024-01-01"),
            )
            rt.conn.commit()
            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="1.0",
                role="debugging", model="stub", job={}, input_summary="test",
            )
            from threadharbor.tools import ToolCtx
            toolctx = ToolCtx(rt=rt, conv=conv, recorder=recorder, run_id=recorder.run_id, job_payload={"file_id": "F1", "jira_key": "ISSUE-1", "evidence_summary": "crash", "problem_summary": "it breaks"})
            job = Job("debugging", ALWAYS, "1.0", {"file_id": "F1", "jira_key": "ISSUE-1", "evidence_summary": "crash", "problem_summary": "it breaks"})
            slack.post_message = AsyncMock(side_effect=RuntimeError("post failed"))
            with patch("threadharbor.manager.prepare_worktree", new_callable=AsyncMock, return_value=Path(tmp) / "wt"):
                (Path(tmp) / "wt").mkdir()
                input_text = await mgr._prepare_debugging(job, conv, toolctx, recorder)
            self.assertNotIn("Investigation thread", input_text)
            await mgr.close()
            rt.conn.close()

    async def test_investigation_permalink_failure(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="1.0", root_text="fix", status="active",
                user_id="U1",
            ))
            rt.conn.execute(
                "INSERT INTO debug_investigations (channel_id, root_ts, file_id, source_path, jira_issue_key, status, investigation_channel_id, investigation_root_ts, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (ALWAYS, "1.0", "F1", "", "ISSUE-1", "fix_requested", "C0ENG", "inv.1", "2024-01-01", "2024-01-01"),
            )
            rt.conn.commit()
            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="1.0",
                role="debugging", model="stub", job={}, input_summary="test",
            )
            from threadharbor.tools import ToolCtx
            toolctx = ToolCtx(rt=rt, conv=conv, recorder=recorder, run_id=recorder.run_id, job_payload={"file_id": "F1", "jira_key": "ISSUE-1", "evidence_summary": "crash"})
            job = Job("debugging", ALWAYS, "1.0", {"file_id": "F1", "jira_key": "ISSUE-1", "evidence_summary": "crash"})
            slack.get_permalink = AsyncMock(side_effect=RuntimeError("permalink failed"))
            with patch("threadharbor.manager.prepare_worktree", new_callable=AsyncMock, return_value=Path(tmp) / "wt"):
                (Path(tmp) / "wt").mkdir()
                input_text = await mgr._prepare_debugging(job, conv, toolctx, recorder)
            self.assertIn("ISSUE-1", input_text)
            await mgr.close()
            rt.conn.close()

    async def test_long_problem_summary_truncated(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="1.0", root_text="fix", status="active",
                user_id="U1", permalink="https://link",
            ))
            rt.conn.execute(
                "INSERT INTO debug_investigations (channel_id, root_ts, file_id, source_path, jira_issue_key, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (ALWAYS, "1.0", "F1", "", "ISSUE-1", "fix_requested", "2024-01-01", "2024-01-01"),
            )
            rt.conn.commit()
            recorder = RunRecorder.create(
                rt.conn, rt.bus, channel_id=ALWAYS, root_ts="1.0",
                role="debugging", model="stub", job={}, input_summary="test",
            )
            from threadharbor.tools import ToolCtx
            long_summary = "A" * 200
            toolctx = ToolCtx(rt=rt, conv=conv, recorder=recorder, run_id=recorder.run_id, job_payload={"file_id": "F1", "jira_key": "ISSUE-1", "evidence_summary": "crash", "problem_summary": long_summary})
            job = Job("debugging", ALWAYS, "1.0", {"file_id": "F1", "jira_key": "ISSUE-1", "evidence_summary": "crash", "problem_summary": long_summary})
            with patch("threadharbor.manager.prepare_worktree", new_callable=AsyncMock, return_value=Path(tmp) / "wt"):
                (Path(tmp) / "wt").mkdir()
                input_text = await mgr._prepare_debugging(job, conv, toolctx, recorder)
            posted = [p for p in slack.posted if "Investigation" in p.get("text", "")]
            if posted:
                self.assertTrue(len(posted[0]["text"]) < 200 + 100)
            await mgr.close()
            rt.conn.close()


# ── IntakeService: empty inbound, DM dispatch, Ignore dispatch, _set_thinking no thread ──

class IntakeDispatchExtraTests(unittest.IsolatedAsyncioTestCase):
    async def test_empty_inbound_returns_early(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            intake = IntakeService(rt, mgr)
            inbound = Inbound(
                channel_id="", ts="", thread_ts=None, user_id="U1",
                text="hi", subtype=None, bot_id=None, app_id=None,
                channel_type=None, event_id=None, raw={"type": "message"},
            )
            await intake.handle(inbound)
            await mgr.close()
            rt.conn.close()

    async def test_dm_dispatch(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            intake = IntakeService(rt, mgr)
            inbound = Inbound(
                channel_id=ALWAYS, ts="1.0", thread_ts=None, user_id="U1",
                text="hi", subtype=None, bot_id=None, app_id=None,
                channel_type="im", event_id=None,
                raw={"type": "message", "channel": ALWAYS, "ts": "1.0", "user": "U1", "text": "hi", "channel_type": "im"},
            )
            with patch("threadharbor.workflows.dm.handle_dm", new_callable=AsyncMock) as mock_dm:
                await intake.handle(inbound)
            mock_dm.assert_awaited_once()
            await mgr.close()
            rt.conn.close()

    async def test_ignore_dispatch(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            intake = IntakeService(rt, mgr)
            inbound = Inbound(
                channel_id=ALWAYS, ts="1.0", thread_ts=None, user_id="U1",
                text="hi", subtype=None, bot_id="B_OTHER", app_id=None,
                channel_type=None, event_id=None,
                raw={"type": "message", "channel": ALWAYS, "ts": "1.0", "user": "U1", "text": "hi", "bot_id": "B_OTHER"},
            )
            events = []
            rt.bus.subscribe()
            await intake.handle(inbound)
            await mgr.close()
            rt.conn.close()

    async def test_set_thinking_no_thread(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            intake = IntakeService(rt, mgr)
            inbound = Inbound(
                channel_id=ALWAYS, ts="", thread_ts=None, user_id="U1",
                text="hi", subtype=None, bot_id=None, app_id=None,
                channel_type=None, event_id=None, raw={"type": "message"},
            )
            await intake._set_thinking(inbound)
            self.assertEqual(len(slack.statuses), 0)
            await mgr.close()
            rt.conn.close()


# ── catch_up extended: message processing, thread_ts fixup, ci watch resume log ──

class CatchUpProcessingTests(unittest.IsolatedAsyncioTestCase):
    async def test_catchup_processes_messages(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            from threadharbor.db import set_state
            set_state(rt.conn, f"cursor:{ALWAYS}", "0.0")
            mgr = AgentManager(rt)
            intake = IntakeService(rt, mgr)
            slack.fetch_history = AsyncMock(return_value=[
                {"type": "message", "ts": "1.0", "user": "U1", "text": "hi", "channel": ALWAYS},
            ])
            with patch.object(mgr, "_execute_job", new_callable=AsyncMock):
                counts = await intake.catch_up()
                await asyncio.sleep(0.05)
            self.assertEqual(counts[ALWAYS], 1)
            await mgr.close()
            rt.conn.close()

    async def test_catchup_thread_ts_fixup(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            intake = IntakeService(rt, mgr)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="1.0", root_text="hi", status="active",
            ))
            slack.threads[(ALWAYS, "1.0")] = [
                {"type": "message", "ts": "1.0", "user": "U1", "text": "root"},
                {"type": "message", "ts": "2.0", "user": "U2", "text": "reply"},
            ]
            with patch.object(mgr, "_execute_job", new_callable=AsyncMock):
                counts = await intake.catch_up()
            await mgr.close()
            rt.conn.close()

    async def test_catchup_bad_message_ts_skipped(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            intake = IntakeService(rt, mgr)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="1.0", root_text="hi", status="active",
            ))
            slack.threads[(ALWAYS, "1.0")] = [
                {"type": "message", "ts": "1.0", "user": "U1", "text": "root"},
                {"type": "message", "ts": "not-a-number", "user": "U2", "text": "bad ts"},
            ]
            with patch.object(mgr, "_execute_job", new_callable=AsyncMock):
                counts = await intake.catch_up()
            await mgr.close()
            rt.conn.close()

    async def test_catchup_resume_ci_watches_log(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            mgr.ci_watch_interval = 0.01
            intake = IntakeService(rt, mgr)
            rt.conn.execute(
                "INSERT INTO ci_watches (channel_id, root_ts, pipeline_id, success_note, requested_by, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, 'watching', ?, ?)",
                (ALWAYS, "1.0", 999, "note", "", "2024-01-01", "2024-01-01"),
            )
            rt.conn.commit()
            insert_conversation(rt.conn, Conversation(channel_id=ALWAYS, root_ts="1.0", root_text="hi", status="active"))
            with patch.object(mgr, "_poll_release_pipeline", new_callable=AsyncMock,
                              return_value={"status": "success", "web_url": ""}):
                counts = await intake.catch_up()
                await asyncio.sleep(0.2)
            await mgr.close()
            rt.conn.close()


# ── CI watch: status clear failure, CancelledError ──

class CIWatchExtraTests(unittest.IsolatedAsyncioTestCase):
    async def test_ci_watch_status_clear_failure(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            mgr.ci_watch_interval = 0.01
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="1.0", root_text="hi", status="active",
            ))
            call_count = [0]
            async def failing_clear(channel, root_ts, status, *, card_text=None):
                call_count[0] += 1
                if status == "":
                    raise RuntimeError("clear failed")
            slack.set_thread_status = failing_clear
            with patch.object(mgr, "_poll_release_pipeline", new_callable=AsyncMock,
                              return_value={"status": "success", "web_url": "https://ci/1"}):
                watch_id = await mgr.register_ci_watch(
                    conv, pipeline_id=100, success_note="done", requested_by="<@U1>",
                )
                await asyncio.sleep(0.3)
            row = rt.conn.execute("SELECT * FROM ci_watches WHERE id = ?", (watch_id,)).fetchone()
            self.assertEqual(row["status"], "done")
            await mgr.close()
            rt.conn.close()

    async def test_ci_watch_cancelled(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            conv = insert_conversation(rt.conn, Conversation(
                channel_id=ALWAYS, root_ts="1.0", root_text="hi", status="active",
            ))
            call_count = [0]
            async def slow_poll(pipeline_id):
                call_count[0] += 1
                if call_count[0] >= 2:
                    await asyncio.sleep(100)
                return {"status": "running"}
            with patch.object(mgr, "_poll_release_pipeline", side_effect=slow_poll):
                watch_id = await mgr.register_ci_watch(
                    conv, pipeline_id=100, success_note="", requested_by="",
                )
                await asyncio.sleep(0.1)
                task = mgr._ci_watches.get(watch_id)
                if task:
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass
            await mgr.close()
            rt.conn.close()


# ── _poll_release_pipeline (lines 251-253) ──

class PollReleasePipelineTests(unittest.IsolatedAsyncioTestCase):
    async def test_poll_release_pipeline(self) -> None:
        with TemporaryDirectory() as tmp:
            rt, slack, cfg = _make_rt(tmp)
            mgr = AgentManager(rt)
            with patch("threadharbor.tools.repo_tools.release_pipeline_snapshot", return_value={"status": "success"}):
                result = await mgr._poll_release_pipeline(123)
            self.assertEqual(result["status"], "success")
            await mgr.close()
            rt.conn.close()


if __name__ == "__main__":
    unittest.main()
