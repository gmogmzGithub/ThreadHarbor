"""Coverage tests for threadharbor/jira_client.py — fills the remaining gaps."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

REAL_ASYNC_CLIENT = httpx.AsyncClient

from threadharbor.jira_client import (
    JiraClient,
    JiraError,
    jira_upload_filename,
)


class JiraClientCoverageTests(unittest.TestCase):
    def make_client(self, handler):
        transport = httpx.MockTransport(handler)
        patcher = patch(
            "threadharbor.jira_client.httpx.AsyncClient",
            side_effect=lambda **kw: REAL_ASYNC_CLIENT(transport=transport, **kw),
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        client = JiraClient("user@example.com", "secret", base_url="https://jira.example")
        self.addCleanup(lambda: asyncio.run(client.close()))
        return client

    def test_search_non_list_issues(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"issues": "not-a-list"})

        client = self.make_client(handler)
        with self.assertRaises(JiraError):
            asyncio.run(client.search("project=ISSUE"))

    def test_search_non_dict_response(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=[1, 2, 3])

        client = self.make_client(handler)
        result = asyncio.run(client.search("project=ISSUE"))
        self.assertEqual(result, [])

    def test_search_filters_non_dict_issues(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"issues": [{"key": "ISSUE-1"}, "not-a-dict", 42]})

        client = self.make_client(handler)
        result = asyncio.run(client.search("project=ISSUE"))
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["key"], "ISSUE-1")

    def test_search_no_fields(self):
        def handler(request: httpx.Request) -> httpx.Response:
            self.assertNotIn("fields", dict(request.url.params))
            return httpx.Response(200, json={"issues": []})

        client = self.make_client(handler)
        asyncio.run(client.search("project=ISSUE"))

    def test_get_issue_non_dict_response(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=[1, 2, 3])

        client = self.make_client(handler)
        with self.assertRaises(JiraError):
            asyncio.run(client.get_issue("ISSUE-1"))

    def test_get_issue_with_fields(self):
        def handler(request: httpx.Request) -> httpx.Response:
            self.assertIn("fields", dict(request.url.params))
            return httpx.Response(200, json={"key": "ISSUE-1"})

        client = self.make_client(handler)
        result = asyncio.run(client.get_issue("ISSUE-1", fields=["summary"]))
        self.assertEqual(result["key"], "ISSUE-1")

    def test_find_account_id_non_list_response(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"error": "bad"})

        client = self.make_client(handler)
        result = asyncio.run(client.find_account_id("nobody"))
        self.assertIsNone(result)

    def test_find_account_id_email_no_account_id(self):
        users = [{"emailAddress": "user@test.com", "displayName": "User"}]

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=users)

        client = self.make_client(handler)
        result = asyncio.run(client.find_account_id("user@test.com"))
        self.assertIsNone(result)

    def test_find_account_id_name_no_matches(self):
        users = [{"displayName": "User"}]

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=users)

        client = self.make_client(handler)
        result = asyncio.run(client.find_account_id("User"))
        self.assertIsNone(result)

    def test_create_issue_no_key_in_response(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(201, json={"id": "123"})

        client = self.make_client(handler)
        with self.assertRaises(JiraError):
            asyncio.run(client.create_issue(issue_type="Bug", summary="s", description="d"))

    def test_add_comment_no_id_in_response(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(201, json={"self": "url"})

        client = self.make_client(handler)
        with self.assertRaises(JiraError):
            asyncio.run(client.add_comment("ISSUE-1", "comment body"))

    def test_attach_file_bad_response(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"no_id": True})

        client = self.make_client(handler)
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "test.txt"
            path.write_text("content")
            with self.assertRaises(JiraError):
                asyncio.run(client.attach_file("ISSUE-1", path))

    def test_attach_file_empty_list_response(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=[])

        client = self.make_client(handler)
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "test.txt"
            path.write_text("content")
            with self.assertRaises(JiraError):
                asyncio.run(client.attach_file("ISSUE-1", path))

    def test_download_attachment(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=b"file content here")

        client = self.make_client(handler)
        with tempfile.TemporaryDirectory() as td:
            dest = Path(td) / "out" / "attachment.bin"
            result = asyncio.run(client.download_attachment("att-1", dest))
            self.assertTrue(result.exists())
            self.assertEqual(result.read_bytes(), b"file content here")

    def test_download_attachment_exceeds_limit(self):
        chunk_data = b"x" * (100 * 1024)

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=chunk_data * 6000)

        client = self.make_client(handler)
        with tempfile.TemporaryDirectory() as td:
            dest = Path(td) / "big.bin"
            with self.assertRaises(JiraError):
                asyncio.run(client.download_attachment("att-big", dest))

    def test_download_attachment_error_status(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(404, text="Not found")

        client = self.make_client(handler)
        with tempfile.TemporaryDirectory() as td:
            dest = Path(td) / "missing.bin"
            with self.assertRaises(JiraError):
                asyncio.run(client.download_attachment("att-missing", dest))

    def test_issue_permalink(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={})

        client = self.make_client(handler)
        self.assertEqual(
            client.issue_permalink("ISSUE-5"),
            "https://example.atlassian.net/browse/ISSUE-5",
        )

    def test_search_410_fallback(self):
        paths = []

        def handler(request: httpx.Request) -> httpx.Response:
            paths.append(request.url.path)
            if request.url.path == "/rest/api/2/search/jql":
                return httpx.Response(410, json={"error": "gone"})
            return httpx.Response(200, json={"issues": []})

        client = self.make_client(handler)
        asyncio.run(client.search("project=ISSUE"))
        self.assertIn("/rest/api/2/search", paths)


class UploadFilenameTests(unittest.TestCase):
    def test_default_filename(self):
        result = jira_upload_filename(Path("some/file.zip"))
        self.assertEqual(result, "file.zip")

    def test_sanitized_filename(self):
        result = jira_upload_filename(Path("file.zip"), filename="bad name!@#$.zip")
        self.assertEqual(result, "bad_name_.zip")

    def test_empty_path_uses_default(self):
        result = jira_upload_filename(Path(""))
        self.assertEqual(result, "debug.zip")


if __name__ == "__main__":
    unittest.main()
