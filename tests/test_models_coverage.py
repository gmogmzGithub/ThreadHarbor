"""Additional tests for threadharbor/models.py — cover reasoning_effort validation error."""

from __future__ import annotations

import unittest

from threadharbor.models import ModelResolutionError, ModelSpec, resolve_model_settings, BACKEND_AGENTS_SDK


class ReasoningEffortErrorTests(unittest.TestCase):
    def test_invalid_reasoning_effort_raises(self) -> None:
        spec = ModelSpec(BACKEND_AGENTS_SDK, "gpt-5.2", reasoning_effort="invalid_value_that_breaks")
        with self.assertRaises(ModelResolutionError) as ctx:
            resolve_model_settings(spec)
        self.assertIn("Invalid reasoning_effort", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
