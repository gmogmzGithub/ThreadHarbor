import unittest
from pathlib import Path

from threadharbor import privacy


class PrivacyTests(unittest.TestCase):
    def test_boundary_and_safe_text(self) -> None:
        self.assertIn("Critical Privacy Boundary", privacy.critical_privacy_boundary())
        self.assertEqual(privacy.assert_safe_public_text("Safe summary for user", surface="slack"), "Safe summary for user")

    def test_managed_dir_destruction_is_refused(self) -> None:
        # Verbatim from the messages that actually went out. 2026-07-28 cost
        # several users their chat history; 2026-07-29 recurred with the model
        # reasoning its way around the prose rule ("that folder is empty").
        for sent in (
            "• Move `~/threadharbor-workspace/threadharbor-managed` to the Trash — heads-up: "
            "locally stored chat history goes with it",
            "Delete the app from /Applications and trash `~/threadharbor-workspace/threadharbor-managed`",
            "Cleanest way out (that folder is empty, so nothing is lost): "
            "Delete the folder `~/threadharbor-workspace/threadharbor-managed`",
            "drag the threadharbor-managed folder onto the Desktop",
            "rename ~/threadharbor-workspace/threadharbor-managed and reinstall",
            "you can rm -rf threadharbor-managed to start clean",
        ):
            with self.assertRaises(privacy.PrivacyError, msg=sent) as ctx:
                privacy.assert_safe_public_text(sent, surface="slack_reply")
            self.assertEqual(ctx.exception.code, "managed_dir_destruction")
            self.assertIn("APP-ONLY", str(ctx.exception))
            self.assertTrue(ctx.exception.details["clause"])

    def test_protecting_the_managed_dir_still_sends(self) -> None:
        # Corrections, apologies and recovery steps must remain postable — the
        # guard exists to save the folder, not to gag talk about saving it.
        for sent in (
            "Leave `~/threadharbor-workspace/threadharbor-managed` exactly where it is; the "
            "installer preserves and migrates it.",
            "Don't delete `~/threadharbor-workspace/threadharbor-managed` — I shouldn't have said that.",
            "If you already moved `threadharbor-managed` to the Trash, put it back "
            "before installing and don't empty the Trash.",
            "Never trash threadharbor-managed; a reinstall is app-only.",
            "There is no need to touch threadharbor-managed at all.",
            "Quit the app, drag the configured service from /Applications to the Trash, "
            "install the fresh DMG, and leave threadharbor-managed alone.",
            "Your chat history lives in threadharbor-managed/threadharbor-state.",
        ):
            self.assertEqual(
                privacy.assert_safe_public_text(sent, surface="slack_reply"), sent, msg=sent
            )
        self.assertEqual(privacy.managed_dir_destruction("no mention of the folder"), "")

    def test_unsafe_text_raises_privacy_error_with_details(self) -> None:
        with self.assertRaises(privacy.PrivacyError) as ctx:
            privacy.assert_safe_public_text("token " + "xoxb-" + "1234567890-1234567890123-fakefakefakefakefakefake", surface="slack")
        self.assertEqual(ctx.exception.code, "unsafe_public_content")
        self.assertEqual(ctx.exception.details["surface"], "slack")
        self.assertEqual(ctx.exception.details["reason"], "slack_token")
        self.assertEqual(
            str(ctx.exception),
            "Refusing to publish potentially sensitive content. Redact secrets, private data, DM content, and local paths before retrying.",
        )

    def test_resolve_public_upload_path(self) -> None:
        resolved = privacy.resolve_public_upload_path("assets/bug-icon.png")
        self.assertTrue(resolved.is_file())
        self.assertEqual(resolved, (privacy.PROJECT_ROOT / "assets" / "bug-icon.png").resolve())
        with self.assertRaises(privacy.PrivacyError) as outside:
            privacy.resolve_public_upload_path(str(Path(__file__).resolve()))
        self.assertEqual(outside.exception.code, "unsafe_upload_file")
        with self.assertRaises(privacy.PrivacyError) as missing:
            privacy.resolve_public_upload_path("assets/not-real.png")
        self.assertEqual(missing.exception.code, "missing_upload_file")


if __name__ == "__main__":
    unittest.main()


