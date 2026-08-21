"""Agent run persistence: agent_runs rows + agent_events transcript."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from .bus import Bus
from .db import utcnow

MAX_EVENT_PAYLOAD = 20_000


def _clip(text: str, limit: int = MAX_EVENT_PAYLOAD) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n… [truncated {len(text) - limit} chars]"


class RunRecorder:
    """Owns one agent_runs row and appends transcript events for it."""

    def __init__(self, conn: sqlite3.Connection, bus: Bus, run_id: int) -> None:
        self.conn = conn
        self.bus = bus
        self.run_id = run_id
        self._seq = 0

    @classmethod
    def create(
        cls,
        conn: sqlite3.Connection,
        bus: Bus,
        *,
        channel_id: str,
        root_ts: str,
        role: str,
        model: str,
        job: dict[str, Any],
        input_summary: str,
    ) -> "RunRecorder":
        cursor = conn.execute(
            """
            INSERT INTO agent_runs (channel_id, root_ts, role, model, status, job_json, input_summary, created_at)
            VALUES (?, ?, ?, ?, 'queued', ?, ?, ?)
            """,
            (channel_id, root_ts, role, model, json.dumps(job), _clip(input_summary, 2000), utcnow()),
        )
        conn.commit()
        recorder = cls(conn, bus, int(cursor.lastrowid))
        bus.publish(
            "run.created",
            run_id=recorder.run_id,
            channel_id=channel_id,
            root_ts=root_ts,
            role=role,
            model=model,
        )
        return recorder

    def started(self) -> None:
        self.conn.execute(
            "UPDATE agent_runs SET status = 'running', started_at = ? WHERE id = ?",
            (utcnow(), self.run_id),
        )
        self.conn.commit()
        self.bus.publish("run.started", run_id=self.run_id)

    def event(self, kind: str, payload: str) -> None:
        self._seq += 1
        clipped = _clip(payload)
        self.conn.execute(
            "INSERT INTO agent_events (run_id, seq, ts, kind, payload) VALUES (?, ?, ?, ?, ?)",
            (self.run_id, self._seq, utcnow(), kind, clipped),
        )
        self.conn.commit()
        self.bus.publish("run.event", run_id=self.run_id, seq=self._seq, kind=kind, payload=clipped)

    def finished(
        self,
        status: str,
        *,
        final_output: str | None = None,
        error: str | None = None,
        turns: int = 0,
        input_tokens: int = 0,
        output_tokens: int = 0,
    ) -> None:
        self.conn.execute(
            """
            UPDATE agent_runs
            SET status = ?, final_output = ?, error = ?, turns = ?,
                input_tokens = ?, output_tokens = ?, ended_at = ?
            WHERE id = ?
            """,
            (
                status,
                _clip(final_output or "", 8000) or None,
                _clip(error or "", 4000) or None,
                turns,
                input_tokens,
                output_tokens,
                utcnow(),
                self.run_id,
            ),
        )
        self.conn.commit()
        self.bus.publish("run.finished", run_id=self.run_id, status=status, error=error)
