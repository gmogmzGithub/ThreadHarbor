"""Repo tools coverage: git worktree, shell, merge requests, pipelines, publish."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock, patch

from agents.tool_context import ToolContext

from threadharbor import db
from threadharbor.bus import Bus
from threadharbor.config import Config, DEFAULT_CONFIG_PATH
from threadharbor.convo import Conversation, insert_conversation
from threadharbor.runs import RunRecorder
from threadharbor.runtime import Runtime
from threadharbor.tools import ToolCtx
from threadharbor.tools.repo_tools import (
    MAX_SHELL_OUTPUT,
    PIPELINE_ACTIVE_STATUSES,
    _format_pipeline,
    _gitlab_api,
    _gitlab_host,
    _gitlab_project_path,
    _glab_command,
    _pipeline_snapshot,
    abandon_fix,
    check_pipeline,
    create_merge_request,
    finalize_self_improvement,
    merge_merge_request,
    prepare_worktree,
    publish_debug_result,
    push_branch_update,
    release_pipeline_snapshot,
    remove_worktree,
    repo_shell,
    run_git,
    scrubbed_env,
    wait_for_pipeline,
    wait_for_release_pipeline,
    watch_release_pipeline,
)

ENV = {
    "SLACK_BOT_TOKEN": "xoxb-test-not-real",
    "SUPPORT_ENGINEERING_CHANNEL_ID": "C0ENG",
}


class FakeSlack:
    def __init__(self) -> None:
        self.posted: list[dict] = []
        self.reactions: list[dict] = []

    async def post_message(self, channel, text, *, thread_ts=None) -> str:
        self.posted.append({"channel": channel, "text": text, "thread_ts": thread_ts})
        return f"{len(self.posted)}.000000"

    async def add_reaction(self, channel, ts, name) -> None:
        self.reactions.append({"channel": channel, "ts": ts, "name": name})

    async def upload_file_reply(self, channel, root_ts, path, text, *, alt_text=None, visibility_timeout_seconds=None) -> str:
        self.posted.append({"channel": channel, "text": text, "file": str(path)})
        return f"{len(self.posted)}.000000"


def _init_git_repo(path: Path, *, bare: bool = False) -> None:
    args = ["git", "init"] + (["--bare"] if bare else ["-b", "main"])
    subprocess.run(args, cwd=str(path), capture_output=True, check=True)
    if not bare:
        subprocess.run(["git", "config", "user.email", "test@test.com"], cwd=str(path), capture_output=True, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=str(path), capture_output=True, check=True)
        (path / "README.md").write_text("init")
        subprocess.run(["git", "add", "."], cwd=str(path), capture_output=True, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=str(path), capture_output=True, check=True)


def _init_repo_with_origin(tmp: str) -> tuple[Path, Path]:
    origin = Path(tmp) / "origin.git"
    origin.mkdir()
    _init_git_repo(origin, bare=True)
    repo = Path(tmp) / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    subprocess.run(["git", "remote", "add", "origin", str(origin)], cwd=str(repo), capture_output=True, check=True)
    subprocess.run(["git", "push", "-u", "origin", "main"], cwd=str(repo), capture_output=True, check=True)
    return repo, origin


# -- install_repo_skills (multi-repo skills overlay) --

class InstallRepoSkillsTests(unittest.IsolatedAsyncioTestCase):
    def _skills_clone(self, root: Path, name: str, skills: list, top_level=False):
        clone = root / name
        base = clone if top_level else clone / "skills"
        for sk in skills:
            d = base / sk
            d.mkdir(parents=True)
            (d / "SKILL.md").write_text("---\ndescription: x\n---\nbody")
        (clone / ".git").mkdir(parents=True, exist_ok=True)
        return clone

    async def test_links_into_both_cli_locations(self) -> None:
        from threadharbor.tools.repo_tools import install_repo_skills
        from types import SimpleNamespace
        with TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            allowed = tmp / "root"; allowed.mkdir()
            self._skills_clone(allowed, "example-runbooks", ["example-dfr", "example-trino-logs"])
            wt = tmp / "wt"; wt.mkdir()
            codex = tmp / "codex"
            cfg = SimpleNamespace(skills_repos=("git@github.com:example/e/example-runbooks.git",))
            out = await install_repo_skills(cfg, wt, allowed_root=allowed, codex_skills_root=codex)
            self.assertEqual(sorted(out["linked"]), ["example-dfr", "example-trino-logs"])
            self.assertTrue((wt / ".claude" / "skills" / "example-dfr").is_symlink())
            self.assertTrue((codex / "example-trino-logs").is_symlink())

    async def test_top_level_layout_discovered(self) -> None:
        from threadharbor.tools.repo_tools import install_repo_skills
        from types import SimpleNamespace
        with TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            allowed = tmp / "root"; allowed.mkdir()
            self._skills_clone(allowed, "sk", ["only"], top_level=True)
            wt = tmp / "wt"; wt.mkdir()
            cfg = SimpleNamespace(skills_repos=("git@github.com:example/e/sk.git",))
            out = await install_repo_skills(cfg, wt, allowed_root=allowed, codex_skills_root=tmp / "cx")
            self.assertEqual(out["linked"], ["only"])

    async def test_codex_real_entry_not_clobbered(self) -> None:
        from threadharbor.tools.repo_tools import install_repo_skills
        from types import SimpleNamespace
        with TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            allowed = tmp / "root"; allowed.mkdir()
            self._skills_clone(allowed, "sk", ["dfr"])
            wt = tmp / "wt"; wt.mkdir()
            codex = tmp / "codex"; (codex / "dfr").mkdir(parents=True)  # a REAL dir
            (codex / "dfr" / "SKILL.md").write_text("operator's own")
            cfg = SimpleNamespace(skills_repos=("git@github.com:example/e/sk.git",))
            out = await install_repo_skills(cfg, wt, allowed_root=allowed, codex_skills_root=codex)
            self.assertIn("codex:dfr (real entry)", out["skipped"])
            self.assertFalse((codex / "dfr").is_symlink())  # untouched
            self.assertTrue((wt / ".claude" / "skills" / "dfr").is_symlink())  # claude still linked

    async def test_bad_skills_repo_never_raises(self) -> None:
        from threadharbor.tools.repo_tools import install_repo_skills
        from types import SimpleNamespace
        with TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            wt = tmp / "wt"; wt.mkdir()
            # non-corp url that ensure_repo will refuse -> caught, empty result
            cfg = SimpleNamespace(skills_repos=("git@github.com:evil/x.git",))
            out = await install_repo_skills(cfg, wt, allowed_root=tmp / "r", codex_skills_root=tmp / "cx")
            self.assertEqual(out["linked"], [])

    async def test_no_skills_repos_is_noop(self) -> None:
        from threadharbor.tools.repo_tools import install_repo_skills
        from types import SimpleNamespace
        with TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            wt = tmp / "wt"; wt.mkdir()
            out = await install_repo_skills(SimpleNamespace(skills_repos=()), wt,
                                            allowed_root=tmp, codex_skills_root=tmp / "cx")
            self.assertEqual(out, {"linked": [], "skipped": []})

    async def test_idempotent_relink(self) -> None:
        from threadharbor.tools.repo_tools import install_repo_skills
        from types import SimpleNamespace
        with TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            allowed = tmp / "root"; allowed.mkdir()
            self._skills_clone(allowed, "sk", ["dfr"])
            wt = tmp / "wt"; wt.mkdir()
            cfg = SimpleNamespace(skills_repos=("git@github.com:example/e/sk.git",))
            k = dict(allowed_root=allowed, codex_skills_root=tmp / "cx")
            await install_repo_skills(cfg, wt, **k)
            out = await install_repo_skills(cfg, wt, **k)  # second pass
            self.assertEqual(out["linked"], ["dfr"])  # replaced own symlink cleanly

    async def test_empty_skills_repo_links_nothing(self) -> None:
        from threadharbor.tools.repo_tools import install_repo_skills
        from types import SimpleNamespace
        with TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            allowed = tmp / "root"; allowed.mkdir()
            clone = allowed / "sk"; (clone / ".git").mkdir(parents=True)  # no skills
            cfg = SimpleNamespace(skills_repos=("git@github.com:example/e/sk.git",))
            out = await install_repo_skills(cfg, tmp / "wt", allowed_root=allowed,
                                            codex_skills_root=tmp / "cx")
            self.assertEqual(out["linked"], [])  # _discover returns []

    async def test_claude_real_entry_skipped(self) -> None:
        from threadharbor.tools.repo_tools import install_repo_skills
        from types import SimpleNamespace
        with TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            allowed = tmp / "root"; allowed.mkdir()
            self._skills_clone(allowed, "sk", ["dfr"])
            wt = tmp / "wt"
            real = wt / ".claude" / "skills" / "dfr"; real.mkdir(parents=True)
            (real / "SKILL.md").write_text("real")  # a real dir, not our symlink
            cfg = SimpleNamespace(skills_repos=("git@github.com:example/e/sk.git",))
            out = await install_repo_skills(cfg, wt, allowed_root=allowed,
                                            codex_skills_root=tmp / "cx")
            self.assertIn("claude:dfr (real entry)", out["skipped"])

    async def test_link_exception_is_swallowed(self) -> None:
        from unittest.mock import patch
        from threadharbor.tools.repo_tools import install_repo_skills
        from types import SimpleNamespace
        with TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            allowed = tmp / "root"; allowed.mkdir()
            self._skills_clone(allowed, "sk", ["dfr"])
            cfg = SimpleNamespace(skills_repos=("git@github.com:example/e/sk.git",))
            with patch.object(Path, "symlink_to", side_effect=OSError("boom")):
                out = await install_repo_skills(cfg, tmp / "wt", allowed_root=allowed,
                                                codex_skills_root=tmp / "cx")
            self.assertEqual(out["linked"], [])  # never raised

    def test_discover_prefers_skills_subtree(self) -> None:
        from threadharbor.tools.repo_tools import _discover_skill_dirs
        with TemporaryDirectory() as tmp:
            clone = Path(tmp)
            (clone / "skills" / "a").mkdir(parents=True)
            (clone / "skills" / "a" / "SKILL.md").write_text("x")
            (clone / "b").mkdir()
            (clone / "b" / "SKILL.md").write_text("x")  # top-level, should be ignored
            found = _discover_skill_dirs(clone)
            self.assertEqual([f.name for f in found], ["a"])


# -- _project_repo_dir (multi-repo project resolution) --

class ProjectRepoDirTests(unittest.TestCase):
    def _ctx(self, tmp, *, worktree=None, target=""):
        from types import SimpleNamespace
        cfg = Config.load(DEFAULT_CONFIG_PATH, env={"SLACK_BOT_TOKEN": "x"})
        rt = SimpleNamespace(cfg=cfg)
        return SimpleNamespace(rt=rt, worktree=worktree,
                               job_payload={"target_repo": target} if target else {})

    def test_defaults_to_product_repo(self) -> None:
        from threadharbor.tools.repo_tools import _project_repo_dir
        with TemporaryDirectory() as tmp:
            c = self._ctx(tmp)
            self.assertEqual(_project_repo_dir(c), c.rt.cfg.product_repo)

    def test_prefers_worktree(self) -> None:
        from threadharbor.tools.repo_tools import _project_repo_dir
        with TemporaryDirectory() as tmp:
            wt = Path(tmp) / "wt"; wt.mkdir()
            c = self._ctx(tmp, worktree=wt)
            self.assertEqual(_project_repo_dir(c), wt)

    def test_target_repo_resolves_when_no_worktree(self) -> None:
        from threadharbor.tools.repo_tools import _project_repo_dir
        from threadharbor.config import RepositoryConfig
        with TemporaryDirectory() as tmp:
            c = self._ctx(tmp, target="example")
            foreign = RepositoryConfig(name="example", git_url="git@github.com:example/e/x.git",
                                       path=Path(tmp) / "example")
            c.rt.cfg.repositories = (*c.rt.cfg.repositories, foreign)
            self.assertEqual(_project_repo_dir(c), foreign.path)


# -- ensure_repo / clone guards --

class EnsureRepoTests(unittest.IsolatedAsyncioTestCase):
    def _cfg(self, tmp, *, is_product=False, git_url="", path=None, name="example"):
        from types import SimpleNamespace
        return SimpleNamespace(
            name=name, git_url=git_url, is_product=is_product,
            path=path if path is not None else Path(tmp) / "threadharbor-workspace" / name,
            default_branch="main",
        )

    def test_public_git_url_forms(self) -> None:
        from threadharbor.tools.repo_tools import _is_allowed_git_url
        self.assertTrue(_is_allowed_git_url("git@github.com:example/project.git"))
        self.assertTrue(_is_allowed_git_url("ssh://git@gitlab.com/example/project.git"))
        self.assertTrue(_is_allowed_git_url("https://bitbucket.org/example/project.git"))
        self.assertFalse(_is_allowed_git_url("git@unknown.example:example/project.git"))
        self.assertFalse(_is_allowed_git_url("file:///tmp/project.git"))
        self.assertFalse(_is_allowed_git_url(""))

    async def test_existing_repo_freshened_not_recloned(self) -> None:
        from threadharbor.tools.repo_tools import ensure_repo
        with TemporaryDirectory() as tmp:
            repo, origin = _init_repo_with_origin(tmp)
            cfg = self._cfg(tmp, is_product=True, path=repo)
            out = await ensure_repo(cfg, allowed_root=Path(tmp), freshen=True)
            self.assertEqual(out, repo)  # returned as-is

    async def test_missing_product_repo_errors(self) -> None:
        from threadharbor.tools.repo_tools import ensure_repo
        with TemporaryDirectory() as tmp:
            cfg = self._cfg(tmp, is_product=True, path=Path(tmp) / "gone")
            with self.assertRaises(RuntimeError):
                await ensure_repo(cfg, allowed_root=Path(tmp))

    async def test_foreign_repo_cloned_on_first_use(self) -> None:
        from threadharbor.tools.repo_tools import ensure_repo
        with TemporaryDirectory() as tmp:
            # a corp-looking origin is faked by monkeypatching the host check
            _repo, origin = _init_repo_with_origin(tmp)
            dest = Path(tmp) / "threadharbor-workspace" / "example"
            cfg = self._cfg(tmp, git_url=f"git@github.com:example/example/x.git", path=dest)
            with patch("threadharbor.tools.repo_tools._is_allowed_git_url", return_value=True), \
                 patch("threadharbor.tools.repo_tools.subprocess.run") as run:
                run.return_value = MagicMock(returncode=0, stderr="", stdout="")
                # simulate clone creating the .git dir
                def side(*a, **k):
                    dest.mkdir(parents=True, exist_ok=True)
                    (dest / ".git").mkdir(exist_ok=True)
                    return MagicMock(returncode=0, stderr="", stdout="")
                run.side_effect = side
                out = await ensure_repo(cfg, allowed_root=Path(tmp))
            self.assertEqual(out, dest.resolve())
            clone_cmd = run.call_args_list[0][0][0]
            self.assertIn("clone", clone_cmd)
            self.assertIn("core.hooksPath=/dev/null", clone_cmd)  # hooks disabled

    async def test_non_corp_url_refused(self) -> None:
        from threadharbor.tools.repo_tools import ensure_repo
        with TemporaryDirectory() as tmp:
            cfg = self._cfg(tmp, git_url="git@unknown.example:evil/x.git",
                            path=Path(tmp) / "threadharbor-workspace" / "evil")
            with self.assertRaises(RuntimeError) as ctx:
                await ensure_repo(cfg, allowed_root=Path(tmp))
            self.assertIn("unsupported git URL", str(ctx.exception))

    async def test_clone_failure_surfaces(self) -> None:
        from threadharbor.tools.repo_tools import ensure_repo
        with TemporaryDirectory() as tmp:
            dest = Path(tmp) / "threadharbor-workspace" / "example"
            cfg = self._cfg(tmp, git_url="git@github.com:example/example/x.git", path=dest)
            with patch("threadharbor.tools.repo_tools.subprocess.run",
                       return_value=MagicMock(returncode=1, stderr="auth failed", stdout="")):
                with self.assertRaises(RuntimeError) as ctx:
                    await ensure_repo(cfg, allowed_root=Path(tmp))
            self.assertIn("clone failed", str(ctx.exception))

    async def test_clone_dest_traversal_refused(self) -> None:
        from threadharbor.tools.repo_tools import ensure_repo
        with TemporaryDirectory() as tmp:
            cfg = self._cfg(tmp, git_url="git@github.com:example/example/x.git",
                            path=Path(tmp) / "threadharbor-workspace" / ".." / ".." / "escape")
            with self.assertRaises(RuntimeError) as ctx:
                await ensure_repo(cfg, allowed_root=Path(tmp) / "threadharbor-workspace")
            self.assertIn("escapes", str(ctx.exception))


# -- scrubbed_env --

class ScrubbedEnvTests(unittest.TestCase):
    def test_secrets_removed(self) -> None:
        with patch.dict(os.environ, {"SECRET_KEY": "s", "MY_TOKEN": "t", "SAFE_VAR": "ok"}, clear=False):
            env = scrubbed_env()
        self.assertNotIn("SECRET_KEY", env)
        self.assertNotIn("MY_TOKEN", env)
        self.assertIn("SAFE_VAR", env)

    def test_defaults_set(self) -> None:
        env = scrubbed_env()
        self.assertIn("HOME", env)
        self.assertIn("PATH", env)
        self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")


# -- run_git --

class RunGitTests(unittest.TestCase):
    def test_success(self) -> None:
        with TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            _init_git_repo(repo)
            result = run_git(repo, "status")
            self.assertEqual(result.returncode, 0)

    def test_failure_raises(self) -> None:
        with TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            _init_git_repo(repo)
            with self.assertRaises(RuntimeError):
                run_git(repo, "checkout", "nonexistent-branch")

    def test_failure_no_check(self) -> None:
        with TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            _init_git_repo(repo)
            result = run_git(repo, "checkout", "nonexistent-branch", check=False)
            self.assertNotEqual(result.returncode, 0)


# -- prepare_worktree / remove_worktree --

class WorktreeTests(unittest.IsolatedAsyncioTestCase):
    async def test_prepare_and_remove(self) -> None:
        with TemporaryDirectory() as tmp:
            repo, origin = _init_repo_with_origin(tmp)
            dest = Path(tmp) / "wt" / "fix-branch"
            wt = await prepare_worktree(repo, "main", dest, "fix-branch")
            self.assertTrue(wt.is_dir())
            self.assertTrue((wt / "README.md").is_file())
            await remove_worktree(repo, wt)

    async def test_prepare_not_a_repo(self) -> None:
        with TemporaryDirectory() as tmp:
            not_repo = Path(tmp) / "empty"
            not_repo.mkdir()
            with self.assertRaises(RuntimeError):
                await prepare_worktree(not_repo, "main", Path(tmp) / "wt", "br")

    async def test_prepare_replaces_existing(self) -> None:
        with TemporaryDirectory() as tmp:
            repo, origin = _init_repo_with_origin(tmp)
            dest = Path(tmp) / "wt" / "replace-branch"
            await prepare_worktree(repo, "main", dest, "replace-branch")
            # Clean up first worktree branch before recreating
            await remove_worktree(repo, dest)
            dest2 = Path(tmp) / "wt" / "replace-branch2"
            await prepare_worktree(repo, "main", dest2, "replace-branch2")
            self.assertTrue(dest2.is_dir())
            await remove_worktree(repo, dest2)

    async def test_prepare_removes_stale_dest(self) -> None:
        with TemporaryDirectory() as tmp:
            repo, origin = _init_repo_with_origin(tmp)
            dest = Path(tmp) / "wt" / "stale-branch"
            await prepare_worktree(repo, "main", dest, "stale-branch")
            self.assertTrue(dest.is_dir())
            run_git(repo, "branch", "-D", "stale-branch", check=False)
            wt = await prepare_worktree(repo, "main", dest, "stale-branch2")
            self.assertTrue(wt.is_dir())
            self.assertTrue((wt / "README.md").is_file())
            await remove_worktree(repo, wt)


# -- repo_shell --

class RepoShellTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        cfg.state_db = Path(self.tmp.name) / "state.sqlite"
        cfg.sessions_db = Path(self.tmp.name) / "sessions.sqlite"
        self.conn = db.connect(cfg.state_db)
        db.init_schema(self.conn)
        self.rt = Runtime(cfg=cfg, conn=self.conn, bus=Bus(), slack=FakeSlack())  # type: ignore[arg-type]
        self.conv = insert_conversation(
            self.conn,
            Conversation(channel_id="C0HELP", root_ts="100.000", root_text="help"),
        )

    async def asyncTearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

    def _toolctx(self, worktree=None) -> ToolCtx:
        recorder = RunRecorder.create(
            self.conn, self.rt.bus, channel_id="C0HELP", root_ts="100.000",
            role="debugging", model="test", job={}, input_summary="t",
        )
        return ToolCtx(rt=self.rt, conv=self.conv, recorder=recorder, run_id=recorder.run_id, worktree=worktree)

    async def _invoke(self, tool, ctx, **kwargs) -> str:
        payload = json.dumps(kwargs)
        wrapper = ToolContext(context=ctx, tool_name=tool.name, tool_call_id="t1", tool_arguments=payload)
        return await tool.on_invoke_tool(wrapper, payload)

    async def test_no_worktree(self) -> None:
        ctx = self._toolctx()
        result = await self._invoke(repo_shell, ctx, command="ls")
        self.assertEqual(result, "No worktree for this run")

    async def test_success(self) -> None:
        wt = Path(self.tmp.name) / "wt"
        wt.mkdir()
        (wt / "hello.txt").write_text("world")
        ctx = self._toolctx(worktree=wt)
        result = await self._invoke(repo_shell, ctx, command="cat hello.txt")
        self.assertIn("world", result)
        self.assertIn("exit=0", result)

    async def test_command_failure(self) -> None:
        wt = Path(self.tmp.name) / "wt2"
        wt.mkdir()
        ctx = self._toolctx(worktree=wt)
        result = await self._invoke(repo_shell, ctx, command="false")
        self.assertIn("exit=1", result)

    async def test_stderr_included(self) -> None:
        wt = Path(self.tmp.name) / "wt3"
        wt.mkdir()
        ctx = self._toolctx(worktree=wt)
        result = await self._invoke(repo_shell, ctx, command="echo err >&2")
        self.assertIn("stderr", result)

    async def test_timeout(self) -> None:
        wt = Path(self.tmp.name) / "wt4"
        wt.mkdir()
        ctx = self._toolctx(worktree=wt)
        result = await self._invoke(repo_shell, ctx, command="sleep 100", timeout_seconds=1)
        # The timeout clamp ensures minimum of 5s, but we can test the branch
        # by mocking subprocess.run to raise TimeoutExpired
        with patch("threadharbor.tools.repo_tools.subprocess.run", side_effect=subprocess.TimeoutExpired("cmd", 5)):
            result = await self._invoke(repo_shell, ctx, command="sleep 100", timeout_seconds=5)
        self.assertIn("timed out", result)

    async def test_truncation(self) -> None:
        wt = Path(self.tmp.name) / "wt5"
        wt.mkdir()
        ctx = self._toolctx(worktree=wt)
        large_output = "x" * (MAX_SHELL_OUTPUT + 1000)
        with patch("threadharbor.tools.repo_tools.subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout=large_output, stderr="")
            result = await self._invoke(repo_shell, ctx, command="echo big")
        self.assertIn("truncated", result)

    async def test_no_output(self) -> None:
        wt = Path(self.tmp.name) / "wt6"
        wt.mkdir()
        ctx = self._toolctx(worktree=wt)
        result = await self._invoke(repo_shell, ctx, command="true")
        self.assertIn("(no output)", result)


# -- _glab_command --

class GlabCommandTests(unittest.TestCase):
    def test_no_data(self) -> None:
        cmd = _glab_command("GET", "projects/:id/pipelines")
        self.assertEqual(cmd, ["glab", "api", "-X", "GET", "projects/:id/pipelines"])

    def test_with_data(self) -> None:
        cmd = _glab_command("POST", "projects/:id/merge_requests", {"title": "Fix", "source_branch": "fix/1"})
        self.assertIn("-f", cmd)
        self.assertIn("title=Fix", cmd)


# -- _gitlab_api --

class GitlabApiTests(unittest.TestCase):
    def test_glab_json_no_data(self) -> None:
        with patch("shutil.which", return_value="/usr/bin/glab"), \
             patch("threadharbor.tools.repo_tools.subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout='{"id": 1}', stderr="")
            result = _gitlab_api(Path("/repo"), None, "GET", "projects/:id/pipelines")
        self.assertEqual(result, {"id": 1})

    def test_glab_json_with_data(self) -> None:
        with patch("shutil.which", return_value="/usr/bin/glab"), \
             patch("threadharbor.tools.repo_tools.subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout='{"iid": 42}', stderr="")
            result = _gitlab_api(Path("/repo"), None, "POST", "projects/:id/merge_requests",
                                 data={"title": "Fix"})
        self.assertEqual(result["iid"], 42)

    def test_glab_raw(self) -> None:
        with patch("shutil.which", return_value="/usr/bin/glab"), \
             patch("threadharbor.tools.repo_tools.subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout="raw trace output", stderr="")
            result = _gitlab_api(Path("/repo"), None, "GET", "projects/:id/jobs/1/trace", raw=True)
        self.assertEqual(result, "raw trace output")

    def test_glab_error(self) -> None:
        with patch("shutil.which", return_value="/usr/bin/glab"), \
             patch("threadharbor.tools.repo_tools.subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=1, stdout="", stderr="auth error")
            with self.assertRaises(RuntimeError):
                _gitlab_api(Path("/repo"), None, "GET", "projects/:id/pipelines")
            self.assertEqual(mock_run.call_count, 1)  # no retry for generic errors

    def test_glab_invalid_grant_retries_once(self) -> None:
        # glab's OAuth token expires ~2-hourly; the first call in the window
        # loses the refresh race. One retry rides the refreshed token.
        with patch("shutil.which", return_value="/usr/bin/glab"), \
             patch("threadharbor.tools.repo_tools.time.sleep"), \
             patch("threadharbor.tools.repo_tools.subprocess.run") as mock_run:
            mock_run.side_effect = [
                MagicMock(returncode=1, stdout="",
                          stderr='oauth2: "invalid_grant" "expired"'),
                MagicMock(returncode=0, stdout='{"id": 7}', stderr=""),
            ]
            result = _gitlab_api(Path("/repo"), None, "GET", "projects/:id/pipelines")
        self.assertEqual(result, {"id": 7})
        self.assertEqual(mock_run.call_count, 2)

    def test_glab_empty_error_retries_once(self) -> None:
        # The OAuth refresh race can also surface as a failure with EMPTY
        # output; that signature failed release-notes scans every ~2 hours.
        with patch("shutil.which", return_value="/usr/bin/glab"), \
             patch("threadharbor.tools.repo_tools.time.sleep"), \
             patch("threadharbor.tools.repo_tools.subprocess.run") as mock_run:
            mock_run.side_effect = [
                MagicMock(returncode=1, stdout="", stderr="   "),
                MagicMock(returncode=0, stdout='{"id": 9}', stderr=""),
            ]
            result = _gitlab_api(Path("/repo"), None, "GET", "projects/:id/pipelines")
        self.assertEqual(result, {"id": 9})
        self.assertEqual(mock_run.call_count, 2)

    def test_glab_bare_error_banner_retries_once(self) -> None:
        # The race also surfaces as glab's colored "ERROR" banner with no body
        # (ANSI codes + whitespace + ERROR); that still failed scans ~2-hourly.
        banner = "\x1b[0m           \n   \x1b[31;1m  ERROR  \x1b[0m\n"
        with patch("shutil.which", return_value="/usr/bin/glab"), \
             patch("threadharbor.tools.repo_tools.time.sleep"), \
             patch("threadharbor.tools.repo_tools.subprocess.run") as mock_run:
            mock_run.side_effect = [
                MagicMock(returncode=1, stdout="", stderr=banner),
                MagicMock(returncode=0, stdout='{"id": 11}', stderr=""),
            ]
            result = _gitlab_api(Path("/repo"), None, "GET", "projects/:id/pipelines")
        self.assertEqual(result, {"id": 11})
        self.assertEqual(mock_run.call_count, 2)

    def test_glab_real_error_with_body_fails_fast(self) -> None:
        # A genuine API error carries a message body and must NOT be retried.
        with patch("shutil.which", return_value="/usr/bin/glab"), \
             patch("threadharbor.tools.repo_tools.time.sleep"), \
             patch("threadharbor.tools.repo_tools.subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(
                returncode=1, stdout="",
                stderr="  ERROR  \n404 Not Found: project does not exist")
            with self.assertRaises(RuntimeError):
                _gitlab_api(Path("/repo"), None, "GET", "projects/:id/pipelines")
            self.assertEqual(mock_run.call_count, 1)

    def test_glab_invalid_grant_retry_exhausted(self) -> None:
        with patch("shutil.which", return_value="/usr/bin/glab"), \
             patch("threadharbor.tools.repo_tools.time.sleep"), \
             patch("threadharbor.tools.repo_tools.subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(
                returncode=1, stdout="", stderr='oauth2: "invalid_grant" "expired"')
            with self.assertRaises(RuntimeError):
                _gitlab_api(Path("/repo"), None, "GET", "projects/:id/pipelines")
            self.assertEqual(mock_run.call_count, 3)  # initial + two retries

    def test_glab_get_retries_mid_read_reset_but_post_does_not(self) -> None:
        # A VPN flap reset an in-flight GET mid-read ("read: connection reset
        # by peer") after connect-phase retries shipped. GET/HEAD are
        # idempotent — safe to retry even mid-request; writes must not be
        # (the request may have executed).
        reset = ("  ERROR  \n  Read tcp 100.96.121.180:50388->10.118.0.117:443: "
                 "read: connection reset by peer.")
        with patch("shutil.which", return_value="/usr/bin/glab"), \
             patch("threadharbor.tools.repo_tools.time.sleep"), \
             patch("threadharbor.tools.repo_tools.subprocess.run") as mock_run:
            mock_run.side_effect = [
                MagicMock(returncode=1, stdout="", stderr=reset),
                MagicMock(returncode=0, stdout='{"id": 21}', stderr=""),
            ]
            result = _gitlab_api(Path("/repo"), None, "GET", "projects/:id/pipelines")
        self.assertEqual(result, {"id": 21})
        self.assertEqual(mock_run.call_count, 2)
        with patch("shutil.which", return_value="/usr/bin/glab"), \
             patch("threadharbor.tools.repo_tools.time.sleep"), \
             patch("threadharbor.tools.repo_tools.subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=1, stdout="", stderr=reset)
            with self.assertRaises(RuntimeError):
                _gitlab_api(Path("/repo"), None, "POST", "projects/:id/mrs",
                            data={"t": "x"})
            self.assertEqual(mock_run.call_count, 1)  # no retry for a write

    def test_glab_get_retries_http_500_but_post_does_not(self) -> None:
        # GitLab served back-to-back 500s to the release-notes scans; the
        # same GET path serves builds' pipeline waits. Idempotent-only.
        err = MagicMock(returncode=1, stdout="", stderr="glab: 500 Internal Server Error (HTTP 500)")
        with patch("shutil.which", return_value="/usr/bin/glab"), \
             patch("threadharbor.tools.repo_tools.time.sleep"), \
             patch("threadharbor.tools.repo_tools.subprocess.run") as mock_run:
            mock_run.side_effect = [err, MagicMock(returncode=0, stdout='{"id": 33}', stderr="")]
            result = _gitlab_api(Path("/repo"), None, "GET", "projects/:id/pipelines")
        self.assertEqual(result, {"id": 33})
        self.assertEqual(mock_run.call_count, 2)
        with patch("shutil.which", return_value="/usr/bin/glab"), \
             patch("threadharbor.tools.repo_tools.time.sleep"), \
             patch("threadharbor.tools.repo_tools.subprocess.run") as mock_run:
            mock_run.return_value = err
            with self.assertRaises(RuntimeError):
                _gitlab_api(Path("/repo"), None, "POST", "projects/:id/mrs", data={"t": "x"})
            self.assertEqual(mock_run.call_count, 1)

    def test_glab_dns_flap_retries_then_succeeds(self) -> None:
        # The machine's VPN DNS flaps several times a day: "dial tcp: lookup
        # github.com/example: no such host" failed release-notes scans and
        # would fail a build's MR call identically. The request never reached
        # the API, so retrying is safe; the second retry rides the settled
        # resolver.
        dns = ('  ERROR  \n  Get "https://github.com/example/api/v4/x": '
               "dial tcp: lookup github.com/example: no such host.")
        with patch("shutil.which", return_value="/usr/bin/glab"), \
             patch("threadharbor.tools.repo_tools.time.sleep") as slept, \
             patch("threadharbor.tools.repo_tools.subprocess.run") as mock_run:
            mock_run.side_effect = [
                MagicMock(returncode=1, stdout="", stderr=dns),
                MagicMock(returncode=1, stdout="", stderr=dns),
                MagicMock(returncode=0, stdout='{"id": 13}', stderr=""),
            ]
            result = _gitlab_api(Path("/repo"), None, "GET", "projects/:id/pipelines")
        self.assertEqual(result, {"id": 13})
        self.assertEqual(mock_run.call_count, 3)
        self.assertEqual([c.args[0] for c in slept.call_args_list], [2, 5])

    def test_glab_null_response(self) -> None:
        with patch("shutil.which", return_value="/usr/bin/glab"), \
             patch("threadharbor.tools.repo_tools.subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
            result = _gitlab_api(Path("/repo"), None, "GET", "projects/:id/thing")
        self.assertIsNone(result)

    def test_httpx_fallback_success(self) -> None:
        with patch("shutil.which", return_value=None), \
             patch("threadharbor.tools.repo_tools.run_git") as mock_git, \
             patch("threadharbor.tools.repo_tools.httpx.request") as mock_req:
            mock_git.return_value = MagicMock(stdout="https://gitlab.com/org/project.git\n")
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = {"id": 1}
            mock_req.return_value = resp
            result = _gitlab_api(Path("/repo"), "token123", "GET", "projects/:id/pipelines")
        self.assertEqual(result, {"id": 1})

    def test_httpx_fallback_raw(self) -> None:
        with patch("shutil.which", return_value=None), \
             patch("threadharbor.tools.repo_tools.run_git") as mock_git, \
             patch("threadharbor.tools.repo_tools.httpx.request") as mock_req:
            mock_git.return_value = MagicMock(stdout="https://gitlab.com/org/project.git\n")
            resp = MagicMock()
            resp.status_code = 200
            resp.text = "raw content"
            mock_req.return_value = resp
            result = _gitlab_api(Path("/repo"), "token123", "GET", "projects/:id/trace", raw=True)
        self.assertEqual(result, "raw content")

    def test_httpx_fallback_error(self) -> None:
        with patch("shutil.which", return_value=None), \
             patch("threadharbor.tools.repo_tools.run_git") as mock_git, \
             patch("threadharbor.tools.repo_tools.httpx.request") as mock_req:
            mock_git.return_value = MagicMock(stdout="https://gitlab.com/org/project.git\n")
            resp = MagicMock()
            resp.status_code = 404
            resp.text = "not found"
            mock_req.return_value = resp
            with self.assertRaises(RuntimeError):
                _gitlab_api(Path("/repo"), "token123", "GET", "projects/:id/pipelines")

    def test_no_glab_no_token_raises(self) -> None:
        with patch("shutil.which", return_value=None):
            with self.assertRaises(RuntimeError):
                _gitlab_api(Path("/repo"), None, "GET", "projects/:id/pipelines")


# -- _gitlab_project_path / _gitlab_host --

class GitlabProjectPathTests(unittest.TestCase):
    def test_ssh_url(self) -> None:
        with patch("threadharbor.tools.repo_tools.run_git") as mock_git:
            mock_git.return_value = MagicMock(stdout="git@gitlab.com:org/project.git\n")
            result = _gitlab_project_path(Path("/repo"))
        self.assertEqual(result, "org/project")

    def test_https_url(self) -> None:
        with patch("threadharbor.tools.repo_tools.run_git") as mock_git:
            mock_git.return_value = MagicMock(stdout="https://gitlab.com/org/project.git\n")
            result = _gitlab_project_path(Path("/repo"))
        self.assertEqual(result, "org/project")

    def test_unparseable_url(self) -> None:
        with patch("threadharbor.tools.repo_tools.run_git") as mock_git:
            mock_git.return_value = MagicMock(stdout="not-a-url\n")
            with self.assertRaises(RuntimeError):
                _gitlab_project_path(Path("/repo"))


class GitlabHostTests(unittest.TestCase):
    def test_ssh_url(self) -> None:
        with patch("threadharbor.tools.repo_tools.run_git") as mock_git:
            mock_git.return_value = MagicMock(stdout="git@gitlab.example.com:org/project.git\n")
            result = _gitlab_host(Path("/repo"))
        self.assertEqual(result, "gitlab.example.com")

    def test_https_url(self) -> None:
        with patch("threadharbor.tools.repo_tools.run_git") as mock_git:
            mock_git.return_value = MagicMock(stdout="https://gitlab.example.com/org/project.git\n")
            result = _gitlab_host(Path("/repo"))
        self.assertEqual(result, "gitlab.example.com")

    def test_unparseable_url(self) -> None:
        with patch("threadharbor.tools.repo_tools.run_git") as mock_git:
            mock_git.return_value = MagicMock(stdout="garbage\n")
            with self.assertRaises(RuntimeError):
                _gitlab_host(Path("/repo"))


# -- _pipeline_snapshot / _format_pipeline --

class PipelineSnapshotTests(unittest.TestCase):
    def test_error(self) -> None:
        with patch("threadharbor.tools.repo_tools.run_git") as mock_git, \
             patch("threadharbor.tools.repo_tools._gitlab_api", side_effect=RuntimeError("network")):
            mock_git.return_value = MagicMock(stdout="main\n")
            result = _pipeline_snapshot(Path("/repo"), "token")
        self.assertIn("error", result)

    def test_no_pipelines(self) -> None:
        with patch("threadharbor.tools.repo_tools.run_git") as mock_git, \
             patch("threadharbor.tools.repo_tools._gitlab_api", return_value=[]):
            mock_git.return_value = MagicMock(stdout="fix-branch\n")
            result = _pipeline_snapshot(Path("/repo"), "token")
        self.assertEqual(result["status"], "none")
        self.assertEqual(result["branch"], "fix-branch")

    def test_success_running(self) -> None:
        with patch("threadharbor.tools.repo_tools.run_git") as mock_git, \
             patch("threadharbor.tools.repo_tools._gitlab_api", return_value=[{"status": "running", "web_url": "https://ci/1", "id": 1}]):
            mock_git.return_value = MagicMock(stdout="fix-branch\n")
            result = _pipeline_snapshot(Path("/repo"), "token")
        self.assertEqual(result["status"], "running")

    def test_failed_with_jobs(self) -> None:
        calls = [0]

        def api_side_effect(wt, token, method, path, **kwargs):
            calls[0] += 1
            if calls[0] == 1:
                return [{"status": "failed", "web_url": "https://ci/1", "id": 1}]
            elif calls[0] == 2:
                return [{"name": "test_job", "stage": "test", "id": 10}]
            elif calls[0] == 3:
                return "error log output tail"
            return None

        with patch("threadharbor.tools.repo_tools.run_git") as mock_git, \
             patch("threadharbor.tools.repo_tools._gitlab_api", side_effect=api_side_effect):
            mock_git.return_value = MagicMock(stdout="fix-branch\n")
            result = _pipeline_snapshot(Path("/repo"), "token")
        self.assertEqual(result["status"], "failed")
        self.assertEqual(len(result["failed_jobs"]), 1)
        self.assertEqual(result["failed_jobs"][0]["name"], "test_job")
        self.assertIn("trace_tail", result["failed_jobs"][0])

    def test_failed_jobs_trace_error(self) -> None:
        calls = [0]

        def api_side_effect(wt, token, method, path, **kwargs):
            calls[0] += 1
            if calls[0] == 1:
                return [{"status": "failed", "web_url": "https://ci/1", "id": 1}]
            elif calls[0] == 2:
                return [{"name": "test_job", "stage": "test", "id": 10}]
            elif calls[0] == 3:
                raise RuntimeError("trace not available")
            return None

        with patch("threadharbor.tools.repo_tools.run_git") as mock_git, \
             patch("threadharbor.tools.repo_tools._gitlab_api", side_effect=api_side_effect):
            mock_git.return_value = MagicMock(stdout="fix-branch\n")
            result = _pipeline_snapshot(Path("/repo"), "token")
        self.assertEqual(len(result["failed_jobs"]), 1)
        self.assertNotIn("trace_tail", result["failed_jobs"][0])

    def test_failed_jobs_api_error(self) -> None:
        calls = [0]

        def api_side_effect(wt, token, method, path, **kwargs):
            calls[0] += 1
            if calls[0] == 1:
                return [{"status": "canceled", "web_url": "https://ci/1", "id": 1}]
            elif calls[0] == 2:
                raise RuntimeError("jobs endpoint down")
            return None

        with patch("threadharbor.tools.repo_tools.run_git") as mock_git, \
             patch("threadharbor.tools.repo_tools._gitlab_api", side_effect=api_side_effect):
            mock_git.return_value = MagicMock(stdout="fix-branch\n")
            result = _pipeline_snapshot(Path("/repo"), "token")
        self.assertEqual(result["status"], "canceled")
        self.assertEqual(result["failed_jobs"], [])


class FormatPipelineTests(unittest.TestCase):
    def test_error(self) -> None:
        result = _format_pipeline({"error": "network failure"})
        self.assertIn("Pipeline query failed", result)

    def test_none(self) -> None:
        result = _format_pipeline({"status": "none", "branch": "fix"})
        self.assertIn("No pipeline found", result)

    def test_success(self) -> None:
        result = _format_pipeline({"status": "success", "web_url": "https://ci/1", "failed_jobs": []})
        self.assertIn("Pipeline status: success", result)

    def test_with_failed_jobs(self) -> None:
        result = _format_pipeline({
            "status": "failed",
            "web_url": "https://ci/1",
            "failed_jobs": [{"name": "lint", "stage": "test", "trace_tail": "syntax error"}],
        })
        self.assertIn("FAILED JOB lint", result)
        self.assertIn("syntax error", result)

    def test_failed_job_no_trace(self) -> None:
        result = _format_pipeline({
            "status": "failed",
            "web_url": "https://ci/1",
            "failed_jobs": [{"name": "lint", "stage": "test"}],
        })
        self.assertIn("FAILED JOB lint", result)


# -- release_pipeline_snapshot --

class ReleasePipelineSnapshotTests(unittest.TestCase):
    def test_success(self) -> None:
        with patch("threadharbor.tools.repo_tools._gitlab_api") as mock_api:
            mock_api.return_value = {"status": "success", "web_url": "https://ci/1"}
            result = release_pipeline_snapshot(Path("/repo"), "token", 42)
        self.assertEqual(result["status"], "success")

    def test_error(self) -> None:
        with patch("threadharbor.tools.repo_tools._gitlab_api", side_effect=RuntimeError("boom")):
            result = release_pipeline_snapshot(Path("/repo"), "token", 42)
        self.assertIn("error", result)

    def test_failed_with_jobs(self) -> None:
        calls = [0]

        def api_side_effect(repo, token, method, path, **kwargs):
            calls[0] += 1
            if calls[0] == 1:
                return {"status": "failed", "web_url": "https://ci/1"}
            elif calls[0] == 2:
                return [{"name": "deploy", "stage": "deploy"}]
            return None

        with patch("threadharbor.tools.repo_tools._gitlab_api", side_effect=api_side_effect):
            result = release_pipeline_snapshot(Path("/repo"), "token", 42)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(len(result["failed_jobs"]), 1)

    def test_failed_jobs_api_error(self) -> None:
        calls = [0]

        def api_side_effect(repo, token, method, path, **kwargs):
            calls[0] += 1
            if calls[0] == 1:
                return {"status": "failed", "web_url": "https://ci/1"}
            elif calls[0] == 2:
                raise RuntimeError("jobs error")
            return None

        with patch("threadharbor.tools.repo_tools._gitlab_api", side_effect=api_side_effect):
            result = release_pipeline_snapshot(Path("/repo"), "token", 42)
        self.assertEqual(result["failed_jobs"], [])

    def test_manual_reports_job_level_detail(self) -> None:
        # 'manual' pipelines get job-level detail so a watch can tell "the
        # clicked chain finished" from "still waiting on the click".
        def api_side_effect(repo, token, method, path, **kwargs):
            if "/jobs" in path:
                return [
                    {"name": "publish-package", "status": "running"},
                    {"name": "promote-latest", "status": "pending"},
                    {"name": "publish-cloudsmith", "status": "manual"},
                    {"name": "build", "status": "success"},
                    {"name": "lint", "status": "failed"},
                    {"name": "downstream", "status": "created"},
                ]
            return {"status": "manual", "web_url": "https://ci/1"}

        with patch("threadharbor.tools.repo_tools._gitlab_api", side_effect=api_side_effect):
            result = release_pipeline_snapshot(Path("/repo"), "token", 42)
        self.assertEqual(result["active_jobs"], 2)
        self.assertEqual(result["finished_jobs"], 2)
        self.assertEqual(result["manual_jobs"], ["publish-cloudsmith"])

    def test_manual_jobs_api_error_reports_unknown_not_quiescent(self) -> None:
        # A jobs-fetch blip must read as "unknown", never as "no jobs running"
        # — a watch that mistakes it for quiescence declares completion early.
        def api_side_effect(repo, token, method, path, **kwargs):
            if "/jobs" in path:
                raise RuntimeError("jobs error")
            return {"status": "manual", "web_url": "https://ci/1"}

        with patch("threadharbor.tools.repo_tools._gitlab_api", side_effect=api_side_effect):
            result = release_pipeline_snapshot(Path("/repo"), "token", 42)
        self.assertIsNone(result["active_jobs"])
        self.assertIsNone(result["finished_jobs"])
        self.assertEqual(result["manual_jobs"], [])


# -- Tool-level tests --

class RepoToolTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        cfg.state_db = Path(self.tmp.name) / "state.sqlite"
        cfg.sessions_db = Path(self.tmp.name) / "sessions.sqlite"
        cfg.debug_logs_dir = Path(self.tmp.name) / "debug-logs"
        cfg.debug_logs_dir.mkdir()
        cfg.local_dir = Path(self.tmp.name) / "local"
        cfg.local_dir.mkdir()
        cfg.gitlab_token = "test-token"
        self.conn = db.connect(cfg.state_db)
        db.init_schema(self.conn)
        self.slack = FakeSlack()
        self.rt = Runtime(cfg=cfg, conn=self.conn, bus=Bus(), slack=self.slack)  # type: ignore[arg-type]
        self.conv = insert_conversation(
            self.conn,
            Conversation(
                channel_id="C0HELP", root_ts="100.000", root_text="bug",
                permalink="https://example.slack.com/archives/C0HELP/p100000",
            ),
        )

    async def asyncTearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

    def _toolctx(self, **extra) -> ToolCtx:
        recorder = RunRecorder.create(
            self.conn, self.rt.bus, channel_id="C0HELP", root_ts="100.000",
            role="debugging", model="test", job={}, input_summary="t",
        )
        return ToolCtx(rt=self.rt, conv=self.conv, recorder=recorder, run_id=recorder.run_id, **extra)

    async def _invoke(self, tool, ctx, **kwargs) -> str:
        payload = json.dumps(kwargs)
        wrapper = ToolContext(context=ctx, tool_name=tool.name, tool_call_id="t1", tool_arguments=payload)
        return await tool.on_invoke_tool(wrapper, payload)

    # -- check_pipeline --

    async def test_check_pipeline_no_worktree(self) -> None:
        ctx = self._toolctx()
        result = await self._invoke(check_pipeline, ctx)
        self.assertEqual(result, "No worktree for this run")

    async def test_check_pipeline_no_token(self) -> None:
        ctx = self._toolctx(worktree=Path(self.tmp.name))
        self.rt.cfg.gitlab_token = None
        with patch("shutil.which", return_value=None):
            result = await self._invoke(check_pipeline, ctx)
        self.assertIn("Neither glab CLI nor GITLAB_PUSH_TOKEN", result)

    async def test_check_pipeline_success(self) -> None:
        ctx = self._toolctx(worktree=Path(self.tmp.name))
        with patch("threadharbor.tools.repo_tools._pipeline_snapshot", return_value={"status": "success", "web_url": "https://ci/1", "failed_jobs": []}):
            result = await self._invoke(check_pipeline, ctx)
        self.assertIn("Pipeline status: success", result)

    # -- wait_for_pipeline --

    async def test_wait_pipeline_no_worktree(self) -> None:
        ctx = self._toolctx()
        result = await self._invoke(wait_for_pipeline, ctx)
        self.assertEqual(result, "No worktree for this run")

    async def test_wait_pipeline_no_token(self) -> None:
        ctx = self._toolctx(worktree=Path(self.tmp.name))
        self.rt.cfg.gitlab_token = None
        with patch("shutil.which", return_value=None):
            result = await self._invoke(wait_for_pipeline, ctx)
        self.assertIn("Neither glab CLI nor GITLAB_PUSH_TOKEN", result)

    async def test_wait_pipeline_immediate_done(self) -> None:
        ctx = self._toolctx(worktree=Path(self.tmp.name))
        with patch("threadharbor.tools.repo_tools._pipeline_snapshot", return_value={"status": "success", "web_url": "https://ci/1", "failed_jobs": []}):
            result = await self._invoke(wait_for_pipeline, ctx, max_minutes=1)
        self.assertIn("Pipeline status: success", result)

    async def test_wait_pipeline_polls_then_done(self) -> None:
        ctx = self._toolctx(worktree=Path(self.tmp.name))
        call_count = [0]

        def snapshot_side_effect(wt, token):
            call_count[0] += 1
            if call_count[0] < 3:
                return {"status": "running", "web_url": "https://ci/1", "failed_jobs": []}
            return {"status": "success", "web_url": "https://ci/1", "failed_jobs": []}

        with patch("threadharbor.tools.repo_tools._pipeline_snapshot", side_effect=snapshot_side_effect), \
             patch("threadharbor.tools.repo_tools.asyncio.sleep", new_callable=AsyncMock):
            result = await self._invoke(wait_for_pipeline, ctx, max_minutes=10)
        self.assertIn("Pipeline status: success", result)
        self.assertGreaterEqual(call_count[0], 3)

    async def test_wait_pipeline_timeout(self) -> None:
        ctx = self._toolctx(worktree=Path(self.tmp.name))
        loop = asyncio.get_running_loop()
        with patch("threadharbor.tools.repo_tools._pipeline_snapshot", return_value={"status": "running", "web_url": "https://ci/1", "failed_jobs": []}), \
             patch("threadharbor.tools.repo_tools.asyncio.get_running_loop") as mock_loop:
            mock_loop.return_value = loop
            original_time = loop.time
            calls = [0]

            def fake_time():
                calls[0] += 1
                if calls[0] > 1:
                    return original_time() + 99999
                return original_time()

            loop.time = fake_time
            try:
                result = await self._invoke(wait_for_pipeline, ctx, max_minutes=1)
            finally:
                loop.time = original_time
        self.assertIn("running", result)

    # -- wait_for_release_pipeline --

    async def test_wait_release_no_token(self) -> None:
        ctx = self._toolctx()
        self.rt.cfg.gitlab_token = None
        with patch("shutil.which", return_value=None):
            result = await self._invoke(wait_for_release_pipeline, ctx, pipeline_id=42)
        self.assertIn("Neither glab CLI nor GITLAB_PUSH_TOKEN", result)

    async def test_wait_release_no_repo(self) -> None:
        ctx = self._toolctx()
        self.rt.cfg.product_repo = Path("/nonexistent/repo")
        result = await self._invoke(wait_for_release_pipeline, ctx, pipeline_id=42)
        self.assertIn("not configured", result)

    async def test_wait_release_error(self) -> None:
        ctx = self._toolctx()
        repo_dir = Path(self.tmp.name) / "product"
        repo_dir.mkdir()
        self.rt.cfg.product_repo = repo_dir
        with patch("threadharbor.tools.repo_tools.release_pipeline_snapshot", return_value={"error": "timeout"}):
            result = await self._invoke(wait_for_release_pipeline, ctx, pipeline_id=42)
        self.assertIn("Pipeline query failed", result)

    async def test_wait_release_success(self) -> None:
        ctx = self._toolctx()
        repo_dir = Path(self.tmp.name) / "product2"
        repo_dir.mkdir()
        self.rt.cfg.product_repo = repo_dir
        with patch("threadharbor.tools.repo_tools.release_pipeline_snapshot", return_value={"status": "success", "web_url": "https://ci/99", "failed_jobs": []}):
            result = await self._invoke(wait_for_release_pipeline, ctx, pipeline_id=42)
        self.assertIn("Pipeline #42 status: success", result)

    async def test_wait_release_polls_then_done(self) -> None:
        ctx = self._toolctx()
        repo_dir = Path(self.tmp.name) / "product_poll"
        repo_dir.mkdir()
        self.rt.cfg.product_repo = repo_dir
        call_count = [0]

        def snapshot_side_effect(repo, token, pid):
            call_count[0] += 1
            if call_count[0] < 3:
                return {"status": "running", "web_url": "https://ci/99", "failed_jobs": []}
            return {"status": "success", "web_url": "https://ci/99", "failed_jobs": []}

        with patch("threadharbor.tools.repo_tools.release_pipeline_snapshot", side_effect=snapshot_side_effect), \
             patch("threadharbor.tools.repo_tools.asyncio.sleep", new_callable=AsyncMock):
            result = await self._invoke(wait_for_release_pipeline, ctx, pipeline_id=42, max_minutes=10)
        self.assertIn("Pipeline #42 status: success", result)
        self.assertGreaterEqual(call_count[0], 3)

    async def test_wait_release_timeout(self) -> None:
        ctx = self._toolctx()
        repo_dir = Path(self.tmp.name) / "product_timeout"
        repo_dir.mkdir()
        self.rt.cfg.product_repo = repo_dir
        loop = asyncio.get_running_loop()
        with patch("threadharbor.tools.repo_tools.release_pipeline_snapshot", return_value={"status": "running", "web_url": "https://ci/99", "failed_jobs": []}), \
             patch("threadharbor.tools.repo_tools.asyncio.get_running_loop") as mock_loop, \
             patch("threadharbor.tools.repo_tools.asyncio.sleep", new_callable=AsyncMock):
            mock_loop.return_value = loop
            original_time = loop.time
            calls = [0]

            def fake_time():
                calls[0] += 1
                if calls[0] > 2:
                    return original_time() + 99999
                return original_time()

            loop.time = fake_time
            try:
                result = await self._invoke(wait_for_release_pipeline, ctx, pipeline_id=42, max_minutes=1)
            finally:
                loop.time = original_time
        self.assertIn("Pipeline #42 status: running", result)

    async def test_wait_release_with_failures(self) -> None:
        ctx = self._toolctx()
        repo_dir = Path(self.tmp.name) / "product3"
        repo_dir.mkdir()
        self.rt.cfg.product_repo = repo_dir
        with patch("threadharbor.tools.repo_tools.release_pipeline_snapshot", return_value={
            "status": "failed", "web_url": "https://ci/99", "failed_jobs": ["deploy (stage deploy)"],
        }):
            result = await self._invoke(wait_for_release_pipeline, ctx, pipeline_id=42)
        self.assertIn("failed", result)
        self.assertIn("deploy", result)

    # -- watch_release_pipeline --

    async def test_watch_no_manager(self) -> None:
        ctx = self._toolctx()
        ctx.rt.manager = None
        result = await self._invoke(watch_release_pipeline, ctx, pipeline_id=42, success_note="done")
        self.assertIn("No manager", result)

    async def test_watch_error(self) -> None:
        ctx = self._toolctx()
        manager = AsyncMock()
        ctx.rt.manager = manager
        repo_dir = Path(self.tmp.name) / "product_w1"
        repo_dir.mkdir()
        self.rt.cfg.product_repo = repo_dir
        with patch("threadharbor.tools.repo_tools.release_pipeline_snapshot", return_value={"error": "timeout"}):
            result = await self._invoke(watch_release_pipeline, ctx, pipeline_id=42, success_note="done")
        self.assertIn("Cannot watch", result)

    async def test_watch_already_finished(self) -> None:
        ctx = self._toolctx()
        manager = AsyncMock()
        ctx.rt.manager = manager
        repo_dir = Path(self.tmp.name) / "product_w2"
        repo_dir.mkdir()
        self.rt.cfg.product_repo = repo_dir
        with patch("threadharbor.tools.repo_tools.release_pipeline_snapshot", return_value={
            "status": "success", "web_url": "https://ci/42", "failed_jobs": [],
        }):
            result = await self._invoke(watch_release_pipeline, ctx, pipeline_id=42, success_note="done")
        self.assertIn("already finished", result)

    async def test_watch_already_finished_with_failures(self) -> None:
        ctx = self._toolctx()
        manager = AsyncMock()
        ctx.rt.manager = manager
        repo_dir = Path(self.tmp.name) / "product_w2b"
        repo_dir.mkdir()
        self.rt.cfg.product_repo = repo_dir
        with patch("threadharbor.tools.repo_tools.release_pipeline_snapshot", return_value={
            "status": "failed", "web_url": "https://ci/42", "failed_jobs": ["deploy (stage deploy)"],
        }):
            result = await self._invoke(watch_release_pipeline, ctx, pipeline_id=42, success_note="done")
        self.assertIn("already finished", result)
        self.assertIn("failed", result)

    async def test_watch_success(self) -> None:
        ctx = self._toolctx()
        manager = AsyncMock()
        manager.register_ci_watch = AsyncMock(return_value=7)
        ctx.rt.manager = manager
        repo_dir = Path(self.tmp.name) / "product_w3"
        repo_dir.mkdir()
        self.rt.cfg.product_repo = repo_dir
        with patch("threadharbor.tools.repo_tools.release_pipeline_snapshot", return_value={
            "status": "running", "web_url": "https://ci/42", "failed_jobs": [],
        }):
            result = await self._invoke(
                watch_release_pipeline, ctx,
                pipeline_id=42, success_note="Build is green!", requested_by="<@U123>",
            )
        self.assertIn("Watch #7 registered", result)
        manager.register_ci_watch.assert_called_once()

    # -- create_merge_request --

    async def test_create_mr_no_worktree(self) -> None:
        ctx = self._toolctx()
        result = await self._invoke(create_merge_request, ctx, title="Fix", description="desc")
        self.assertEqual(result, "No worktree for this run")

    async def test_create_mr_no_credentials(self) -> None:
        wt = Path(self.tmp.name) / "mr_wt"
        wt.mkdir()
        ctx = self._toolctx(worktree=wt)
        self.rt.cfg.gitlab_token = None
        with patch("shutil.which", return_value=None):
            result = await self._invoke(create_merge_request, ctx, title="Fix", description="desc")
        self.assertIn("Neither glab CLI nor GITLAB_PUSH_TOKEN", result)

    async def test_create_mr_no_target(self) -> None:
        wt = Path(self.tmp.name) / "mr_wt2"
        wt.mkdir()
        ctx = self._toolctx(worktree=wt)
        self.rt.cfg.gitlab_token = "token"
        result = await self._invoke(create_merge_request, ctx, title="Fix", description="desc")
        self.assertIn("No target branch", result)

    async def test_create_mr_uncommitted(self) -> None:
        with TemporaryDirectory() as tmp2:
            repo, origin = _init_repo_with_origin(tmp2)
            ctx = self._toolctx(worktree=repo, repo_branch="main")
            self.rt.cfg.gitlab_token = "token"
            (repo / "dirty.txt").write_text("dirty")
            result = await self._invoke(create_merge_request, ctx, title="Fix", description="desc")
            self.assertIn("Uncommitted changes", result)

    async def test_create_mr_success(self) -> None:
        wt = Path(self.tmp.name) / "mr_wt_ok"
        wt.mkdir()
        ctx = self._toolctx(worktree=wt, repo_branch="main")
        self.rt.cfg.gitlab_token = "token"

        def mock_run_git(repo, *args, check=True):
            if "status" in args and "--porcelain" in args:
                return MagicMock(stdout="", returncode=0)
            if "rev-parse" in args:
                return MagicMock(stdout="fix/test\n", returncode=0)
            if "merge-base" in args:
                return MagicMock(returncode=0)
            return MagicMock(stdout="", returncode=0)

        with patch("threadharbor.tools.repo_tools._gitlab_api", return_value={"web_url": "https://gitlab/mr/1", "target_branch": "main"}), \
             patch("threadharbor.tools.repo_tools.run_git", side_effect=mock_run_git):
            result = await self._invoke(create_merge_request, ctx, title="ISSUE-123: Fix crash", description="desc")
        self.assertIn("Merge request created", result)
        self.assertIn("target branch: main", result)

    async def test_create_mr_opens_as_draft(self) -> None:
        # All ThreadHarbor MRs open as drafts (the maintainer, 2026-07-22); the prefix is
        # idempotent when the agent already passed one.
        wt = Path(self.tmp.name) / "mr_wt_draft"
        wt.mkdir()
        ctx = self._toolctx(worktree=wt, repo_branch="main")
        self.rt.cfg.gitlab_token = "token"

        def mock_run_git(repo, *args, check=True):
            if "status" in args and "--porcelain" in args:
                return MagicMock(stdout="", returncode=0)
            if "rev-parse" in args:
                return MagicMock(stdout="fix/test\n", returncode=0)
            if "merge-base" in args:
                return MagicMock(returncode=0)
            return MagicMock(stdout="", returncode=0)

        calls = []

        def capture_api(repo, token, method, path, *, data=None, raw=False):
            calls.append(data)
            return {"web_url": "https://gitlab/mr/1", "target_branch": "main"}

        with patch("threadharbor.tools.repo_tools._gitlab_api", side_effect=capture_api), \
             patch("threadharbor.tools.repo_tools.run_git", side_effect=mock_run_git):
            await self._invoke(create_merge_request, ctx,
                               title="ISSUE-123: Fix crash", description="d")
            await self._invoke(create_merge_request, ctx,
                               title="Draft: ISSUE-124: Other fix", description="d")
        self.assertEqual(calls[0]["title"], "Draft: ISSUE-123: Fix crash")
        self.assertEqual(calls[1]["title"], "Draft: ISSUE-124: Other fix")

    async def test_create_mr_already_exists(self) -> None:
        wt = Path(self.tmp.name) / "mr_wt_dup"
        wt.mkdir()
        ctx = self._toolctx(worktree=wt, repo_branch="main")
        self.rt.cfg.gitlab_token = "token"

        def mock_run_git(repo, *args, check=True):
            if "status" in args and "--porcelain" in args:
                return MagicMock(stdout="", returncode=0)
            if "rev-parse" in args:
                return MagicMock(stdout="fix/test\n", returncode=0)
            if "merge-base" in args:
                return MagicMock(returncode=0)
            return MagicMock(stdout="", returncode=0)

        with patch("threadharbor.tools.repo_tools.run_git", side_effect=mock_run_git), \
             patch("threadharbor.tools.repo_tools._gitlab_api", side_effect=RuntimeError("409 already exists")):
            result = await self._invoke(create_merge_request, ctx, title="Fix", description="desc")
        self.assertIn("already exists", result)

    async def test_create_mr_other_error(self) -> None:
        wt = Path(self.tmp.name) / "mr_wt_err"
        wt.mkdir()
        ctx = self._toolctx(worktree=wt, repo_branch="main")
        self.rt.cfg.gitlab_token = "token"

        def mock_run_git(repo, *args, check=True):
            if "status" in args and "--porcelain" in args:
                return MagicMock(stdout="", returncode=0)
            if "rev-parse" in args:
                return MagicMock(stdout="fix/test\n", returncode=0)
            if "merge-base" in args:
                return MagicMock(returncode=0)
            return MagicMock(stdout="", returncode=0)

        with patch("threadharbor.tools.repo_tools.run_git", side_effect=mock_run_git), \
             patch("threadharbor.tools.repo_tools._gitlab_api", side_effect=RuntimeError("server error")):
            result = await self._invoke(create_merge_request, ctx, title="Fix", description="desc")
        self.assertIn("MR creation failed", result)

    async def test_create_mr_divergence_warning(self) -> None:
        wt = Path(self.tmp.name) / "mr_wt_div"
        wt.mkdir()
        ctx = self._toolctx(worktree=wt, repo_branch="main")
        self.rt.cfg.gitlab_token = "token"

        def mock_run_git(repo, *args, check=True):
            if "status" in args and "--porcelain" in args:
                return MagicMock(stdout="", returncode=0)
            if "rev-parse" in args:
                return MagicMock(stdout="fix/test\n", returncode=0)
            if "merge-base" in args:
                return MagicMock(returncode=1)
            return MagicMock(stdout="", returncode=0)

        with patch("threadharbor.tools.repo_tools.run_git", side_effect=mock_run_git), \
             patch("threadharbor.tools.repo_tools._gitlab_api", return_value={"web_url": "https://gitlab/mr/1", "target_branch": "main"}):
            result = await self._invoke(create_merge_request, ctx, title="Fix", description="desc")
        self.assertIn("WARNING", result)

    # -- merge_merge_request --

    async def test_merge_mr_no_human_request(self) -> None:
        ctx = self._toolctx()
        result = await self._invoke(merge_merge_request, ctx, mr_number=100, human_request="")
        self.assertIn("REFUSED", result)

    async def test_merge_mr_no_credentials(self) -> None:
        ctx = self._toolctx()
        self.rt.cfg.gitlab_token = None
        with patch("shutil.which", return_value=None):
            result = await self._invoke(merge_merge_request, ctx, mr_number=100, human_request="merge it")
        self.assertIn("Neither glab CLI nor GITLAB_PUSH_TOKEN", result)

    async def test_merge_mr_squash_commit(self) -> None:
        ctx = self._toolctx()
        repo_dir = Path(self.tmp.name) / "merge_squash"
        repo_dir.mkdir()
        self.rt.cfg.product_repo = repo_dir
        self.rt.cfg.gitlab_token = "token"
        with patch("threadharbor.tools.repo_tools._gitlab_api", return_value={
            "state": "merged", "target_branch": "main",
            "merge_commit_sha": None, "squash_commit_sha": "def456abc",
        }):
            result = await self._invoke(merge_merge_request, ctx, mr_number=100, human_request="merge it")
        self.assertIn("already merged", result)
        self.assertIn("def456ab", result)

    async def test_merge_mr_no_product_repo(self) -> None:
        ctx = self._toolctx()
        self.rt.cfg.gitlab_token = "token"
        self.rt.cfg.product_repo = Path("/nonexistent")
        result = await self._invoke(merge_merge_request, ctx, mr_number=100, human_request="merge it")
        self.assertIn("not configured", result)

    async def test_merge_mr_load_error(self) -> None:
        ctx = self._toolctx()
        repo_dir = Path(self.tmp.name) / "merge_repo"
        repo_dir.mkdir()
        self.rt.cfg.product_repo = repo_dir
        self.rt.cfg.gitlab_token = "token"
        with patch("threadharbor.tools.repo_tools._gitlab_api", side_effect=RuntimeError("404")):
            result = await self._invoke(merge_merge_request, ctx, mr_number=100, human_request="merge it")
        self.assertIn("Could not load MR", result)

    async def test_merge_mr_already_merged(self) -> None:
        ctx = self._toolctx()
        repo_dir = Path(self.tmp.name) / "merge_repo2"
        repo_dir.mkdir()
        self.rt.cfg.product_repo = repo_dir
        self.rt.cfg.gitlab_token = "token"
        with patch("threadharbor.tools.repo_tools._gitlab_api", return_value={
            "state": "merged", "target_branch": "main", "merge_commit_sha": "abc123def",
        }):
            result = await self._invoke(merge_merge_request, ctx, mr_number=100, human_request="merge it")
        self.assertIn("already merged", result)

    async def test_merge_mr_not_open(self) -> None:
        ctx = self._toolctx()
        repo_dir = Path(self.tmp.name) / "merge_repo3"
        repo_dir.mkdir()
        self.rt.cfg.product_repo = repo_dir
        self.rt.cfg.gitlab_token = "token"
        with patch("threadharbor.tools.repo_tools._gitlab_api", return_value={"state": "closed", "target_branch": "main"}):
            result = await self._invoke(merge_merge_request, ctx, mr_number=100, human_request="merge it")
        self.assertIn("REFUSED", result)
        self.assertIn("closed", result)

    async def test_merge_mr_not_mergeable(self) -> None:
        ctx = self._toolctx()
        repo_dir = Path(self.tmp.name) / "merge_repo4"
        repo_dir.mkdir()
        self.rt.cfg.product_repo = repo_dir
        self.rt.cfg.gitlab_token = "token"
        with patch("threadharbor.tools.repo_tools._gitlab_api", return_value={
            "state": "opened", "target_branch": "main", "detailed_merge_status": "ci_must_pass",
        }):
            result = await self._invoke(merge_merge_request, ctx, mr_number=100, human_request="merge it")
        self.assertIn("REFUSED", result)
        self.assertIn("ci_must_pass", result)

    async def test_merge_mr_undraft_then_merge(self) -> None:
        # An explicit human merge order on a draft implies "mark it ready":
        # the tool strips the prefix via PUT, re-checks, and merges.
        ctx = self._toolctx()
        repo_dir = Path(self.tmp.name) / "merge_repo_draft"
        repo_dir.mkdir()
        self.rt.cfg.product_repo = repo_dir
        self.rt.cfg.gitlab_token = "token"
        puts = []

        def api_side_effect(repo, token, method, path, *, data=None, raw=False):
            if method == "GET" and "merge_requests/100" in path:
                return {"state": "opened", "target_branch": "main",
                        "detailed_merge_status": "draft_status",
                        "title": "Draft: ISSUE-1: Fix"}
            if method == "PUT" and path.endswith("merge_requests/100"):
                puts.append(data)
                return {"state": "opened", "target_branch": "main",
                        "detailed_merge_status": "mergeable", "title": data["title"]}
            if method == "PUT" and path.endswith("/merge"):
                return {"state": "merged", "merge_commit_sha": "cafe123456"}
            return []  # pipeline poll

        with patch("threadharbor.tools.repo_tools._gitlab_api", side_effect=api_side_effect), \
             patch("threadharbor.tools.repo_tools.time.sleep"):
            result = await self._invoke(merge_merge_request, ctx, mr_number=100,
                                        human_request="merge !100")
        self.assertEqual(puts, [{"title": "ISSUE-1: Fix"}])
        self.assertIn("Merged !100", result)

    async def test_merge_mr_undraft_put_fails(self) -> None:
        ctx = self._toolctx()
        repo_dir = Path(self.tmp.name) / "merge_repo_draft2"
        repo_dir.mkdir()
        self.rt.cfg.product_repo = repo_dir
        self.rt.cfg.gitlab_token = "token"

        def api_side_effect(repo, token, method, path, *, data=None, raw=False):
            if method == "GET":
                return {"state": "opened", "target_branch": "main",
                        "detailed_merge_status": "draft_status", "title": "Draft: X"}
            raise RuntimeError("403 forbidden")

        with patch("threadharbor.tools.repo_tools._gitlab_api", side_effect=api_side_effect):
            result = await self._invoke(merge_merge_request, ctx, mr_number=100,
                                        human_request="merge it")
        self.assertIn("Could not mark draft !100 ready", result)

    async def test_merge_mr_merge_fails(self) -> None:
        ctx = self._toolctx()
        repo_dir = Path(self.tmp.name) / "merge_repo5"
        repo_dir.mkdir()
        self.rt.cfg.product_repo = repo_dir
        self.rt.cfg.gitlab_token = "token"
        calls = [0]

        def api_side_effect(repo, token, method, path, **kwargs):
            calls[0] += 1
            if calls[0] == 1:
                return {"state": "opened", "target_branch": "main", "detailed_merge_status": "mergeable"}
            raise RuntimeError("merge conflict")

        with patch("threadharbor.tools.repo_tools._gitlab_api", side_effect=api_side_effect):
            result = await self._invoke(merge_merge_request, ctx, mr_number=100, human_request="merge it")
        self.assertIn("merge failed", result)

    async def test_merge_mr_merge_state_not_merged(self) -> None:
        ctx = self._toolctx()
        repo_dir = Path(self.tmp.name) / "merge_repo6"
        repo_dir.mkdir()
        self.rt.cfg.product_repo = repo_dir
        self.rt.cfg.gitlab_token = "token"
        calls = [0]

        def api_side_effect(repo, token, method, path, **kwargs):
            calls[0] += 1
            if calls[0] == 1:
                return {"state": "opened", "target_branch": "main", "detailed_merge_status": "mergeable"}
            return {"state": "opened"}

        with patch("threadharbor.tools.repo_tools._gitlab_api", side_effect=api_side_effect):
            result = await self._invoke(merge_merge_request, ctx, mr_number=100, human_request="merge it")
        self.assertIn("did not merge", result)

    async def test_merge_mr_success_with_pipeline(self) -> None:
        ctx = self._toolctx()
        repo_dir = Path(self.tmp.name) / "merge_repo7"
        repo_dir.mkdir()
        self.rt.cfg.product_repo = repo_dir
        self.rt.cfg.gitlab_token = "token"
        calls = [0]

        def api_side_effect(repo, token, method, path, **kwargs):
            calls[0] += 1
            if calls[0] == 1:
                return {"state": "opened", "target_branch": "main", "detailed_merge_status": "mergeable"}
            if calls[0] == 2:
                return {"state": "merged", "merge_commit_sha": "abc123def456", "target_branch": "main"}
            # Pipeline check
            return [{"web_url": "https://ci/pipeline/99", "status": "running"}]

        with patch("threadharbor.tools.repo_tools._gitlab_api", side_effect=api_side_effect), \
             patch("threadharbor.tools.repo_tools.time.sleep"):
            result = await self._invoke(merge_merge_request, ctx, mr_number=100, human_request="merge it please")
        self.assertIn("Merged !100", result)
        self.assertIn("Release pipeline", result)

    async def test_merge_mr_success_no_pipeline(self) -> None:
        ctx = self._toolctx()
        repo_dir = Path(self.tmp.name) / "merge_repo8"
        repo_dir.mkdir()
        self.rt.cfg.product_repo = repo_dir
        self.rt.cfg.gitlab_token = "token"
        calls = [0]

        def api_side_effect(repo, token, method, path, **kwargs):
            calls[0] += 1
            if calls[0] == 1:
                return {"state": "opened", "target_branch": "main", "detailed_merge_status": "mergeable"}
            if calls[0] == 2:
                return {"state": "merged", "merge_commit_sha": "abc123", "target_branch": "main"}
            return []  # No pipeline found

        with patch("threadharbor.tools.repo_tools._gitlab_api", side_effect=api_side_effect), \
             patch("threadharbor.tools.repo_tools.time.sleep"):
            result = await self._invoke(merge_merge_request, ctx, mr_number=100, human_request="merge it")
        self.assertIn("Merged !100", result)
        self.assertIn("not visible yet", result)

    async def test_merge_mr_pipeline_check_error(self) -> None:
        ctx = self._toolctx()
        repo_dir = Path(self.tmp.name) / "merge_repo9"
        repo_dir.mkdir()
        self.rt.cfg.product_repo = repo_dir
        self.rt.cfg.gitlab_token = "token"
        calls = [0]

        def api_side_effect(repo, token, method, path, **kwargs):
            calls[0] += 1
            if calls[0] == 1:
                return {"state": "opened", "target_branch": "main", "detailed_merge_status": "mergeable"}
            if calls[0] == 2:
                return {"state": "merged", "merge_commit_sha": "abc", "target_branch": "main"}
            raise RuntimeError("pipeline endpoint down")

        with patch("threadharbor.tools.repo_tools._gitlab_api", side_effect=api_side_effect), \
             patch("threadharbor.tools.repo_tools.time.sleep"):
            result = await self._invoke(merge_merge_request, ctx, mr_number=100, human_request="merge it")
        self.assertIn("Merged !100", result)

    # -- push_branch_update --

    async def test_push_no_worktree(self) -> None:
        ctx = self._toolctx()
        result = await self._invoke(push_branch_update, ctx)
        self.assertEqual(result, "No worktree for this run")

    async def test_push_uncommitted(self) -> None:
        wt = Path(self.tmp.name) / "push_wt"
        wt.mkdir()
        ctx = self._toolctx(worktree=wt)
        with patch("threadharbor.tools.repo_tools.run_git") as mock_git:
            mock_git.return_value = MagicMock(stdout="M dirty.txt\n", returncode=0)
            result = await self._invoke(push_branch_update, ctx)
        self.assertIn("Uncommitted changes", result)

    async def test_push_success(self) -> None:
        wt = Path(self.tmp.name) / "push_wt2"
        wt.mkdir()
        ctx = self._toolctx(worktree=wt)
        calls = [0]

        def mock_run_git(repo, *args, check=True):
            calls[0] += 1
            if calls[0] == 1:
                return MagicMock(stdout="", returncode=0)  # status clean
            if calls[0] == 2:
                return MagicMock(stdout="fix/test\n", returncode=0)  # branch name
            if calls[0] == 3:
                return MagicMock(stdout="", returncode=0)  # push
            return MagicMock(stdout="abc1234\n", returncode=0)  # sha

        with patch("threadharbor.tools.repo_tools.run_git", side_effect=mock_run_git):
            result = await self._invoke(push_branch_update, ctx)
        self.assertIn("Pushed", result)

    async def test_push_force_on_non_fast_forward(self) -> None:
        # Regression (2026-07-24): a plain push to a diverged own-branch was
        # rejected non-fast-forward and the agent retried it forever (~2h Sol
        # runaway). It must force-push its own threadharbor/fix-* branch instead.
        wt = Path(self.tmp.name) / "push_wt3"
        wt.mkdir()
        ctx = self._toolctx(worktree=wt)
        calls: list = []

        def mock_run_git(repo, *args, check=True):
            calls.append(args)
            if args[0] == "status":
                return MagicMock(stdout="", returncode=0)
            if args[0] == "rev-parse" and "--abbrev-ref" in args:
                return MagicMock(stdout="threadharbor/fix-issue1-9\n", returncode=0)
            if args[0] == "push" and "--force" not in args:
                return MagicMock(stdout="", returncode=1, stderr="! [rejected] (non-fast-forward)")
            if args[0] == "push" and "--force" in args:
                return MagicMock(stdout="", returncode=0)
            return MagicMock(stdout="def5678\n", returncode=0)

        with patch("threadharbor.tools.repo_tools.run_git", side_effect=mock_run_git):
            result = await self._invoke(push_branch_update, ctx)
        self.assertIn("Pushed", result)
        self.assertTrue(any(a[0] == "push" and "--force" in a for a in calls),
                        "expected a force-push fallback on non-fast-forward")

    async def test_push_other_error_returns_message_not_loop(self) -> None:
        wt = Path(self.tmp.name) / "push_wt4"
        wt.mkdir()
        ctx = self._toolctx(worktree=wt)

        def mock_run_git(repo, *args, check=True):
            if args[0] == "status":
                return MagicMock(stdout="", returncode=0)
            if args[0] == "rev-parse" and "--abbrev-ref" in args:
                return MagicMock(stdout="threadharbor/fix-x\n", returncode=0)
            if args[0] == "push":
                return MagicMock(stdout="", returncode=1, stderr="fatal: remote: permission denied")
            return MagicMock(stdout="", returncode=0)

        with patch("threadharbor.tools.repo_tools.run_git", side_effect=mock_run_git):
            result = await self._invoke(push_branch_update, ctx)
        # Surfaces the failure (no force-push for a non-FF error), doesn't loop.
        self.assertIn("push failed", result.lower())
        self.assertNotIn("Pushed", result)

    # -- abandon_fix --

    async def test_abandon_fix_marks_investigation_and_logs(self) -> None:
        # A human-ordered stop must reach the harness: without the abandoned
        # marker, publish-recovery re-dispatched work an engineer had just
        # declared a duplicate.
        from threadharbor.db import utcnow
        self.conn.execute(
            "INSERT INTO debug_investigations (channel_id, root_ts, file_id, "
            "source_path, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("C0HELP", "100.000", "F1", "/tmp/f1.zip", "fix_running", utcnow(), utcnow()),
        )
        self.conn.commit()
        ctx = self._toolctx()
        with self.assertLogs("threadharbor.repo_tools", level="INFO") as captured:
            result = await self._invoke(
                abandon_fix, ctx, reason="duplicate of ISSUE-164 per engineer; stopped on his order"
            )
        self.assertIn("marked abandoned", result)
        self.assertIn("investigation abandoned", captured.records[0].getMessage())
        row = self.conn.execute(
            "SELECT status FROM debug_investigations WHERE channel_id='C0HELP' AND root_ts='100.000'"
        ).fetchone()
        self.assertEqual(row["status"], "abandoned")

    async def test_abandon_fix_requires_reason(self) -> None:
        ctx = self._toolctx()
        result = await self._invoke(abandon_fix, ctx, reason="   ")
        self.assertIn("REJECTED", result)

    async def test_abandon_fix_without_live_investigation(self) -> None:
        from threadharbor.db import utcnow
        self.conn.execute(
            "INSERT INTO debug_investigations (channel_id, root_ts, file_id, "
            "source_path, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("C0HELP", "100.000", "F2", "/tmp/f2.zip", "published", utcnow(), utcnow()),
        )
        self.conn.commit()
        ctx = self._toolctx()
        result = await self._invoke(abandon_fix, ctx, reason="stand-down ordered")
        self.assertIn("No live investigation", result)
        row = self.conn.execute(
            "SELECT status FROM debug_investigations WHERE file_id='F2'"
        ).fetchone()
        self.assertEqual(row["status"], "published")

    # -- publish_debug_result --

    async def test_publish_same_thread_is_one_peer_completion(self) -> None:
        # Engineering-sourced work: one peer-voiced message — no reporter
        # template, no "Workaround:" line, no self-referential origin link
        # (a feature request closeout once told the asking engineer that a
        # "product issue" fix was "sent to the integration engineers").
        ctx = self._toolctx(job_payload={
            "jira_key": "ISSUE-213",
            "investigation_channel_id": "C0HELP",
            "investigation_root_ts": "100.000",
        })
        result = await self._invoke(
            publish_debug_result, ctx,
            mr_url="https://gitlab/x/-/merge_requests/140", workaround="",
            engineering_summary="Sonnet 5 added as default; 4.6 kept; migration one-time.",
            engineering_only=False,
        )
        self.assertIn("engineering thread", result)
        self.assertEqual(len(self.slack.posted), 1)
        text = self.slack.posted[0]["text"]
        self.assertIn("ISSUE-213", text)
        self.assertIn("ready for review", text)
        self.assertNotIn("complete", text)  # earned at merge time, not MR time
        self.assertIn("MR !140", text)
        self.assertNotIn("Workaround", text)
        self.assertNotIn("origin thread", text)
        self.assertNotIn("product issue", text)
        row = self.conn.execute(
            "SELECT status FROM debug_investigations WHERE channel_id='C0HELP'"
        ).fetchone()
        if row is not None:
            self.assertEqual(row["status"], "published")

    async def test_publish_labels_ticket_completed(self) -> None:
        # Kanban visibility (the maintainer, 2026-07-22): a published build labels its
        # ticket ThreadHarbor-completed; failures never sink the publish.
        class FakeJira:
            def __init__(self):
                self.labels = []

            async def add_label(self, key, label):
                self.labels.append((key, label))

        fake = FakeJira()
        self.rt.jira = fake
        ctx = self._toolctx(job_payload={
            "jira_key": "ISSUE-283",
            "investigation_channel_id": "C0HELP",
            "investigation_root_ts": "100.000",
        })
        result = await self._invoke(
            publish_debug_result, ctx,
            mr_url="https://gitlab/x/-/merge_requests/212", workaround="",
            engineering_summary="Fixed.", engineering_only=False,
        )
        self.assertEqual(fake.labels, [("ISSUE-283", "threadharbor-completed")])
        self.assertIn("Labeled ISSUE-283 threadharbor-completed", result)

    async def test_publish_label_failure_is_tolerated(self) -> None:
        self.rt.jira = None  # require_jira raises
        ctx = self._toolctx(job_payload={
            "jira_key": "ISSUE-9",
            "investigation_channel_id": "C0HELP",
            "investigation_root_ts": "100.000",
        })
        result = await self._invoke(
            publish_debug_result, ctx,
            mr_url="https://gitlab/x/-/merge_requests/1", workaround="",
            engineering_summary="Fixed.", engineering_only=False,
        )
        self.assertIn("Published the completion", result)
        self.assertIn("add it manually", result)

    async def test_publish_rejects_internal_machinery_in_user_message(self) -> None:
        ctx = self._toolctx(job_payload={
            "jira_key": "ISSUE-283",
            "investigation_channel_id": "C0ENG",
            "investigation_root_ts": "100.000",
        })
        result = await self._invoke(
            publish_debug_result, ctx,
            mr_url="https://gitlab/x/-/merge_requests/1", workaround="",
            engineering_summary="Fixed.",
            user_message="The worktree was rebuilt and the fix is ready.",
        )
        self.assertIn("REJECTED", result)
        self.assertIn("internal machinery", result)
        self.assertEqual(self.slack.posted, [])

    async def test_publish_appends_cap_disclosure_when_flagged(self) -> None:
        # Harness-enforced: an agent skipped the instructed cap note once
        # (ISSUE-278) — the disclosure must ride the summary mechanically.
        ctx = self._toolctx(job_payload={
            "jira_key": "ISSUE-278",
            "investigation_channel_id": "C0HELP",
            "investigation_root_ts": "100.000",
            "_consortium_plan_capped_unapproved": True,
        })
        await self._invoke(
            publish_debug_result, ctx,
            mr_url="https://gitlab/x/-/merge_requests/206", workaround="",
            engineering_summary="Scheduler misclassification fixed.",
            engineering_only=False,
        )
        text = self.slack.posted[0]["text"]
        self.assertIn("plan review ended at the round cap WITHOUT consortium", text)
        self.assertIn("Do not read this as an approved review", text)

    async def test_publish_no_disclosure_without_flag(self) -> None:
        ctx = self._toolctx(job_payload={
            "jira_key": "ISSUE-1",
            "investigation_channel_id": "C0HELP",
            "investigation_root_ts": "100.000",
        })
        await self._invoke(
            publish_debug_result, ctx,
            mr_url="https://gitlab/x/-/merge_requests/1", workaround="",
            engineering_summary="Fixed.", engineering_only=False,
        )
        self.assertNotIn("round cap", self.slack.posted[0]["text"])

    def test_with_cap_disclosure_helper_shapes(self) -> None:
        from types import SimpleNamespace
        from threadharbor.tools.repo_tools import _with_cap_disclosure

        c = SimpleNamespace(job_payload={})
        self.assertEqual(_with_cap_disclosure(c, "body"), "body")
        c = SimpleNamespace(job_payload={"_consortium_code_capped_unapproved": True})
        out = _with_cap_disclosure(c, "")
        self.assertTrue(out.startswith("Review-process note: code review ended"))
        c = SimpleNamespace(job_payload={
            "_consortium_plan_capped_unapproved": True,
            "_consortium_code_capped_unapproved": True,
        })
        out = _with_cap_disclosure(c, "body")
        self.assertIn("plan review and code review ended at the round cap", out)
        self.assertTrue(out.startswith("body\n\n"))

    async def test_publish_split_topology_requires_user_message(self) -> None:
        ctx = self._toolctx(job_payload={
            "jira_key": "ISSUE-9",
            "investigation_channel_id": "C0ENG",
            "investigation_root_ts": "900.000",
        })
        result = await self._invoke(
            publish_debug_result, ctx,
            mr_url="https://gitlab/x/-/merge_requests/9", workaround="",
            engineering_summary="fix", engineering_only=False,
        )
        self.assertIn("Compose user_message", result)
        self.assertEqual(self.slack.posted, [])

    async def test_publish_split_topology_uses_composed_user_message(self) -> None:
        # The reporter-thread completion is the agent's own audience-matched
        # message; the canned "I found a product issue" template is only the
        # legacy fallback (it once closed out an engineer's direct MR request
        # as if a user-facing bug had been fixed).
        ctx = self._toolctx(job_payload={
            "jira_key": "ISSUE-220",
            "investigation_channel_id": "C0ENG",
            "investigation_root_ts": "900.000",
        })
        result = await self._invoke(
            publish_debug_result, ctx,
            mr_url="https://gitlab/x/-/merge_requests/143", workaround="",
            engineering_summary="Replicated !64 on beta-latest.",
            engineering_only=False,
            user_message="MR !143 targeting beta-latest is up and ready for review,\n\npipelines green.",
        )
        self.assertIn("Published", result)
        user_post = self.slack.posted[0]["text"]
        self.assertIn("ready for review", user_post)
        self.assertIn("pipelines green", user_post)
        self.assertNotIn("\n\n", user_post)  # whitespace collapsed
        self.assertNotIn("product issue", user_post)

    async def test_publish_user_message_too_long_rejected(self) -> None:
        ctx = self._toolctx(job_payload={
            "jira_key": "ISSUE-9",
            "investigation_channel_id": "C0ENG",
            "investigation_root_ts": "900.000",
        })
        result = await self._invoke(
            publish_debug_result, ctx,
            mr_url="https://gitlab/x/-/merge_requests/9", workaround="",
            engineering_summary="fix", engineering_only=False,
            user_message="z" * 1300,
        )
        self.assertIn("REJECTED: user_message", result)
        self.assertEqual(self.slack.posted, [])

    async def test_publish_url_in_workaround(self) -> None:
        ctx = self._toolctx()
        result = await self._invoke(
            publish_debug_result, ctx,
            mr_url="https://gitlab/mr/1", workaround="See https://example.com",
            engineering_summary="fix", engineering_only=False,
        )
        self.assertIn("user-safe plain language", result)

    async def test_publish_mr_reference_in_workaround(self) -> None:
        ctx = self._toolctx()
        result = await self._invoke(
            publish_debug_result, ctx,
            mr_url="https://gitlab/mr/1", workaround="See merge request !121",
            engineering_summary="fix", engineering_only=False,
        )
        self.assertIn("user-safe plain language", result)

    async def test_publish_long_summary_rejected(self) -> None:
        ctx = self._toolctx()
        result = await self._invoke(
            publish_debug_result, ctx,
            mr_url="https://gitlab/mr/1", workaround="Restart the app",
            engineering_summary="x" * 800, engineering_only=False,
        )
        self.assertIn("REJECTED", result)

    async def test_publish_long_summary_second_attempt(self) -> None:
        ctx = self._toolctx()
        ctx.job_payload["_pub_length_nudged"] = True
        self.rt.cfg.engineering_channel_id = "C0ENG"
        now = db.utcnow()
        self.conn.execute(
            """INSERT INTO jira_intake (channel_id, root_ts, jira_issue_key, action, issue_type, created_at, updated_at)
               VALUES (?, ?, ?, 'created', 'Bug', ?, ?)""",
            ("C0HELP", "100.000", "ISSUE-100", now, now),
        )
        self.conn.commit()
        result = await self._invoke(
            publish_debug_result, ctx,
            mr_url="https://gitlab.com/org/project/-/merge_requests/42",
            user_message="The fix is on its way — I'll update this thread when there's a build with it.",
            workaround="Restart the app",
            engineering_summary="x" * 800, engineering_only=False,
        )
        self.assertIn("Published debug result", result)

    async def test_publish_engineering_only(self) -> None:
        ctx = self._toolctx()
        self.rt.cfg.engineering_channel_id = "C0ENG"
        now = db.utcnow()
        self.conn.execute(
            """INSERT INTO jira_intake (channel_id, root_ts, jira_issue_key, action, issue_type, created_at, updated_at)
               VALUES (?, ?, ?, 'created', 'Bug', ?, ?)""",
            ("C0HELP", "100.000", "ISSUE-200", now, now),
        )
        self.conn.commit()
        result = await self._invoke(
            publish_debug_result, ctx,
            mr_url="https://gitlab.com/org/project/-/merge_requests/10",
            workaround="Restart", engineering_summary="Root cause: X",
            engineering_only=True,
        )
        self.assertIn("Published debug result", result)
        # No user message posted, only engineering
        self.assertEqual(len(self.slack.posted), 2)  # alert + detail

    async def test_publish_with_investigation_thread(self) -> None:
        ctx = self._toolctx()
        ctx.job_payload["investigation_channel_id"] = "C0ENG"
        ctx.job_payload["investigation_root_ts"] = "200.000"
        self.rt.cfg.engineering_channel_id = "C0ENG"
        result = await self._invoke(
            publish_debug_result, ctx,
            mr_url="https://gitlab.com/org/project/-/merge_requests/5",
            user_message="The fix is on its way — I'll update this thread when there's a build with it.",
            workaround="Restart the app",
            engineering_summary="Root cause: bug in X",
            engineering_only=False,
        )
        self.assertIn("Published debug result", result)

    async def test_publish_no_engineering_channel(self) -> None:
        ctx = self._toolctx()
        self.rt.cfg.engineering_channel_id = None
        result = await self._invoke(
            publish_debug_result, ctx,
            mr_url="https://gitlab/mr/1", workaround="Restart the app",
            user_message="The fix is on its way — I'll update this thread when there's a build with it.",
            engineering_summary="Root cause found", engineering_only=False,
        )
        self.assertIn("Published debug result to user thread", result)
        self.assertNotIn("investigation thread", result)

    async def test_publish_with_jira_key_from_payload(self) -> None:
        ctx = self._toolctx()
        ctx.job_payload["jira_key"] = "ISSUE-999"
        self.rt.cfg.engineering_channel_id = "C0ENG"
        result = await self._invoke(
            publish_debug_result, ctx,
            mr_url="mr-url", workaround="Restart the app",
            user_message="The fix is on its way — I'll update this thread when there's a build with it.",
            engineering_summary="Fix applied", engineering_only=False,
        )
        self.assertIn("Published debug result", result)

    async def test_publish_prompts_a_reread_of_guidance_about_the_ticket(self) -> None:
        """A shipped fix must confront the guidance that still calls it open.

        Symptom-to-ticket entries are written the day the bug is found and said
        "known, filed" forever; a reporter hitting the fixed bug was then told it
        was open instead of being told to update.
        """
        from threadharbor.notes import add_standing_guidance

        add_standing_guidance(
            self.conn,
            text="ISSUE-777: the enable modal shows a prefixed id — known open bug, filed today.",
            author_role="support",
        )
        add_standing_guidance(
            self.conn,
            text="Unrelated entry about marketplace access lists, mentions no ticket at all.",
            author_role="support",
        )
        ctx = self._toolctx()
        ctx.job_payload["jira_key"] = "ISSUE-777"
        self.rt.cfg.engineering_channel_id = "C0ENG"
        result = await self._invoke(
            publish_debug_result, ctx,
            mr_url="https://gitlab.com/org/project/-/merge_requests/77",
            workaround="", user_message="A fix is on the way; I'll post the build here.",
            engineering_summary="Root cause: prefix not stripped", engineering_only=False,
        )
        self.assertIn("STANDING GUIDANCE MENTIONS ISSUE-777", result)
        self.assertIn("supersedes=", result)
        self.assertNotIn("marketplace access lists", result)

    async def test_publish_without_engineering_channel_still_prompts_a_reread(self) -> None:
        from threadharbor.notes import add_standing_guidance

        add_standing_guidance(
            self.conn,
            text="ISSUE-778 symptom mapping recorded while the fix was still in progress.",
            author_role="support",
        )
        ctx = self._toolctx()
        ctx.job_payload["jira_key"] = "ISSUE-778"
        self.rt.cfg.engineering_channel_id = None
        result = await self._invoke(
            publish_debug_result, ctx,
            mr_url="https://gitlab/mr/1", workaround="",
            user_message="A fix is on the way; I'll post the build here.",
            engineering_summary="Root cause found", engineering_only=False,
        )
        self.assertIn("STANDING GUIDANCE MENTIONS ISSUE-778", result)

    async def test_publish_mr_url_not_http(self) -> None:
        ctx = self._toolctx()
        self.rt.cfg.engineering_channel_id = "C0ENG"
        result = await self._invoke(
            publish_debug_result, ctx,
            mr_url="not-a-url", workaround="Restart the app",
            user_message="The fix is on its way — I'll update this thread when there's a build with it.",
            engineering_summary="Fix applied", engineering_only=False,
        )
        self.assertIn("Published debug result", result)

    async def test_publish_no_permalink(self) -> None:
        ctx = self._toolctx()
        ctx.conv.permalink = ""
        self.rt.cfg.engineering_channel_id = "C0ENG"
        result = await self._invoke(
            publish_debug_result, ctx,
            mr_url="https://gitlab.com/org/project/-/merge_requests/1",
            user_message="The fix is on its way — I'll update this thread when there's a build with it.",
            workaround="Restart", engineering_summary="Fix X",
            engineering_only=False,
        )
        self.assertIn("Published debug result", result)

    # -- finalize_self_improvement --

    async def test_finalize(self) -> None:
        ctx = self._toolctx()
        with patch("threadharbor.workflows.finalizer.finalize", new_callable=AsyncMock, return_value="Finalized: pushed to main") as mock_fin:
            result = await self._invoke(
                finalize_self_improvement, ctx,
                commit_message="Fix typo", summary="Fixed a typo in config",
            )
        self.assertIn("Finalized", result)
        mock_fin.assert_called_once()


if __name__ == "__main__":
    unittest.main()


class BridgeGuardShellTests(unittest.IsolatedAsyncioTestCase):
    async def test_repo_shell_blocks_bridge_access(self) -> None:
        # Debugging worktrees must not reach the operator-identity bridge.
        import json as _json
        from tempfile import TemporaryDirectory
        from pathlib import Path
        from agents.tool_context import ToolContext
        from threadharbor import db as _db
        from threadharbor.bus import Bus as _Bus
        from threadharbor.config import Config as _Config, DEFAULT_CONFIG_PATH as _DCP
        from threadharbor.convo import Conversation as _Conv
        from threadharbor.runs import RunRecorder as _RR
        from threadharbor.runtime import Runtime as _RT
        from threadharbor.tools import ToolCtx as _TC

        with TemporaryDirectory() as tmp:
            cfg = _Config.load(_DCP, env={"SLACK_BOT_TOKEN": "xoxb-test-not-real"})
            cfg.state_db = Path(tmp) / "state.sqlite"
            conn = _db.connect(cfg.state_db)
            _db.init_schema(conn)
            rt = _RT(cfg=cfg, conn=conn, bus=_Bus(), slack=None)  # type: ignore[arg-type]
            conv = _Conv(channel_id="C1", root_ts="1.0", root_text="bug")
            rec = _RR.create(conn, rt.bus, channel_id="C1", root_ts="1.0",
                             role="debugging", model="t", job={}, input_summary="t")
            wt = Path(tmp) / "wt"; wt.mkdir()
            toolctx = _TC(rt=rt, conv=conv, recorder=rec, run_id=rec.run_id, worktree=wt)
            payload = _json.dumps({"command": "curl http://127.0.0.1:8765/glean/glean_chat"})
            wrapper = ToolContext(context=toolctx, tool_name=repo_shell.name,
                                  tool_call_id="t1", tool_arguments=payload)
            result = await repo_shell.on_invoke_tool(wrapper, payload)
            self.assertIn("Blocked", result)
            self.assertIn("operator's configured integration identity", result)

            # Same shell, second boundary: booting the product app on the
            # operator's own laptop (keychain prompt flood + live-profile writes).
            payload = _json.dumps({"command": "electron . --dev"})
            wrapper = ToolContext(context=toolctx, tool_name=repo_shell.name,
                                  tool_call_id="t2", tool_arguments=payload)
            result = await repo_shell.on_invoke_tool(wrapper, payload)
            self.assertIn("Blocked", result)
            self.assertIn("keychain", result)
            self.assertIn("debug bundle", result)

            # Third boundary: a whole-machine sweep (run 1982 hung 15 min on one).
            payload = _json.dumps({"command": 'find / -iname "*screenshot*"'})
            wrapper = ToolContext(context=toolctx, tool_name=repo_shell.name,
                                  tool_call_id="t3", tool_arguments=payload)
            result = await repo_shell.on_invoke_tool(wrapper, payload)
            self.assertIn("Blocked", result)
            self.assertIn("entire machine", result)
            # ...while a scoped search inside the worktree still runs.
            payload = _json.dumps({"command": "find . -maxdepth 1 -name '*.none'"})
            wrapper = ToolContext(context=toolctx, tool_name=repo_shell.name,
                                  tool_call_id="t4", tool_arguments=payload)
            result = await repo_shell.on_invoke_tool(wrapper, payload)
            self.assertNotIn("Blocked", result)
            conn.close()
