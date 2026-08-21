"""Tests for the mrkdwn → Block Kit rich_text converter."""

from __future__ import annotations

import unittest

from threadharbor.richtext import has_bullets, mrkdwn_to_rich_text


def _one_block(text: str) -> list:
    blocks = mrkdwn_to_rich_text(text)
    assert blocks is not None and len(blocks) == 1
    return blocks[0]["elements"]


class RichTextTests(unittest.TestCase):
    def test_bullets_become_native_lists_with_nesting(self) -> None:
        elements = _one_block("Header:\n• first\n• second\n  ◦ nested one\n  ◦ nested two\n• third")
        kinds = [(e["type"], e.get("indent", 0)) for e in elements]
        self.assertEqual(
            kinds,
            [("rich_text_section", 0), ("rich_text_list", 0),
             ("rich_text_list", 1), ("rich_text_list", 0)],
        )
        top = elements[1]
        self.assertEqual(top["style"], "bullet")
        self.assertEqual(len(top["elements"]), 2)
        self.assertEqual(top["elements"][0]["elements"][0]["text"], "first")
        nested = elements[2]
        self.assertEqual(len(nested["elements"]), 2)

    def test_normalized_nbsp_bullets_use_marker_for_level(self) -> None:
        nbsp3, nbsp7 = " " * 3, " " * 7
        elements = _one_block(f"{nbsp3}• top\n{nbsp7}◦ sub")
        self.assertEqual(elements[0].get("indent", 0), 0)
        self.assertEqual(elements[1].get("indent", 0), 1)

    def test_inline_styles_links_and_mentions(self) -> None:
        elements = _one_block(
            "• *bold* and `code` and <https://x.test|label> and <@U000APPROVER> :tada:"
        )
        inline = elements[0]["elements"][0]["elements"]
        types = [(e["type"], e.get("style"), e.get("text") or e.get("name") or e.get("user_id"))
                 for e in inline]
        self.assertIn(("text", {"bold": True}, "bold"), types)
        self.assertIn(("text", {"code": True}, "code"), types)
        self.assertIn(("link", None, "label"), [(e["type"], None, e.get("text")) for e in inline if e["type"] == "link"])
        self.assertIn("U000APPROVER", [e.get("user_id") for e in inline])
        self.assertIn("tada", [e.get("name") for e in inline])

    def test_snake_case_survives(self) -> None:
        elements = _one_block("• set enabled_flag and use wait_for_pipeline here")
        inline = elements[0]["elements"][0]["elements"]
        self.assertEqual(len(inline), 1)
        self.assertEqual(inline[0]["text"], "set enabled_flag and use wait_for_pipeline here")

    def test_code_fence_becomes_preformatted(self) -> None:
        elements = _one_block("• item\n```\nline one\nline two\n```")
        self.assertEqual(elements[-1]["type"], "rich_text_preformatted")
        self.assertEqual(elements[-1]["elements"][0]["text"], "line one\nline two")

    def test_unknown_control_falls_back(self) -> None:
        self.assertIsNone(mrkdwn_to_rich_text("• weird <!date^123^{date}|x> token"))
        self.assertIsNone(mrkdwn_to_rich_text("```unterminated fence\n• x"))

    def test_has_bullets(self) -> None:
        self.assertTrue(has_bullets("• x"))
        self.assertTrue(has_bullets("prose\n  ◦ y"))
        self.assertFalse(has_bullets("plain prose *bold*"))
        self.assertTrue(has_bullets("1. first thing"))

    def test_numbered_lines_become_ordered_lists(self) -> None:
        # Release notes use numbered items so readers can refer to "item 3".
        elements = _one_block("Build out! :rocket:\n1. first (ISSUE-1)\n2. second\n3. third")
        self.assertEqual(elements[1]["type"], "rich_text_list")
        self.assertEqual(elements[1]["style"], "ordered")
        self.assertEqual(len(elements[1]["elements"]), 3)

    def test_ordered_and_bullet_lists_stay_separate(self) -> None:
        elements = _one_block("1. numbered\n• bulleted")
        self.assertEqual(
            [(e["type"], e.get("style")) for e in elements],
            [("rich_text_list", "ordered"), ("rich_text_list", "bullet")],
        )

    def test_blank_line_after_list_renders_as_gap(self) -> None:
        # Slack renders a list→section boundary with no vertical space; the
        # author's blank line must survive as a leading newline.
        elements = _one_block("1. one\n2. two\n\nClosing line")
        closing = elements[-1]["elements"][0]["text"]
        self.assertTrue(closing.startswith("\n"))
        # No gap authored → no gap invented.
        elements = _one_block("1. one\nClosing line")
        closing = elements[-1]["elements"][0]["text"]
        self.assertFalse(closing.startswith("\n"))
        # Paragraph-to-paragraph blank lines don't get the marker either.
        elements = _one_block("para one\n\npara two")
        second = elements[-1]["elements"][0]["text"]
        self.assertFalse(second.startswith("\n"))


