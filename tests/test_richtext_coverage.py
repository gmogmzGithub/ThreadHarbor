"""Coverage tests for threadharbor/richtext.py — fills the remaining gaps."""

from __future__ import annotations

import unittest

from threadharbor.richtext import mrkdwn_to_rich_text


class RichTextCoverageTests(unittest.TestCase):
    def test_italic_inline(self):
        blocks = mrkdwn_to_rich_text("_italic text_")
        self.assertIsNotNone(blocks)
        elements = blocks[0]["elements"][0]["elements"]
        self.assertTrue(any(e.get("style", {}).get("italic") for e in elements))

    def test_strikethrough_inline(self):
        blocks = mrkdwn_to_rich_text("~strikethrough~")
        self.assertIsNotNone(blocks)
        elements = blocks[0]["elements"][0]["elements"]
        self.assertTrue(any(e.get("style", {}).get("strike") for e in elements))

    def test_channel_reference(self):
        blocks = mrkdwn_to_rich_text("<#C0ABC123|general>")
        self.assertIsNotNone(blocks)
        elements = blocks[0]["elements"][0]["elements"]
        self.assertTrue(any(e.get("type") == "channel" for e in elements))

    def test_usergroup_reference(self):
        blocks = mrkdwn_to_rich_text("<!subteam^S0ABC123|@team>")
        self.assertIsNotNone(blocks)
        elements = blocks[0]["elements"][0]["elements"]
        self.assertTrue(any(e.get("type") == "usergroup" for e in elements))

    def test_broadcast_reference(self):
        blocks = mrkdwn_to_rich_text("<!here|here>")
        self.assertIsNotNone(blocks)
        elements = blocks[0]["elements"][0]["elements"]
        self.assertTrue(any(e.get("type") == "broadcast" for e in elements))

    def test_link_with_style(self):
        blocks = mrkdwn_to_rich_text("*<https://test.com|click here>*")
        self.assertIsNotNone(blocks)

    def test_link_without_label(self):
        blocks = mrkdwn_to_rich_text("<https://example.com>")
        self.assertIsNotNone(blocks)
        elements = blocks[0]["elements"][0]["elements"]
        link = next(e for e in elements if e["type"] == "link")
        self.assertNotIn("text", link)

    def test_empty_text(self):
        self.assertIsNone(mrkdwn_to_rich_text(""))
        self.assertIsNone(mrkdwn_to_rich_text(None))

    def test_code_fence_with_language_hint(self):
        blocks = mrkdwn_to_rich_text("```python\nprint('hello')\n```")
        self.assertIsNotNone(blocks)
        pre = blocks[0]["elements"][0]
        self.assertEqual(pre["type"], "rich_text_preformatted")


if __name__ == "__main__":
    unittest.main()