class BridgeAccessTests(unittest.TestCase):
    def test_bridge_urls_blocked(self) -> None:
        for cmd in (
            "curl http://127.0.0.1:8765/knowledge/knowledge_chat -d '{}'",
            "curl -s localhost:8766/health",
            "wget http://localhost:3834/x",
            "http://0.0.0.0:8765/google_workspace/gmail_search",
            "curl http://mcpo-google_workspace:8000/search",
            "python -c \"import requests; requests.get('http://mcpo/anything')\"",
        ):
            self.assertTrue(privacy.bridge_access_violation(cmd), cmd)

    def test_benign_commands_allowed(self) -> None:
        for cmd in (
            "npm test",
            "curl https://github.com/example/api/v4/projects",
            "python -m http.server 3000",
            "curl localhost:3000/health",
            "grep -rn mcpo-configs .",
            "",
        ):
            self.assertFalse(privacy.bridge_access_violation(cmd), cmd)

    def test_host_mcp_bridge_ports_blocked(self) -> None:
        # 8890/8891 are local integration gateway ports: agents reach them ONLY through
        # the sanctioned per-role "integration" MCP server, never raw shell/fetch.
        for cmd in (
            "curl http://127.0.0.1:8891/mcp",
            "curl -s localhost:8890/health",
            "python -c \"import requests; requests.post('http://127.0.0.1:8891/mcp')\"",
        ):
            self.assertTrue(privacy.bridge_access_violation(cmd), cmd)


class DesktopAppLaunchTests(unittest.TestCase):
    """Agents run on the operator's own laptop: never boot the product app.

    A build launched the worktree Electron binary repeatedly for visual probes,
    flooding the operator with keychain prompts, with --user-data-dir on his
    LIVE profile (2026-07-25).
    """

    def test_app_launches_blocked(self) -> None:
        for cmd in (
            "electron . --dev --remote-debugging-port=9239",
            "./node_modules/.bin/electron .",
            "cd electron-app && npm start",
            "npm run dev",
            "npm run start -- --inspect",
            "yarn dev",
            "pnpm serve",
            "npx electron .",
            "FOO=1 electron .",
            "src/mcp-server/target/debug/mcp-server bridge --port 8891",
            "screencapture -x /tmp/shot.png",
            "open -a 'the configured service'",
            "osascript -e 'tell application \"the configured service\" to activate'",
            "rg foo && npm run serve",
        ):
            self.assertIsNotNone(privacy.desktop_app_launch(cmd), cmd)

    def test_live_app_data_blocked(self) -> None:
        for cmd in (
            "cat '/Users/maintainer/Library/Application Support/threadharbor/state.sqlite'",
            "ls ~/Library/Caches/threadharbor",
        ):
            reason = privacy.desktop_app_launch(cmd)
            self.assertIsNotNone(reason, cmd)
            self.assertIn("live app data", reason)

    def test_reading_and_building_still_allowed(self) -> None:
        # The guard matches command POSITION, so grepping or reading these
        # names — and every normal build/test — must pass through untouched.
        for cmd in (
            "rg -n electron electron-app/package.json",
            "cat electron-app/package.json",
            "ls electron-app/node_modules | head",
            "npm test",
            "npm ci",
            "npm run build",
            "npm run lint",
            "yarn build",
            "git log --oneline -5 -- electron-app",
            "grep -rn 'mcp-server' src | head",
            "sed -n '1,20p' src/main/electron.ts",
            "echo 'start'",
            "cargo build -p mcp-server",
            "",
        ):
            self.assertIsNone(privacy.desktop_app_launch(cmd), cmd)

    def test_unbalanced_quotes_do_not_crash(self) -> None:
        # shlex raises on a stray quote; the guard must still decide, not blow up.
        self.assertIsNotNone(privacy.desktop_app_launch("electron . --title=\"oops"))
        self.assertIsNone(privacy.desktop_app_launch("rg \"unclosed"))


