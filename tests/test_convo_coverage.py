"""Additional tests for threadharbor/convo.py — cover missing lines."""

from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from threadharbor import db
from threadharbor.convo import (
    Conversation,
    get_conversation,
    insert_conversation,
    recent_conversations,
    update_conversation,
)


class ConvoCoverageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.conn = db.connect(Path(self.tmp.name) / "test.sqlite")
        db.init_schema(self.conn)

    def tearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

    def test_insert_existing_returns_original(self) -> None:
        conv = Conversation(channel_id="C1", root_ts="1.0", root_text="hello")
        inserted = insert_conversation(self.conn, conv)
        self.assertEqual(inserted.root_text, "hello")
        second = insert_conversation(self.conn, Conversation(channel_id="C1", root_ts="1.0", root_text="different"))
        self.assertEqual(second.root_text, "hello")

    def test_recent_conversations_no_since_returns_all_capped(self) -> None:
        for i in range(3):
            insert_conversation(self.conn, Conversation(
                channel_id="C1", root_ts=f"{i}.0", status="resolved"))
        # No `since` → recency-ordered, status-agnostic, bounded by limit.
        rows = recent_conversations(self.conn, since=None, limit=2)
        self.assertEqual(len(rows), 2)

    def test_recent_conversations_since_filters_old(self) -> None:
        insert_conversation(self.conn, Conversation(channel_id="C1", root_ts="1.0"))
        # A cutoff far in the future excludes everything.
        self.assertEqual(recent_conversations(self.conn, since="9999-01-01T00:00:00+00:00"), [])
        # A cutoff far in the past includes it.
        rows = recent_conversations(self.conn, since="2000-01-01T00:00:00+00:00")
        self.assertEqual(len(rows), 1)

    def test_update_unknown_field_raises(self) -> None:
        conv = Conversation(channel_id="C1", root_ts="1.0", root_text="hi")
        insert_conversation(self.conn, conv)
        with self.assertRaises(ValueError) as ctx:
            update_conversation(self.conn, conv, nonexistent_field="x")
        self.assertIn("nonexistent_field", str(ctx.exception))

    def test_update_empty_fields_noop(self) -> None:
        conv = Conversation(channel_id="C1", root_ts="2.0", root_text="hi")
        insert_conversation(self.conn, conv)
        result = update_conversation(self.conn, conv)
        self.assertEqual(result.root_text, "hi")


if __name__ == "__main__":
    unittest.main()