class ResplitFlattenedTests(unittest.TestCase):
    def test_inline_bullets_and_trailing_paragraph_are_restored(self) -> None:
        from threadharbor.richtext import resplit_flattened_bullets

        # The trailing "tail" used to stay welded to the last bullet — this
        # assertion encoded that bug until a closing sentence shipped inside a
        # bullet in a reply to zstevens.
        flat = "Head    • one thing    • two things  tail"
        self.assertEqual(resplit_flattened_bullets(flat),
                         "Head\n• one thing\n• two things\ntail")

    def test_real_flattened_fallback_from_slack(self) -> None:
        from threadharbor.richtext import resplit_flattened_bullets

        # Verbatim shape Slack returns for a rich_text message: newlines gone,
        # non-breaking-space indent left in front of each item.
        nbsp = " " * 3
        flat = (
            f"<@U1> Publishing doesn't push an agent:  {nbsp}• *Where to look:* the "
            f"*Discover* tab. Never appears until installed.  {nbsp}• *Access list:* "
            f"emails must match.  {nbsp}• *App version:* recent addition.  If it's "
            "still invisible, send me the name."
        )
        restored = resplit_flattened_bullets(flat)
        lines = restored.split("\n")
        self.assertEqual(len(lines), 5)
        self.assertTrue(lines[0].startswith("<@U1> Publishing"))
        self.assertEqual(sum(line.startswith("• ") for line in lines), 3)
        self.assertEqual(lines[4], "If it's still invisible, send me the name.")
        self.assertNotIn(nbsp, restored)

    def test_inline_numbered_items_are_restored(self) -> None:
        from threadharbor.richtext import resplit_flattened_bullets

        flat = "Head    1. one    2. two    3. three"
        self.assertEqual(resplit_flattened_bullets(flat),
                         "Head\n1. one\n2. two\n3. three")

    def test_nested_markers_split_on_marker_not_indent(self) -> None:
        from threadharbor.richtext import resplit_flattened_bullets
        from threadharbor.textutil import slack_bullets

        flat = f"Head  {' ' * 3}• top  {' ' * 7}◦ nested"
        restored = resplit_flattened_bullets(flat)
        self.assertEqual(restored, "Head\n• top\n◦ nested")
        # Nesting survives because slack_bullets re-derives it from the marker.
        self.assertEqual(slack_bullets(restored),
                         f"Head\n{' ' * 3}• top\n{' ' * 7}◦ nested")

    def test_code_spans_keep_their_space_runs(self) -> None:
        from threadharbor.richtext import resplit_flattened_bullets

        flat = "Run this:    • `docker  ps -a` first    • then `a  b` again"
        self.assertEqual(
            resplit_flattened_bullets(flat),
            "Run this:\n• `docker  ps -a` first\n• then `a  b` again",
        )

    def test_structured_or_plain_text_passes_through(self) -> None:
        from threadharbor.richtext import resplit_flattened_bullets

        structured = "Head\n• one\n• two"
        self.assertEqual(resplit_flattened_bullets(structured), structured)
        self.assertEqual(resplit_flattened_bullets(""), "")
        prose = "One sentence • with a single inline dot"
        self.assertEqual(resplit_flattened_bullets(prose), prose)
        # Single spaces are ordinary prose and must never become breaks.
        one_space = "Head    • one thing    • two things"
        self.assertEqual(resplit_flattened_bullets(one_space),
                         "Head\n• one thing\n• two things")


if __name__ == "__main__":
    unittest.main()