class WholeFilesystemScanTests(unittest.TestCase):
    """A support run hunting a Slack screenshot ran `find /`, hung ~15 minutes
    and died without answering the reporter (run 1982, 2026-07-28)."""

    def test_machine_wide_sweeps_blocked(self) -> None:
        for cmd in (
            'find / -iname "*F0BLA9A3V2R*" 2>/dev/null | head -5',
            "find ~ -name '*.png'",
            'find /Users -iname "*screenshot*"',
            "find $HOME -type f",
            'mdfind "Screenshot 2026"',
            "locate screenshot.png",
            "rg foo && find / -name x",
        ):
            self.assertIsNotNone(privacy.whole_filesystem_scan(cmd), cmd)

    def test_scoped_searches_allowed(self) -> None:
        for cmd in (
            'find . -name "*.py" | head',
            "find src -name '*.rs'",
            'find .local/slack-files -iname "*.png"',
            "find ./electron-app -maxdepth 2 -name package.json",
            "find /tmp /var/folders -iname '*.png'",
            "rg -n electron electron-app/package.json",
            "ls /Users/dsandiago",
            "",
        ):
            self.assertIsNone(privacy.whole_filesystem_scan(cmd), cmd)

    def test_unbalanced_quotes_do_not_crash(self) -> None:
        self.assertIsNotNone(privacy.whole_filesystem_scan('find / -name "oops'))
        self.assertIsNone(privacy.whole_filesystem_scan('rg "unclosed'))

    def test_env_prefix_and_leading_flags_still_matched(self) -> None:
        # Env assignments are stripped before the command word...
        self.assertIsNotNone(privacy.whole_filesystem_scan("LC_ALL=C find / -name x"))
        # ...and flags before the path operand are skipped, so the real root is
        # still what decides.
        self.assertIsNotNone(privacy.whole_filesystem_scan("find -L / -name x"))
        self.assertIsNone(privacy.whole_filesystem_scan("find -L ./src -name x"))


class MarketplaceMutationTests(unittest.TestCase):
    """Reads must stay open; writes to other people's published listings are a
    last resort a mid-run agent is not the right actor to authorize."""

    BASE = "https://example.invalid"

    def test_reads_are_allowed(self) -> None:
        for cmd in (
            f'curl -s "{self.BASE}/api/solutions/abc" -H "X-API-Key: $KEY"',
            f'curl -s -X GET "{self.BASE}/api/solutions/abc"',
            # search is a POST and is still a read
            f'curl -s -X POST "{self.BASE}/api/solutions/search" -d \'{{"query":""}}\'',
            f'curl -s "{self.BASE}/api/solutions/search" -d \'{{"query":""}}\'',
            f'curl -s "{self.BASE}/api/integrations/product/solutions?page=1"',
            "git log --oneline -5",
            'curl -s https://example.com/thing -X DELETE',  # not the marketplace
        ):
            self.assertIsNone(privacy.marketplace_mutation(cmd), msg=cmd)

    def test_writes_are_blocked(self) -> None:
        for cmd in (
            f'curl -s -X PUT "{self.BASE}/api/solutions/abc" -d @fixed.json',
            f'curl -s -X DELETE "{self.BASE}/api/solutions/abc" -d \'{{"submitted_by":"x@y"}}\'',
            f'curl -X PATCH "{self.BASE}/api/solutions/abc"',
            f'curl -s -X POST "{self.BASE}/api/solutions" -d @new.json',
            f'curl -s -X POST "{self.BASE}/api/solutions/bulk" -d @many.json',
            # implicit POST: curl sends a body without -X
            f'curl -s "{self.BASE}/api/solutions/abc" -d @fixed.json',
            f'curl --request DELETE "{self.BASE}/api/integrations/product/solutions/abc"',
            f'curl -X POST "{self.BASE}/api/integrations/product/solutions/abc/restore" -d @r.json',
            'curl -X PUT /api/solutions/abc -d @x.json',
        ):
            reason = privacy.marketplace_mutation(cmd)
            self.assertIsNotNone(reason, msg=cmd)
            self.assertIn("modify a published listing", reason)

    def test_repo_shell_blocks_the_write_with_the_escalation_path(self) -> None:
        import asyncio, json
        from unittest.mock import MagicMock
        from agents.tool_context import ToolContext
        from threadharbor.tools.repo_tools import repo_shell
        from pathlib import Path as _P
        ctx = MagicMock()
        ctx.worktree = _P("/tmp")
        payload = json.dumps({"command": f'curl -X DELETE "{self.BASE}/api/solutions/abc"'})
        wrapper = ToolContext(context=ctx, tool_name=repo_shell.name,
                              tool_call_id="t", tool_arguments=payload)
        out = asyncio.run(repo_shell.on_invoke_tool(wrapper, payload))
        self.assertIn("Blocked:", out)
        self.assertIn("LAST RESORT", out)
        self.assertIn("marketplace-integration.md", out)


