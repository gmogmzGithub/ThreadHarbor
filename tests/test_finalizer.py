"""Tests for threadharbor/workflows/finalizer.py — bring from 0% to 100% line coverage.

Uses real local git repos in temp dirs to exercise the full finalize pipeline:
validate guardrails, run validation, commit+push, update live checkout.
"""

from __future__ import annotations

import os
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock, patch

from threadharbor import db
from threadharbor.bus import Bus
from threadharbor.config import Config, DEFAULT_CONFIG_PATH
from threadharbor.convo import Conversation, insert_conversation
from threadharbor.runs import RunRecorder
from threadharbor.runtime import Runtime
from threadharbor.workflows.finalizer import (
    PROTECTED_PATHS,
    RECEIPT_SUFFIX,
    VALIDATION_COMMANDS,
    FinalizerError,
    _changed_paths,
    _commit_and_push,
    _update_live_checkout,
    finalize,
    run_validation,
    validate_guardrails,
)

ENV = {
    "SLACK_BOT_TOKEN": "xoxb-test-not-real",
    "SUPPORT_ENGINEERING_CHANNEL_ID": "C0ENG",
}

_GIT_ENV = {
    "HOME": os.path.expanduser("~"),
    "PATH": os.environ.get("PATH", os.defpath),
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_AUTHOR_NAME": "test",
    "GIT_AUTHOR_EMAIL": "test@test.com",
    "GIT_COMMITTER_NAME": "test",
    "GIT_COMMITTER_EMAIL": "test@test.com",
}


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=True, env=_GIT_ENV, timeout=30, check=True,
    )


def _init_bare(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "--bare")
    return path


def _init_repo_with_guardrails(path: Path, *, branch: str = "main") -> Path:
    """Create a repo with guardrail files committed on the given branch."""
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", branch)
    # An empty clone has no checked-out branch yet; make the requested branch
    # explicit before creating the first commit.
    _git(path, "checkout", "-B", branch)
    (path / "AGENTS.md").write_text("# AGENTS\n", encoding="utf-8")
    tools_dir = path / "threadharbor" / "tools"
    tools_dir.mkdir(parents=True, exist_ok=True)
    (tools_dir / "slack_tools.py").write_text("# Tools\n", encoding="utf-8")
    _git(path, "add", "-A")
    _git(path, "commit", "-m", "initial")
    return path


def _clone_from_bare(bare: Path, dest: Path, *, branch: str = "main") -> Path:
    subprocess.run(
        ["git", "clone", str(bare), str(dest)],
        capture_output=True, text=True, env=_GIT_ENV, timeout=30, check=True,
    )
    remote_ref = subprocess.run(
        ["git", "-C", str(dest), "show-ref", "--verify", "--quiet",
         f"refs/remotes/origin/{branch}"],
        capture_output=True, text=True, env=_GIT_ENV, timeout=30,
    )
    if remote_ref.returncode == 0:
        _git(dest, "checkout", "-B", branch, f"origin/{branch}")
    else:
        _git(dest, "checkout", "-B", branch)
    return dest


class ChangedPathsTests(unittest.TestCase):
    def test_detects_new_and_modified_files(self) -> None:
        with TemporaryDirectory() as tmp:
            repo = _init_repo_with_guardrails(Path(tmp) / "repo")
            _git(repo, "remote", "add", "origin", str(repo))
            _git(repo, "fetch", "origin")
            (repo / "new_file.py").write_text("print('hi')\n", encoding="utf-8")
            _git(repo, "add", "new_file.py")
            paths = _changed_paths(repo, "main")
            self.assertIn("new_file.py", paths)


