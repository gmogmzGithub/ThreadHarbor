"""Read-only marketplace inspection: reports honestly, never writes."""

from __future__ import annotations

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock, patch

from agents.tool_context import ToolContext

from threadharbor import db
from threadharbor.bus import Bus
from threadharbor.config import Config, DEFAULT_CONFIG_PATH
from threadharbor.convo import Conversation, insert_conversation
from threadharbor.runs import RunRecorder
from threadharbor.runtime import Runtime
from threadharbor.tools import ToolCtx
from threadharbor.tools.marketplace_tools import (
    marketplace_get_solution,
    marketplace_search_solutions,
)

ENV = {"SLACK_BOT_TOKEN": "xoxb-not-real", "SUPPORT_ENGINEERING_CHANNEL_ID": "C0ENG"}


def _response(status: int, payload=None, text: str = "") -> MagicMock:
    resp = MagicMock()
    resp.status_code = status
    resp.text = text or json.dumps(payload or {})
    resp.json = MagicMock(return_value=payload if payload is not None else {})
    return resp


class MarketplaceToolTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        self.cfg.state_db = Path(self.tmp.name) / "state.sqlite"
        self.conn = db.connect(self.cfg.state_db)
        db.init_schema(self.conn)
        self.rt = Runtime(cfg=self.cfg, conn=self.conn, bus=Bus(), slack=None)  # type: ignore[arg-type]
        self.conv = insert_conversation(self.conn, Conversation(
            channel_id="C0HELP", root_ts="1.0", root_text="agent missing",
            user_id="U1", user_name="T", user_ldap="t",
        ))

    async def asyncTearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

    def _ctx(self) -> ToolCtx:
        rec = RunRecorder.create(self.conn, self.rt.bus, channel_id="C0HELP", root_ts="1.0",
                                 role="support", model="m", job={}, input_summary="s")
        return ToolCtx(rt=self.rt, conv=self.conv, recorder=rec, run_id=rec.run_id)

    async def _call(self, tool, **kwargs) -> str:
        payload = json.dumps(kwargs)
        wrapper = ToolContext(context=self._ctx(), tool_name=tool.name,
                              tool_call_id="t", tool_arguments=payload)
        return await tool.on_invoke_tool(wrapper, payload)

    async def test_no_key_says_so_instead_of_guessing(self) -> None:
        for tool, kwargs in ((marketplace_get_solution, {"solution_id": "abc"}),
                             (marketplace_search_solutions, {"query": "Smart Slides"})):
            out = await self._call(tool, **kwargs)
            self.assertIn("No marketplace key is configured", out)
            self.assertIn("AI_MARKETPLACE_SERVICE_API_KEY", out)
            self.assertIn("fall back to asking the user", out)

    async def test_get_uses_the_threadharbor_namespace_when_the_service_key_exists(self) -> None:
        self.cfg.marketplace_service_api_key = "svc"
        record = {"id": "abc", "name": "Smart Slides", "type": "product-agents",
                  "status": "active", "submitted_by": "z@example.com",
                  "allowed_emails": ["a@example.com", "b@example.com"], "secret_field": "hidden"}
        client = MagicMock()
        client.get = AsyncMock(return_value=_response(200, record))
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=False)
        with patch("httpx.AsyncClient", return_value=client):
            out = await self._call(marketplace_get_solution, solution_id="abc")
        url = client.get.await_args[0][0]
        self.assertIn("/api/integrations/product/solutions/abc", url)
        parsed = json.loads(out)
        self.assertEqual(parsed["allowed_emails_count"], 2)
        # only the documented fields travel back
        self.assertNotIn("secret_field", parsed)

    async def test_get_falls_back_to_the_legacy_route_with_the_general_key(self) -> None:
        self.cfg.marketplace_api_key = "gen"
        client = MagicMock()
        client.get = AsyncMock(return_value=_response(200, {"id": "abc", "status": "deleted"}))
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=False)
        with patch("httpx.AsyncClient", return_value=client):
            await self._call(marketplace_get_solution, solution_id="abc")
        self.assertIn("/api/solutions/abc", client.get.await_args[0][0])

    async def test_503_is_reported_as_a_missing_credential_not_a_verdict(self) -> None:
        self.cfg.marketplace_service_api_key = "svc"
        client = MagicMock()
        client.get = AsyncMock(return_value=_response(
            503, text='{"error":"the configured service service API key not configured on server"}'))
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=False)
        with patch("httpx.AsyncClient", return_value=client):
            out = await self._call(marketplace_get_solution, solution_id="abc")
        self.assertIn("not configured on the SERVER", out)
        self.assertIn("says nothing about the listing", out)

    async def test_gateway_503_reads_as_an_outage_not_a_credential_gap(self) -> None:
        # 2026-08-07: a mid-deploy nginx 503 must not be misread as a key problem.
        self.cfg.marketplace_service_api_key = "svc"
        client = MagicMock()
        client.get = AsyncMock(return_value=_response(
            503, text="<html><h1>503 Service Temporarily Unavailable</h1><hr>nginx</html>"))
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=False)
        with patch("httpx.AsyncClient", return_value=client):
            out = await self._call(marketplace_get_solution, solution_id="abc")
        self.assertIn("down or mid-deploy", out)
        self.assertIn("temporarily unavailable", out)
        self.assertNotIn("not configured on the SERVER", out)

    async def test_error_statuses_and_network_failure_are_surfaced(self) -> None:
        self.cfg.marketplace_service_api_key = "svc"
        for status, expect in ((401, "401 unauthorized"), (404, "404: no such solution"),
                               (500, "returned 500")):
            client = MagicMock()
            client.get = AsyncMock(return_value=_response(status, text="boom"))
            client.__aenter__ = AsyncMock(return_value=client)
            client.__aexit__ = AsyncMock(return_value=False)
            with patch("httpx.AsyncClient", return_value=client):
                out = await self._call(marketplace_get_solution, solution_id="abc")
            self.assertIn(expect, out)
        client = MagicMock()
        client.get = AsyncMock(side_effect=RuntimeError("dns"))
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=False)
        with patch("httpx.AsyncClient", return_value=client):
            out = await self._call(marketplace_get_solution, solution_id="abc")
        self.assertIn("Marketplace request failed", out)

    async def test_empty_id_rejected(self) -> None:
        self.cfg.marketplace_service_api_key = "svc"
        self.assertIn("REJECTED", await self._call(marketplace_get_solution, solution_id="  "))

    async def test_search_filters_by_name_and_caps_results(self) -> None:
        self.cfg.marketplace_api_key = "gen"
        rows = [{"id": str(i), "name": f"Deck {i}", "type": "product-agents",
                 "status": "active"} for i in range(40)]
        rows.append({"id": "x", "name": "Unrelated", "status": "active"})
        client = MagicMock()
        client.post = AsyncMock(return_value=_response(200, {"results": rows}))
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=False)
        with patch("httpx.AsyncClient", return_value=client):
            out = await self._call(marketplace_search_solutions, query="Deck", limit=5)
        parsed = json.loads(out)
        self.assertEqual(parsed["count"], 5)
        self.assertTrue(all("Deck" in r["name"] for r in parsed["results"]))
        # the legacy search is a POST and that is fine — it is a read
        self.assertIn("/api/solutions/search", client.post.await_args[0][0])

    async def test_search_no_hits_and_service_namespace_paging(self) -> None:
        self.cfg.marketplace_api_key = "gen"
        client = MagicMock()
        client.post = AsyncMock(return_value=_response(200, {"results": []}))
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=False)
        with patch("httpx.AsyncClient", return_value=client):
            self.assertIn("No matching listings",
                          await self._call(marketplace_search_solutions, query="zzz"))
        self.cfg.marketplace_service_api_key = "svc"
        client2 = MagicMock()
        client2.get = AsyncMock(return_value=_response(200, {"solutions": [
            {"id": "1", "name": "Deck", "status": "active"}]}))
        client2.__aenter__ = AsyncMock(return_value=client2)
        client2.__aexit__ = AsyncMock(return_value=False)
        with patch("httpx.AsyncClient", return_value=client2):
            out = await self._call(marketplace_search_solutions,
                                   query="Deck", solution_type="skills", limit=3)
        self.assertIn("/api/integrations/product/solutions", client2.get.await_args[0][0])
        self.assertEqual(client2.get.await_args[1]["params"]["pageSize"], 3)
        self.assertEqual(client2.get.await_args[1]["params"]["type"], "skills")
        self.assertEqual(json.loads(out)["count"], 1)

    async def test_search_error_and_exception_paths(self) -> None:
        self.cfg.marketplace_api_key = "gen"
        client = MagicMock()
        client.post = AsyncMock(return_value=_response(500, text="bad"))
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=False)
        with patch("httpx.AsyncClient", return_value=client):
            self.assertIn("returned 500", await self._call(marketplace_search_solutions, query="a"))
        client2 = MagicMock()
        client2.post = AsyncMock(side_effect=RuntimeError("dns"))
        client2.__aenter__ = AsyncMock(return_value=client2)
        client2.__aexit__ = AsyncMock(return_value=False)
        with patch("httpx.AsyncClient", return_value=client2):
            self.assertIn("search failed", await self._call(marketplace_search_solutions, query="a"))

    async def test_non_json_and_dict_results_are_handled(self) -> None:
        self.cfg.marketplace_service_api_key = "svc"
        resp = _response(200, text="<html>")
        resp.json = MagicMock(side_effect=ValueError("nope"))
        client = MagicMock()
        client.get = AsyncMock(return_value=resp)
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=False)
        with patch("httpx.AsyncClient", return_value=client):
            self.assertIn("non-JSON", await self._call(marketplace_get_solution, solution_id="a"))
        client2 = MagicMock()
        client2.get = AsyncMock(return_value=_response(200, {"items": {"id": "1", "name": "One"}}))
        client2.__aenter__ = AsyncMock(return_value=client2)
        client2.__aexit__ = AsyncMock(return_value=False)
        with patch("httpx.AsyncClient", return_value=client2):
            out = await self._call(marketplace_search_solutions, query="", limit=2)
        self.assertEqual(json.loads(out)["count"], 1)

    async def test_legacy_search_applies_the_type_filter(self) -> None:
        # line 148: the legacy route carries the type as a body filter, not a param
        self.cfg.marketplace_api_key = "gen"
        client = MagicMock()
        client.post = AsyncMock(return_value=_response(200, {"results": [
            {"id": "1", "name": "Deck", "type": "skills", "status": "active"}]}))
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=False)
        with patch("httpx.AsyncClient", return_value=client):
            out = await self._call(marketplace_search_solutions,
                                   query="Deck", solution_type="skills", limit=2)
        body = client.post.await_args[1]["json"]
        self.assertEqual(body["filters"], {"type": ["skills"]})
        self.assertEqual(json.loads(out)["count"], 1)

    async def test_search_skips_rows_whose_name_does_not_match(self) -> None:
        # line 168: a non-matching row is skipped rather than returned
        self.cfg.marketplace_api_key = "gen"
        client = MagicMock()
        client.post = AsyncMock(return_value=_response(200, {"results": [
            {"id": "1", "name": "Totally Other", "status": "active"},
            {"id": "2", "name": "Deck Personalizer", "status": "active"}]}))
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=False)
        with patch("httpx.AsyncClient", return_value=client):
            out = await self._call(marketplace_search_solutions, query="Deck", limit=5)
        parsed = json.loads(out)
        self.assertEqual(parsed["count"], 1)
        self.assertEqual(parsed["results"][0]["id"], "2")

    async def test_identical_keys_mean_the_legacy_key_was_pasted_twice(self) -> None:
        # 2026-08-07: one value in both .env slots; the service namespace 401s
        # it, so routing service-first would brick every call.
        self.cfg.marketplace_api_key = "same-value"
        self.cfg.marketplace_service_api_key = "same-value"
        client = MagicMock()
        client.get = AsyncMock(return_value=_response(200, {"id": "abc", "status": "active"}))
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=False)
        with patch("httpx.AsyncClient", return_value=client):
            with self.assertLogs("threadharbor.marketplace", level="WARNING") as logs:
                await self._call(marketplace_get_solution, solution_id="abc")
        self.assertIn("/api/solutions/abc", client.get.await_args[0][0])
        self.assertTrue(any("equals the legacy key" in line for line in logs.output))

    async def test_get_falls_back_to_legacy_when_the_service_key_is_rejected(self) -> None:
        self.cfg.marketplace_service_api_key = "svc-unprovisioned"
        self.cfg.marketplace_api_key = "gen"
        client = MagicMock()
        client.get = AsyncMock(side_effect=[
            _response(401, text="denied"),
            _response(200, {"id": "abc", "status": "active"}),
        ])
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=False)
        with patch("httpx.AsyncClient", return_value=client):
            out = await self._call(marketplace_get_solution, solution_id="abc")
        first, second = (call[0][0] for call in client.get.await_args_list)
        self.assertIn("/api/integrations/product/solutions/abc", first)
        self.assertIn("/api/solutions/abc", second)
        self.assertEqual(json.loads(out)["status"], "active")

    async def test_search_falls_back_to_legacy_when_the_service_key_is_rejected(self) -> None:
        self.cfg.marketplace_service_api_key = "svc-unprovisioned"
        self.cfg.marketplace_api_key = "gen"
        client = MagicMock()
        client.get = AsyncMock(return_value=_response(401, text="denied"))
        client.post = AsyncMock(return_value=_response(200, {"results": [
            {"id": "1", "name": "Deck", "status": "active"}]}))
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=False)
        with patch("httpx.AsyncClient", return_value=client):
            out = await self._call(marketplace_search_solutions, query="Deck")
        self.assertIn("/api/solutions/search", client.post.await_args[0][0])
        self.assertEqual(json.loads(out)["count"], 1)

    async def test_viewer_probe_sends_x_remote_user_and_labels_the_view(self) -> None:
        self.cfg.marketplace_api_key = "gen"
        client = MagicMock()
        client.get = AsyncMock(return_value=_response(200, {
            "id": "abc", "status": "active", "allowed_emails": ["v@example.com"]}))
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=False)
        with patch("httpx.AsyncClient", return_value=client):
            out = await self._call(marketplace_get_solution,
                                   solution_id="abc", viewer_email="v@example.com")
        headers = client.get.await_args[1]["headers"]
        self.assertEqual(headers["x-remote-user"], "v@example.com")
        self.assertEqual(json.loads(out)["visible_to"], "v@example.com")

    async def test_viewer_probe_404_reads_as_their_install_error(self) -> None:
        self.cfg.marketplace_api_key = "gen"
        client = MagicMock()
        client.get = AsyncMock(return_value=_response(404, text="nope"))
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=False)
        with patch("httpx.AsyncClient", return_value=client):
            out = await self._call(marketplace_get_solution,
                                   solution_id="abc", viewer_email="w@contractor.example.com")
        self.assertIn("hides this listing from w@contractor.example.com", out)
        self.assertIn("solution_not_found", out)

    async def test_viewer_probe_with_a_service_key_takes_the_legacy_route(self) -> None:
        # A viewer means identity, and identity lives on the legacy route only.
        self.cfg.marketplace_service_api_key = "svc"
        self.cfg.marketplace_api_key = "gen"
        client = MagicMock()
        client.get = AsyncMock(return_value=_response(200, {"id": "abc", "status": "active"}))
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=False)
        with patch("httpx.AsyncClient", return_value=client):
            await self._call(marketplace_get_solution,
                             solution_id="abc", viewer_email="v@example.com")
        self.assertEqual(client.get.await_count, 1)
        self.assertIn("/api/solutions/abc", client.get.await_args[0][0])

    async def test_viewer_probe_without_a_legacy_key_says_what_is_missing(self) -> None:
        self.cfg.marketplace_service_api_key = "svc"
        for tool, kwargs in ((marketplace_get_solution, {"solution_id": "abc"}),
                             (marketplace_search_solutions, {"query": "Deck"})):
            out = await self._call(tool, viewer_email="v@example.com", **kwargs)
            self.assertIn("Viewer probes need the legacy key", out)
            self.assertIn("AI_MARKETPLACE_API_KEY", out)

    async def test_search_viewer_probe_rides_the_post_and_labels_the_view(self) -> None:
        self.cfg.marketplace_service_api_key = "svc"
        self.cfg.marketplace_api_key = "gen"
        client = MagicMock()
        client.post = AsyncMock(return_value=_response(200, {"results": [
            {"id": "1", "name": "Deck", "status": "active"}]}))
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=False)
        with patch("httpx.AsyncClient", return_value=client):
            out = await self._call(marketplace_search_solutions,
                                   query="Deck", viewer_email="v@example.com")
        headers = client.post.await_args[1]["headers"]
        self.assertEqual(headers["x-remote-user"], "v@example.com")
        parsed = json.loads(out)
        self.assertEqual(parsed["visible_to"], "v@example.com")
        client.get.assert_not_called()

    def test_no_write_tool_exists(self) -> None:
        import threadharbor.tools.marketplace_tools as mod
        exported = [n for n in dir(mod) if n.startswith("marketplace_")]
        self.assertEqual(sorted(exported),
                         ["marketplace_get_solution", "marketplace_search_solutions"])
        for banned in ("update", "delete", "create", "restore", "publish", "unpublish"):
            self.assertFalse([n for n in dir(mod) if banned in n.lower()], banned)


if __name__ == "__main__":
    unittest.main()
