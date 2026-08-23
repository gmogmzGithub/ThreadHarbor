"""Coverage tests for threadharbor/language.py — fills the remaining gaps."""

from __future__ import annotations

import unittest

from threadharbor.language import user_language_instruction


class LanguageCoverageTests(unittest.TestCase):
    def test_user_language_instruction_en(self):
        result = user_language_instruction("en")
        self.assertIn("English (en)", result)


if __name__ == "__main__":
    unittest.main()
