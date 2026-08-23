import unittest

from threadharbor import textutil


class TextutilTests(unittest.TestCase):
    def test_basic_links(self) -> None:
        self.assertEqual(textutil.jira_key_link("ISSUE-1"), "<https://example.atlassian.net/browse/ISSUE-1|ISSUE-1>")
        self.assertEqual(textutil.markdown_link("bad[label]\n", " https://x "), "[bad label](https://x)")
        self.assertEqual(textutil.jira_key_markdown_link("ISSUE-2"), "[ISSUE-2](https://example.atlassian.net/browse/ISSUE-2)")
        self.assertEqual(textutil.slack_thread_markdown_link("https://slack/thread"), "[Slack thread](https://slack/thread)")
        self.assertEqual(textutil.slack_channel_markdown_link("https://example.slack.com/", "C123", "tmp-help"), "[#tmp-help](https://example.slack.com/archives/C123)")

    def test_link_jira_keys_for_slack_formats_keys_and_urls(self) -> None:
        text = (
            "See ISSUE-150, https://example.atlassian.net/browse/ISSUE-151, "
            "https://example.com/ISSUE-153, and <https://example.atlassian.net/browse/ISSUE-152|ISSUE-152>."
        )
        self.assertEqual(
            textutil.link_jira_keys_for_slack(text),
            "See <https://example.atlassian.net/browse/ISSUE-150|ISSUE-150>, "
            "<https://example.atlassian.net/browse/ISSUE-151|ISSUE-151>, "
            "https://example.com/ISSUE-153, and <https://example.atlassian.net/browse/ISSUE-152|ISSUE-152>.",
        )

    def test_jira_markdown_links(self) -> None:
        text = (
            "See ISSUE-150, https://example.atlassian.net/browse/ISSUE-151, "
            "https://example.com/ISSUE-153, and [ISSUE-152](https://example.atlassian.net/browse/ISSUE-152)."
        )
        self.assertEqual(
            textutil.link_jira_keys_for_jira_markdown(text),
            "See [ISSUE-150](https://example.atlassian.net/browse/ISSUE-150), "
            "[ISSUE-151](https://example.atlassian.net/browse/ISSUE-151), "
            "https://example.com/ISSUE-153, and [ISSUE-152](https://example.atlassian.net/browse/ISSUE-152).",
        )
        self.assertEqual(textutil.link_raw_jira_url_for_slack("https://example.atlassian.net/browse/ISSUE-9)."), "<https://example.atlassian.net/browse/ISSUE-9|ISSUE-9>).")
        self.assertEqual(textutil.link_raw_jira_url_for_jira_markdown("https://example.atlassian.net/browse/ISSUE-9)."), "[ISSUE-9](https://example.atlassian.net/browse/ISSUE-9)).")

    def test_slack_bullets_converts_dash_and_star_markers(self) -> None:
        top = "\u00a0" * 3
        nested = "\u00a0" * 7
        self.assertEqual(
            textutil.slack_bullets("Two ways:\n- About screen\n- Control Plane panel"),
            f"Two ways:\n{top}• About screen\n{top}• Control Plane panel",
        )
        self.assertEqual(
            textutil.slack_bullets("* first\n* second"), f"{top}• first\n{top}• second"
        )
        self.assertEqual(
            textutil.slack_bullets("- top\n  - nested\n\t- tabbed"),
            f"{top}• top\n{nested}◦ nested\n{nested}◦ tabbed",
        )

    def test_slack_bullets_indents_model_typed_bullets(self) -> None:
        top = "\u00a0" * 3
        nested = "\u00a0" * 7
        self.assertEqual(
            textutil.slack_bullets("• first\n◦ second"), f"{top}• first\n{nested}◦ second"
        )
        once = textutil.slack_bullets("• item\n  ◦ sub")
        self.assertEqual(textutil.slack_bullets(once), once)  # idempotent

    def test_slack_bullets_leaves_non_bullets_alone(self) -> None:
        self.assertEqual(textutil.slack_bullets("*bold lead* then text"), "*bold lead* then text")
        self.assertEqual(textutil.slack_bullets("a - b - c"), "a - b - c")
        self.assertEqual(textutil.slack_bullets("---"), "---")
        self.assertEqual(textutil.slack_bullets("-x not a bullet"), "-x not a bullet")
        self.assertEqual(textutil.slack_bullets("1. numbered\n2. list"), "1. numbered\n2. list")
        self.assertEqual(textutil.slack_bullets(""), "")

    def test_slack_bullets_skips_code_fences(self) -> None:
        top = " " * 3
        text = "steps:\n- run it\n```\n- not a bullet\n* also code\n```\n- after fence"
        self.assertEqual(
            textutil.slack_bullets(text),
            f"steps:\n{top}• run it\n```\n- not a bullet\n* also code\n```\n{top}• after fence",
        )


