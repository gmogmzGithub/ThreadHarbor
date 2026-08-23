import os
import re
import time
import unittest

from threadharbor import titles


class TitlesTests(unittest.TestCase):
    """Title dates use local time on purpose (legacy-compatible); pin the
    timezone so expectations hold on any runner (CI runs in UTC)."""

    def setUp(self) -> None:
        self._old_tz = os.environ.get("TZ")
        os.environ["TZ"] = "America/New_York"
        time.tzset()

    def tearDown(self) -> None:
        if self._old_tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = self._old_tz
        time.tzset()

    def test_title_descriptions_match_legacy_edges(self) -> None:
        self.assertEqual(titles.title_case_phrase(""), "")
        self.assertEqual(titles.title_case_phrase("  API   error  "), "API Error")
        self.assertEqual(titles.brief_question_description("", [{"id": "F"}]), "Review Attachment")
        self.assertEqual(titles.brief_question_description(""), "Support Request")
        self.assertEqual(titles.brief_question_description("Nothing happens"), "Support Bug")
        self.assertEqual(titles.brief_question_description("This thing is broken"), "Support Bug")
        self.assertEqual(titles.brief_question_description("Broken bug"), "Support Bug")
        self.assertEqual(titles.issue_report_description("This !!! fails"), "Support Bug")
        self.assertEqual(titles.brief_question_description("How do I configure the data platform connector correctly?"), "How To Configure")
        self.assertEqual(
            titles.brief_question_description("This workspace selection thing is not working for me. Nothing happens when I click on it."),
            "Workspace Selection Bug",
        )
        self.assertEqual(titles.brief_question_description('What is the point of this "Needs Attention" thing?'), "Explain Needs Attention")

    def test_clean_trim_dates_and_ldap(self) -> None:
        self.assertEqual(titles.clean_slack_text("<https://x|label> <@U1> `hi` https://example.com"), "label hi")
        self.assertEqual(titles.trim_title_description(" -- "), "Support Request")
        truncated = titles.trim_title_description("averyveryveryveryveryveryveryveryveryveryveryveryveryveryverylongword")
        self.assertEqual(len(truncated), titles.MAX_TITLE_DESCRIPTION_LENGTH)
        self.assertTrue(truncated.startswith("avery"))
        self.assertEqual(titles.title_date_from_ts("0"), "12/31/1969")
        self.assertRegex(titles.title_date_from_ts("bad-ts"), r"\d{2}/\d{2}/\d{4}")
        self.assertEqual(titles.ldap_from_email("Person.Name@example.com"), "person.name")
        self.assertIsNone(titles.ldap_from_email("not-email"))
        self.assertEqual(titles.normalize_ldap("User Name!"), "username")
        self.assertIsNone(titles.normalize_ldap(None))
        self.assertIsNone(titles.normalize_ldap("!!!"))

    def test_conversation_title(self) -> None:
        self.assertEqual(titles.conversation_title("0", "User.Name", "How do I configure the connector?"), "12/31/1969 - user.name - How To Configure")
        self.assertTrue(re.match(r"\d{2}/\d{2}/\d{4} - unknown - Review Attachment", titles.conversation_title("bad", None, "", [{"id": "F"}])))


if __name__ == "__main__":
    unittest.main()
