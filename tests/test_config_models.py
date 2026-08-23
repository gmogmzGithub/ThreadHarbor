"""Tests for threadharbor.config and threadharbor.models."""

from __future__ import annotations

import unittest

from threadharbor.config import ALL_ROLES, Config, ConfigError, DEFAULT_CONFIG_PATH, ROLE_DEBUGGING, ROLE_RECEPTIONIST
from threadharbor.models import (
    BACKEND_AGENTS_SDK,
    ModelResolutionError,
    ModelSpec,
    is_openai_model,
    litellm_name,
    parse_model_spec,
    resolve_model,
    resolve_model_settings,
)
from threadharbor.config import RoleModel

ENV = {
    "SLACK_BOT_TOKEN": "xoxb-test-not-real",
    "SLACK_APP_TOKEN": "xapp-test-not-real",
}


class ConfigTests(unittest.TestCase):
    def test_load_real_config(self) -> None:
        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        self.assertEqual(cfg.slack_bot_token, "xoxb-test-not-real")
        self.assertTrue(cfg.channels)
        self.assertTrue(cfg.is_tracked_channel(next(c.id for c in cfg.channels if c.id)))
        # Pending entries have id="" and must never match a lookup.
        self.assertIsNone(cfg.channel(""))
        self.assertFalse(cfg.is_tracked_channel("C_NOPE"))
        for role in ALL_ROLES:
            self.assertTrue(cfg.model_for(role).model)
        self.assertEqual(cfg.model_for("nonexistent-role"), cfg.default_model)
        self.assertIn("A000BRIDGE1", cfg.allowed_app_ids)
        # Streaming is OFF (operator order 2026-08-14: the draft/post race
        # left duplicate replies) — pinned in the toml AND the code default.
        self.assertFalse(cfg.reply_streaming_enabled)
        consult = cfg.model_for("consult_secondary")
        self.assertEqual(consult.model, "gpt-5.2")
        self.assertEqual(consult.reasoning_effort, "high")

    def test_missing_bot_token(self) -> None:
        with self.assertRaises(ConfigError):
            Config.load(DEFAULT_CONFIG_PATH, env={})

    def test_example_deploy_channel_trigger_parses(self) -> None:
        # #deployments auto-dispatches on GitLab deploy announcements
        # (2026-08-21) — promoted to static config so the trigger is config,
        # not just a channel rule.
        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        channel = cfg.channel("C000DEPLOY")
        self.assertIsNotNone(channel)
        self.assertEqual(channel.profile, "generic")
        self.assertEqual(channel.first_agent, "assistant")
        self.assertEqual(len(channel.triggers), 1)
        trigger = channel.triggers[0]
        self.assertTrue(trigger.allow_bot_authors)
        self.assertEqual(trigger.author_app_ids, ())
        self.assertTrue(trigger.matches_text(
            "example-publisher-daemon has been deployed to prod."))
        self.assertFalse(trigger.matches_text("deploy to staging finished"))

    def test_channel_trigger_invalid_regex_never_matches(self) -> None:
        from threadharbor.config import ChannelTrigger

        trigger = ChannelTrigger(pattern="(unclosed")
        self.assertFalse(trigger.matches_text("(unclosed anything"))

    def test_agent_toml_models_apply(self) -> None:
        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        self.assertEqual(cfg.model_for(ROLE_DEBUGGING).reasoning_effort, "max")
        self.assertEqual(cfg.model_for(ROLE_DEBUGGING).model, "gpt-5.2")
        self.assertEqual(cfg.model_for("support").reasoning_effort, "max")
        self.assertEqual(cfg.model_for(ROLE_RECEPTIONIST).model, "gpt-5.2")
        self.assertEqual(cfg.model_for("engineering").model, "gpt-5.2")
        # threadharbor.toml [models.<role>] overrides agent.toml
        self.assertEqual(cfg.model_for("consult_primary").model, "gpt-5.2")


