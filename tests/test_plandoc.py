"""create_plan_doc: the plan gate's doc pipeline, owned by code.

The chain is styled docx upload -> plain native Doc -> caller's in-thread
fallback. Every failure here must come back as ("", reason) — the gate parks
the plan whether or not Drive cooperated, so this module never raises at its
caller.
"""

from __future__ import annotations

import asyncio
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from threadharbor import plandoc
from threadharbor.plandoc import (
    _DOC_LINK_RE,
    _serve_bytes_once,
    create_plan_doc,
    parse_plan_markdown,
)

CREATED = (
    "Created Google Doc 'ISSUE-9 — implementation plan (ThreadHarbor)' "
    "(ID: 1c5Wa65l-9OwU8DylCwnRr5H1ntlAHr3iTjAUJmWu8Wk) for maintainer@example.com. "
    "Link: https://docs.google.com/document/d/1c5Wa65l-9OwU8DylCwnRr5H1ntlAHr3iTjAUJmWu8Wk/edit"
)
DOC_URL = "https://docs.google.com/document/d/1c5Wa65l-9OwU8DylCwnRr5H1ntlAHr3iTjAUJmWu8Wk/edit"
DRIVE_CREATED = (
    "Successfully created file 'ISSUE-9 Implementation Plan' "
    "(ID: 1xgdgFEpAwVsSwA6X61q1GWN4vyK9Q4GT) in folder 'root' for maintainer@example.com. "
    "Link: https://docs.google.com/document/d/1xgdgFEpAwVsSwA6X61q1GWN4vyK9Q4GT/edit?usp=drivesdk&rtpof=true&sd=true"
)
DRIVE_URL = (
    "https://docs.google.com/document/d/1xgdgFEpAwVsSwA6X61q1GWN4vyK9Q4GT/edit?usp=drivesdk&rtpof=true&sd=true"
)


def _cfg(tmp: str, *, token: bool = True) -> SimpleNamespace:
    token_file = ""
    if token:
        path = Path(tmp) / "bridge.token"
        path.write_text("integration_mcp_test_token")
        token_file = str(path)
    return SimpleNamespace(
        integration_bridge_url="http://127.0.0.1:8891/mcp",
        integration_bridge_token_file=token_file,
        local_dir=Path(tmp),
    )


