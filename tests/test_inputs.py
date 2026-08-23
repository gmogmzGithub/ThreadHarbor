"""Tests for threadharbor/inputs.py — bring to 100% line coverage."""

from __future__ import annotations

import unittest

from threadharbor.convo import Conversation
from threadharbor.inputs import (
    _ts_to_human,
    annotate_bot_mentions,
    format_transcript,
    _conversation_header,
    initial_input,
    followup_input,
    classifier_input,
    debugging_input,
    self_improvement_input,
    MAX_TRANSCRIPT_MESSAGES,
    MAX_MESSAGE_CHARS,
)


class TsToHumanTests(unittest.TestCase):
    def test_valid_ts(self) -> None:
        result = _ts_to_human("0")
        self.assertIn("1970", result)
        self.assertIn("UTC", result)

    def test_invalid_ts(self) -> None:
        self.assertEqual(_ts_to_human("not-a-number"), "not-a-number")


class FormatTranscriptTests(unittest.TestCase):
    def test_empty_messages(self) -> None:
        self.assertEqual(format_transcript([], None), "(no messages)")

    def test_bot_user_labelled(self) -> None:
        msgs = [{"ts": "100.0", "user": "UBOT", "text": "hello"}]
        result = format_transcript(msgs, "UBOT")
        self.assertIn("ThreadHarbor (you)", result)

    def test_regular_user(self) -> None:
        msgs = [{"ts": "100.0", "user": "U123", "text": "help"}]
        result = format_transcript(msgs, "UBOT")
        self.assertIn("<@U123>", result)

    def test_bot_id_without_user(self) -> None:
        msgs = [{"ts": "100.0", "bot_id": "B123", "text": "beep"}]
        result = format_transcript(msgs, "UBOT")
        self.assertIn("bot:B123", result)

    def test_truncation(self) -> None:
        long_text = "x" * (MAX_MESSAGE_CHARS + 100)
        msgs = [{"ts": "100.0", "user": "U1", "text": long_text}]
        result = format_transcript(msgs, None)
        self.assertIn("…[truncated]", result)

    def test_unfurled_attachments_included(self) -> None:
        msgs = [{
            "ts": "100.0", "user": "U1",
            "text": "see https://x.slack.com/archives/C1/p1",
            "attachments": [
                {"author_name": "Phillip Garcia",
                 "text": "OAuth flow never completes — callback never fires"},
                {"fallback": "fallback-only content", "title": "Report"},
                {"footer": "no text at all"},
            ],
        }]
        result = format_transcript(msgs, None)
        self.assertIn("[linked content — Phillip Garcia]: OAuth flow never completes", result)
        self.assertIn("[linked content — Report]: fallback-only content", result)
        self.assertEqual(result.count("linked content"), 2)  # empty attachment skipped

    def test_unfurled_attachment_truncated(self) -> None:
        msgs = [{
            "ts": "100.0", "user": "U1", "text": "link",
            "attachments": [{"text": "y" * (MAX_MESSAGE_CHARS + 50)}],
        }]
        result = format_transcript(msgs, None)
        self.assertIn("…[truncated]", result)
        self.assertIn("linked content", result)

    def test_files_noted(self) -> None:
        msgs = [{"ts": "100.0", "user": "U1", "text": "see file", "files": [{"name": "log.txt", "id": "F1"}]}]
        result = format_transcript(msgs, None)
        self.assertIn("[attached:", result)
        self.assertIn("log.txt", result)

    def test_max_messages_trimmed(self) -> None:
        msgs = [{"ts": f"{i}.0", "user": "U1", "text": f"msg{i}"} for i in range(MAX_TRANSCRIPT_MESSAGES + 10)]
        result = format_transcript(msgs, None)
        lines = result.strip().split("\n")
        self.assertEqual(len(lines), MAX_TRANSCRIPT_MESSAGES)

    def test_unknown_author_fallback(self) -> None:
        msgs = [{"ts": "100.0", "text": "anon"}]
        result = format_transcript(msgs, None)
        self.assertIn("<@unknown>", result)


