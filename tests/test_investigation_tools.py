"""Investigation tools coverage: engineering thread, methodology report, etc."""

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
from threadharbor.tools.investigation_tools import (
    ask_engineering,
    check_investigation_thread,
    investigation_thread,
    notify_reporter,
    post_investigation_update,
    post_methodology_report,
    post_plan_diagram,
    sanitize_plan_svg,
)

ENV = {
    "SLACK_BOT_TOKEN": "xoxb-test-not-real",
    "SUPPORT_ENGINEERING_CHANNEL_ID": "C0ENG",
}


class FakeSlack:
    def __init__(self) -> None:
        self.posted: list[dict] = []
        self.reactions: list[dict] = []

    async def post_message(self, channel, text, *, thread_ts=None) -> str:
        self.posted.append({"channel": channel, "text": text, "thread_ts": thread_ts})
        return f"{len(self.posted)}.000000"

    async def add_reaction(self, channel, ts, name) -> None:
        self.reactions.append({"channel": channel, "ts": ts, "name": name})

    async def get_permalink(self, channel, ts) -> str:
        return f"https://example.slack.com/archives/{channel}/p{ts.replace('.', '')}"

    async def fetch_thread(self, channel, root_ts) -> list[dict]:
        return [
            {"ts": root_ts, "user": "U0USER", "text": "root message"},
            {"ts": "101.0", "user": "U0BOT", "text": "bot reply"},
        ]

    async def upload_file_reply(self, channel, root_ts, path, text, *, alt_text=None, visibility_timeout_seconds=None) -> str:
        self.posted.append({"channel": channel, "text": text, "file": str(path)})
        return f"{len(self.posted)}.000000"


class InvestigationThreadTests(unittest.TestCase):
    def test_thread_present(self) -> None:
        ctx = MagicMock()
        ctx.job_payload = {
            "investigation_channel_id": "C0ENG",
            "investigation_root_ts": "200.000",
        }
        result = investigation_thread(ctx)
        self.assertEqual(result, ("C0ENG", "200.000"))

    def test_thread_missing_channel(self) -> None:
        ctx = MagicMock()
        ctx.job_payload = {"investigation_root_ts": "200.000"}
        self.assertIsNone(investigation_thread(ctx))

    def test_thread_missing_ts(self) -> None:
        ctx = MagicMock()
        ctx.job_payload = {"investigation_channel_id": "C0ENG"}
        self.assertIsNone(investigation_thread(ctx))

    def test_thread_empty_values(self) -> None:
        ctx = MagicMock()
        ctx.job_payload = {"investigation_channel_id": "", "investigation_root_ts": ""}
        self.assertIsNone(investigation_thread(ctx))


class InvestigationToolTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        cfg.state_db = Path(self.tmp.name) / "state.sqlite"
        cfg.sessions_db = Path(self.tmp.name) / "sessions.sqlite"
        self.conn = db.connect(cfg.state_db)
        db.init_schema(self.conn)
        self.slack = FakeSlack()
        self.rt = Runtime(cfg=cfg, conn=self.conn, bus=Bus(), slack=self.slack)  # type: ignore[arg-type]
        self.rt.bot_user_id = "U0BOT"
        self.conv = insert_conversation(
            self.conn,
            Conversation(channel_id="C0HELP", root_ts="100.000", root_text="bug report"),
        )

    async def asyncTearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

    def _toolctx(self, **job_payload) -> ToolCtx:
        recorder = RunRecorder.create(
            self.conn, self.rt.bus, channel_id="C0HELP", root_ts="100.000",
            role="debugging", model="test", job={}, input_summary="t",
        )
        return ToolCtx(
            rt=self.rt, conv=self.conv, recorder=recorder,
            run_id=recorder.run_id, job_payload=dict(job_payload),
        )

    async def _invoke(self, tool, ctx, **kwargs) -> str:
        payload = json.dumps(kwargs)
        wrapper = ToolContext(
            context=ctx, tool_name=tool.name, tool_call_id="t1", tool_arguments=payload,
        )
        return await tool.on_invoke_tool(wrapper, payload)

    # -- post_investigation_update --

    async def test_post_update_no_thread(self) -> None:
        ctx = self._toolctx()
        result = await self._invoke(post_investigation_update, ctx, text="finding X")
        self.assertIn("No investigation thread", result)

    async def test_post_update_too_long_rejected_once(self) -> None:
        ctx = self._toolctx(
            investigation_channel_id="C0ENG", investigation_root_ts="200.000",
        )
        result = await self._invoke(post_investigation_update, ctx, text="x" * 1000)
        self.assertIn("REJECTED", result)
        # Second attempt passes through
        result2 = await self._invoke(post_investigation_update, ctx, text="x" * 1000)
        self.assertIn("Posted investigation update", result2)

    async def test_post_update_success(self) -> None:
        ctx = self._toolctx(
            investigation_channel_id="C0ENG", investigation_root_ts="200.000",
        )
        result = await self._invoke(post_investigation_update, ctx, text="Root cause found")
        self.assertIn("Posted investigation update", result)
        self.assertEqual(self.slack.posted[0]["channel"], "C0ENG")
        self.assertEqual(self.slack.posted[0]["thread_ts"], "200.000")

    # -- check_investigation_thread --

    async def test_check_thread_no_thread(self) -> None:
        ctx = self._toolctx()
        result = await self._invoke(check_investigation_thread, ctx)
        self.assertIn("No investigation thread", result)

    async def test_check_thread_success(self) -> None:
        ctx = self._toolctx(
            investigation_channel_id="C0ENG", investigation_root_ts="200.000",
        )
        result = await self._invoke(check_investigation_thread, ctx)
        self.assertIn("root message", result)

    # -- ask_engineering --

    async def test_ask_engineering_no_thread(self) -> None:
        ctx = self._toolctx()
        result = await self._invoke(ask_engineering, ctx, question="Is this expected?")
        self.assertIn("No investigation thread", result)

    async def test_ask_engineering_success(self) -> None:
        ctx = self._toolctx(
            investigation_channel_id="C0ENG", investigation_root_ts="200.000",
        )
        result = await self._invoke(
            ask_engineering, ctx, question="Is this expected?", context="OAuth flow breaks",
        )
        self.assertIn("Question posted", result)
        self.assertIn("notify_reporter", result)
        posted = self.slack.posted[0]
        self.assertIn("Question for engineering", posted["text"])
        self.assertIn("OAuth flow breaks", posted["text"])

    async def test_ask_engineering_with_mention(self) -> None:
        self.rt.cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        self.rt.cfg.state_db = Path(self.tmp.name) / "state.sqlite"
        # engineering_mention is set from ENV
        ctx = self._toolctx(
            investigation_channel_id="C0ENG", investigation_root_ts="200.000",
        )
        result = await self._invoke(ask_engineering, ctx, question="Is this a known issue?")
        self.assertIn("Question posted", result)

    async def test_ask_engineering_in_dm_addresses_operator(self) -> None:
        # A DM investigation is private: a usergroup mention there notifies
        # nobody (run 657 pinged @integration-devs inside the operator's DM). The
        # question must go to the operator who commissioned the build.
        self.conv.user_id = "U0OWNER"
        ctx = self._toolctx(
            investigation_channel_id="D0BFFSBR5BJ", investigation_root_ts="200.000",
        )
        result = await self._invoke(ask_engineering, ctx, question="Which route for Ultra?")
        self.assertIn("Question posted", result)
        posted = self.slack.posted[0]
        self.assertIn("<@U0OWNER>", posted["text"])
        self.assertIn("Question for you", posted["text"])
        self.assertNotIn("subteam", posted["text"])
        self.assertNotIn("Question for engineering", posted["text"])

    async def test_ask_engineering_in_dm_without_user_id(self) -> None:
        self.conv.user_id = None
        ctx = self._toolctx(
            investigation_channel_id="D0BFFSBR5BJ", investigation_root_ts="200.000",
        )
        result = await self._invoke(ask_engineering, ctx, question="Which route?")
        self.assertIn("Question posted", result)
        self.assertIn("Question for you", self.slack.posted[0]["text"])
        self.assertNotIn("<@", self.slack.posted[0]["text"].split("*")[0])

    # -- notify_reporter --

    async def test_notify_reporter_success(self) -> None:
        ctx = self._toolctx()
        result = await self._invoke(notify_reporter, ctx, text="We are looking into this.")
        self.assertIn("Reporter notified", result)
        self.assertEqual(self.slack.posted[0]["channel"], "C0HELP")
        self.assertEqual(self.slack.posted[0]["thread_ts"], "100.000")

    async def test_notify_reporter_rejects_internal_machinery(self) -> None:
        # A dying fix run told a security reporter "the fix workspace became
        # unavailable during review" (2026-07-22) — internal process events
        # are never reporter-relevant; the harness refuses them now.
        ctx = self._toolctx()
        result = await self._invoke(
            notify_reporter, ctx,
            text="The fix workspace became unavailable during review, so I've "
                 "asked engineering to restore it; no action is needed from you.",
        )
        self.assertIn("REJECTED", result)
        self.assertIn("internal machinery", result)
        self.assertEqual(self.slack.posted, [])  # nothing reached the reporter

    async def test_notify_reporter_allows_product_workspace_vocabulary(self) -> None:
        # "workspace" is legitimate product vocabulary (Agent VM /workspace).
        ctx = self._toolctx()
        result = await self._invoke(
            notify_reporter, ctx,
            text="Your uploads should now appear in the Agent VM workspace.",
        )
        self.assertIn("Reporter notified", result)

    # -- post_methodology_report (schedules; the manager posts after the run) --

    async def test_methodology_report_no_thread(self) -> None:
        ctx = self._toolctx()
        result = await self._invoke(post_methodology_report, ctx)
        self.assertIn("No investigation thread", result)

    async def test_methodology_report_schedules_instead_of_posting(self) -> None:
        ctx = self._toolctx(
            investigation_channel_id="C0ENG", investigation_root_ts="200.000",
        )
        result = await self._invoke(post_methodology_report, ctx)
        self.assertIn("scheduled", result)
        self.assertIn("final act", result)
        self.assertEqual(
            ctx.job_payload["_methodology_on_finish"],
            {"channel": "C0ENG", "root": "200.000"},
        )
        # Nothing posts until the run finishes and its usage is recorded.
        self.assertEqual(self.slack.posted, [])

    async def test_render_and_post_methodology_render_failure_raises(self) -> None:
        from threadharbor.tools.investigation_tools import render_and_post_methodology

        self.rt.cfg.local_dir = Path(self.tmp.name) / "local"
        self.rt.cfg.local_dir.mkdir(exist_ok=True)
        with patch("threadharbor.diagram.gather_methodology") as mock_gather, \
             patch("threadharbor.diagram.gather_economics") as mock_econ, \
             patch("threadharbor.diagram.build_svg") as mock_svg, \
             patch("threadharbor.diagram.render_png", side_effect=RuntimeError("no rsvg")):
            mock_gather.return_value = MagicMock()
            mock_econ.return_value = MagicMock()
            mock_svg.return_value = ("<svg/>", 100, 100)
            with self.assertRaises(RuntimeError):
                await render_and_post_methodology(
                    self.rt, conv_channel="C0HELP", conv_root="100.000",
                    run_id=7, jira_key="ISSUE-1", channel="C0ENG", root="200.000",
                )
        self.assertEqual(self.slack.posted, [])

    async def test_render_and_post_methodology_success(self) -> None:
        from threadharbor.tools.investigation_tools import render_and_post_methodology

        self.rt.cfg.local_dir = Path(self.tmp.name) / "local2"
        self.rt.cfg.local_dir.mkdir(exist_ok=True)
        png_path = Path(self.tmp.name) / "diagram.png"
        png_path.write_bytes(b"\x89PNG\r\n\x1a\n")
        with patch("threadharbor.diagram.gather_methodology") as mock_gather, \
             patch("threadharbor.diagram.gather_economics") as mock_econ, \
             patch("threadharbor.diagram.build_svg") as mock_svg, \
             patch("threadharbor.diagram.render_png", return_value=png_path), \
             patch("threadharbor.diagram.economics_text", return_value="Cost: $0.50"):
            mock_gather.return_value = MagicMock()
            mock_econ.return_value = MagicMock()
            mock_svg.return_value = ("<svg/>", 100, 100)
            result = await render_and_post_methodology(
                self.rt, conv_channel="C0HELP", conv_root="100.000",
                run_id=7, jira_key="ISSUE-1", channel="C0ENG", root="200.000",
            )
        self.assertIn("Methodology recap", result)
        self.assertEqual(len(self.slack.posted), 2)
        self.assertEqual(self.slack.posted[0]["text"], "Cost: $0.50")
        self.assertEqual(self.slack.posted[0]["channel"], "C0ENG")
        self.assertEqual(self.slack.posted[1]["file"], str(png_path))

    async def _render_with_origin_agent(self, agent: str) -> list[dict]:
        from threadharbor.convo import Conversation, insert_conversation
        from threadharbor.tools.investigation_tools import render_and_post_methodology

        insert_conversation(
            self.conn,
            Conversation(
                channel_id="C0HELP", root_ts="300.000", root_text="ask",
                user_id="U1", user_name="Req", user_ldap="req",
                current_agent=agent,
            ),
        )
        self.rt.cfg.local_dir = Path(self.tmp.name) / f"local-{agent}"
        self.rt.cfg.local_dir.mkdir(exist_ok=True)
        png_path = Path(self.tmp.name) / f"diagram-{agent}.png"
        png_path.write_bytes(b"\x89PNG\r\n\x1a\n")
        with patch("threadharbor.diagram.gather_methodology") as mock_gather, \
             patch("threadharbor.diagram.gather_economics") as mock_econ, \
             patch("threadharbor.diagram.build_svg") as mock_svg, \
             patch("threadharbor.diagram.render_png", return_value=png_path), \
             patch("threadharbor.diagram.economics_text", return_value="Cost: $0.50"):
            mock_gather.return_value = MagicMock()
            mock_econ.return_value = MagicMock()
            mock_svg.return_value = ("<svg/>", 100, 100)
            result = await render_and_post_methodology(
                self.rt, conv_channel="C0HELP", conv_root="300.000",
                run_id=7, jira_key="ISSUE-1", channel="C0ENG", root="200.000",
            )
        self._last_result = result
        return self.slack.posted

    async def test_methodology_never_mirrored_to_engineering_owned_origin(self) -> None:
        # Regression: a reporter's public thread routed to the engineering
        # agent is still a reporter's public thread — a recap (with internal
        # cost economics) leaked into a security reporter's bug-bash thread
        # exactly that way (2026-07-22). Recaps go to the investigation
        # thread only, no matter who owns the origin conversation.
        posted = await self._render_with_origin_agent("engineering")
        self.assertEqual(len(posted), 2)
        self.assertEqual({p["channel"] for p in posted}, {"C0ENG"})
        self.assertNotIn("requesting engineer", self._last_result)

    async def test_methodology_not_posted_to_user_owned_thread(self) -> None:
        posted = await self._render_with_origin_agent("support")
        self.assertEqual(len(posted), 2)
        self.assertEqual({p["channel"] for p in posted}, {"C0ENG"})
        self.assertNotIn("requesting engineer", self._last_result)

    async def test_methodology_suppressed_for_non_internal_target(self) -> None:
        # Defense in depth: even if the recorded investigation thread points
        # at a public channel (stale rows, payload mishaps), the recap must
        # not post there.
        from threadharbor.tools.investigation_tools import render_and_post_methodology

        result = await render_and_post_methodology(
            self.rt, conv_channel="C0HELP", conv_root="400.000",
            run_id=7, jira_key="ISSUE-1", channel="C0HELP", root="400.000",
        )
        self.assertIn("suppressed", result)
        self.assertEqual(self.slack.posted, [])

    async def test_methodology_allowed_in_operator_dm(self) -> None:
        from threadharbor.tools.investigation_tools import render_and_post_methodology

        self.rt.cfg.local_dir = Path(self.tmp.name) / "local-dm"
        self.rt.cfg.local_dir.mkdir(exist_ok=True)
        png_path = Path(self.tmp.name) / "diagram-dm.png"
        png_path.write_bytes(b"\x89PNG\r\n\x1a\n")
        with patch("threadharbor.diagram.gather_methodology") as mock_gather, \
             patch("threadharbor.diagram.gather_economics") as mock_econ, \
             patch("threadharbor.diagram.build_svg") as mock_svg, \
             patch("threadharbor.diagram.render_png", return_value=png_path), \
             patch("threadharbor.diagram.economics_text", return_value="Cost: $0.50"):
            mock_gather.return_value = MagicMock()
            mock_econ.return_value = MagicMock()
            mock_svg.return_value = ("<svg/>", 100, 100)
            result = await render_and_post_methodology(
                self.rt, conv_channel="D0OPS", conv_root="500.000",
                run_id=7, jira_key="ISSUE-1", channel="D0OPS", root="500.000",
            )
        self.assertIn("Methodology recap", result)
        self.assertEqual(self.slack.posted[0]["channel"], "D0OPS")