class ValidateGuardrailsTests(unittest.TestCase):
    def test_clean_passes(self) -> None:
        with TemporaryDirectory() as tmp:
            repo = _init_repo_with_guardrails(Path(tmp) / "repo")
            _git(repo, "remote", "add", "origin", str(repo))
            _git(repo, "fetch", "origin")
            validate_guardrails(repo, "main")

    def test_protected_file_modified_raises(self) -> None:
        with TemporaryDirectory() as tmp:
            repo = _init_repo_with_guardrails(Path(tmp) / "repo")
            _git(repo, "remote", "add", "origin", str(repo))
            _git(repo, "fetch", "origin")
            (repo / ".env").write_text("SECRET=x\n", encoding="utf-8")
            _git(repo, "add", ".env")
            with self.assertRaises(FinalizerError) as ctx:
                validate_guardrails(repo, "main")
            self.assertIn(".env", str(ctx.exception))


class RunValidationTests(unittest.TestCase):
    def test_passing_validation(self) -> None:
        with TemporaryDirectory() as tmp:
            repo = _init_repo_with_guardrails(Path(tmp) / "repo")
            tests_dir = repo / "tests"
            tests_dir.mkdir()
            (tests_dir / "__init__.py").write_text("", encoding="utf-8")
            (tests_dir / "test_noop.py").write_text(
                "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): pass\n",
                encoding="utf-8",
            )
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "add tests")
            with patch("threadharbor.workflows.finalizer.VALIDATION_COMMANDS", [
                (sys.executable, "-c", "import sys; sys.exit(0)"),
            ]):
                run_validation(repo)

    def test_failing_validation_raises(self) -> None:
        with TemporaryDirectory() as tmp:
            repo = _init_repo_with_guardrails(Path(tmp) / "repo")
            with patch("threadharbor.workflows.finalizer.VALIDATION_COMMANDS", [
                (sys.executable, "-c", "import sys; sys.exit(1)"),
            ]):
                with self.assertRaises(FinalizerError) as ctx:
                    run_validation(repo)
                self.assertIn("Validation failed", str(ctx.exception))