class ConversationHeaderTests(unittest.TestCase):
    def _conv(self, **kw) -> Conversation:
        defaults = dict(channel_id="C1", root_ts="1.0", root_text="test")
        defaults.update(kw)
        return Conversation(**defaults)

    def test_full_header(self) -> None:
        conv = self._conv(user_name="Alice", user_ldap="alice", channel_name="help", permalink="https://link")
        result = _conversation_header(conv)
        self.assertIn("#help", result)
        self.assertIn("Alice", result)
        self.assertIn("https://link", result)

    def test_minimal_header(self) -> None:
        conv = self._conv()
        result = _conversation_header(conv)
        self.assertIn("C1", result)
        self.assertIn("(no permalink)", result)


class InitialInputTests(unittest.TestCase):
    def test_basic(self) -> None:
        conv = Conversation(channel_id="C1", root_ts="1.0", kind="support", root_text="help me")
        result = initial_input(conv, "transcript here", "")
        self.assertIn("New support thread", result)
        self.assertIn("help me", result)
        self.assertIn("transcript here", result)

    def test_with_files_note(self) -> None:
        conv = Conversation(channel_id="C1", root_ts="1.0", root_text="see attached")
        result = initial_input(conv, "transcript", "\nAttached files:\n- log.txt\n")
        self.assertIn("log.txt", result)

    def test_root_mention_gets_deterministic_guard(self) -> None:
        # "@ThreadHarbor what are you working on currently?" was dismissed as peer
        # conversation on initial intake — the followup guard never covered
        # new threads.
        conv = Conversation(
            channel_id="C1", root_ts="1.0",
            root_text="<@U0BOT> what are you working on currently?",
        )
        result = initial_input(conv, "t", "", bot_user_id="U0BOT")
        self.assertIn("addressed TO you", result)
        self.assertIn("only names you while speaking to the channel", result)

    def test_no_mention_no_guard(self) -> None:
        conv = Conversation(channel_id="C1", root_ts="1.0", root_text="hello team")
        result = initial_input(conv, "t", "", bot_user_id="U0BOT")
        self.assertNotIn("addressed TO you", result)
        # And without a bot id the guard never fires even on mention-shaped text.
        conv2 = Conversation(channel_id="C1", root_ts="1.0", root_text="<@U0BOT> hi")
        self.assertNotIn("addressed TO you", initial_input(conv2, "t", ""))


class FollowupInputTests(unittest.TestCase):
    def test_basic(self) -> None:
        conv = Conversation(channel_id="C1", root_ts="1.0", root_text="hi", permalink="https://x")
        new_msgs = [{"ts": "2.0", "user": "U1", "text": "follow up"}]
        result = followup_input(conv, "full transcript", new_msgs, "UBOT", "")
        self.assertIn("New activity", result)
        self.assertIn("follow up", result)
        self.assertNotIn("@-mentions you directly", result)

    def test_direct_mention_gets_undismissable_note(self) -> None:
        # "@ThreadHarbor what can you do?" was once dismissed as peer conversation.
        conv = Conversation(channel_id="C1", root_ts="1.0", root_text="hi")
        new_msgs = [{"ts": "2.0", "user": "U1", "text": "<@UBOT> what can you do?"}]
        result = followup_input(conv, "t", new_msgs, "UBOT", "")
        self.assertIn("@-mentions you directly", result)
        self.assertIn("never classify", result)

    def test_mention_of_someone_else_gets_no_note(self) -> None:
        conv = Conversation(channel_id="C1", root_ts="1.0", root_text="hi")
        new_msgs = [{"ts": "2.0", "user": "U1", "text": "<@UOTHER> can you look?"}]
        result = followup_input(conv, "t", new_msgs, "UBOT", "")
        self.assertNotIn("@-mentions you directly", result)


class ClassifierInputTests(unittest.TestCase):
    def test_basic(self) -> None:
        conv = Conversation(channel_id="C1", root_ts="1.0", root_text="problem with login")
        result = classifier_input(conv, "transcript", ["support", "ignore"])
        self.assertIn("Classify", result)
        self.assertIn("support, ignore", result)