SAFE_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="600" height="400">'
    '<rect x="10" y="10" width="200" height="80" fill="#eef"/>'
    '<text x="20" y="50">Router</text>'
    '<line x1="210" y1="50" x2="380" y2="50" stroke="#333"/>'
    '<text x="390" y="50">Worker</text></svg>'
)


class SanitizePlanSvgTests(unittest.TestCase):
    def test_safe_svg_passes(self) -> None:
        error, decoded = sanitize_plan_svg(SAFE_SVG)
        self.assertIsNone(error)
        self.assertIn("Router", decoded)

    def test_decoded_text_includes_tails(self) -> None:
        error, decoded = sanitize_plan_svg(
            '<svg xmlns="http://www.w3.org/2000/svg">'
            '<text><tspan>head</tspan>tail-part</text></svg>')
        self.assertIsNone(error)
        self.assertIn("tail-part", decoded)

    def test_rejects_doctype_and_entities(self) -> None:
        error, _ = sanitize_plan_svg('<!DOCTYPE svg [<!ENTITY x "y">]><svg/>')
        self.assertIn("not allowed", error)

    def test_rejects_comments_and_processing_instructions(self) -> None:
        # ElementTree drops comments/PIs from the parse tree, so their content
        # would evade the decoded-text privacy walk yet ship verbatim in the
        # SVG-source fallback upload. They are banned outright.
        for bad in ("<!-- hidden -->", "<?note hidden?>", "<![CDATA[hidden]]>"):
            error, _ = sanitize_plan_svg(
                f'<svg xmlns="http://www.w3.org/2000/svg">{bad}</svg>')
            self.assertIn("not allowed", error, bad)

    def test_allows_leading_xml_declaration(self) -> None:
        error, _ = sanitize_plan_svg(
            '<?xml version="1.0" encoding="UTF-8"?>' + SAFE_SVG)
        self.assertIsNone(error)

    def test_rejects_script_image_foreignobject(self) -> None:
        for bad in ("<script>1</script>", '<image width="1" height="1"/>',
                    "<foreignObject/>", "<style>.a{}</style>", '<use x="1"/>'):
            error, _ = sanitize_plan_svg(f'<svg xmlns="http://www.w3.org/2000/svg">{bad}</svg>')
            self.assertIsNotNone(error, bad)

    def test_rejects_href_and_style_attrs(self) -> None:
        for attrs in ('href="a.png"', 'xlink:href="a" xmlns:xlink="http://www.w3.org/1999/xlink"',
                      'style="fill:red"', 'onclick="x()"'):
            error, _ = sanitize_plan_svg(f'<svg xmlns="http://www.w3.org/2000/svg"><rect {attrs}/></svg>')
            self.assertIsNotNone(error, attrs)

    def test_rejects_resource_refs_even_entity_encoded(self) -> None:
        error, _ = sanitize_plan_svg(
            '<svg xmlns="http://www.w3.org/2000/svg"><rect fill="url&#40;#x)"/></svg>')
        self.assertIn("URL/resource", error)
        error, _ = sanitize_plan_svg(
            '<svg xmlns="http://www.w3.org/2000/svg"><rect fill="https&#58;//evil"/></svg>')
        self.assertIn("URL/resource", error)

    def test_rejects_non_svg_root_and_bad_xml(self) -> None:
        error, _ = sanitize_plan_svg("<div>hi</div>")
        self.assertIn("root element must be <svg>", error)
        error, _ = sanitize_plan_svg("<svg><rect></svg>")
        self.assertIn("not well-formed", error)


