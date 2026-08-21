"""Test-wide safety defaults.

Auto-retry is disabled for every test unless a test opts in: a failure-path
test's retry job would otherwise execute after the test's patches exit and
reach a real backend (spawning an actual CLI mid-teardown and hanging the
suite). Tests that exercise the retry itself set `mgr.auto_retry_enabled =
True` on their manager instance.
"""

from threadharbor.manager import AgentManager

AgentManager.auto_retry_enabled = False
