"""Function tools exposed to agents.

Every tool receives a RunContextWrapper[ToolCtx]. ToolCtx binds the tool to one
conversation and one agent run, so tools can only act on their own Slack thread.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..convo import Conversation
from ..runs import RunRecorder
from ..runtime import Runtime

if TYPE_CHECKING:  # pragma: no cover
    pass


@dataclass
class ToolCtx:
    rt: Runtime
    conv: Conversation
    recorder: RunRecorder
    run_id: int
    worktree: Path | None = None
    repo_branch: str | None = None
    extraction_dir: Path | None = None
    job_payload: dict[str, Any] = field(default_factory=dict)
    is_consult: bool = False  # consultation sub-runs cannot spawn further consults

    def refresh_conversation(self) -> Conversation:
        from ..convo import get_conversation

        conv = get_conversation(self.rt.conn, self.conv.channel_id, self.conv.root_ts)
        if conv is not None:
            self.conv = conv
        return self.conv
