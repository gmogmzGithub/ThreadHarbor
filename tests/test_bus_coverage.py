"""Coverage tests for threadharbor.bus — exercises the QueueFull drop-oldest path."""

from __future__ import annotations

import asyncio
import unittest
from unittest.mock import patch

from threadharbor.bus import Bus


class BusCoverageTests(unittest.TestCase):
    def test_subscribe_publish_receive(self) -> None:
        bus = Bus()
        queue = bus.subscribe()
        bus.publish("hello", value=1)
        event = queue.get_nowait()
        self.assertEqual(event["topic"], "hello")
        self.assertEqual(event["value"], 1)
        self.assertIn("time", event)

    def test_unsubscribe_stops_delivery(self) -> None:
        bus = Bus()
        queue = bus.subscribe()
        bus.unsubscribe(queue)
        bus.publish("gone")
        self.assertTrue(queue.empty())

    def test_unsubscribe_unknown_queue_is_safe(self) -> None:
        bus = Bus()
        unknown: asyncio.Queue = asyncio.Queue()
        bus.unsubscribe(unknown)

    def test_publish_drops_oldest_when_full(self) -> None:
        bus = Bus(max_queue=1)
        queue = bus.subscribe()
        bus.publish("first")
        bus.publish("second")
        event = queue.get_nowait()
        self.assertEqual(event["topic"], "second")

    def test_publish_inner_queue_full_is_swallowed(self) -> None:
        """Cover the except (QueueEmpty, QueueFull): pass branch by making
        the inner put_nowait raise QueueFull after get_nowait succeeds."""
        bus = Bus(max_queue=1)
        queue = bus.subscribe()
        bus.publish("fill")

        original_put = queue.put_nowait

        def broken_put(item):
            raise asyncio.QueueFull

        queue.put_nowait = broken_put
        bus.publish("boom")
        queue.put_nowait = original_put
        # The bus drained "fill" via get_nowait(), then broken_put raised
        # QueueFull so "boom" was not added either — queue is now empty.
        self.assertTrue(queue.empty())

    def test_multiple_subscribers(self) -> None:
        bus = Bus()
        q1 = bus.subscribe()
        q2 = bus.subscribe()
        bus.publish("multi")
        self.assertEqual(q1.get_nowait()["topic"], "multi")
        self.assertEqual(q2.get_nowait()["topic"], "multi")


if __name__ == "__main__":
    unittest.main()