class CreatePlanDocTests(unittest.IsolatedAsyncioTestCase):
    async def test_styled_docx_route_creates_shares_and_returns_the_link(self) -> None:
        with TemporaryDirectory() as tmp:
            calls: list[tuple[str, dict]] = []

            async def bridge(cfg, tool_name, arguments):
                calls.append((tool_name, arguments))
                return DRIVE_CREATED if tool_name.endswith("create_drive_file") else "shared"

            with patch("threadharbor.plandoc._call_bridge_tool", side_effect=bridge):
                url, note = await create_plan_doc(
                    _cfg(tmp),
                    title="ISSUE-9 — implementation plan (ThreadHarbor)",
                    plan_text="# Fix the updater\nReview status: Approved 2/2\n\n## Executive summary\nDone.",
                    jira_key="ISSUE-9",
                    # Tool-known rows: the duplicate Review status must lose to
                    # the plan's own, the novel row must land in the table.
                    meta_rows=[("Review status", "stale duplicate"), ("Target branch", "beta")],
                )
            self.assertEqual(url, DRIVE_URL)
            self.assertEqual(note, "")
            create_name, create_args = calls[0]
            self.assertEqual(create_name, "google_workspace__create_drive_file")
            self.assertEqual(create_args["file_name"], "ISSUE-9 Implementation Plan")
            self.assertIn("wordprocessingml.document", create_args["mime_type"])
            self.assertIn("http://host.docker.internal:", create_args["fileUrl"])
            share_name, share_args = calls[1]
            self.assertEqual(share_name, "google_workspace__share_drive_file")
            self.assertEqual(share_args["share_type"], "domain")
            self.assertEqual(share_args["role"], "commenter")
            self.assertEqual(share_args["file_id"], "1xgdgFEpAwVsSwA6X61q1GWN4vyK9Q4GT")
            # audit copy under .local/plan-docs
            copies = list((Path(tmp) / "plan-docs").glob("ISSUE-9-*.docx"))
            self.assertEqual(len(copies), 1)

    async def test_diagram_png_is_read_and_embedded(self) -> None:
        # The visual rides inside the styled doc (the maintainer, 2026-08-21).
        with TemporaryDirectory() as tmp:
            png = Path(tmp) / "plan-diagram.png"
            png.write_bytes(b"\x89PNG\r\n\x1a\nfake")
            seen: dict = {}
            real_render = plandoc.render_plan_docx

            def spy_render(**kwargs):
                seen["diagram_png"] = kwargs.get("diagram_png")
                seen["diagram_px"] = kwargs.get("diagram_px")
                return real_render(**kwargs)

            async def bridge(cfg, tool_name, arguments):
                return DRIVE_CREATED if tool_name.endswith("create_drive_file") else "shared"

            with patch("threadharbor.plandoc._call_bridge_tool", side_effect=bridge), \
                 patch("threadharbor.plandoc.render_plan_docx", side_effect=spy_render):
                url, _ = await create_plan_doc(
                    _cfg(tmp), title="t", plan_text="# P\n## Executive summary\nx",
                    jira_key="ISSUE-9",
                    diagram_png_path=png, diagram_px=(600, 400),
                )
            self.assertEqual(url, DRIVE_URL)
            self.assertEqual(seen["diagram_png"], png.read_bytes())
            self.assertEqual(seen["diagram_px"], (600, 400))

    async def test_unreadable_diagram_is_skipped_not_fatal(self) -> None:
        with TemporaryDirectory() as tmp:
            seen: dict = {}
            real_render = plandoc.render_plan_docx

            def spy_render(**kwargs):
                seen["diagram_png"] = kwargs.get("diagram_png")
                return real_render(**kwargs)

            async def bridge(cfg, tool_name, arguments):
                return DRIVE_CREATED if tool_name.endswith("create_drive_file") else "shared"

            with patch("threadharbor.plandoc._call_bridge_tool", side_effect=bridge), \
                 patch("threadharbor.plandoc.render_plan_docx", side_effect=spy_render):
                url, _ = await create_plan_doc(
                    _cfg(tmp), title="t", plan_text="p",
                    diagram_png_path=Path(tmp) / "missing.png", diagram_px=(600, 400),
                )
            self.assertEqual(url, DRIVE_URL)
            self.assertIsNone(seen["diagram_png"])

    async def test_docx_failure_falls_back_to_native_doc(self) -> None:
        with TemporaryDirectory() as tmp:
            async def bridge(cfg, tool_name, arguments):
                if tool_name.endswith("create_drive_file"):
                    raise RuntimeError("bridge exploded")
                if tool_name.endswith("create_doc"):
                    return CREATED
                return "shared"

            with patch("threadharbor.plandoc._call_bridge_tool", side_effect=bridge):
                url, note = await create_plan_doc(_cfg(tmp), title="t", plan_text="p")
            self.assertEqual(url, DOC_URL)
            self.assertIn("styled rendering failed", note)

    async def test_missing_token_file_reports_not_configured(self) -> None:
        with TemporaryDirectory() as tmp:
            url, note = await create_plan_doc(
                _cfg(tmp, token=False), title="t", plan_text="p"
            )
            self.assertEqual(url, "")
            self.assertIn("not configured", note)

    async def test_total_failure_reports_both_reasons(self) -> None:
        with TemporaryDirectory() as tmp:
            with patch(
                "threadharbor.plandoc._call_bridge_tool",
                AsyncMock(side_effect=RuntimeError("bridge call failed: connect refused")),
            ):
                url, note = await create_plan_doc(_cfg(tmp), title="t", plan_text="p")
            self.assertEqual(url, "")
            self.assertIn("styled route failed", note)
            self.assertIn("create_doc failed", note)

    async def test_linkless_responses_end_with_a_reason(self) -> None:
        with TemporaryDirectory() as tmp:
            with patch(
                "threadharbor.plandoc._call_bridge_tool",
                AsyncMock(return_value="integration bridge error: 503 upstream"),
            ):
                url, note = await create_plan_doc(_cfg(tmp), title="t", plan_text="p")
            self.assertEqual(url, "")
            self.assertIn("no document link", note)
            self.assertIn("503 upstream", note)

    async def test_share_failure_keeps_the_styled_doc(self) -> None:
        with TemporaryDirectory() as tmp:
            async def bridge(cfg, tool_name, arguments):
                if tool_name.endswith("create_drive_file"):
                    return DRIVE_CREATED
                raise RuntimeError("share blew up")

            with patch("threadharbor.plandoc._call_bridge_tool", side_effect=bridge):
                url, note = await create_plan_doc(_cfg(tmp), title="t", plan_text="p")
            self.assertEqual(url, DRIVE_URL)
            self.assertIn("sharing failed", note)

    async def test_drive_link_without_id_is_kept_but_flagged(self) -> None:
        with TemporaryDirectory() as tmp:
            with patch(
                "threadharbor.plandoc._call_bridge_tool",
                AsyncMock(return_value="Done. Link: https://drive.google.com/open?id-less"),
            ):
                url, note = await create_plan_doc(_cfg(tmp), title="t", plan_text="p")
            self.assertEqual(url, "https://drive.google.com/open?id-less")
            self.assertIn("not domain-shared", note)

    async def test_id_only_response_synthesizes_the_drive_link(self) -> None:
        with TemporaryDirectory() as tmp:
            async def bridge(cfg, tool_name, arguments):
                if tool_name.endswith("create_drive_file"):
                    return "created (ID: 1xgdgFEpAwVsSwA6X61q1GWN4vyK9Q4GT) no link today"
                return "shared"

            with patch("threadharbor.plandoc._call_bridge_tool", side_effect=bridge):
                url, note = await create_plan_doc(_cfg(tmp), title="t", plan_text="p")
            self.assertEqual(
                url, "https://drive.google.com/file/d/1xgdgFEpAwVsSwA6X61q1GWN4vyK9Q4GT/view"
            )
            self.assertEqual(note, "")

    async def test_native_share_without_id_flags_the_note(self) -> None:
        with TemporaryDirectory() as tmp:
            async def bridge(cfg, tool_name, arguments):
                if tool_name.endswith("create_drive_file"):
                    raise RuntimeError("styled down")
                return f"Done. Link: {DOC_URL}"

            with patch("threadharbor.plandoc._call_bridge_tool", side_effect=bridge):
                url, note = await create_plan_doc(_cfg(tmp), title="t", plan_text="p")
            self.assertEqual(url, DOC_URL)
            self.assertIn("not domain-shared", note)

    async def test_local_copy_failures_never_break_publishing(self) -> None:
        with TemporaryDirectory() as tmp:
            cfg = _cfg(tmp)
            cfg.local_dir = None  # Path(None) raises -> swallowed as debug

            async def bridge(_cfg, tool_name, arguments):
                return DRIVE_CREATED if tool_name.endswith("create_drive_file") else "shared"

            with patch("threadharbor.plandoc._call_bridge_tool", side_effect=bridge):
                url, _ = await create_plan_doc(cfg, title="t", plan_text="p")
            self.assertEqual(url, DRIVE_URL)

    async def test_json_encoded_link_is_not_swallowed(self) -> None:
        # The bridge returns JSON-encoded text: the link arrives followed by
        # `"}}` and a naive \\S* match swallowed it (live, 2026-07-31).
        wrapped = '{"result": "' + CREATED + '"}}'
        match = _DOC_LINK_RE.search(wrapped)
        assert match is not None
        self.assertEqual(match.group(0), DOC_URL)