class RepositoryRegistryTests(unittest.TestCase):
    def _write(self, extra: str) -> str:
        import tempfile
        base = open(DEFAULT_CONFIG_PATH).read()
        f = tempfile.NamedTemporaryFile("w", suffix=".toml", delete=False)
        f.write(base + "\n" + extra)
        f.close()
        return f.name

    def test_product_repo_is_first_registry_entry(self) -> None:
        # Backward compat: with no [[repositories]], the registry is exactly
        # the product repo — integration behavior unchanged (the maintainer: no bugs in
        # regular integration operations).
        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        self.assertGreaterEqual(len(cfg.repositories), 1)
        prod = cfg.product_repository()
        self.assertTrue(prod.is_product)
        self.assertEqual(prod.path, cfg.product_repo)
        self.assertEqual(prod.default_branch, cfg.product_branch)
        self.assertIs(cfg.repositories[0], prod)

    def test_extra_repository_parsed_with_defaults(self) -> None:
        path = self._write(
            '[[repositories]]\nname = "example"\n'
            'git_url = "git@github.com:example/example-org/example-project/example.git"\n'
            'skills_repos = ["git@github.com:example/example-org/example-project/example-runbooks.git"]\n'
        )
        cfg = Config.load(path, env=dict(ENV, HOME="/home/tester"))
        example = cfg.repository("example")
        self.assertIsNotNone(example)
        self.assertFalse(example.is_product)
        self.assertEqual(example.default_branch, "main")
        self.assertEqual(str(example.path), "/home/tester/threadharbor-workspace/example")  # default path
        self.assertEqual(len(example.skills_repos), 1)
        # resolvable by git URL too
        self.assertIs(cfg.repository(example.git_url), example)

    def test_repository_requires_name_and_url(self) -> None:
        path = self._write('[[repositories]]\nname = "x"\n')  # no git_url
        with self.assertRaises(ConfigError):
            Config.load(path, env=dict(ENV))

    def test_duplicate_repository_name_rejected(self) -> None:
        prod_name = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV)).product_repository().name
        path = self._write(
            f'[[repositories]]\nname = "{prod_name}"\ngit_url = "git@x:y/z.git"\n'
        )
        with self.assertRaises(ConfigError):
            Config.load(path, env=dict(ENV))

    def test_repository_for_path_matches_deepest(self) -> None:
        from pathlib import Path
        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        prod = cfg.product_repository()
        # a worktree path under the product repo resolves back to it
        self.assertIs(cfg.repository_for_path(prod.path), prod)
        self.assertIsNone(cfg.repository_for_path(Path("/tmp/unrelated-xyz")))

    def test_unknown_ref_never_auto_added(self) -> None:
        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        before = len(cfg.repositories)
        self.assertIsNone(cfg.repository("git@github.com:example/some/other.git"))
        self.assertEqual(len(cfg.repositories), before)  # static: no mutation

    def test_single_table_and_nondict_forms_tolerated(self) -> None:
        # A single [repositories] table (not array) is accepted; a stray
        # non-table entry is skipped, not fatal.
        path = self._write(
            '[repositories]\nname = "solo"\ngit_url = "git@x:y/z.git"\n'
        )
        cfg = Config.load(path, env=dict(ENV, HOME="/home/t"))
        self.assertIsNotNone(cfg.repository("solo"))

    def test_nondict_repository_entry_skipped(self) -> None:
        import tempfile
        base = open(DEFAULT_CONFIG_PATH).read()
        f = tempfile.NamedTemporaryFile("w", suffix=".toml", delete=False)
        # Root key must PRECEDE any [table] section, else TOML binds it to the
        # last table. array-of-strings: entries aren't tables -> skipped.
        f.write('repositories = ["not-a-table"]\n' + base)
        f.close()
        cfg = Config.load(f.name, env=dict(ENV))
        self.assertEqual(len(cfg.repositories), 1)  # only the product entry

    def test_repository_empty_ref_is_none(self) -> None:
        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        self.assertIsNone(cfg.repository(""))
        self.assertIsNone(cfg.repository("   "))

    def test_repository_for_path_survives_resolve_errors(self) -> None:
        from unittest.mock import patch
        from pathlib import Path
        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        # outer resolve failure -> None
        with patch.object(Path, "resolve", side_effect=OSError("boom")):
            self.assertIsNone(cfg.repository_for_path(cfg.product_repo))
        # per-entry resolve failure is skipped, not fatal: first call (input)
        # ok, subsequent (registry entries) raise -> no match, returns None
        calls = {"n": 0}
        real = Path.resolve
        def flaky(self, *a, **k):
            calls["n"] += 1
            if calls["n"] == 1:
                return real(self, *a, **k)
            raise RuntimeError("loop")
        with patch.object(Path, "resolve", flaky):
            self.assertIsNone(cfg.repository_for_path(Path("/tmp/nope-xyz")))


