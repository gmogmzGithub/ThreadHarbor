"""ToolBus: lets tool calls from CLI-backend subprocesses execute in the bot.

Codex spawns MCP servers as subprocesses, so its tool calls arrive from outside
the bot process. The bot hosts a unix-socket JSONL server; each run registers
its ToolInvoker under a random token, and the stdio bridge (threadharbor.toolbridge)
spawned by the CLI forwards MCP list/call requests here. Tools therefore always
execute in the bot process with full runtime access and the usual guardrails.

Protocol (one JSON object per line):
  -> {"token": "...", "op": "list"}
  <- {"ok": true, "tools": [{name, description, input_schema}]}
  -> {"token": "...", "op": "call", "name": "...", "arguments": {...}}
  <- {"ok": true, "result": "..."}
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
from pathlib import Path

from .toolinvoker import ToolInvoker

logger = logging.getLogger("threadharbor.toolbus")

MAX_REQUEST_BYTES = 10_000_000


WATCHDOG_INTERVAL_SECONDS = 15

# asyncio's StreamReader defaults to a 64 KiB line buffer; a single tool
# payload larger than that (a code review's full diff, a big file read) made
# readline() raise "Separator is not found, and chunk exceed the limit",
# dropping that bus connection mid-run (seen on a real build 2026-07-23 — the
# tool bridge reconnected, but a worse case could lose a critical result).
# Frames are newline-delimited JSON, so raise the limit generously.
TOOLBUS_STREAM_LIMIT = 64 * 1024 * 1024  # 64 MiB per line


class ToolBus:
    # Set by AgentManager at startup; carries the `threadharbor nudge` operator op.
    # The socket file is chmod 0600, so anything that can speak to this bus
    # already owns the account the bot runs as — the same trust boundary the
    # supervisor CLIs (edit-message, replan) rely on.
    operator = None

    def __init__(self, socket_path: Path) -> None:
        self.socket_path = Path(socket_path)
        self._invokers: dict[str, ToolInvoker] = {}
        self._server: asyncio.Server | None = None
        self._watchdog: asyncio.Task | None = None

    async def _path_has_live_listener(self) -> bool:
        try:
            _, writer = await asyncio.open_unix_connection(str(self.socket_path))
        except OSError:
            return False
        writer.close()
        return True

    async def start(self) -> None:
        if self._server is not None:
            return
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        if self.socket_path.exists():
            # Never steal a live socket: a second instance binding here would
            # orphan the first's listener (its clients get [Errno 2] on every
            # new connect — the 2026-07-10 tool outage). Stale files from an
            # unclean shutdown are safe to clear.
            if await self._path_has_live_listener():
                raise RuntimeError(
                    f"toolbus socket {self.socket_path} already has a live listener — "
                    "is another ThreadHarbor instance running?"
                )
            self.socket_path.unlink(missing_ok=True)
        self._server = await asyncio.start_unix_server(
            self._serve, path=str(self.socket_path), limit=TOOLBUS_STREAM_LIMIT)
        os.chmod(self.socket_path, 0o600)
        self._watchdog = asyncio.create_task(self._watch_socket_file())

    async def _watch_socket_file(self) -> None:
        """Self-heal if the socket FILE vanishes while the server is up.

        An unlinked unix socket leaves the listener alive but unreachable —
        every new bridge connect fails with [Errno 2] while the bot looks
        healthy. Whatever removes the file (shutdown races, stray cleanup),
        rebinding restores service without a restart."""
        while self._server is not None:
            await asyncio.sleep(WATCHDOG_INTERVAL_SECONDS)
            if self._server is None:
                return
            if self.socket_path.exists():
                continue
            logger.critical(
                "toolbus socket file %s vanished — rebinding", self.socket_path
            )
            server, self._server = self._server, None
            server.close()
            await server.wait_closed()
            self._server = await asyncio.start_unix_server(
                self._serve, path=str(self.socket_path), limit=TOOLBUS_STREAM_LIMIT
            )
            os.chmod(self.socket_path, 0o600)

    async def close(self) -> None:
        owned = self._server is not None
        if self._watchdog is not None:
            self._watchdog.cancel()
            self._watchdog = None
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
        # Unlink only a socket we bound: closing an instance that never
        # started (or lost a startup race) must not delete a live peer's file.
        if owned:
            self.socket_path.unlink(missing_ok=True)

    def register(self, invoker: ToolInvoker) -> str:
        token = secrets.token_urlsafe(24)
        self._invokers[token] = invoker
        return token

    def unregister(self, token: str) -> None:
        self._invokers.pop(token, None)

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                try:
                    line = await reader.readline()
                except (ConnectionError, asyncio.LimitOverrunError):
                    # ConnectionError, not just ConnectionResetError: asyncio
                    # reports a FAILED TRANSPORT WRITE through whichever await
                    # is pending, so a client that dies while the bus is
                    # replying raises BrokenPipeError out of readline() —
                    # _write_sendmsg sets it on the read waiter. Guarding
                    # writer.drain() alone did not catch it, and the ERROR kept
                    # firing after the first attempt at this fix.
                    break
                if not line:
                    break
                if len(line) > MAX_REQUEST_BYTES:
                    break
                response = await self._handle(line)
                try:
                    writer.write(json.dumps(response).encode() + b"\n")
                    await writer.drain()
                except ConnectionError:
                    # The client vanished mid-reply. A killed, timed-out, or
                    # simply finished agent subprocess does this routinely —
                    # the read path above already treats it as ordinary. Left
                    # to the handler below it logged ERROR with a traceback,
                    # which fired 14 times in three days and pulled the
                    # supervisor off a live build to read a non-event.
                    break
        except Exception:  # noqa: BLE001 - a broken client must not kill the bus
            logger.exception("toolbus connection error")
        finally:
            writer.close()

    async def _handle_run_op(self, request: dict) -> dict:
        invoker = self._invokers.get(str(request.get("token") or ""))
        if invoker is None:
            return {"ok": False, "error": "unknown or expired run token"}
        op = request.get("op")
        if op == "list":
            return {"ok": True, "tools": invoker.schemas()}
        if op == "call":
            name = str(request.get("name") or "")
            arguments = request.get("arguments") or {}
            result = await invoker.invoke(name, arguments)
            return {"ok": True, "result": result}
        return {"ok": False, "error": f"unknown op {op!r}"}

    async def _handle(self, line: bytes) -> dict:
        try:
            request = json.loads(line)
        except ValueError:
            return {"ok": False, "error": "invalid JSON"}
        if request.get("op") == "operator_nudge":
            # Operator op: no run token — the 0600 socket is the auth
            # boundary (local account owner only), exactly like the
            # supervisor CLIs that read .env.
            if self.operator is None:
                return {"ok": False, "error": "manager not attached yet"}
            result = await self.operator.operator_nudge(
                str(request.get("channel_id") or ""),
                str(request.get("root_ts") or ""),
                str(request.get("instruction") or ""),
                role=str(request.get("role") or ""),
            )
            return {"ok": not result.startswith("REJECTED"), "result": result}
        return await self._handle_run_op(request)
