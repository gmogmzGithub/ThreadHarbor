"""Hidden cross-agent notes: db helpers, jot_note tool, and input injection."""

from __future__ import annotations

import json
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from agents.tool_context import ToolContext

from threadharbor import db
from threadharbor.bus import Bus
from threadharbor.config import Config, DEFAULT_CONFIG_PATH
from threadharbor.convo import Conversation, insert_conversation
from threadharbor.inputs import debugging_input, followup_input, initial_input
from threadharbor.notes import (
    MAX_CHANNEL_NOTES,
    MAX_CONVERSATION_NOTES,
    MAX_GLOBAL_NOTES,
    MAX_NOTE_CHARS,
    MAX_STANDING_CHARS,
    MAX_STANDING_ENTRIES,
    RECALL_WINDOW_DAYS,
    STANDING_PRESSURE_RATIO,
    active_standing_count,
    add_note,
    add_standing_guidance,
    duplicate_standing_entry,
    guidance_refresh_note,
    internal_notes_block,
    retire_standing_guidance,
    rule_shaped,
    standing_guidance_block,
)
from threadharbor.runs import RunRecorder
from threadharbor.runtime import Runtime
from threadharbor.tools import ToolCtx
from threadharbor.tools.note_tools import jot_note, record_standing_guidance, retire_guidance

ENV = {
    "SLACK_BOT_TOKEN": "xoxb-test-not-real",
    "SUPPORT_ENGINEERING_CHANNEL_ID": "C0ENG",
}


class NotesDbTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.conn = db.connect(Path(self.tmp.name) / "state.sqlite")
        db.init_schema(self.conn)

    def tearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

    def test_add_note_rejects_bad_scope(self) -> None:
        with self.assertRaises(ValueError):
            add_note(
                self.conn, scope="galactic", channel_id="C1", root_ts="1.0",
                author_role="support", text="x",
            )

    def test_add_note_rejects_empty_text(self) -> None:
        with self.assertRaises(ValueError):
            add_note(
                self.conn, scope="channel", channel_id="C1", root_ts="1.0",
                author_role="support", text="   ",
            )

    def test_add_note_trims_and_collapses(self) -> None:
        note_id = add_note(
            self.conn, scope="conversation", channel_id="C1", root_ts="1.0",
            author_role="support", text="  a\n\nb   c  " + "z" * (2 * MAX_NOTE_CHARS),
        )
        row = self.conn.execute("SELECT * FROM agent_notes WHERE id = ?", (note_id,)).fetchone()
        self.assertTrue(row["text"].startswith("a b c"))
        self.assertEqual(len(row["text"]), MAX_NOTE_CHARS)

    def test_channel_and_global_notes_do_not_keep_root_ts(self) -> None:
        note_id = add_note(
            self.conn, scope="channel", channel_id="C1", root_ts="1.0",
            author_role="support", text="channel fact",
        )
        row = self.conn.execute("SELECT * FROM agent_notes WHERE id = ?", (note_id,)).fetchone()
        self.assertEqual(row["root_ts"], "")

    def test_block_empty_when_no_notes(self) -> None:
        self.assertEqual(internal_notes_block(self.conn, "C1", "1.0"), "")

    def test_block_scoping_and_sections(self) -> None:
        add_note(self.conn, scope="conversation", channel_id="C1", root_ts="1.0",
                 author_role="support", text="this thread fact")
        add_note(self.conn, scope="conversation", channel_id="C1", root_ts="2.0",
                 author_role="support", text="other thread fact")
        add_note(self.conn, scope="channel", channel_id="C1", root_ts="1.0",
                 author_role="jira_intake", text="channel fact")
        add_note(self.conn, scope="channel", channel_id="C2", root_ts="9.0",
                 author_role="support", text="other channel fact")
        add_note(self.conn, scope="global", channel_id="C9", root_ts="9.0",
                 author_role="support", text="global fact")
        block = internal_notes_block(self.conn, "C1", "1.0")
        self.assertIn("INTERNAL AGENT NOTES", block)
        self.assertIn("This thread:", block)
        self.assertIn("this thread fact", block)
        self.assertNotIn("other thread fact", block)
        self.assertIn(f"This channel (last {RECALL_WINDOW_DAYS} days):", block)
        self.assertIn("channel fact", block)
        self.assertNotIn("other channel fact", block)
        self.assertIn(f"Product-wide (last {RECALL_WINDOW_DAYS} days):", block)
        self.assertIn("global fact", block)
        self.assertIn("[jira_intake ·", block)

    def test_block_ages_out_old_channel_and_global_notes(self) -> None:
        old = (datetime.now(timezone.utc) - timedelta(days=RECALL_WINDOW_DAYS + 1)).isoformat(
            timespec="seconds"
        )
        for scope in ("channel", "global"):
            note_id = add_note(self.conn, scope=scope, channel_id="C1", root_ts="1.0",
                               author_role="support", text=f"stale {scope} fact")
            self.conn.execute("UPDATE agent_notes SET created_at = ? WHERE id = ?", (old, note_id))
        self.conn.commit()
        self.assertEqual(internal_notes_block(self.conn, "C1", "1.0"), "")
        # Conversation notes never age out — same-thread history stays.
        add_note(self.conn, scope="conversation", channel_id="C1", root_ts="1.0",
                 author_role="support", text="thread fact")
        self.conn.execute("UPDATE agent_notes SET created_at = ? WHERE scope = 'conversation'", (old,))
        self.conn.commit()
        self.assertIn("thread fact", internal_notes_block(self.conn, "C1", "1.0"))

    def test_channel_rules_never_expire_and_stay_channel_local(self) -> None:
        # "You can teach me and I'll adjust over time" was only true for
        # RECALL_WINDOW_DAYS before this scope existed (2026-08-13).
        rule_id = add_note(self.conn, scope="channel_rule", channel_id="C1", root_ts="1.0",
                           author_role="assistant", text="always answer in Spanish here")
        ancient = (datetime.now(timezone.utc) - timedelta(days=180)).isoformat(timespec="seconds")
        self.conn.execute("UPDATE agent_notes SET created_at = ? WHERE id = ?", (ancient, rule_id))
        self.conn.commit()
        block = internal_notes_block(self.conn, "C1", "1.0")
        self.assertIn("DURABLE CHANNEL RULES", block)
        self.assertIn("never expire", block)
        self.assertIn("always answer in Spanish here", block)
        # A different channel never sees it.
        self.assertEqual(internal_notes_block(self.conn, "C2", "1.0"), "")
        # Rules also render for generic channels (standing guidance excluded).
        no_standing = internal_notes_block(self.conn, "C1", "1.0", include_standing=False)
        self.assertIn("always answer in Spanish here", no_standing)

    def test_channel_rules_cap_rejects_with_consolidate_hint(self) -> None:
        from threadharbor.notes import MAX_CHANNEL_RULES

        for index in range(MAX_CHANNEL_RULES):
            add_note(self.conn, scope="channel_rule", channel_id="C1", root_ts="1.0",
                     author_role="assistant", text=f"rule {index}")
        with self.assertRaises(ValueError) as caught:
            add_note(self.conn, scope="channel_rule", channel_id="C1", root_ts="1.0",
                     author_role="assistant", text="one rule too many")
        self.assertIn("consolidate", str(caught.exception))
        # The cap is per channel: another channel still has room.
        add_note(self.conn, scope="channel_rule", channel_id="C2", root_ts="1.0",
                 author_role="assistant", text="fresh channel rule")

    def test_block_caps_note_counts_keeping_newest(self) -> None:
        for index in range(MAX_CONVERSATION_NOTES + 5):
            add_note(self.conn, scope="conversation", channel_id="C1", root_ts="1.0",
                     author_role="support", text=f"conv note {index}")
        for index in range(MAX_CHANNEL_NOTES + 5):
            add_note(self.conn, scope="channel", channel_id="C1", root_ts="1.0",
                     author_role="support", text=f"chan note {index}")
        for index in range(MAX_GLOBAL_NOTES + 5):
            add_note(self.conn, scope="global", channel_id="C1", root_ts="1.0",
                     author_role="support", text=f"glob note {index}")
        block = internal_notes_block(self.conn, "C1", "1.0")
        self.assertNotIn("conv note 0 ", block + " ")
        self.assertIn(f"conv note {MAX_CONVERSATION_NOTES + 4}", block)
        self.assertNotIn("chan note 0 ", block + " ")
        self.assertIn(f"chan note {MAX_CHANNEL_NOTES + 4}", block)
        self.assertNotIn("glob note 0 ", block + " ")
        self.assertIn(f"glob note {MAX_GLOBAL_NOTES + 4}", block)
        # Oldest surviving note renders before the newest (chronological order).
        first = block.index(f"conv note {5}")
        last = block.index(f"conv note {MAX_CONVERSATION_NOTES + 4}")
        self.assertLess(first, last)


class StandingGuidanceDbTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.conn = db.connect(Path(self.tmp.name) / "state.sqlite")
        db.init_schema(self.conn)

    def tearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

    def _add(self, text: str, **kwargs) -> int:
        guidance_id, _ = add_standing_guidance(
            self.conn, text=text, author_role=kwargs.pop("author_role", "support"), **kwargs
        )
        return guidance_id

    def test_rejects_empty_and_oversize(self) -> None:
        with self.assertRaises(ValueError):
            self._add("   ")
        with self.assertRaises(ValueError):
            self._add("z" * (MAX_STANDING_CHARS + 1))

    def test_collapses_whitespace_and_counts_active(self) -> None:
        guidance_id = self._add("  export\n\n  integration  ", source_url="https://s/1")
        row = self.conn.execute(
            "SELECT * FROM standing_guidance WHERE id = ?", (guidance_id,)
        ).fetchone()
        self.assertEqual(row["text"], "export integration")
        self.assertEqual(row["source_url"], "https://s/1")
        self.assertIsNone(row["retired_at"])
        self.assertEqual(active_standing_count(self.conn), 1)

    def test_no_recency_window_or_count_eviction(self) -> None:
        # The whole point: unlike the note buffer, nothing here ages out or is
        # pushed out by newer entries.
        ancient = (datetime.now(timezone.utc) - timedelta(days=365)).isoformat(timespec="seconds")
        first = self._add("the oldest rule still applies")
        self.conn.execute(
            "UPDATE standing_guidance SET created_at = ? WHERE id = ?", (ancient, first)
        )
        self.conn.commit()
        for index in range(MAX_GLOBAL_NOTES * 3):
            self._add(f"later rule {index}")
        block = standing_guidance_block(self.conn)
        self.assertIn("the oldest rule still applies", block)
        self.assertIn(f"later rule {MAX_GLOBAL_NOTES * 3 - 1}", block)

    def test_supersede_retires_the_old_entry(self) -> None:
        old = self._add("bundling: open an MR with the yaml by hand")
        new = self._add("bundling: Control Plane Export Integration", supersedes=old)
        rows = {
            row["id"]: row
            for row in self.conn.execute("SELECT * FROM standing_guidance").fetchall()
        }
        self.assertIsNotNone(rows[old]["retired_at"])
        self.assertEqual(rows[old]["retired_reason"], f"superseded by #{new}")
        self.assertEqual(rows[new]["supersedes"], old)
        self.assertEqual(active_standing_count(self.conn), 1)
        block = standing_guidance_block(self.conn)
        self.assertNotIn("by hand", block)
        self.assertIn("Export Integration", block)

    def test_supersede_unknown_or_already_retired_raises(self) -> None:
        with self.assertRaises(ValueError):
            self._add("replacement", supersedes=4242)
        target = self._add("original")
        retire_standing_guidance(
            self.conn, guidance_id=target, reason="obsolete", author_role="support"
        )
        with self.assertRaises(ValueError):
            self._add("replacement", supersedes=target)

    def test_cap_refuses_rather_than_evicting(self) -> None:
        for index in range(MAX_STANDING_ENTRIES):
            self._add(f"rule {index}")
        with self.assertRaises(ValueError) as caught:
            self._add("one too many")
        self.assertIn("full", str(caught.exception))
        # A supersede still lands at the cap — replacing is always allowed.
        self._add("replacement rule", supersedes=1)
        self.assertEqual(active_standing_count(self.conn), MAX_STANDING_ENTRIES)

    def test_retire_requires_reason_and_reports_miss(self) -> None:
        with self.assertRaises(ValueError):
            retire_standing_guidance(
                self.conn, guidance_id=1, reason="  ", author_role="support"
            )
        self.assertFalse(
            retire_standing_guidance(
                self.conn, guidance_id=999, reason="gone", author_role="support"
            )
        )
        target = self._add("wrong rule")
        self.assertTrue(
            retire_standing_guidance(
                self.conn, guidance_id=target, reason="product changed", author_role="triage"
            )
        )
        row = self.conn.execute(
            "SELECT * FROM standing_guidance WHERE id = ?", (target,)
        ).fetchone()
        self.assertEqual(row["retired_by"], "triage")
        self.assertEqual(row["retired_reason"], "product changed")
        self.assertEqual(active_standing_count(self.conn), 0)
        self.assertEqual(standing_guidance_block(self.conn), "")

    def test_block_renders_id_date_role_and_source(self) -> None:
        self._add("always tag the reporter", source_url="https://slack/x", author_role="triage")
        block = standing_guidance_block(self.conn)
        self.assertIn("STANDING GUIDANCE (1 entries)", block)
        self.assertIn("NEVER ages out", block)
        self.assertIn("record_standing_guidance(..., supersedes=<id>)", block)
        # Name the tool that actually exists — the block first shipped
        # pointing at a "retire_standing_guidance" tool agents have no way
        # to call, which would strand anyone trying to drop a wrong rule.
        self.assertIn("or retire_guidance to drop it", block)
        self.assertEqual(retire_guidance.name, "retire_guidance")
        self.assertIn("- [#1 · ", block)
        self.assertIn("· triage · https://slack/x] always tag the reporter", block)

    def test_duplicate_detection_thresholds(self) -> None:
        self._add(
            "Never tell a user to trash delete rename or move the threadharbor-managed directory "
            "because the installer preserves and migrates it and it holds their whole chat history"
        )
        # A restatement in different words still overlaps heavily.
        self.assertEqual(
            duplicate_standing_entry(
                self.conn,
                "Rule: never instruct anyone to delete or move the threadharbor-managed directory; "
                "the installer migrates it and their chat history lives there",
            ),
            1,
        )
        # A genuinely different fact does not.
        self.assertEqual(
            duplicate_standing_entry(
                self.conn,
                "Snowflake connections.toml is imported into Keychain and replaced with a stub, "
                "breaking Cortex Code until the tools point at another directory",
            ),
            0,
        )
        # Too short to judge — never call it a duplicate on thin evidence.
        self.assertEqual(duplicate_standing_entry(self.conn, "installer migrates managed"), 0)
        # Nothing active to compare against.
        retire_standing_guidance(
            self.conn, guidance_id=1, reason="test", author_role="support"
        )
        self.assertEqual(
            duplicate_standing_entry(
                self.conn,
                "Rule: never instruct anyone to delete or move the threadharbor-managed directory; "
                "the installer migrates it and their chat history lives there",
            ),
            0,
        )

    def test_block_omits_source_separator_when_absent(self) -> None:
        self._add("no source rule")
        self.assertIn("· support] no source rule", standing_guidance_block(self.conn))

    def test_standing_guidance_leads_the_injected_block(self) -> None:
        self._add("settled: Export Integration is the bundling path")
        add_note(self.conn, scope="global", channel_id="C1", root_ts="1.0",
                 author_role="support", text="recent global fact")
        block = internal_notes_block(self.conn, "C1", "1.0")
        self.assertLess(block.index("STANDING GUIDANCE"), block.index("INTERNAL AGENT NOTES"))
        self.assertIn("the standing guidance above outranks it", block)
        self.assertIn("recent global fact", block)

    def test_standing_guidance_alone_still_produces_a_block(self) -> None:
        self._add("settled rule with no notes alongside it")
        block = internal_notes_block(self.conn, "C1", "1.0")
        self.assertIn("settled rule with no notes alongside it", block)
        self.assertNotIn("INTERNAL AGENT NOTES", block)


class StandingGuidanceToolTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        cfg.state_db = Path(self.tmp.name) / "state.sqlite"
        self.conn = db.connect(cfg.state_db)
        db.init_schema(self.conn)
        self.rt = Runtime(cfg=cfg, conn=self.conn, bus=Bus(), slack=None)  # type: ignore[arg-type]
        self.conv = insert_conversation(
            self.conn,
            Conversation(
                channel_id="C0HELP", root_ts="100.000", root_text="help",
                user_id="U0USER", user_name="Test User", user_ldap="tuser",
            ),
        )

    async def asyncTearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

    def _toolctx(self) -> ToolCtx:
        recorder = RunRecorder.create(
            self.conn, self.rt.bus, channel_id="C0HELP", root_ts="100.000",
            role="support", model="test", job={}, input_summary="t",
        )
        return ToolCtx(rt=self.rt, conv=self.conv, recorder=recorder, run_id=recorder.run_id)

    async def _call(self, tool, ctx, **kwargs) -> str:
        payload = json.dumps(kwargs)
        wrapper = ToolContext(
            context=ctx, tool_name=tool.name, tool_call_id="t1", tool_arguments=payload,
        )
        return await tool.on_invoke_tool(wrapper, payload)

    async def test_record_persists_and_confirms_truthfully(self) -> None:
        with self.assertLogs("threadharbor.notes", level="INFO") as captured:
            result = await self._call(
                record_standing_guidance, self._toolctx(),
                text="Bundling an MCP server goes through Export Integration.",
                source_url="https://slack/p1784740944828619",
            )
        self.assertIn("Recorded as standing guidance #1", result)
        self.assertIn(f"1/{MAX_STANDING_ENTRIES} active", result)
        self.assertIn("truthfully say you have recorded", result)
        row = self.conn.execute("SELECT * FROM standing_guidance").fetchone()
        self.assertEqual(row["author_role"], "support")
        self.assertEqual(row["source_url"], "https://slack/p1784740944828619")
        message = captured.records[0].getMessage()
        self.assertIn("standing_guidance.recorded id=1", message)
        self.assertIn("author=support", message)
        self.assertIn("Export Integration", message)

    async def test_record_reports_supersede_in_its_confirmation(self) -> None:
        ctx = self._toolctx()
        await self._call(record_standing_guidance, ctx, text="old rule")
        result = await self._call(
            record_standing_guidance, ctx, text="corrected rule", supersedes=1
        )
        self.assertIn("replacing #1", result)
        self.assertIn(f"1/{MAX_STANDING_ENTRIES} active", result)

    async def test_record_rejections_surface_the_reason(self) -> None:
        ctx = self._toolctx()
        self.assertIn("REJECTED: empty guidance text", await self._call(
            record_standing_guidance, ctx, text="   "))
        self.assertIn("REJECTED: guidance is", await self._call(
            record_standing_guidance, ctx, text="z" * (MAX_STANDING_CHARS + 1)))
        self.assertIn("no active standing guidance #7", await self._call(
            record_standing_guidance, ctx, text="replacement", supersedes=7))

    async def test_record_warns_the_supervisor_at_capacity_pressure(self) -> None:
        ctx = self._toolctx()
        threshold = int(MAX_STANDING_ENTRIES * STANDING_PRESSURE_RATIO)
        for index in range(threshold - 1):
            add_standing_guidance(self.conn, text=f"rule {index}", author_role="support")
        with self.assertLogs("threadharbor.notes", level="WARNING") as captured:
            await self._call(record_standing_guidance, ctx, text="the one that tips it")
        self.assertIn(
            f"standing_guidance.pressure active={threshold} cap={MAX_STANDING_ENTRIES}",
            captured.records[-1].getMessage(),
        )

    async def test_retire_drops_the_entry_and_logs(self) -> None:
        ctx = self._toolctx()
        await self._call(record_standing_guidance, ctx, text="rule that will rot")
        with self.assertLogs("threadharbor.notes", level="INFO") as captured:
            result = await self._call(
                retire_guidance, ctx, guidance_id=1, reason="feature was removed on beta"
            )
        self.assertIn("Retired standing guidance #1", result)
        self.assertEqual(active_standing_count(self.conn), 0)
        self.assertIn("standing_guidance.retired id=1", captured.records[-1].getMessage())

    async def test_retire_rejects_missing_id_and_empty_reason(self) -> None:
        ctx = self._toolctx()
        self.assertIn("REJECTED: a retire reason is required", await self._call(
            retire_guidance, ctx, guidance_id=1, reason=" "))
        self.assertIn("REJECTED: no active standing guidance #1", await self._call(
            retire_guidance, ctx, guidance_id=1, reason="stale"))

    async def test_global_note_restating_standing_guidance_is_refused(self) -> None:
        # Measured 2026-07-29: six of the ten recalled global notes restated
        # permanent entries, so most of the recent-context channel was spent
        # repeating text already in the same prompt.
        ctx = self._toolctx()
        rule = (
            "Never publicly attribute a failure to one owning team or tell a reporter that another "
            "team's check covers it before an owner confirms where the problem actually sits; name "
            "both candidate surfaces instead and say it is being investigated from both ends."
        )
        await self._call(record_standing_guidance, ctx, text=rule)
        payload = json.dumps({"text": rule, "scope": "global"})
        wrapper = ToolContext(
            context=ctx, tool_name=jot_note.name, tool_call_id="t1", tool_arguments=payload,
        )
        result = await jot_note.on_invoke_tool(wrapper, payload)
        self.assertIn("REJECTED: this mostly restates standing guidance #1", result)
        self.assertIn("supersedes=1", result)
        self.assertIn('scope="conversation"', result)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM agent_notes").fetchone()[0], 0
        )

    async def test_distinct_global_note_and_other_scopes_still_land(self) -> None:
        ctx = self._toolctx()
        await self._call(
            record_standing_guidance, ctx,
            text=(
                "Bundling an MCP server goes through Control Plane Export Integration, attaching the "
                "zip and a logo image to the ticket rather than hand-writing config files."
            ),
        )
        for scope, text in (
            ("global", "Snowflake runtime files are imported into Keychain and the source overwritten "
                       "with a three line stub, which breaks external consumers reading that path."),
            # The duplicate check is global-only: a channel or conversation note
            # is scoped memory, not a competitor for the product-wide slots.
            ("channel", "Bundling an MCP server goes through Control Plane Export Integration, "
                        "attaching the zip and a logo image to the ticket."),
        ):
            payload = json.dumps({"text": text, "scope": scope})
            wrapper = ToolContext(
                context=ctx, tool_name=jot_note.name, tool_call_id="t1", tool_arguments=payload,
            )
            self.assertIn(f"Noted ({scope}", await jot_note.on_invoke_tool(wrapper, payload))

    async def test_jot_note_channel_rule_records_and_caps_via_the_tool(self) -> None:
        from threadharbor.notes import MAX_CHANNEL_RULES

        ctx = self._toolctx()
        payload = json.dumps({"text": "always answer in Spanish here", "scope": "channel_rule"})
        wrapper = ToolContext(
            context=ctx, tool_name=jot_note.name, tool_call_id="t1", tool_arguments=payload,
        )
        result = await jot_note.on_invoke_tool(wrapper, payload)
        self.assertIn("Recorded durable channel rule", result)
        self.assertIn("never expires", result)
        for index in range(MAX_CHANNEL_RULES - 1):
            extra = json.dumps({"text": f"rule number {index}", "scope": "channel_rule"})
            await jot_note.on_invoke_tool(
                ToolContext(context=ctx, tool_name=jot_note.name,
                            tool_call_id="t1", tool_arguments=extra),
                extra,
            )
        overflow = json.dumps({"text": "one rule too many", "scope": "channel_rule"})
        rejected = await jot_note.on_invoke_tool(
            ToolContext(context=ctx, tool_name=jot_note.name,
                        tool_call_id="t1", tool_arguments=overflow),
            overflow,
        )
        self.assertIn("REJECTED", rejected)
        self.assertIn("consolidate", rejected)

    async def test_rules_render_alongside_standing_guidance(self) -> None:
        add_note(self.conn, scope="channel_rule", channel_id="C1", root_ts="1.0",
                 author_role="assistant", text="channel rule text")
        add_standing_guidance(self.conn, author_role="support", text=(
            "A durable product-wide ruling that satisfies the length the guidance "
            "store demands from every entry recorded in it."
        ))
        block = internal_notes_block(self.conn, "C1", "1.0")
        self.assertIn("STANDING GUIDANCE", block)
        self.assertIn("DURABLE CHANNEL RULES", block)
        self.assertLess(block.index("STANDING"), block.index("DURABLE"))

    async def test_jot_note_channel_and_global_returns_point_at_the_durable_store(self) -> None:
        # The dishonesty this whole store exists to prevent: a global note is
        # not durable recording, and the tool must say so in the same breath.
        ctx = self._toolctx()
        for scope, cap in (("global", MAX_GLOBAL_NOTES), ("channel", MAX_CHANNEL_NOTES)):
            payload = json.dumps({"text": "a rule the maintainer dictated", "scope": scope})
            wrapper = ToolContext(
                context=ctx, tool_name=jot_note.name, tool_call_id="t1", tool_arguments=payload,
            )
            result = await jot_note.on_invoke_tool(wrapper, payload)
            self.assertIn(f"only the {cap} most recent {scope} notes", result)
            self.assertIn("record_standing_guidance", result)
            self.assertIn("do not tell anyone you have", result)


class JotNoteToolTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        cfg.state_db = Path(self.tmp.name) / "state.sqlite"
        self.conn = db.connect(cfg.state_db)
        db.init_schema(self.conn)
        self.rt = Runtime(cfg=cfg, conn=self.conn, bus=Bus(), slack=None)  # type: ignore[arg-type]
        self.conv = insert_conversation(
            self.conn,
            Conversation(
                channel_id="C0HELP", root_ts="100.000", root_text="help",
                user_id="U0USER", user_name="Test User", user_ldap="tuser",
            ),
        )

    async def asyncTearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

    def _toolctx(self) -> ToolCtx:
        recorder = RunRecorder.create(
            self.conn, self.rt.bus, channel_id="C0HELP", root_ts="100.000",
            role="incident", model="test", job={}, input_summary="t",
        )
        return ToolCtx(rt=self.rt, conv=self.conv, recorder=recorder, run_id=recorder.run_id)

    async def _invoke(self, ctx, **kwargs) -> str:
        payload = json.dumps(kwargs)
        wrapper = ToolContext(
            context=ctx, tool_name=jot_note.name, tool_call_id="t1", tool_arguments=payload,
        )
        return await jot_note.on_invoke_tool(wrapper, payload)

    async def test_jot_default_scope_records_author_role(self) -> None:
        result = await self._invoke(self._toolctx(), text="ISSUE-221 rescoped to compaction")
        self.assertIn("Noted (conversation", result)
        row = self.conn.execute("SELECT * FROM agent_notes").fetchone()
        self.assertEqual(row["scope"], "conversation")
        self.assertEqual(row["author_role"], "incident")
        self.assertEqual(row["channel_id"], "C0HELP")
        self.assertEqual(row["root_ts"], "100.000")

    async def test_jot_channel_scope(self) -> None:
        result = await self._invoke(self._toolctx(), text="fact", scope="Channel")
        self.assertIn("Noted (channel", result)

    async def test_jot_rejects_bad_scope(self) -> None:
        result = await self._invoke(self._toolctx(), text="fact", scope="thread")
        self.assertIn("REJECTED: scope", result)

    async def test_jot_rejects_empty_text(self) -> None:
        result = await self._invoke(self._toolctx(), text="   ")
        self.assertEqual(result, "REJECTED: empty note")

    async def test_jot_rejects_oversize_text(self) -> None:
        result = await self._invoke(self._toolctx(), text="z" * (MAX_NOTE_CHARS + 1))
        self.assertIn("REJECTED: note is", result)

    async def test_jot_unknown_run_records_unknown_role(self) -> None:
        ctx = self._toolctx()
        ctx.run_id = 999999
        result = await self._invoke(ctx, text="fact")
        self.assertIn("Noted", result)
        row = self.conn.execute("SELECT * FROM agent_notes").fetchone()
        self.assertEqual(row["author_role"], "unknown")

    async def test_jot_global_scope_logs_for_promotion(self) -> None:
        # Channel/global notes age out of run inputs after 14 days; the
        # supervisor's log watch promotes rule-shaped ones into agents.d —
        # so saving one MUST emit the note.saved log line it triggers on.
        with self.assertLogs("threadharbor.notes", level="INFO") as captured:
            await self._invoke(self._toolctx(), text="never cite private channels", scope="global")
        self.assertEqual(len(captured.records), 1)
        message = captured.records[0].getMessage()
        self.assertIn("note.saved scope=global", message)
        self.assertIn("author=incident", message)
        self.assertIn("never cite private channels", message)

    async def test_jot_channel_scope_logs_for_promotion(self) -> None:
        with self.assertLogs("threadharbor.notes", level="INFO") as captured:
            await self._invoke(self._toolctx(), text="channel fact", scope="channel")
        self.assertIn("note.saved scope=channel", captured.records[0].getMessage())

    async def test_jot_conversation_scope_does_not_log(self) -> None:
        with self.assertNoLogs("threadharbor.notes", level="INFO"):
            await self._invoke(self._toolctx(), text="thread handoff fact")


class InputInjectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.conv = Conversation(
            channel_id="C0HELP", root_ts="100.000", root_text="help",
            user_id="U0USER", user_name="Test User", user_ldap="tuser",
        )

    def test_initial_input_includes_notes_block(self) -> None:
        text = initial_input(self.conv, "(no messages)", "", internal_notes="INTERNAL AGENT NOTES:\n- fact")
        self.assertIn("INTERNAL AGENT NOTES", text)

    def test_initial_input_omits_empty_notes(self) -> None:
        text = initial_input(self.conv, "(no messages)", "", internal_notes="  ")
        self.assertNotIn("INTERNAL AGENT NOTES", text)

    def test_followup_input_includes_notes_block(self) -> None:
        text = followup_input(
            self.conv, "(no messages)", [], None, "",
            internal_notes="INTERNAL AGENT NOTES:\n- fact",
        )
        self.assertIn("INTERNAL AGENT NOTES", text)

    def test_debugging_input_includes_notes_block(self) -> None:
        text = debugging_input(
            self.conv, worktree="/w", branch="main", extraction_summary="",
            jira_key="ISSUE-1", evidence_summary="",
            internal_notes="INTERNAL AGENT NOTES:\n- fact",
        )
        self.assertIn("INTERNAL AGENT NOTES", text)


