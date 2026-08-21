"""Manual smoke test for CLI executors: `python tests/smoke_cli_backends.py codex|claude`.

Uses your local codex/claude logins (tiny prompt, read-only tool, no Slack).
Not collected by unittest (no test_ prefix)."""

import asyncio
import os
import sys

os.environ.setdefault("SLACK_BOT_TOKEN", "xoxb-smoke-placeholder")

from pathlib import Path
from tempfile import TemporaryDirectory

from threadharbor import db
from threadharbor.bus import Bus
from threadharbor.config import Config
from threadharbor.convo import Conversation
from threadharbor.executors import claude_cli, codex_cli
from threadharbor.models import BACKEND_CLAUDE_CLI, BACKEND_CODEX_CLI, ModelSpec
from threadharbor.runs import RunRecorder
from threadharbor.runtime import Runtime
from threadharbor.toolbus import ToolBus
from threadharbor.tools import ToolCtx
from threadharbor.tools.slack_tools import read_support_reference

PROMPT = (
    "Call the read_support_reference tool with name='common-questions.md'. "
    "Then reply with only the exact first markdown heading line of that document, nothing else."
)
INSTRUCTIONS = "You are a smoke-test agent. Use the provided tool exactly as asked. Be terse."


async def main(backend: str) -> None:
    with TemporaryDirectory() as tmp:
        cfg = Config.load()
        cfg.state_db = Path(tmp) / "s.sqlite"
        conn = db.connect(cfg.state_db)
        db.init_schema(conn)
        toolbus = ToolBus(Path(tmp) / "bus.sock")
        rt = Runtime(cfg=cfg, conn=conn, bus=Bus(), slack=None, toolbus=toolbus)
        await toolbus.start()
        conv = Conversation(channel_id="C1", root_ts="1.0", root_text="smoke")
        recorder = RunRecorder.create(
            conn, rt.bus, channel_id="C1", root_ts="1.0", role="support",
            model=backend, job={}, input_summary="smoke",
        )
        ctx = ToolCtx(rt=rt, conv=conv, recorder=recorder, run_id=recorder.run_id)
        tools = [read_support_reference]
        if backend == "codex":
            spec = ModelSpec(BACKEND_CODEX_CLI, "gpt-5.5")
            result = await codex_cli.run(
                rt, spec, "support", ctx, recorder, PROMPT,
                instructions=INSTRUCTIONS, tools=tools, session_id=None,
            )
        else:
            spec = ModelSpec(BACKEND_CLAUDE_CLI, "sonnet")
            result = await claude_cli.run(
                rt, spec, "support", ctx, recorder, PROMPT,
                instructions=INSTRUCTIONS, tools=tools, session_id=None,
            )
        print(f"[{backend}] FINAL: {result.final_text.strip()[:200]}")
        print(f"[{backend}] turns={result.turns} tokens={result.input_tokens}/{result.output_tokens}")
        events = conn.execute(
            "SELECT kind FROM agent_events WHERE run_id = ? ORDER BY seq", (recorder.run_id,)
        ).fetchall()
        print(f"[{backend}] transcript kinds: {[row['kind'] for row in events]}")
        await toolbus.close()
        conn.close()


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1]))