class PostPlanDiagramTests(InvestigationToolTests):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.rt.cfg.local_dir = Path(self.tmp.name) / "local"
        self.inv = {"investigation_channel_id": "C0ENG", "investigation_root_ts": "200.000"}

    async def test_no_thread(self) -> None:
        ctx = self._toolctx()
        result = await self._invoke(
            post_plan_diagram, ctx, svg=SAFE_SVG, width=600, height=400)
        self.assertIn("No investigation thread", result)

    async def test_rejects_non_internal_surface(self) -> None:
        ctx = self._toolctx(
            investigation_channel_id="C0PUBLIC", investigation_root_ts="200.000")
        result = await self._invoke(
            post_plan_diagram, ctx, svg=SAFE_SVG, width=600, height=400)
        self.assertIn("not an internal surface", result)
        self.assertEqual(self.slack.posted, [])

    async def test_rejects_bad_dimensions(self) -> None:
        ctx = self._toolctx(**self.inv)
        for w, h in ((100, 400), (600, 5000), (1600, 1600)):
            result = await self._invoke(
                post_plan_diagram, ctx, svg=SAFE_SVG, width=w, height=h)
            self.assertIn("REJECTED", result, (w, h))

    async def test_rejects_unsafe_svg(self) -> None:
        ctx = self._toolctx(**self.inv)
        result = await self._invoke(
            post_plan_diagram, ctx,
            svg='<svg xmlns="http://www.w3.org/2000/svg"><script>x</script></svg>',
            width=600, height=400)
        self.assertIn("unsafe or invalid SVG", result)
        self.assertNotIn("_plan_diagram_posted", ctx.job_payload)

    async def test_rejects_oversized_svg(self) -> None:
        ctx = self._toolctx(**self.inv)
        big = "<svg>" + "a" * 120_000 + "</svg>"
        result = await self._invoke(
            post_plan_diagram, ctx, svg=big, width=600, height=400)
        self.assertIn("REJECTED", result)

    async def test_posts_png_and_sets_gate_flag(self) -> None:
        ctx = self._toolctx(**self.inv)
        fake_png = Path(self.tmp.name) / "plan-diagram.png"
        fake_png.write_bytes(b"png")
        with patch("threadharbor.diagram.render_png", return_value=fake_png) as rp:
            result = await self._invoke(
                post_plan_diagram, ctx, svg=SAFE_SVG, width=600, height=400,
                caption="Orchestration after the change", alt_text="Plan diagram")
        self.assertIn("Plan diagram posted", result)
        self.assertTrue(rp.called)
        post = self.slack.posted[-1]
        self.assertEqual(post["channel"], "C0ENG")
        self.assertEqual(post["file"], str(fake_png))
        self.assertIn("Orchestration", post["text"])
        self.assertTrue(ctx.job_payload.get("_plan_diagram_posted"))
        # The doc embed rides on these (submit threads them to create_plan_doc).
        self.assertEqual(ctx.job_payload.get("_plan_diagram_path"), str(fake_png))
        self.assertEqual(ctx.job_payload.get("_plan_diagram_px"), [600, 400])

    async def test_render_failure_falls_back_to_svg_source(self) -> None:
        ctx = self._toolctx(**self.inv)
        with patch("threadharbor.diagram.render_png", side_effect=RuntimeError("no renderer")):
            result = await self._invoke(
                post_plan_diagram, ctx, svg=SAFE_SVG, width=600, height=400)
        self.assertIn("SVG source", result)
        self.assertTrue(ctx.job_payload.get("_plan_diagram_posted"))
        self.assertTrue(self.slack.posted[-1]["file"].endswith("plan-diagram.svg"))
        # No embeddable PNG exists on this path — nothing stashed for the doc.
        self.assertNotIn("_plan_diagram_path", ctx.job_payload)
        self.assertNotIn("_plan_diagram_px", ctx.job_payload)


if __name__ == "__main__":
    unittest.main()