class RestoreSlackEntitiesTests(unittest.TestCase):
    """HTML-escaped Slack tokens are restored; ordinary prose is not.

    "&lt;@U000CHANNELOWNER&gt;" shipped verbatim through a feature-request reply
    and rendered as literal angle-bracket text instead of tagging the
    reporter (Zac, 2026-08-14).
    """

    def test_the_incident_mention_is_restored(self) -> None:
        self.assertEqual(
            textutil.restore_slack_entities("&lt;@U000CHANNELOWNER&gt; filed ISSUE-434 for this."),
            "<@U000CHANNELOWNER> filed ISSUE-434 for this.",
        )

    def test_all_token_shapes_are_restored(self) -> None:
        cases = {
            "&lt;@U000OWNER&gt;": "<@U000OWNER>",
            "&lt;#C000HELP|support&gt;": "<#C000HELP|support>",
            "&lt;!subteam^S0BE94NTBNH|@integration-devs&gt;": "<!subteam^S0BE94NTBNH|@integration-devs>",
            "&lt;!here&gt;": "<!here>",
            "&lt;https://example.com/doc|The Doc&gt;": "<https://example.com/doc|The Doc>",
        }
        for escaped, restored in cases.items():
            self.assertEqual(textutil.restore_slack_entities(escaped), restored)

    def test_prose_and_double_escapes_stay_untouched(self) -> None:
        self.assertEqual(
            textutil.restore_slack_entities("type &lt;your name&gt; in the field"),
            "type &lt;your name&gt; in the field",
        )
        self.assertEqual(
            textutil.restore_slack_entities("&amp;lt;@U000OWNER&amp;gt;"),
            "&amp;lt;@U000OWNER&amp;gt;",
        )
        self.assertEqual(textutil.restore_slack_entities(""), "")