class GuidanceRefreshNoteTests(unittest.TestCase):
    """A shipped fix must prompt a re-read of the guidance that called it open."""

    def setUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.conn = db.connect(Path(self.tmp.name) / "state.sqlite")
        db.init_schema(self.conn)

    def tearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

    def _add(self, text: str) -> int:
        guidance_id, _ = add_standing_guidance(
            self.conn, text=text, author_role="support"
        )
        return guidance_id

    def test_quiet_when_nothing_mentions_the_key(self) -> None:
        self._add("Unrelated guidance about the marketplace publish flow and access lists.")
        self.assertEqual(guidance_refresh_note(self.conn, "ISSUE-383"), "")

    def test_names_the_entries_and_asks_for_a_decision(self) -> None:
        first = self._add("ISSUE-383: prefixed server id in the enable modal is a known open bug.")
        self._add("Separate guidance that also cites ISSUE-383 for the restart route symptom.")
        note = guidance_refresh_note(self.conn, "ISSUE-383")
        self.assertIn(f"#{first}", note)
        self.assertIn("STANDING GUIDANCE MENTIONS ISSUE-383", note)
        self.assertIn("supersedes=", note)
        # It must not silently retire anything — the decision is the agent's.
        self.assertEqual(active_standing_count(self.conn), 2)

    def test_key_matching_is_exact(self) -> None:
        self._add("ISSUE-3831 is a completely different ticket about Snowflake connections.")
        self.assertEqual(guidance_refresh_note(self.conn, "ISSUE-383"), "")

    def test_case_insensitive_and_ignores_junk_keys(self) -> None:
        self._add("ISSUE-400 lowercase mention of the ticket in stored guidance.")
        self.assertIn("#", guidance_refresh_note(self.conn, "ISSUE-400"))
        for junk in ("", "   ", "not a key", "ISSUE-", "DROP TABLE"):
            self.assertEqual(guidance_refresh_note(self.conn, junk), "")

    def test_retired_entries_are_not_resurfaced(self) -> None:
        guidance_id = self._add("ISSUE-500 symptom mapping that has since been retired.")
        retire_standing_guidance(
            self.conn, guidance_id=guidance_id, reason="superseded", author_role="support"
        )
        self.assertEqual(guidance_refresh_note(self.conn, "ISSUE-500"), "")

    def test_caps_the_list_and_says_how_many_more(self) -> None:
        for i in range(7):
            self._add(f"ISSUE-600 flavor {i}: distinct symptom wording for the same ticket.")
        note = guidance_refresh_note(self.conn, "ISSUE-600")
        self.assertIn("...and 2 more mentioning ISSUE-600.", note)

    def test_a_broken_table_never_breaks_a_publish(self) -> None:
        self.conn.execute("DROP TABLE standing_guidance")
        self.assertEqual(guidance_refresh_note(self.conn, "ISSUE-383"), "")


if __name__ == "__main__":
    unittest.main()


class ContradictoryStandingGuidanceTests(unittest.TestCase):
    """Two active entries must never disagree about the same thing.

    The injected guidance block is a snapshot taken at dispatch, so a run
    cannot see an entry written after it started and has no way to know it
    should supersede one. On 2026-07-30 #63 was written four minutes into run
    2227; the run then wrote #64 correcting the same facts, and both stayed
    active — every future run would have been told both that appTrack is only a
    build TRACK (unverified) and that it carries the full build tag (verified,
    64 users), along with a retracted six-name list presented as proven.
    """

    def setUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.conn = db.connect(Path(self.tmp.name) / "state.sqlite")
        db.init_schema(self.conn)

    def tearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

    _FIRST = (
        "999-fff census: appTrack in the llmproxy index carries the build track from the "
        "x-threadharbor-workspace-track header; unverified whether sentinel builds set a distinct value"
    )
    _RESTATES_IT = (
        "999-fff census verified: appTrack in llmproxy carries the build tag from the "
        "x-threadharbor-workspace-track header; 64 users found and the earlier fingerprint list is retracted"
    )

    def _add(self, text: str, **kwargs) -> int:
        guidance_id, _ = add_standing_guidance(
            self.conn, text=text, author_role="support", **kwargs
        )
        return guidance_id

    def test_a_contradicting_addition_is_refused_and_quotes_the_entry(self) -> None:
        first = self._add(self._FIRST)
        with self.assertRaises(ValueError) as caught:
            self._add(self._RESTATES_IT)
        message = str(caught.exception)
        self.assertIn(f"#{first}", message)
        self.assertIn("supersedes=", message)
        self.assertIn("appTrack", message)  # the existing text, so it can be judged
        self.assertEqual(active_standing_count(self.conn), 1)

    def test_superseding_is_the_way_through(self) -> None:
        first = self._add(self._FIRST)
        second = self._add(self._RESTATES_IT, supersedes=first)
        self.assertEqual(active_standing_count(self.conn), 1)
        row = self.conn.execute(
            "SELECT retired_at, retired_reason FROM standing_guidance WHERE id = ?", (first,)
        ).fetchone()
        self.assertIsNotNone(row["retired_at"])
        self.assertIn(str(second), row["retired_reason"])

    def test_unrelated_guidance_is_untouched(self) -> None:
        self._add(self._FIRST)
        self._add(
            "Slack MCP cold-cache warm-up runs about fifteen minutes after any container "
            "recreation; wait it out and never toggle the integration, which resets it"
        )
        self.assertEqual(active_standing_count(self.conn), 2)

    def test_a_retired_entry_never_blocks_a_rewrite(self) -> None:
        first = self._add(self._FIRST)
        retire_standing_guidance(
            self.conn, guidance_id=first, reason="wrong", author_role="supervisor"
        )
        self._add(self._RESTATES_IT)
        self.assertEqual(active_standing_count(self.conn), 1)