class ParsePlanMarkdownTests(unittest.TestCase):
    def test_title_status_meta_and_body_split(self) -> None:
        title, status, meta, body = parse_plan_markdown(
            "# Updater race fix\n"
            "Review status: Capped 3/3, one objection\n"
            "Target branch: beta\n"
            "**Constraint**: static validation only\n"
            "\n"
            "## Executive summary\nText."
        )
        self.assertEqual(title, "Updater race fix")
        self.assertEqual(status, "Capped 3/3, one objection")
        self.assertEqual(meta, [("Target branch", "beta"), ("Constraint", "static validation only")])
        self.assertTrue(body.startswith("## Executive summary"))

    def test_plain_paragraph_before_headings_is_body_not_meta(self) -> None:
        title, status, meta, body = parse_plan_markdown(
            "This plan fixes the updater. It has: several parts.\n## Summary\nx"
        )
        self.assertEqual(title, "")
        self.assertEqual(status, "")
        self.assertEqual(meta, [])
        self.assertTrue(body.startswith("This plan fixes"))

    def test_empty_plan_degrades_to_defaults(self) -> None:
        self.assertEqual(parse_plan_markdown(""), ("", "", [], ""))

    def test_meta_cap_stops_runaway_key_value_lists(self) -> None:
        lines = "\n".join(f"Key{i}: value" for i in range(20))
        _, _, meta, _ = parse_plan_markdown(lines)
        self.assertEqual(len(meta), 12)


