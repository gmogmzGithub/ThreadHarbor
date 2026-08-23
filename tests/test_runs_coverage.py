"""Additional tests for threadharbor/runs.py — cover the _clip truncation path."""

from __future__ import annotations

import unittest

from threadharbor.runs import _clip, MAX_EVENT_PAYLOAD


class ClipTests(unittest.TestCase):
    def test_short_text_unchanged(self) -> None:
        self.assertEqual(_clip("hello"), "hello")

    def test_exact_limit_unchanged(self) -> None:
        text = "x" * MAX_EVENT_PAYLOAD
        self.assertEqual(_clip(text), text)

    def test_over_limit_truncated(self) -> None:
        text = "x" * (MAX_EVENT_PAYLOAD + 500)
        result = _clip(text)
        self.assertTrue(result.startswith("x" * MAX_EVENT_PAYLOAD))
        self.assertIn("truncated 500 chars", result)


if __name__ == "__main__":
    unittest.main()