class RuleShapedGlobalNoteTests(unittest.TestCase):
    """A durable rule must not be written into the 10-slot global buffer.

    This is the 2026-07-23 failure in a new costume. standing_guidance fixed the
    STORE, but agents kept picking the perishable one for permanent content: by
    2026-07-31 three rules had already scrolled out of the global buffer,
    including "when directing a user to an in-app UI element, verify it" — whose
    absence produced an invented OrbStack click path that same week.
    """

    # Verbatim openings of real notes that had scrolled out or were about to.
    MUST_BLOCK = (
        "Rule: when directing a user to an in-app UI element, verify it exists",
        "Rule: never answer container/service-topology questions from memory",
        "Routing rule (GROUP0001, 2026-07-28, thread ...): storage asks go to platform",
        "Standing answer, code-verified 2026-07-28: copy-on-click is by design",
        "Bridge/skills facts per the maintainer (2026-07-31): the bridge exposes find_relevant_skills",
        "Never relay ship dates for planned bridge work",
        "Policy: always verify the tool tier before claiming a tool exists",
    )
    MUST_PASS = (
        "Glean was down during this run; used Jira search instead.",
        "Model lineup verified 2026-07-29 from model_catalog.yaml: Sonnet 5 default.",
        "zdavies has ~43 containers in OrbStack, ~31 of them ours.",
        "The reporter never sent a build number, so ISSUE-323 is still blocked.",
        "ISSUE-390 filed today for the package_prepare_failed signature.",
    )

    def test_durable_rules_are_detected(self) -> None:
        for text in self.MUST_BLOCK:
            self.assertTrue(rule_shaped(text), msg=text)

    def test_short_term_context_is_not(self) -> None:
        for text in self.MUST_PASS:
            self.assertEqual(rule_shaped(text), "", msg=text)


class JotNoteRefusesRuleShapedGlobalTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = TemporaryDirectory()
        cfg = Config.load(DEFAULT_CONFIG_PATH, env=dict(ENV))
        cfg.state_db = Path(self.tmp.name) / "state.sqlite"
        conn = db.connect(cfg.state_db)
        db.init_schema(conn)
        self.rt = Runtime(cfg=cfg, conn=conn, bus=Bus(), slack=None)
        self.conv = Conversation(channel_id="C0HELP", root_ts="1.0", root_text="q")
        insert_conversation(conn, self.conv)
        self.recorder = RunRecorder.create(
            conn, self.rt.bus, channel_id="C0HELP", root_ts="1.0",
            role="support", model="stub", job={}, input_summary="t",
        )
        self.ctx = ToolCtx(
            rt=self.rt, conv=self.conv, recorder=self.recorder, run_id=self.recorder.run_id
        )

    def tearDown(self) -> None:
        self.rt.conn.close()
        self.tmp.cleanup()

    async def _jot(self, text: str, scope: str) -> str:
        wrapper = ToolContext(
            context=self.ctx, tool_name="jot_note", tool_call_id="t1", tool_arguments="{}"
        )
        return await jot_note.on_invoke_tool(wrapper, json.dumps({"text": text, "scope": scope}))

    async def test_a_rule_is_refused_at_global_scope_and_points_at_the_store(self) -> None:
        result = await self._jot("Rule: never answer topology questions from memory", "global")
        self.assertIn("REJECTED", result)
        self.assertIn("record_standing_guidance", result)
        self.assertEqual(
            self.rt.conn.execute(
                "SELECT COUNT(*) FROM agent_notes WHERE scope='global'"
            ).fetchone()[0],
            0,
        )

    async def test_the_same_text_is_allowed_at_conversation_scope(self) -> None:
        # Thread-local handoff is exactly what the buffer is for.
        result = await self._jot("Rule: never answer topology questions from memory", "conversation")
        self.assertIn("Noted", result)

    async def test_ordinary_global_context_still_saves(self) -> None:
        result = await self._jot("Glean was down this run; used Jira search instead.", "global")
        self.assertIn("Noted", result)