class CommitAndPushTests(unittest.TestCase):
    def _setup_repos(self, tmp: str) -> tuple[Path, Path, Path]:
        bare = _init_bare(Path(tmp) / "origin.git")
        repo = _init_repo_with_guardrails(Path(tmp) / "source")
        _git(repo, "remote", "add", "origin", str(bare))
        _git(repo, "push", "origin", "main")
        worktree_path = Path(tmp) / "worktree"
        _git(repo, "worktree", "add", "-b", "fix-branch", str(worktree_path), "main")
        return bare, repo, worktree_path

    def test_commit_and_push_clean_worktree_no_ahead_raises(self) -> None:
        with TemporaryDirectory() as tmp:
            _, repo, wt = self._setup_repos(tmp)
            with self.assertRaises(FinalizerError) as ctx:
                _commit_and_push(wt, "main", "test commit")
            self.assertIn("No changes", str(ctx.exception))

    def test_commit_and_push_with_changes(self) -> None:
        with TemporaryDirectory() as tmp:
            bare, repo, wt = self._setup_repos(tmp)
            (wt / "improvement.py").write_text("# improvement\n", encoding="utf-8")
            sha = _commit_and_push(wt, "main", "test improvement")
            self.assertTrue(len(sha) >= 7)

    def test_commit_and_push_already_committed(self) -> None:
        with TemporaryDirectory() as tmp:
            bare, repo, wt = self._setup_repos(tmp)
            (wt / "improvement.py").write_text("# improvement\n", encoding="utf-8")
            _git(wt, "add", "-A")
            _git(wt, "commit", "-m", "pre-committed")
            sha = _commit_and_push(wt, "main", "test improvement")
            self.assertTrue(len(sha) >= 7)

    def test_commit_and_push_conflict_rebase(self) -> None:
        with TemporaryDirectory() as tmp:
            bare, repo, wt = self._setup_repos(tmp)
            (wt / "file_a.py").write_text("# a\n", encoding="utf-8")
            competing = Path(tmp) / "competing"
            _clone_from_bare(bare, competing)
            (competing / "file_b.py").write_text("# b\n", encoding="utf-8")
            _git(competing, "add", "-A")
            _git(competing, "commit", "-m", "competing change")
            _git(competing, "push", "origin", "main")
            with patch("threadharbor.workflows.finalizer.run_validation"):
                sha = _commit_and_push(wt, "main", "rebased commit")
            self.assertTrue(len(sha) >= 7)


    def test_push_fails_all_attempts(self) -> None:
        with TemporaryDirectory() as tmp:
            bare, repo, wt = self._setup_repos(tmp)
            (wt / "file_a.py").write_text("# a\n", encoding="utf-8")
            from threadharbor.workflows import finalizer as _fin_mod
            real_run_git = _fin_mod.run_git

            def fake_run_git(repo_path, *args, check=True):
                if args[0] == "push":
                    return subprocess.CompletedProcess(args, returncode=1, stdout="", stderr="push rejected")
                if args[0] == "rebase" and len(args) > 1 and args[1].startswith("origin/"):
                    return subprocess.CompletedProcess(args, returncode=0, stdout="", stderr="")
                return real_run_git(repo_path, *args, check=check)

            with patch.object(_fin_mod, "run_git", side_effect=fake_run_git):
                with patch.object(_fin_mod, "run_validation"):
                    with self.assertRaises(FinalizerError) as ctx:
                        _commit_and_push(wt, "main", "will fail")
            self.assertIn("Push failed", str(ctx.exception))

    def test_rebase_conflict_aborts(self) -> None:
        with TemporaryDirectory() as tmp:
            bare, repo, wt = self._setup_repos(tmp)
            (wt / "conflict_file.txt").write_text("worktree version\n", encoding="utf-8")
            _git(wt, "add", "-A")
            _git(wt, "commit", "-m", "worktree change")
            competing = Path(tmp) / "competing"
            _clone_from_bare(bare, competing)
            (competing / "conflict_file.txt").write_text("competing version\n", encoding="utf-8")
            _git(competing, "add", "-A")
            _git(competing, "commit", "-m", "competing change to same file")
            _git(competing, "push", "origin", "main")
            with self.assertRaises(FinalizerError) as ctx:
                _commit_and_push(wt, "main", "will conflict")
            self.assertIn("Rebase onto origin/main failed", str(ctx.exception))

    def test_ancestor_check_fails(self) -> None:
        with TemporaryDirectory() as tmp:
            bare, repo, wt = self._setup_repos(tmp)
            (wt / "file.py").write_text("# file\n", encoding="utf-8")
            from threadharbor.workflows import finalizer as _fin_mod
            real_run_git = _fin_mod.run_git

            def tracking_run_git(repo_path, *args, check=True):
                if args[0] == "merge-base" and "--is-ancestor" in args:
                    return subprocess.CompletedProcess(args, returncode=1, stdout="", stderr="")
                return real_run_git(repo_path, *args, check=check)
            with patch.object(_fin_mod, "run_git", side_effect=tracking_run_git):
                with self.assertRaises(FinalizerError) as ctx:
                    _commit_and_push(wt, "main", "test")
            self.assertIn("does not contain", str(ctx.exception))