class ServeBytesOnceTests(unittest.IsolatedAsyncioTestCase):
    async def test_serves_exactly_the_payload_on_the_token_path(self) -> None:
        payload = b"PK-fake-docx-bytes"
        url, server = await _serve_bytes_once(payload)
        try:
            _, _, hostport_path = url.partition("://")
            hostport, _, token = hostport_path.partition("/")
            port = int(hostport.rsplit(":", 1)[1])

            async def fetch(path: str) -> bytes:
                reader, writer = await asyncio.open_connection("127.0.0.1", port)
                writer.write(f"GET /{path} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
                await writer.drain()
                data = await reader.read()
                writer.close()
                return data

            good = await fetch(token)
            self.assertIn(b"200 OK", good)
            self.assertTrue(good.endswith(payload))
            bad = await fetch("wrong-token")
            self.assertIn(b"404", bad)
        finally:
            server.close()


class BridgeCallTests(unittest.IsolatedAsyncioTestCase):
    async def test_connect_failures_retry_then_surface(self) -> None:
        from threadharbor import plandoc

        with TemporaryDirectory() as tmp:
            attempts = []

            class FailingTransport:
                async def __aenter__(self):
                    attempts.append(1)
                    raise ConnectionError("refused")

                async def __aexit__(self, *exc):
                    return False

            with patch(
                "mcp.client.streamable_http.streamablehttp_client",
                return_value=FailingTransport(),
            ), patch("asyncio.sleep", AsyncMock()):
                with self.assertRaises(RuntimeError) as caught:
                    await plandoc._call_bridge_tool(_cfg(tmp), "x", {})
            self.assertIn("attempt", str(caught.exception))
            self.assertEqual(len(attempts), plandoc._CONNECT_ATTEMPTS)


class SessionHappyPathTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_real_session_flow_returns_the_tool_text(self) -> None:
        from threadharbor import plandoc

        class FakeTransport:
            async def __aenter__(self):
                return ("r", "w", None)

            async def __aexit__(self, *exc):
                return False

        class FakeSession:
            def __init__(self, read, write):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def initialize(self):
                return None

            async def call_tool(self, name, arguments):
                assert name == "call_bridge_tool"
                assert arguments["tool_name"] == "google_workspace__create_doc"
                return SimpleNamespace(
                    content=[
                        SimpleNamespace(text="part one"),
                        SimpleNamespace(text=None),   # non-text content degrades
                        SimpleNamespace(text="part two"),
                    ]
                )

        with TemporaryDirectory() as tmp:
            with patch(
                "mcp.client.streamable_http.streamablehttp_client",
                return_value=FakeTransport(),
            ), patch("mcp.client.session.ClientSession", FakeSession):
                out = await plandoc._call_bridge_tool(
                    _cfg(tmp), "google_workspace__create_doc", {"title": "t", "content": "c"}
                )
        self.assertEqual(out, "part one\npart two")


class PlanChunkTests(unittest.TestCase):
    def test_short_plan_is_one_chunk(self) -> None:
        from threadharbor.tools.investigation_tools import _plan_chunks

        self.assertEqual(_plan_chunks("a\nb"), ["a\nb"])

    def test_long_plan_splits_on_lines(self) -> None:
        from threadharbor.tools.investigation_tools import _PLAN_CHUNK_CHARS, _plan_chunks

        plan = "\n".join(f"line {i} " + "x" * 200 for i in range(200))
        chunks = _plan_chunks(plan)
        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            self.assertLessEqual(len(chunk), _PLAN_CHUNK_CHARS + 210)
        self.assertEqual("\n".join(chunks), plan)  # nothing lost

    def test_absurd_plan_is_capped_with_a_pointer(self) -> None:
        from threadharbor.tools.investigation_tools import _PLAN_MAX_CHUNKS, _plan_chunks

        plan = "\n".join("y" * 500 for _ in range(400))
        chunks = _plan_chunks(plan)
        self.assertEqual(len(chunks), _PLAN_MAX_CHUNKS)
        self.assertIn("plan truncated", chunks[-1])


if __name__ == "__main__":
    unittest.main()