class DebuggingInputTests(unittest.TestCase):
    def test_basic(self) -> None:
        conv = Conversation(channel_id="C1", root_ts="1.0", root_text="bug")
        result = debugging_input(
            conv,
            worktree="/tmp/wt",
            branch="main",
            extraction_summary="files here",
            jira_key="ISSUE-123",
            evidence_summary="stack trace",
        )
        self.assertIn("ISSUE-123", result)
        self.assertIn("/tmp/wt", result)
        self.assertIn("files here", result)

    def test_empty_evidence(self) -> None:
        conv = Conversation(channel_id="C1", root_ts="1.0", root_text="bug")
        result = debugging_input(
            conv, worktree="/tmp/wt", branch="main",
            extraction_summary="", jira_key="ISSUE-1", evidence_summary="",
        )
        self.assertIn("(none provided)", result)
        self.assertIn("(no debug bundle", result)


class SelfImprovementInputTests(unittest.TestCase):
    def test_with_plan(self) -> None:
        conv = Conversation(channel_id="C1", root_ts="1.0", root_text="improve")
        result = self_improvement_input(
            conv, worktree="/tmp/si", source_text="make threadharbor faster",
            approval_summary="Speed up", approval_plan="Cache responses",
        )
        self.assertIn("make threadharbor faster", result)
        self.assertIn("Speed up", result)
        self.assertIn("Cache responses", result)

    def test_without_plan(self) -> None:
        conv = Conversation(channel_id="C1", root_ts="1.0", root_text="improve")
        result = self_improvement_input(
            conv, worktree="/tmp/si", source_text="improve",
            approval_summary=None, approval_plan=None,
        )
        self.assertIn("(none)", result)


class AnnotateBotMentionTests(unittest.TestCase):
    """The bot's own mention must read as self-referential inside agent input.

    2026-08-03: a receptionist saw "<@U0BOT>... can you review this please?"
    and filed it as one human asking another human — the guard NOTE existed
    and did not save it. The annotation lives in the message text itself.
    """

    def test_annotates_every_occurrence(self) -> None:
        out = annotate_bot_mentions("<@U0BOT> hi and again <@U0BOT>", "U0BOT")
        self.assertEqual(out.count("(THIS IS YOU, ThreadHarbor)"), 2)

    def test_no_bot_id_or_empty_text_pass_through(self) -> None:
        self.assertEqual(annotate_bot_mentions("<@U0BOT> hi", None), "<@U0BOT> hi")
        self.assertEqual(annotate_bot_mentions("", "U0BOT"), "")

    def test_other_mentions_untouched(self) -> None:
        out = annotate_bot_mentions("<@U0HUMAN> please review", "U0BOT")
        self.assertNotIn("THIS IS YOU", out)

    def test_transcript_messages_carry_the_annotation(self) -> None:
        out = format_transcript(
            [{"ts": "1.0", "user": "U0HUMAN", "text": "<@U0BOT>... can you review this please?"}],
            "U0BOT",
        )
        self.assertIn("<@U0BOT> (THIS IS YOU, ThreadHarbor)... can you review this please?", out)

    def test_initial_input_root_message_is_annotated(self) -> None:
        conv = Conversation(
            channel_id="C1", root_ts="1.0", root_text="<@U0BOT> can you review this?"
        )
        result = initial_input(conv, "(no messages)", "", bot_user_id="U0BOT")
        self.assertIn("(THIS IS YOU, ThreadHarbor)", result)
        self.assertIn("the root message @-mentions you", result)

    def test_classifier_input_is_annotated(self) -> None:
        conv = Conversation(
            channel_id="C1", root_ts="1.0", root_text="<@U0BOT> is this broken?"
        )
        result = classifier_input(conv, "(none)", ["support"], bot_user_id="U0BOT")
        self.assertIn("(THIS IS YOU, ThreadHarbor)", result)

    def test_classifier_input_without_bot_id_still_works(self) -> None:
        conv = Conversation(channel_id="C1", root_ts="1.0", root_text="plain report")
        result = classifier_input(conv, "(none)", ["support"])
        self.assertIn("plain report", result)


if __name__ == "__main__":
    unittest.main()
