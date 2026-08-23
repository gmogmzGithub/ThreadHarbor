import unittest

from threadharbor import language


class LanguageTests(unittest.TestCase):
    def test_language_detection_and_names(self) -> None:
        self.assertEqual(language.SUPPORTED_LANGUAGES, {"en", "ja"})
        self.assertEqual(language.DEFAULT_LANGUAGE, "en")
        self.assertEqual(language.normalize_language("ja_JP"), "ja")
        self.assertEqual(language.normalize_language("fr"), "en")
        self.assertEqual(language.language_name("ja"), "Japanese")
        self.assertEqual(language.language_name(None), "English")
        self.assertIn("Japanese (ja)", language.user_language_instruction("ja"))

    def test_messages(self) -> None:
        self.assertIn("#tmp-help", language.dm_redirect_message("tmp-help", "en"))
        self.assertIn("こんにちは", language.dm_redirect_message("#tmp-help", "ja"))
        ja_sequence = language.debug_log_request_sequence("ログを確認したいです", "ja")
        self.assertIn("ログを確認したいです", ja_sequence[0]["text"])
        self.assertEqual(ja_sequence[0]["file"], "assets/bug-icon.png")
        en_sequence = language.debug_log_request_sequence("Need logs", "en")
        self.assertIn("Need logs", en_sequence[0]["text"])
        # The debug-bundle ack, the debug-result completion, and the closing
        # line are no longer canned strings — the agent composes them (see
        # ack_debug_bundle / publish_debug_result's user_message / closeout's
        # message). Nothing canned remains to assert here.


if __name__ == "__main__":
    unittest.main()