class ModelsTests(unittest.TestCase):
    def test_openai_passthrough(self) -> None:
        self.assertEqual(resolve_model("gpt-5.5"), "gpt-5.5")
        self.assertTrue(is_openai_model("gpt-5.5"))
        self.assertIsNone(litellm_name("gpt-5.5"))

    def test_litellm_prefix_is_provider_neutral(self) -> None:
        self.assertEqual(
            litellm_name("litellm/gemini/gemini-2.5-pro"),
            "gemini/gemini-2.5-pro",
        )
        model = resolve_model("litellm/gemini/gemini-2.5-pro")
        self.assertEqual(type(model).__name__, "LitellmModel")
        self.assertEqual(model.model, "gemini/gemini-2.5-pro")
        self.assertFalse(is_openai_model("litellm/gemini/gemini-2.5-pro"))

    def test_litellm_prefix_requires_a_model_identifier(self) -> None:
        with self.assertRaises(ModelResolutionError):
            parse_model_spec(RoleModel("litellm/"))

    def test_model_settings_reasoning(self) -> None:
        self.assertIsNone(resolve_model_settings(ModelSpec(BACKEND_AGENTS_SDK, "gpt-5.5")))
        settings = resolve_model_settings(
            ModelSpec(BACKEND_AGENTS_SDK, "gpt-5.5", reasoning_effort="high")
        )
        self.assertIsNotNone(settings)
        self.assertEqual(settings.reasoning.effort, "high")
        self.assertIsNone(
            resolve_model_settings(
                ModelSpec(
                    BACKEND_AGENTS_SDK,
                    "litellm/gemini/gemini-2.5-pro",
                    reasoning_effort="high",
                )
            )
        )

    def test_parse_model_spec(self) -> None:
        spec = parse_model_spec(
            RoleModel(model="gpt-5.5", reasoning_effort="high")
        )
        self.assertEqual(spec, ModelSpec(BACKEND_AGENTS_SDK, "gpt-5.5", "high"))
        lite = parse_model_spec(
            RoleModel(model="litellm/gemini/gemini-2.5-pro")
        )
        self.assertEqual(lite.backend, BACKEND_AGENTS_SDK)
        with self.assertRaises(ModelResolutionError):
            parse_model_spec(RoleModel(model=""))
        with self.assertRaises(ModelResolutionError):
            parse_model_spec(RoleModel(model="local-cli/example"))

    def test_default_config_uses_api_backend(self) -> None:
        from threadharbor.config import (
            SLOT_CONSULT_PRIMARY,
            SLOT_CONSULT_SECONDARY,
        )

        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        for slot in cfg.model_slots():
            self.assertEqual(
                parse_model_spec(cfg.model_for(slot)).backend,
                BACKEND_AGENTS_SDK,
                slot,
            )
        self.assertEqual(cfg.model_for(SLOT_CONSULT_PRIMARY).model, "gpt-5.2")
        self.assertEqual(cfg.model_for(SLOT_CONSULT_SECONDARY).model, "gpt-5.2")

if __name__ == "__main__":
    unittest.main()
