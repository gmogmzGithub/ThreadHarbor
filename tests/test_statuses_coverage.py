"""Additional tests for threadharbor/statuses.py — cover push_custom_status unsupported path."""

from __future__ import annotations

import unittest
from types import SimpleNamespace

from threadharbor.statuses import push_custom_status


class PushCustomStatusUnsupportedTests(unittest.IsolatedAsyncioTestCase):
    async def test_returns_false_when_unsupported(self) -> None:
        toolctx = SimpleNamespace(
            is_consult=False,
            job_payload={"_status_unsupported": True},
        )
        result = await push_custom_status(toolctx, "Working...")
        self.assertFalse(result)


if __name__ == "__main__":
    unittest.main()