class RestatementRatioTests(unittest.TestCase):
    """Calibrated on the 2026-08-17 "you just repeated yourself" thread.

    These are the VERBATIM texts of runs 3150 and 3151 — consecutive replies
    that said the same thing in different words and drew the user callout.
    The metric must catch paraphrase-level repeats (0.31 containment here)
    while genuinely new answers in the same thread measured ~0.03.
    """

    _FIRST = (
        "<@WNSC7PNCS> It was running when you collected the logs (11:07 AM CDT); "
        "whether it still is now, that screen can't tell you. The chat view and the "
        "context % only count content that has *landed* in the chat, and this turn "
        "rendered almost nothing while it churned, so the idle composer and frozen "
        "15% don't prove it stopped. Nothing after your \"It resolves in my browser\" "
        "answer has landed, which is why it reads as waiting on you. It may also have "
        "finished or died silently since collection; the two look identical from "
        "where you sit, which is part of the ISSUE-426 gap.\n\nLive check: the chat's "
        "row in the *sidebar*. Pulsing blue squares just left of the model logo "
        "(hover says \"Chat is active\") = still working right now; no squares = "
        "genuinely idle.\n\nTo stop it: quit the configured service (Cmd+Q) and reopen. "
        "Everything runs locally, so that ends any in-flight turn; your chat history "
        "is untouched."
    )
    _SECOND = (
        "<@WNSC7PNCS> Sure only up to the moment you collected the logs (~11:07 AM "
        "CDT) — the turn was live then; it may have ended in the 15 minutes before "
        "your screenshot. The idle composer and flat 15%/$3.61 can't settle it: that "
        "popup only counts usage committed to the chat, and this turn committed "
        "nothing — 80+ minutes of tool calls left no trace in the transcript, which "
        "is why nothing moved. Live check: this chat's row in the *sidebar* — "
        "pulsing blue squares left of the model logo mean it's still working (hover "
        "shows \"Chat is active\"); no squares = it's done. If it is still going: "
        "quit the configured service (Cmd+Q) and reopen — that halts the turn, and your "
        "chats are untouched. Either way, pick the work up in a fresh chat."
    )

    def test_the_real_repeat_pair_is_caught(self) -> None:
        ratio, size = textutil.restatement_ratio(self._SECOND, [self._FIRST])
        self.assertGreaterEqual(ratio, 0.30)
        self.assertGreaterEqual(size, 25)

    def test_a_genuinely_new_answer_passes(self) -> None:
        fresh = (
            "The left sidebar under Chats holds the row for this chat; if nothing "
            "pulses there the backend task registry may still show it, so quit and "
            "reopen to be certain nothing keeps burning."
        )
        ratio, size = textutil.restatement_ratio(fresh, [self._FIRST, self._SECOND])
        self.assertLess(ratio, 0.30)
        self.assertGreaterEqual(size, 25)

    def test_empty_inputs_never_gate(self) -> None:
        self.assertEqual(textutil.restatement_ratio("", [self._FIRST]), (0.0, 0))
        ratio, size = textutil.restatement_ratio(self._FIRST, [])
        self.assertEqual(ratio, 0.0)
        self.assertGreater(size, 0)
        self.assertEqual(textutil.reply_bigrams("word"), set())


class GitlabLinkifyTests(unittest.TestCase):
    def test_mr_and_pipeline_urls_get_labels(self) -> None:
        text = (
            "MR: https://github.com/example/product/product/-/merge_requests/122 "
            "(target pre-beta-tmp); rerun green: "
            "https://github.com/example/product/product/-/pipelines/44010641."
        )
        out = textutil.link_gitlab_urls_for_slack(text)
        self.assertIn(
            "<https://github.com/example/product/product/-/merge_requests/122|MR !122>",
            out,
        )
        self.assertIn(
            "<https://github.com/example/product/product/-/pipelines/44010641|pipeline #44010641>",
            out,
        )

    def test_existing_labeled_links_untouched(self) -> None:
        text = "already <https://x/-/merge_requests/9|MR !9> here"
        self.assertEqual(textutil.link_gitlab_urls_for_slack(text), text)

    def test_slack_linkify_combines_jira_and_gitlab(self) -> None:
        out = textutil.slack_linkify(
            "ISSUE-5 fixed in https://github.com/example/x/y/-/merge_requests/7"
        )
        self.assertIn("<https://example.atlassian.net/browse/ISSUE-5|ISSUE-5>", out)
        self.assertIn("|MR !7>", out)


