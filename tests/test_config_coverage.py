"""Additional tests for threadharbor/config.py — cover missing error paths."""

from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from unittest.mock import patch

from threadharbor.config import Config, ConfigError, DEFAULT_CONFIG_PATH


class ConfigErrorTests(unittest.TestCase):
    def test_environment_can_select_an_untracked_deployment_config(self) -> None:
        with NamedTemporaryFile(suffix=".toml", mode="w", delete=False) as f:
            f.write(
                '[slack]\n[models]\ndefault = "gpt-5.2"\n'
                '[[channels]]\nid = "C_ENV_CONFIG"\nname = "local-demo"\n'
            )
            f.flush()
            cfg = Config.load(
                env={
                    "SLACK_BOT_TOKEN": "xoxb-test",
                    "THREADHARBOR_CONFIG": f.name,
                }
            )

        self.assertEqual(cfg.config_path, Path(f.name))
        self.assertIsNotNone(cfg.channel("C_ENV_CONFIG"))

    def test_missing_config_file(self) -> None:
        with self.assertRaises(ConfigError) as ctx:
            Config.load(Path("/nonexistent/config.toml"), env={"SLACK_BOT_TOKEN": "xoxb-test"})
        self.assertIn("Missing config", str(ctx.exception))

    def test_empty_channels(self) -> None:
        with NamedTemporaryFile(suffix=".toml", mode="w", delete=False) as f:
            f.write('[slack]\n[models]\ndefault = "gpt-5.2"\n')
            f.flush()
            with self.assertRaises(ConfigError) as ctx:
                Config.load(Path(f.name), env={"SLACK_BOT_TOKEN": "xoxb-test"})
            self.assertIn("at least one", str(ctx.exception))

    def test_invalid_triage_value(self) -> None:
        with NamedTemporaryFile(suffix=".toml", mode="w", delete=False) as f:
            f.write(
                '[slack]\n[models]\ndefault = "gpt-5.2"\n'
                '[[channels]]\nid = "C1"\nname = "test"\ntriage = "invalid"\n'
            )
            f.flush()
            with self.assertRaises(ConfigError) as ctx:
                Config.load(Path(f.name), env={"SLACK_BOT_TOKEN": "xoxb-test"})
            self.assertIn("triage must be", str(ctx.exception))

    def test_integration_bridge_parsing_and_role_gate(self) -> None:
        with TemporaryDirectory() as tmp:
            token = Path(tmp) / "integration.token"
            token.write_text("t")
            with NamedTemporaryFile(suffix=".toml", mode="w", delete=False) as f:
                f.write(
                    '[slack]\n[models]\ndefault = "gpt-5.2"\n'
                    '[[channels]]\nid = "C1"\nname = "test"\n'
                    "[integration_bridge]\n"
                    'url = "http://127.0.0.1:9999/mcp"\n'
                    f'token_file = "{token}"\n'
                    'roles = ["debugging", "engineering"]\n'
                )
                f.flush()
                cfg = Config.load(Path(f.name), env={"SLACK_BOT_TOKEN": "xoxb-test"})
            self.assertEqual(cfg.integration_bridge_url, "http://127.0.0.1:9999/mcp")
            self.assertEqual(cfg.integration_bridge_roles, ("debugging", "engineering"))
            env = cfg.integration_bridge_for_role("debugging")
            self.assertEqual(env["INTEGRATION_BRIDGE_URL"], "http://127.0.0.1:9999/mcp")
            self.assertEqual(env["INTEGRATION_BRIDGE_TOKEN_FILE"], str(token))
            # Not in the granted list → denied even with a valid token file.
            self.assertIsNone(cfg.integration_bridge_for_role("support"))
            self.assertIsNone(cfg.integration_bridge_for_role("self_improvement"))

    def test_integration_bridge_secrets_can_come_from_environment(self) -> None:
        with TemporaryDirectory() as tmp:
            token = Path(tmp) / "integration.token"
            token.write_text("t")
            with NamedTemporaryFile(suffix=".toml", mode="w", delete=False) as f:
                f.write(
                    '[slack]\n[models]\ndefault = "gpt-5.2"\n'
                    '[[channels]]\nid = "C1"\nname = "test"\n'
                    '[integration_bridge]\nroles = ["engineering"]\n'
                )
                f.flush()
                cfg = Config.load(
                    Path(f.name),
                    env={
                        "SLACK_BOT_TOKEN": "xoxb-test",
                        "INTEGRATION_BRIDGE_URL": "http://127.0.0.1:9998/mcp",
                        "INTEGRATION_BRIDGE_TOKEN_FILE": str(token),
                    },
                )

            bridge_env = cfg.integration_bridge_for_role("engineering")
            self.assertEqual(bridge_env["INTEGRATION_BRIDGE_URL"], "http://127.0.0.1:9998/mcp")
            self.assertEqual(bridge_env["INTEGRATION_BRIDGE_TOKEN_FILE"], str(token))

    def test_integration_bridge_defaults_and_missing_token_file(self) -> None:
        with NamedTemporaryFile(suffix=".toml", mode="w", delete=False) as f:
            f.write(
                '[slack]\n[models]\ndefault = "gpt-5.2"\n'
                '[[channels]]\nid = "C1"\nname = "test"\n'
            )
            f.flush()
            cfg = Config.load(Path(f.name), env={"SLACK_BOT_TOKEN": "xoxb-test"})
        self.assertEqual(cfg.integration_bridge_url, "http://127.0.0.1:8891/mcp")
        self.assertEqual(
            cfg.integration_bridge_roles, ("debugging", "engineering", "self_improvement")
        )
        # No token_file configured → the bridge is off for everyone.
        self.assertIsNone(cfg.integration_bridge_for_role("debugging"))
        # Configured but the file doesn't exist → still off (the app mints it).
        cfg.integration_bridge_token_file = "/nope/never/integration.token"
        self.assertIsNone(cfg.integration_bridge_for_role("debugging"))

    def test_single_release_notes_table_tolerated(self) -> None:
        with NamedTemporaryFile(suffix=".toml", mode="w", delete=False) as f:
            f.write(
                '[slack]\n[models]\ndefault = "gpt-5.2"\n'
                '[[channels]]\nid = "C1"\nname = "test"\n'
                '[release_notes]\nbranch = "beta-latest"\n'
                'jobs = ["publish-cloudsmith"]\nchannel_id = "C2"\n'
            )
            f.flush()
            cfg = Config.load(Path(f.name), env={"SLACK_BOT_TOKEN": "xoxb-test"})
            self.assertEqual(len(cfg.release_notes), 1)
            self.assertEqual(cfg.release_notes[0].branch, "beta-latest")

    def test_incomplete_release_notes_entry_rejected(self) -> None:
        with NamedTemporaryFile(suffix=".toml", mode="w", delete=False) as f:
            f.write(
                '[slack]\n[models]\ndefault = "gpt-5.2"\n'
                '[[channels]]\nid = "C1"\nname = "test"\n'
                '[[release_notes]]\nbranch = "beta-latest"\njobs = []\n'
            )
            f.flush()
            with self.assertRaises(ConfigError) as ctx:
                Config.load(Path(f.name), env={"SLACK_BOT_TOKEN": "xoxb-test"})
            self.assertIn("release_notes", str(ctx.exception))

    def test_default_model_not_string(self) -> None:
        with NamedTemporaryFile(suffix=".toml", mode="w", delete=False) as f:
            f.write(
                '[slack]\n[[channels]]\nid = "C1"\nname = "test"\n'
                '[models]\ndefault = 42\n'
            )
            f.flush()
            with self.assertRaises(ConfigError) as ctx:
                Config.load(Path(f.name), env={"SLACK_BOT_TOKEN": "xoxb-test"})
            self.assertIn("must be a string", str(ctx.exception))

    def test_role_model_as_string(self) -> None:
        with NamedTemporaryFile(suffix=".toml", mode="w", delete=False) as f:
            f.write(
                '[slack]\n[[channels]]\nid = "C1"\nname = "test"\n'
                '[models]\ndefault = "gpt-5.2"\nsupport = "gpt-5.5"\n'
            )
            f.flush()
            cfg = Config.load(Path(f.name), env={"SLACK_BOT_TOKEN": "xoxb-test"})
            self.assertEqual(cfg.role_models["support"].model, "gpt-5.5")

    def test_role_model_dict_empty_model(self) -> None:
        with NamedTemporaryFile(suffix=".toml", mode="w", delete=False) as f:
            f.write(
                '[slack]\n[[channels]]\nid = "C1"\nname = "test"\n'
                '[models]\ndefault = "gpt-5.2"\n'
                '[models.support]\nmodel = ""\n'
            )
            f.flush()
            with self.assertRaises(ConfigError) as ctx:
                Config.load(Path(f.name), env={"SLACK_BOT_TOKEN": "xoxb-test"})
            self.assertIn("must set model", str(ctx.exception))

    def test_role_model_invalid_type(self) -> None:
        with NamedTemporaryFile(suffix=".toml", mode="w", delete=False) as f:
            f.write(
                '[slack]\n[[channels]]\nid = "C1"\nname = "test"\n'
                '[models]\ndefault = "gpt-5.2"\nsupport = 42\n'
            )
            f.flush()
            with self.assertRaises(ConfigError) as ctx:
                Config.load(Path(f.name), env={"SLACK_BOT_TOKEN": "xoxb-test"})
            self.assertIn("must be a string or table", str(ctx.exception))

    def test_engineering_channel_placeholder_cleared(self) -> None:
        with NamedTemporaryFile(suffix=".toml", mode="w", delete=False) as f:
            f.write(
                '[slack]\nengineering_channel_id = "C...ENGINEERING"\n'
                '[[channels]]\nid = "C1"\nname = "test"\n'
                '[models]\ndefault = "gpt-5.2"\n'
            )
            f.flush()
            cfg = Config.load(Path(f.name), env={"SLACK_BOT_TOKEN": "xoxb-test"})
            self.assertIsNone(cfg.engineering_channel_id)

    def test_operator_and_dm_helpers(self) -> None:
        cfg = Config.load(DEFAULT_CONFIG_PATH, env={"SLACK_BOT_TOKEN": "xoxb-test"})
        ops = cfg.operator_ids()
        self.assertIn(cfg.approver_user_id, ops)
        for uid in cfg.release_approver_ids:
            self.assertIn(uid, ops)
        self.assertTrue(cfg.is_operator(cfg.approver_user_id))
        self.assertFalse(cfg.is_operator("U0RANDO"))
        self.assertFalse(cfg.is_operator(None))
        self.assertTrue(Config.is_dm_channel("D0ABC123"))
        self.assertFalse(Config.is_dm_channel("C0PUBLIC"))
        self.assertFalse(Config.is_dm_channel(""))

    def test_coding_cli_run_timeout_default_and_override(self) -> None:
        base = (
            '[slack]\n[[channels]]\nid = "C1"\nname = "test"\n'
            '[models]\ndefault = "gpt-5.2"\n'
        )
        with NamedTemporaryFile(suffix=".toml", mode="w", delete=False) as f:
            f.write(base)
            f.flush()
            cfg = Config.load(Path(f.name), env={"SLACK_BOT_TOKEN": "xoxb-test"})
            self.assertEqual(cfg.coding_cli_run_timeout_seconds, 14400)
        with NamedTemporaryFile(suffix=".toml", mode="w", delete=False) as f:
            f.write(base + "[limits]\ncoding_cli_run_timeout_seconds = 7200\n")
            f.flush()
            cfg = Config.load(Path(f.name), env={"SLACK_BOT_TOKEN": "xoxb-test"})
            self.assertEqual(cfg.coding_cli_run_timeout_seconds, 7200)

    def test_mcp_bridge_url_default_toml_and_env(self) -> None:
        base = (
            '[slack]\n[[channels]]\nid = "C1"\nname = "test"\n'
            '[models]\ndefault = "gpt-5.2"\n'
        )
        with NamedTemporaryFile(suffix=".toml", mode="w", delete=False) as f:
            f.write(base)
            f.flush()
            cfg = Config.load(Path(f.name), env={"SLACK_BOT_TOKEN": "xoxb-test"})
            self.assertEqual(cfg.mcp_bridge_url, "http://127.0.0.1:8765")
            cfg = Config.load(
                Path(f.name),
                env={"SLACK_BOT_TOKEN": "xoxb-test", "INTEGRATION_MCP_BRIDGE_URL": "http://bridge:9"},
            )
            self.assertEqual(cfg.mcp_bridge_url, "http://bridge:9")
        with NamedTemporaryFile(suffix=".toml", mode="w", delete=False) as f:
            f.write(base + '[mcp_bridge]\nurl = "http://toml-bridge:2"\n')
            f.flush()
            cfg = Config.load(Path(f.name), env={"SLACK_BOT_TOKEN": "xoxb-test"})
            self.assertEqual(cfg.mcp_bridge_url, "http://toml-bridge:2")


if __name__ == "__main__":
    unittest.main()