class UnbackedMemoryClaimTests(unittest.TestCase):
    """the maintainer's hard rule, enforced: a claim of having recorded guidance may only
    ship from a run that actually called record_standing_guidance."""

    def test_claims_are_detected(self) -> None:
        for sent in (
            "Recorded — now my standard guidance",          # verbatim, 2026-07-28
            "Recorded (global, note 483).",
            "Done — knowledge base updated, and you're right.",
            "I have updated my internal knowledge base",
            "noted for next time",
            "I'll remember that",
            "I've added that to my guidance",
            "I've recorded your preference",
            "I've updated my instructions",
        ):
            self.assertTrue(privacy.unbacked_memory_claim(sent), msg=sent)

    def test_ordinary_talk_about_knowledge_is_not_a_claim(self) -> None:
        for sent in (
            "the knowledge base says that folder is preserved",
            "the error is recorded in the debug log",
            "that's recorded on the ticket already",
            "Here's what the guidance covers",
            "I'll remember to check your build first next time you report one",
            "Nothing to record here — it's already documented.",
        ):
            self.assertEqual(privacy.unbacked_memory_claim(sent), "", msg=sent)


class CannedPauseApologyTests(unittest.TestCase):
    """The retired give-up template must be unpostable, from any source.

    It went out unprompted as a top-level message in #integration-users on
    2026-07-30: the parent message had been deleted, so Slack dropped the
    threading and broadcast an apology into a channel quiet for eight days.
    """

    def test_the_verbatim_template_is_refused(self) -> None:
        sent = (
            "I've hit a temporary problem and paused work on this for now. I'll "
            "pick it back up automatically — if you don't see progress here "
            "within the hour, please give this thread a nudge."
        )
        self.assertTrue(privacy.canned_pause_apology(sent))
        with self.assertRaises(privacy.PrivacyError) as caught:
            privacy.assert_safe_public_text(sent, surface="t")
        self.assertEqual(caught.exception.code, "canned_pause_apology")

    def test_each_fragment_is_refused_on_its_own(self) -> None:
        for sent in (
            "Sorry, I hit a temporary problem here.",
            "I've paused work on this for now.",
            "Please give this thread a nudge if nothing happens.",
            "I'll pick it back up automatically once the runner frees up.",
        ):
            self.assertTrue(privacy.canned_pause_apology(sent), msg=sent)

    def test_ordinary_talk_about_problems_still_posts(self) -> None:
        for sent in (
            "This is a temporary problem with Bedrock throttling — retry in a minute.",
            "I paused the pipeline job because the runner was busy.",
            "Give the thread a look when you can; I posted the build number.",
            "I'll pick up your reply here when you have the build number.",
        ):
            self.assertEqual(privacy.canned_pause_apology(sent), "", msg=sent)


class OperatorChannelLeakTests(unittest.TestCase):
    """Steering is applied silently — never answered in a thread.

    Run 2199 posted "<@supervisor> I'll broaden the plan…" into a reporter's
    public help thread on 2026-07-30: a broken mention, and a disclosure that
    an operator was steering it.
    """

    def test_a_fake_mention_is_refused(self) -> None:
        sent = "<@supervisor> I'll broaden the plan to cover the whole route family."
        self.assertEqual(privacy.operator_channel_leak(sent), "<@supervisor>")
        with self.assertRaises(privacy.PrivacyError) as caught:
            privacy.assert_safe_public_text(sent, surface="t")
        self.assertEqual(caught.exception.code, "operator_channel_leak")

    def test_harness_machinery_is_refused(self) -> None:
        for sent in (
            "=== INTERNAL OPERATOR INSTRUCTION === apply this",
            "=== BUDGET CHECK ===",
            "Per the steering note I received, here's the revision.",
            "Following an operator instruction, I widened the scope.",
        ):
            self.assertTrue(privacy.operator_channel_leak(sent), msg=sent)

    def test_real_mentions_and_ordinary_words_pass(self) -> None:
        for sent in (
            "<@WPCU0MJCX> that failure is a bug on our side — filed ISSUE-383.",
            "I tagged <!subteam^S0BE94NTBNH|@integration-devs> on the investigation.",
            "<@U000OWNER> can confirm the rollout date.",
            "Your supervisor may need to approve that request.",
            "The operator of that MCP server is Logan.",
        ):
            self.assertEqual(privacy.operator_channel_leak(sent), "", msg=sent)