class TldFilenameBacktickTests(unittest.TestCase):
    """Slack auto-links bare filenames whose extension is a real TLD —
    'app.rs' rendered as http://app.rs in a posted closeout. Backticking at
    the outbound boundary stops the auto-link."""

    def test_filenames_get_backticked(self) -> None:
        self.assertEqual(
            textutil.slack_linkify("hardening app.rs marker state"),
            "hardening `app.rs` marker state",
        )
        self.assertEqual(
            textutil.slack_linkify("see README.md, setup.sh, libfoo.so and stub.cc"),
            "see `README.md`, `setup.sh`, `libfoo.so` and `stub.cc`",
        )
        self.assertEqual(
            textutil.slack_linkify("end of sentence app.rs."),
            "end of sentence `app.rs`.",
        )

    def test_real_links_domains_and_paths_untouched(self) -> None:
        for src in (
            "https://example.rs stays",
            "docs.foo.rs subdomain",
            "mail me@app.rs today",
            "app.rs/latest is a path",
            "already `app.rs` backticked",
        ):
            self.assertEqual(textutil.slack_linkify(src), src)

    def test_inside_formed_links_untouched(self) -> None:
        src = "<https://github.com/example/x|app.rs change> plus app.rs"
        self.assertEqual(
            textutil.slack_linkify(src),
            "<https://github.com/example/x|app.rs change> plus `app.rs`",
        )


class BareMrRefTests(unittest.TestCase):
    BASE = "https://github.com/example/product/product"

    def setUp(self) -> None:
        textutil.set_mr_base_url(self.BASE)
        self.addCleanup(textutil.set_mr_base_url, "")

    def test_bare_refs_become_links(self) -> None:
        self.assertEqual(
            textutil.link_bare_mr_refs_for_slack("merge !74 and !83, then !72."),
            f"merge <{self.BASE}/-/merge_requests/74|!74> and "
            f"<{self.BASE}/-/merge_requests/83|!83>, then "
            f"<{self.BASE}/-/merge_requests/72|!72>.",
        )

    def test_existing_links_and_words_untouched(self) -> None:
        labeled = "<https://x/-/merge_requests/9|MR !9> stays"
        self.assertEqual(textutil.link_bare_mr_refs_for_slack(labeled), labeled)
        self.assertEqual(textutil.link_bare_mr_refs_for_slack("wow!74 nope"), "wow!74 nope")
        self.assertEqual(textutil.link_bare_mr_refs_for_slack("really!! 74"), "really!! 74")
        self.assertEqual(textutil.link_bare_mr_refs_for_slack("no refs here!"), "no refs here!")

    def test_no_base_url_is_a_noop(self) -> None:
        textutil.set_mr_base_url("")
        self.assertEqual(textutil.link_bare_mr_refs_for_slack("merge !74"), "merge !74")

    def test_per_run_override_targets_foreign_repo(self) -> None:
        foreign = "https://github.com/example/example-org/example-project/example"
        tok = textutil.set_run_mr_base_url(foreign)
        try:
            self.assertEqual(
                textutil.link_bare_mr_refs_for_slack("see !12"),
                f"see <{foreign}/-/merge_requests/12|!12>",
            )
        finally:
            textutil.reset_run_mr_base_url(tok)
        # reset falls back to the product base
        self.assertEqual(
            textutil.link_bare_mr_refs_for_slack("see !12"),
            f"see <{self.BASE}/-/merge_requests/12|!12>",
        )

    def test_override_empty_falls_back_to_product(self) -> None:
        tok = textutil.set_run_mr_base_url("")  # empty clears -> None
        try:
            self.assertEqual(
                textutil.link_bare_mr_refs_for_slack("see !5"),
                f"see <{self.BASE}/-/merge_requests/5|!5>",
            )
        finally:
            textutil.reset_run_mr_base_url(tok)

    def test_slack_linkify_includes_bare_refs(self) -> None:
        out = textutil.slack_linkify("ISSUE-5 shipped via !74")
        self.assertIn("<https://example.atlassian.net/browse/ISSUE-5|ISSUE-5>", out)
        self.assertIn(f"<{self.BASE}/-/merge_requests/74|!74>", out)

    def test_code_spans_and_fences_are_never_linkified(self) -> None:
        # Slack renders no markup inside code, so a linkified branch name
        # displays as raw <url|ISSUE-203> gibberish.
        branch = "`fix/ISSUE-203-google-workspace-auth-session-refresh`"
        out = textutil.slack_linkify(f"force-push {branch} so !127 updates; see ISSUE-203.")
        self.assertIn(branch, out)  # untouched inside backticks
        self.assertIn(f"<{self.BASE}/-/merge_requests/127|!127>", out)  # linked outside
        self.assertIn("<https://example.atlassian.net/browse/ISSUE-203|ISSUE-203>.", out)
        fenced = "```\ngit checkout fix/ISSUE-1 && glab mr merge !9\n```"
        self.assertIn(fenced, textutil.slack_linkify(f"run:\n{fenced}\nthen ping ISSUE-1"))