class UpdateLiveCheckoutTests(unittest.TestCase):
    def test_successful_ff(self) -> None:
        with TemporaryDirectory() as tmp:
            bare = _init_bare(Path(tmp) / "origin.git")
            live = _clone_from_bare(bare, Path(tmp) / "live")
            _init_repo_with_guardrails(live, branch="main")
            _git(live, "push", "origin", "main")
            wt = Path(tmp) / "worktree"
            _clone_from_bare(bare, wt)
            (wt / "change.py").write_text("# change\n", encoding="utf-8")
            _git(wt, "add", "-A")
            _git(wt, "commit", "-m", "update")
            _git(wt, "push", "origin", "main")
            sha = _git(wt, "rev-parse", "HEAD").stdout.strip()
            _update_live_checkout(live, "main", sha)

    def test_wrong_branch_raises(self) -> None:
        with TemporaryDirectory() as tmp:
            repo = _init_repo_with_guardrails(Path(tmp) / "repo")
            _git(repo, "checkout", "-b", "other")
            with self.assertRaises(FinalizerError) as ctx:
                _update_live_checkout(repo, "main", "abc123")
            self.assertIn("expected 'main'", str(ctx.exception))

    def test_dirty_checkout_stashed(self) -> None:
        with TemporaryDirectory() as tmp:
            bare = _init_bare(Path(tmp) / "origin.git")
            live = _clone_from_bare(bare, Path(tmp) / "live")
            _init_repo_with_guardrails(live, branch="main")
            _git(live, "push", "origin", "main")
            wt = Path(tmp) / "worktree_src"
            _clone_from_bare(bare, wt)
            (wt / "change.py").write_text("# change\n", encoding="utf-8")
            _git(wt, "add", "-A")
            _git(wt, "commit", "-m", "update")
            _git(wt, "push", "origin", "main")
            sha = _git(wt, "rev-parse", "HEAD").stdout.strip()
            (live / "local_edit.txt").write_text("local\n", encoding="utf-8")
            _update_live_checkout(live, "main", sha)
            self.assertTrue((live / "local_edit.txt").is_file())

    def test_ff_fail_raises(self) -> None:
        with TemporaryDirectory() as tmp:
            bare = _init_bare(Path(tmp) / "origin.git")
            live = _clone_from_bare(bare, Path(tmp) / "live")
            _init_repo_with_guardrails(live, branch="main")
            _git(live, "push", "origin", "main")
            (live / "conflict.py").write_text("# conflict\n", encoding="utf-8")
            _git(live, "add", "-A")
            _git(live, "commit", "-m", "local diverge")
            wt = Path(tmp) / "worktree_src"
            _clone_from_bare(bare, wt)
            (wt / "other.py").write_text("# other\n", encoding="utf-8")
            _git(wt, "add", "-A")
            _git(wt, "commit", "-m", "remote update")
            _git(wt, "push", "origin", "main")
            sha = _git(wt, "rev-parse", "HEAD").stdout.strip()
            with self.assertRaises(FinalizerError) as ctx:
                _update_live_checkout(live, "main", sha)
            self.assertIn("fast-forward failed", str(ctx.exception))


    def test_stash_pop_failure_raises(self) -> None:
        with TemporaryDirectory() as tmp:
            bare = _init_bare(Path(tmp) / "origin.git")
            live = _clone_from_bare(bare, Path(tmp) / "live")
            _init_repo_with_guardrails(live, branch="main")
            _git(live, "push", "origin", "main")
            wt = Path(tmp) / "worktree_src"
            _clone_from_bare(bare, wt)
            (wt / "change.py").write_text("# change\n", encoding="utf-8")
            _git(wt, "add", "-A")
            _git(wt, "commit", "-m", "update")
            _git(wt, "push", "origin", "main")
            sha = _git(wt, "rev-parse", "HEAD").stdout.strip()
            (live / "local_edit.txt").write_text("local\n", encoding="utf-8")
            from threadharbor.workflows import finalizer as _fin_mod
            real_run_git = _fin_mod.run_git
            def patched_run_git(repo_path, *args, check=True):
                if args[0] == "stash" and len(args) > 1 and args[1] == "pop":
                    return subprocess.CompletedProcess(args, returncode=1, stdout="", stderr="conflict on pop")
                return real_run_git(repo_path, *args, check=check)
            with patch.object(_fin_mod, "run_git", side_effect=patched_run_git):
                with self.assertRaises(FinalizerError) as ctx:
                    _update_live_checkout(live, "main", sha)
            self.assertIn("restoring local changes failed", str(ctx.exception))

    def test_live_checkout_ancestor_check_fails(self) -> None:
        with TemporaryDirectory() as tmp:
            bare = _init_bare(Path(tmp) / "origin.git")
            live = _clone_from_bare(bare, Path(tmp) / "live")
            _init_repo_with_guardrails(live, branch="main")
            _git(live, "push", "origin", "main")
            wt = Path(tmp) / "worktree_src"
            _clone_from_bare(bare, wt)
            (wt / "change.py").write_text("# change\n", encoding="utf-8")
            _git(wt, "add", "-A")
            _git(wt, "commit", "-m", "update")
            _git(wt, "push", "origin", "main")
            sha = _git(wt, "rev-parse", "HEAD").stdout.strip()
            from threadharbor.workflows import finalizer as _fin_mod
            real_run_git = _fin_mod.run_git
            def patched_run_git(repo_path, *args, check=True):
                if args[0] == "merge-base" and "--is-ancestor" in args:
                    return subprocess.CompletedProcess(args, returncode=1, stdout="", stderr="")
                return real_run_git(repo_path, *args, check=check)
            with patch.object(_fin_mod, "run_git", side_effect=patched_run_git):
                with self.assertRaises(FinalizerError) as ctx:
                    _update_live_checkout(live, "main", sha)
            self.assertIn("does not contain", str(ctx.exception))


class FinalizeIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def _setup(self, tmp_path: Path):
        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        cfg.state_db = tmp_path / "state.sqlite"
        cfg.local_dir = tmp_path / "local"
        cfg.local_dir.mkdir()
        cfg.support_branch = "main"
        conn = db.connect(cfg.state_db)
        db.init_schema(conn)
        slack = AsyncMock()
        slack.post_message = AsyncMock(return_value="receipt.ts")
        rt = Runtime(cfg=cfg, conn=conn, bus=Bus(), slack=slack)
        conv = Conversation(channel_id="C1", root_ts="1.0", root_text="improve")
        insert_conversation(conn, conv)
        recorder = RunRecorder.create(
            conn, rt.bus, channel_id="C1", root_ts="1.0",
            role="self_improvement", model="stub", job={}, input_summary="test",
        )
        return cfg, conn, rt, conv, recorder

    async def test_finalize_no_request_row(self) -> None:
        with TemporaryDirectory() as tmp:
            cfg, conn, rt, conv, recorder = await self._setup(Path(tmp))
            from threadharbor.tools import ToolCtx
            ctx = ToolCtx(rt=rt, conv=conv, recorder=recorder, run_id=recorder.run_id,
                          worktree=Path(tmp) / "wt", job_payload={"source_ts": "1.0"})
            result = await finalize(ctx, commit_message="test", summary="test improvement")
            self.assertIn("No self-improvement request", result)
            conn.close()

    async def test_finalize_already_finalized(self) -> None:
        with TemporaryDirectory() as tmp:
            cfg, conn, rt, conv, recorder = await self._setup(Path(tmp))
            conn.execute(
                "INSERT INTO self_improvement_requests "
                "(channel_id, root_ts, source_ts, source_text, approval_status, status, "
                "commit_sha, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("C1", "1.0", "1.0", "improve", "approved", "complete", "abc123",
                 "2024-01-01", "2024-01-01"),
            )
            conn.commit()
            from threadharbor.tools import ToolCtx
            ctx = ToolCtx(rt=rt, conv=conv, recorder=recorder, run_id=recorder.run_id,
                          worktree=Path(tmp), job_payload={"source_ts": "1.0"})
            result = await finalize(ctx, commit_message="test", summary="test")
            self.assertIn("Already finalized", result)
            conn.close()

    async def test_finalize_no_worktree(self) -> None:
        with TemporaryDirectory() as tmp:
            cfg, conn, rt, conv, recorder = await self._setup(Path(tmp))
            conn.execute(
                "INSERT INTO self_improvement_requests "
                "(channel_id, root_ts, source_ts, source_text, approval_status, status, "
                "created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                ("C1", "1.0", "1.0", "improve", "approved", "queued",
                 "2024-01-01", "2024-01-01"),
            )
            conn.commit()
            from threadharbor.tools import ToolCtx
            ctx = ToolCtx(rt=rt, conv=conv, recorder=recorder, run_id=recorder.run_id,
                          worktree=None, job_payload={"source_ts": "1.0"})
            result = await finalize(ctx, commit_message="test", summary="test")
            self.assertIn("No worktree", result)
            conn.close()

    async def test_finalize_error_posts_failure(self) -> None:
        with TemporaryDirectory() as tmp:
            cfg, conn, rt, conv, recorder = await self._setup(Path(tmp))
            conn.execute(
                "INSERT INTO self_improvement_requests "
                "(channel_id, root_ts, source_ts, source_text, approval_status, status, "
                "created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                ("C1", "1.0", "1.0", "improve", "approved", "queued",
                 "2024-01-01", "2024-01-01"),
            )
            conn.commit()
            wt = Path(tmp) / "worktree"
            wt.mkdir()
            from threadharbor.tools import ToolCtx
            ctx = ToolCtx(rt=rt, conv=conv, recorder=recorder, run_id=recorder.run_id,
                          worktree=wt, job_payload={"source_ts": "1.0"})
            with patch("threadharbor.workflows.finalizer.validate_guardrails", side_effect=FinalizerError("guardrails broken")):
                result = await finalize(ctx, commit_message="test", summary="test")
            self.assertIn("guardrails broken", result)
            rt.slack.post_message.assert_awaited()
            row = conn.execute("SELECT * FROM self_improvement_requests").fetchone()
            self.assertEqual(row["status"], "blocked")
            conn.close()

    async def test_finalize_success_end_to_end(self) -> None:
        with TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg, conn, rt, conv, recorder = await self._setup(tmp_path)
            bare = _init_bare(tmp_path / "origin.git")
            live = _clone_from_bare(bare, tmp_path / "live")
            _init_repo_with_guardrails(live, branch="main")
            _git(live, "push", "origin", "main")
            wt = tmp_path / "worktree_src"
            _clone_from_bare(bare, wt)
            (wt / "AGENTS.md").write_text("# AGENTS\nCritical privacy boundary\n", encoding="utf-8")
            tools_dir = wt / "threadharbor" / "tools"
            tools_dir.mkdir(parents=True, exist_ok=True)
            (tools_dir / "slack_tools.py").write_text("assert_safe_public_text\n", encoding="utf-8")
            (wt / "improvement.py").write_text("# improvement\n", encoding="utf-8")
            cfg.support_repo = live
            cfg.support_branch = "main"
            conn.execute(
                "INSERT INTO self_improvement_requests "
                "(channel_id, root_ts, source_ts, source_text, approval_status, status, "
                "created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                ("C1", "1.0", "1.0", "improve", "approved", "queued",
                 "2024-01-01", "2024-01-01"),
            )
            conn.commit()
            from threadharbor.tools import ToolCtx
            ctx = ToolCtx(rt=rt, conv=conv, recorder=recorder, run_id=recorder.run_id,
                          worktree=wt, job_payload={"source_ts": "1.0"})
            with patch("threadharbor.workflows.finalizer.VALIDATION_COMMANDS", [
                (sys.executable, "-c", "import sys; sys.exit(0)"),
            ]):
                result = await finalize(ctx, commit_message="test improvement", summary="made it better")
            self.assertIn("Finalized", result)
            self.assertIn("pushed", result)
            row = conn.execute("SELECT * FROM self_improvement_requests").fetchone()
            self.assertEqual(row["status"], "complete")
            self.assertTrue(len(row["commit_sha"]) >= 7)
            conn.close()


if __name__ == "__main__":
    unittest.main()
