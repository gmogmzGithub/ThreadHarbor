from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

REAL_ASYNC_CLIENT = httpx.AsyncClient

from threadharbor.jira_client import JiraClient, JiraError, extract_jira_keys, jira_issue_url, normalize_jira_key


class JiraClientTests(unittest.TestCase):
    def make_client(self, handler):
        transport = httpx.MockTransport(handler)
        patcher = patch("threadharbor.jira_client.httpx.AsyncClient", side_effect=lambda **kw: REAL_ASYNC_CLIENT(transport=transport, **kw))
        patcher.start()
        self.addCleanup(patcher.stop)
        client = JiraClient("user@example.com", "super-secret", base_url="https://jira.example")
        self.addCleanup(lambda: asyncio.run(client.close()))
        return client

    def test_key_helpers(self):
        self.assertEqual(normalize_jira_key(" ISSUE-123 "), "ISSUE-123")
        # Any real project key normalizes — the completed-label flow failed on
        # DATOOLS-285 when this validator was ISSUE-only (2026-08-13).
        self.assertEqual(normalize_jira_key("datools-285"), "DATOOLS-285")
        self.assertEqual(normalize_jira_key("MISC-36"), "MISC-36")
        for garbage in ("notakey", "123-ABC", "A-", "-1", "ISSUE 123"):
            with self.assertRaises(JiraError):
                normalize_jira_key(garbage)
        self.assertEqual(extract_jira_keys("see ISSUE-1 and ISSUE-2 and ISSUE-1"), ["ISSUE-1", "ISSUE-2"])
        self.assertEqual(jira_issue_url("ISSUE-7"), "https://example.atlassian.net/browse/ISSUE-7")

    def test_search_uses_jql_endpoint_and_falls_back(self):
        paths = []

        def handler(request: httpx.Request) -> httpx.Response:
            paths.append(request.url.path)
            if request.url.path == "/rest/api/2/search/jql":
                return httpx.Response(404, json={"error": "gone"})
            self.assertEqual(request.url.params["jql"], "project=ISSUE")
            self.assertEqual(request.url.params["fields"], "summary,status")
            return httpx.Response(200, json={"issues": [{"key": "ISSUE-1", "fields": {"summary": "s"}}]})

        client = self.make_client(handler)
        issues = asyncio.run(client.search("project=ISSUE", fields=["summary", "status"], max_results=3))
        self.assertEqual(paths, ["/rest/api/2/search/jql", "/rest/api/2/search"])
        self.assertEqual(issues[0]["key"], "ISSUE-1")

    def test_find_account_id_email_exact_match_and_name_fallback(self):
        users = [
            {"accountId": "acc-farrieta", "displayName": "Fabian Arrieta", "emailAddress": "farrieta@contractor.example.com"},
            {"accountId": "acc-fhans", "displayName": "Fabian Hans", "emailAddress": "fhans@example.com"},
        ]

        def handler(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.url.path, "/rest/api/2/user/search")
            return httpx.Response(200, json=users)

        client = self.make_client(handler)
        # email queries require an exact email match
        self.assertEqual(asyncio.run(client.find_account_id("fhans@example.com")), "acc-fhans")
        self.assertIsNone(asyncio.run(client.find_account_id("nobody@example.com")))
        # name queries take the first result with an accountId
        self.assertEqual(asyncio.run(client.find_account_id("Fabian")), "acc-farrieta")

    def test_create_issue_sets_reporter_and_set_reporter_updates(self):
        payloads = []

        def handler(request: httpx.Request) -> httpx.Response:
            payloads.append((request.method, request.url.path, json.loads(request.content.decode())))
            if request.method == "POST":
                return httpx.Response(201, json={"key": "ISSUE-77"})
            return httpx.Response(204)

        client = self.make_client(handler)
        key = asyncio.run(client.create_issue(
            issue_type="Bug", summary="s", description="d", reporter_account_id="acc-1"
        ))
        self.assertEqual(key, "ISSUE-77")
        self.assertEqual(payloads[0][2]["fields"]["reporter"], {"id": "acc-1"})
        asyncio.run(client.set_reporter("ISSUE-77", "acc-2"))
        method, path, body = payloads[1]
        self.assertEqual((method, path), ("PUT", "/rest/api/2/issue/ISSUE-77"))
        self.assertEqual(body["fields"]["reporter"], {"id": "acc-2"})

    def test_add_label(self):
        payloads = []

        def handler(request: httpx.Request) -> httpx.Response:
            payloads.append((request.method, request.url.path, json.loads(request.content.decode())))
            return httpx.Response(204)

        client = self.make_client(handler)
        asyncio.run(client.add_label("ISSUE-283", "ThreadHarbor-completed"))
        method, path, body = payloads[0]
        self.assertEqual((method, path), ("PUT", "/rest/api/2/issue/ISSUE-283"))
        self.assertEqual(body["update"]["labels"], [{"add": "ThreadHarbor-completed"}])

    def test_create_issue_parent_and_set_parent(self):
        payloads = []

        def handler(request: httpx.Request) -> httpx.Response:
            payloads.append((request.method, request.url.path, json.loads(request.content.decode())))
            if request.method == "POST":
                return httpx.Response(201, json={"key": "ISSUE-80"})
            return httpx.Response(204)

        client = self.make_client(handler)
        key = asyncio.run(client.create_issue(
            issue_type="Bug", summary="s", description="d", parent_key="ISSUE-108"
        ))
        self.assertEqual(key, "ISSUE-80")
        self.assertEqual(payloads[0][2]["fields"]["parent"], {"key": "ISSUE-108"})
        asyncio.run(client.set_parent("ISSUE-80", "ISSUE-275"))
        method, path, body = payloads[1]
        self.assertEqual((method, path), ("PUT", "/rest/api/2/issue/ISSUE-80"))
        self.assertEqual(body["fields"]["parent"], {"key": "ISSUE-275"})

    def test_create_issue_without_reporter_omits_field(self):
        def handler(request: httpx.Request) -> httpx.Response:
            payload = json.loads(request.content.decode())
            self.assertNotIn("reporter", payload["fields"])
            return httpx.Response(201, json={"key": "ISSUE-78"})

        client = self.make_client(handler)
        self.assertEqual(asyncio.run(client.create_issue(issue_type="Bug", summary="s", description="d")), "ISSUE-78")

    def test_create_comment_attach_happy_paths(self):
        seen = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append((request.method, request.url.path))
            if request.url.path == "/rest/api/2/issue" and request.method == "POST":
                payload = json.loads(request.content.decode())
                self.assertEqual(payload["fields"]["project"]["key"], "ISSUE")
                self.assertEqual(payload["fields"]["labels"], ["Incident"])
                return httpx.Response(201, json={"key": "ISSUE-55"})
            if request.url.path == "/rest/api/2/issue/ISSUE-55/comment":
                return httpx.Response(201, json={"id": "10001"})
            if request.url.path == "/rest/api/2/issue/ISSUE-55/attachments":
                self.assertEqual(request.headers["X-Atlassian-Token"], "no-check")
                self.assertIn('filename="bad_name.zip"', request.content.decode("latin1"))
                return httpx.Response(200, json=[{"id": "att-1", "filename": "bad_name.zip"}])
            return httpx.Response(500)

        client = self.make_client(handler)
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "file.txt"
            path.write_text("hello")
            key = asyncio.run(client.create_issue(issue_type="Bug", summary="sum", description="desc", labels=["Incident"]))
            comment_id = asyncio.run(client.add_comment(key, "body"))
            attachment = asyncio.run(client.attach_file(key, path, filename="../bad name.zip"))
        self.assertEqual(key, "ISSUE-55")
        self.assertEqual(comment_id, "10001")
        self.assertEqual(attachment, {"id": "att-1", "filename": "bad_name.zip"})
        self.assertIn(("POST", "/rest/api/2/issue/ISSUE-55/attachments"), seen)

    def test_error_surfaces_status_body_without_secret(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(401, text="nope " + "x" * 400)

        client = self.make_client(handler)
        with self.assertRaises(JiraError) as cm:
            asyncio.run(client.get_issue("ISSUE-1"))
        message = str(cm.exception)
        self.assertIn("HTTP 401", message)
        self.assertLessEqual(len(message), 380)
        self.assertNotIn("super-secret", message)


if __name__ == "__main__":
    unittest.main()