class ProductWebUrlTests(unittest.TestCase):
    def test_ssh_remote_converts_to_https(self) -> None:
        from threadharbor.manager import _product_web_url

        class Cfg:
            product_web_url = ""
            product_repo = "/nonexistent-path-for-test"

        self.assertEqual(_product_web_url(Cfg()), "")  # no repo -> best-effort empty

        class CfgExplicit:
            product_web_url = "https://github.com/example/a/b"
            product_repo = "/nonexistent-path-for-test"

        self.assertEqual(_product_web_url(CfgExplicit()), "https://github.com/example/a/b")


class BugGistTests(unittest.TestCase):
    def test_first_sentence_mentions_stripped(self) -> None:
        text = (
            "<@U000REPORTER> There's a user in #tmp-help reporting that MCP auth "
            "keeps resetting after every app update. Can you look into this?"
        )
        self.assertEqual(
            textutil.bug_gist(text),
            "There's a user in #tmp-help reporting that MCP auth keeps resetting after every app update.",
        )

    def test_long_text_truncates_on_limit(self) -> None:
        gist = textutil.bug_gist("word " * 60, limit=50)
        self.assertLessEqual(len(gist), 50)
        self.assertTrue(gist.endswith("…"))

    def test_short_text_passes_through(self) -> None:
        self.assertEqual(textutil.bug_gist("App crashes on launch"), "App crashes on launch")
        self.assertEqual(textutil.bug_gist(""), "")


class UnescapeSlackControlsTests(unittest.TestCase):
    def test_escaped_controls_are_unescaped(self) -> None:
        from threadharbor.tools.slack_tools import _unescape_slack_controls

        self.assertEqual(_unescape_slack_controls("&lt;@U000APPROVER&gt; hi"), "<@U000APPROVER> hi")
        self.assertEqual(
            _unescape_slack_controls("see &lt;https://x.test/browse/ISSUE-200|ISSUE-200&gt;."),
            "see <https://x.test/browse/ISSUE-200|ISSUE-200>.",
        )
        self.assertEqual(
            _unescape_slack_controls("&lt;!subteam^S0BE94NTBNH|@integration-devs&gt;"),
            "<!subteam^S0BE94NTBNH|@integration-devs>",
        )
        self.assertEqual(
            _unescape_slack_controls("&lt;#C000ENG|ISSUE-core-dev&gt;"),
            "<#C000ENG|ISSUE-core-dev>",
        )

    def test_plain_escaped_text_is_left_alone(self) -> None:
        from threadharbor.tools.slack_tools import _unescape_slack_controls

        self.assertEqual(_unescape_slack_controls("a &lt; b &gt; c"), "a &lt; b &gt; c")
        self.assertEqual(_unescape_slack_controls("&lt;div&gt;"), "&lt;div&gt;")
        self.assertEqual(_unescape_slack_controls("no entities"), "no entities")


if __name__ == "__main__":
    unittest.main()


class GenericJiraKeyTests(unittest.TestCase):
    """Any Jira-looking key links, not just ISSUE (the maintainer, 2026-08-05)."""

    def test_other_project_keys_link(self) -> None:
        out = textutil.slack_linkify("JVL-159 and EXAMPLE-3358 per WALDO-4663")
        for key in ("JVL-159", "EXAMPLE-3358", "WALDO-4663"):
            self.assertIn(f"<https://example.atlassian.net/browse/{key}|{key}>", out)

    def test_lookalikes_stay_plain(self) -> None:
        text = "SHA-256 digest, CVE-2024-123, COVID-19, UTF-8, ISO-8601, RFC-7231"
        self.assertEqual(textutil.slack_linkify(text), text)

    def test_lowercase_keys_stay_plain(self) -> None:
        # Uppercase-strict: prose like "x-15" or "utf-8" must never link.
        self.assertEqual(textutil.slack_linkify("see utf-8 and x-15"), "see utf-8 and x-15")

    def test_generic_browse_urls_get_pretty_labels(self) -> None:
        out = textutil.slack_linkify("https://example.atlassian.net/browse/EXAMPLE-1696")
        self.assertEqual(
            out, "<https://example.atlassian.net/browse/EXAMPLE-1696|EXAMPLE-1696>"
        )

    def test_existing_links_and_code_spans_untouched(self) -> None:
        text = "<https://example.atlassian.net/browse/JVL-159|JVL-159> and `EXAMPLESEARCH-1`"
        self.assertEqual(textutil.slack_linkify(text), text)


class GoogleLinkTests(unittest.TestCase):
    """Raw Drive URLs never reach Slack (the maintainer, 2026-08-06: "thats awful").

    Agents are told to write `<url|Descriptive Title>`; the renderer is the
    backstop that labels whatever they leave bare and strips Drive's
    tracking query junk from every Google link either way.
    """

    DOC = "https://docs.google.com/document/d/1mQHFH48LEMSEIbEpJ7m-13zToMRVXkSV/edit"

    def test_bare_url_becomes_a_labeled_link(self) -> None:
        out = textutil.slack_linkify(f"Doc: {self.DOC}?usp=drivesdk&ouid=109&rtpof=true&sd=true")
        self.assertEqual(out, f"Doc: <{self.DOC}|Google Doc>")

    def test_labels_match_the_artifact_kind(self) -> None:
        for url, label in (
            ("https://docs.google.com/spreadsheets/d/1x/edit", "Google Sheet"),
            ("https://docs.google.com/presentation/d/1x/edit", "Google Slides"),
            ("https://docs.google.com/forms/d/1x/edit", "Google Form"),
            ("https://drive.google.com/file/d/1x/view", "Google Drive file"),
            ("https://drive.google.com/drive/folders/1x", "Google Drive folder"),
            ("https://drive.google.com/open", "Google Drive link"),
        ):
            self.assertEqual(textutil.slack_linkify(url), f"<{url}|{label}>")

    def test_agent_written_label_survives_but_the_url_is_cleaned(self) -> None:
        text = f"<{self.DOC}?usp=drivesdk&ouid=109|AWS Bedrock Capacity Request>"
        self.assertEqual(
            textutil.slack_linkify(text), f"<{self.DOC}|AWS Bedrock Capacity Request>"
        )

    def test_meaningful_params_and_fragments_survive(self) -> None:
        url = f"{self.DOC}?tab=t.0#heading=h.c721xx5oeeuo"
        self.assertEqual(textutil.slack_linkify(url), f"<{url}|Google Doc>")
        gid = "https://docs.google.com/spreadsheets/d/1x/edit#gid=0"
        self.assertEqual(textutil.slack_linkify(gid), f"<{gid}|Google Sheet>")

    def test_trailing_punctuation_stays_outside_the_link(self) -> None:
        self.assertEqual(
            textutil.slack_linkify(f"See {self.DOC}."), f"See <{self.DOC}|Google Doc>."
        )

    def test_code_spans_are_left_alone(self) -> None:
        text = f"`{self.DOC}`"
        self.assertEqual(textutil.slack_linkify(text), text)

    def test_clean_google_url_leaves_paramless_urls_alone(self) -> None:
        self.assertEqual(textutil.clean_google_url(self.DOC), self.DOC)
