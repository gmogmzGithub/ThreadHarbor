"""CLI entrypoint: threadharbor [tui|run|check|init-db|backfill|edit-message|delete-message|nudge|replan]."""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from pathlib import Path

from dotenv import load_dotenv

from .config import Config, ConfigError, PROJECT_ROOT
from .textutil import jira_key_markdown_link
from .privacy import (
    assert_safe_public_text,
)


def _load_config() -> Config:
    load_dotenv(PROJECT_ROOT / ".env")
    return Config.load()


def _setup_logging(to_file: bool) -> None:
    handlers: list[logging.Handler] = []
    if to_file:
        log_path = PROJECT_ROOT / ".local" / "threadharbor.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(log_path))
    else:
        handlers.append(logging.StreamHandler())
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=handlers,
    )
    logging.getLogger("slack_bolt").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)


async def _run_headless(cfg: Config, backfill_hours: float | None) -> None:
    from agents import set_tracing_disabled

    from .manager import AgentManager, IntakeService
    from .runtime import build_runtime
    from .slack_app import SlackService

    set_tracing_disabled(True)
    rt = build_runtime(cfg)
    manager = AgentManager(rt)
    intake = IntakeService(rt, manager)
    logger = logging.getLogger("threadharbor")

    async def _log_bus() -> None:
        queue = rt.bus.subscribe()
        while True:
            event = await queue.get()
            topic = event.get("topic", "")
            if topic in {"run.event"}:
                continue
            details = {k: v for k, v in event.items() if k not in {"topic", "time"}}
            logger.info("%s %s", topic, details)

    slack_service = SlackService(rt)
    await rt.startup()
    bus_task = asyncio.create_task(_log_bus())
    window = int(backfill_hours * 3600) if backfill_hours is not None else None

    async def _catch_up_background() -> None:
        # Startup recovery must never delay the live socket: a rate-limited
        # history sweep once held the connect back 5½ minutes (2026-08-05,
        # the maintainer: startup work is non-blocking, with progress logging).
        # Concurrency is safe by design — live traffic and the sweep share
        # the messages_seen dedupe, and the stale-run repair only touches
        # rows predating catch-up start.
        try:
            await intake.catch_up(window)
        except Exception:  # noqa: BLE001 - recovery must not kill the socket
            logger.exception("startup catch-up failed")

    catchup_task = asyncio.create_task(_catch_up_background())
    logger.info(
        "ThreadHarbor is watching Slack (Socket Mode); catch-up sweeping in the "
        "background. Ctrl-C to stop."
    )
    try:
        await slack_service.start()
    finally:
        catchup_task.cancel()
        bus_task.cancel()
        await manager.close()
        await slack_service.close()
        await rt.close()


def cmd_run(args: argparse.Namespace) -> int:
    cfg = _load_config()
    _setup_logging(to_file=False)
    try:
        asyncio.run(_run_headless(cfg, args.backfill_hours))
    except KeyboardInterrupt:
        print("\nStopped.")
    return 0


def cmd_tui(args: argparse.Namespace) -> int:
    cfg = _load_config()
    _setup_logging(to_file=True)
    from .tui.app import ThreadHarborTUI

    ThreadHarborTUI(cfg, backfill_hours=args.backfill_hours).run()
    return 0


def cmd_init_db(_: argparse.Namespace) -> int:
    cfg = _load_config()
    from . import db
    from .migrate import migrate_legacy_state

    cfg.ensure_local_dirs()
    conn = db.connect(cfg.state_db)
    db.init_schema(conn)
    counts = migrate_legacy_state(conn, cfg)
    print(f"Initialized {cfg.state_db}")
    if counts:
        print(f"Migrated legacy router state: {counts}")
    return 0


def cmd_migrate_legacy(args: argparse.Namespace) -> int:
    cfg = _load_config()
    from . import db
    from .migrate import MIGRATION_MARKER, legacy_db_path, migrate_legacy_state

    cfg.ensure_local_dirs()
    conn = db.connect(cfg.state_db)
    db.init_schema(conn)
    legacy_path = Path(args.legacy_path) if args.legacy_path else legacy_db_path(cfg)
    counts = migrate_legacy_state(conn, cfg, legacy_path, force=args.force)
    if counts is None:
        marker = db.get_state(conn, MIGRATION_MARKER)
        if marker:
            print(f"Already migrated ({marker}); use --force to re-run (INSERT OR IGNORE, safe).")
        else:
            print(f"No legacy database found at {legacy_path}.")
        return 0
    print(f"Migrated legacy router state: {counts}")
    return 0


def cmd_edit_message(args: argparse.Namespace) -> int:
    """Edit one of ThreadHarbor's Slack messages through the bot's own renderer.

    Supervisors repair ThreadHarbor's replies by hand often enough that doing it with
    a raw chat.update is a standing hazard: a rich_text message's `text` field
    is Slack's FLATTENED fallback, so fetching it, changing a word, and posting
    it back collapses a bulleted answer into one run-on paragraph. That is
    exactly how a three-bullet reply to zstevens was wrecked on 2026-07-28.
    This routes the edit through SlackIO.update_message, which resplits the
    flattened form and re-renders native lists. New text comes from stdin so
    quoting and newlines survive the shell.
    """
    cfg = _load_config()
    _setup_logging(to_file=False)
    new_text = sys.stdin.read()
    if not new_text.strip():
        print("Refusing to post an empty message (nothing on stdin).", file=sys.stderr)
        return 1

    async def _edit() -> None:
        from .richtext import has_bullets
        from .slackio import SlackIO

        slack = SlackIO.from_config(cfg)
        try:
            await slack.update_message(args.channel, args.ts, new_text)
        finally:
            await slack.close()
        shape = "native list" if has_bullets(new_text) else "plain mrkdwn"
        print(f"Edited {args.channel}/{args.ts} as {shape}.")

    asyncio.run(_edit())
    return 0


def cmd_delete_message(args: argparse.Namespace) -> int:
    """Delete one of ThreadHarbor's Slack messages (supervisor repair path).

    The twin of edit-message: replacing a botched multi-part answer often
    means removing messages, not just rewriting one. Same trust boundary —
    local owner with the bot's .env.
    """
    cfg = _load_config()
    _setup_logging(to_file=False)

    async def _delete() -> None:
        from .slackio import SlackIO

        slack = SlackIO.from_config(cfg)
        try:
            await slack.delete_message(args.channel, args.ts)
        finally:
            await slack.close()
        print(f"Deleted {args.channel}/{args.ts}.")

    asyncio.run(_delete())
    return 0


def cmd_nudge(args: argparse.Namespace) -> int:
    """Queue an operator-instructed agent run on a conversation (via toolbus).

    The instruction (stdin) reaches the agent on the authenticated steering
    channel, so it is treated as verified operator input. Requires the bot
    to be running — the nudge executes inside its process.
    """
    cfg = _load_config()
    _setup_logging(to_file=False)
    instruction = sys.stdin.read().strip()
    if not instruction:
        print("Refusing to send an empty instruction (nothing on stdin).", file=sys.stderr)
        return 1

    async def _send() -> int:
        import json as _json

        socket_path = cfg.local_dir / "toolbus.sock"
        try:
            reader, writer = await asyncio.open_unix_connection(str(socket_path))
        except (ConnectionError, FileNotFoundError, OSError) as exc:
            print(f"Cannot reach the bot's toolbus at {socket_path}: {exc}", file=sys.stderr)
            print("Is the bot running?", file=sys.stderr)
            return 1
        request = {
            "op": "operator_nudge",
            "channel_id": args.channel,
            "root_ts": args.ts,
            "instruction": instruction,
            "role": args.role or "",
        }
        writer.write(_json.dumps(request).encode() + b"\n")
        await writer.drain()
        raw = await reader.readline()
        writer.close()
        response = _json.loads(raw.decode() or "{}")
        print(response.get("result") or response.get("error") or "(no response)")
        return 0 if response.get("ok") else 1

    return asyncio.run(_send())


_PLAN_WALL_PREFIXES = ("*Approved plan:*", "*Plan (")
_PLAN_FALLBACK_MARKER = "_The full plan is posted above (Google Doc unavailable)._"


def cmd_replan(args: argparse.Namespace) -> int:
    """Rebuild an investigation's plan document in the reference format.

    Recovers the reviewed plan text (from the in-thread fallback wall, or by
    exporting the previously published doc), renders it through the styled
    docx pipeline, updates the investigation record, swaps the link into the
    review-ask message, and deletes the wall posts. Deterministic supervisor
    tooling: no agent in the loop.
    """
    import re as _re

    cfg = _load_config()
    _setup_logging(to_file=False)

    async def _replan() -> int:
        from . import db
        from .plandoc import _call_bridge_tool, create_plan_doc
        from .slackio import SlackIO

        conn = db.connect(cfg.state_db)
        row = conn.execute(
            "SELECT * FROM debug_investigations WHERE jira_issue_key = ? "
            "ORDER BY updated_at DESC LIMIT 1",
            (args.jira,),
        ).fetchone()
        if row is None:
            print(f"No investigation found for {args.jira}.", file=sys.stderr)
            return 1
        inv_channel = row["investigation_channel_id"] or row["channel_id"]
        inv_root = row["investigation_root_ts"] or row["root_ts"]

        slack = SlackIO.from_config(cfg)
        try:
            messages = await slack.fetch_thread(inv_channel, inv_root)
            bot_messages = [m for m in messages if m.get("bot_id") or m.get("app_id")]

            plan_text = ""
            wall_ts: list[str] = []
            for message in bot_messages:
                text = str(message.get("text") or "")
                if any(text.startswith(p) for p in _PLAN_WALL_PREFIXES):
                    wall_ts.append(str(message.get("ts")))
                    plan_text += _re.sub(r"^\*(Approved plan|Plan \(\d+\)):\*\n?", "", text) + "\n"
            plan_text = plan_text.strip()

            old_doc_url = str(row["plan_doc_url"] or "")
            if not plan_text and old_doc_url:
                doc_id_match = _re.search(r"/d/([\w-]{20,})", old_doc_url)
                if doc_id_match:
                    exported = await _call_bridge_tool(
                        cfg,
                        "google_workspace__export_doc_as_markdown",
                        {"document_id": doc_id_match.group(1)},
                    )
                    # The bridge returns a JSON envelope whose result carries a
                    # "# Markdown Export: ..." header block, then `---`, then
                    # the document body. Unwrap properly — slicing the raw
                    # envelope once fed JSON goo into a published doc.
                    import json as _json

                    try:
                        payload = _json.loads(exported)
                        inner = payload["result"]["result"]
                    except (ValueError, TypeError, KeyError):
                        inner = exported
                    _, sep, body_md = inner.partition("\n---\n")
                    plan_text = (body_md if sep else inner).strip()
            if not plan_text:
                print("Could not recover any plan text (no wall posts, no doc).", file=sys.stderr)
                return 1

            conv_row = conn.execute(
                "SELECT permalink FROM conversations WHERE channel_id = ? AND root_ts = ?",
                (row["channel_id"], row["root_ts"]),
            ).fetchone()
            meta_rows: list[tuple[str, str]] = [
                (
                    "Jira",
                    jira_key_markdown_link(args.jira),
                )
            ]
            if conv_row and conv_row["permalink"]:
                meta_rows.append(("Investigation", f"[reporter thread]({conv_row['permalink']})"))
            workspace = (cfg.workspace_url or "").rstrip("/")
            if workspace:
                review_link = f"{workspace}/archives/{inv_channel}/p{str(inv_root).replace('.', '')}"
                meta_rows.append(("Engineering thread", f"[plan review thread]({review_link})"))

            doc, note = await create_plan_doc(
                cfg,
                title=f"{args.jira} — implementation plan (ThreadHarbor)",
                plan_text=plan_text,
                jira_key=args.jira,
                meta_rows=meta_rows,
            )
            if not doc:
                print(f"Plan doc creation failed: {note}", file=sys.stderr)
                return 1

            from .db import utcnow

            conn.execute(
                "UPDATE debug_investigations SET plan_doc_url = ?, updated_at = ? "
                "WHERE channel_id = ? AND root_ts = ? AND file_id = ?",
                (doc, utcnow(), row["channel_id"], row["root_ts"], row["file_id"]),
            )
            conn.commit()

            # Swap the link into the review-ask message (or say so afresh).
            ask_updated = False
            for message in bot_messages:
                text = str(message.get("text") or "")
                new_text = ""
                if _PLAN_FALLBACK_MARKER in text:
                    new_text = text.replace(_PLAN_FALLBACK_MARKER, f"<{doc}|Plan document>")
                elif old_doc_url and old_doc_url in text:
                    new_text = text.replace(old_doc_url, doc)
                if new_text and new_text != text:
                    await slack.update_message(
                        inv_channel,
                        str(message.get("ts")),
                        assert_safe_public_text(new_text, surface="replan:ask"),
                    )
                    ask_updated = True
                    break
            if not ask_updated:
                body = assert_safe_public_text(
                    f"<{doc}|Plan document> (rebuilt in the standard format)",
                    surface="replan:note",
                )
                await slack.post_message(inv_channel, body, thread_ts=inv_root)

            for ts in wall_ts:
                await slack.delete_message(inv_channel, ts)
        finally:
            await slack.close()

        suffix = f" ({note})" if note else ""
        print(f"Rebuilt plan doc for {args.jira}: {doc}{suffix}")
        if wall_ts:
            print(f"Deleted {len(wall_ts)} in-thread plan wall message(s).")
        return 0

    return asyncio.run(_replan())


def cmd_backfill(args: argparse.Namespace) -> int:
    cfg = _load_config()
    _setup_logging(to_file=False)

    async def _backfill() -> None:
        from agents import set_tracing_disabled

        from .manager import AgentManager, IntakeService
        from .runtime import build_runtime

        set_tracing_disabled(True)
        rt = build_runtime(cfg)
        manager = AgentManager(rt)
        intake = IntakeService(rt, manager)
        await rt.startup()
        counts = await intake.catch_up(int(args.hours * 3600))
        print(f"Backfill queued work from history: {counts}")
        # Let queued agent runs drain before exiting.
        while manager.running or any(not q.empty() for q in manager._queues.values()):  # noqa: SLF001
            await asyncio.sleep(1)
        await manager.close()
        await rt.close()

    asyncio.run(_backfill())
    return 0


def cmd_check(_: argparse.Namespace) -> int:
    try:
        cfg = _load_config()
    except ConfigError as exc:
        print(f"✗ config: {exc}")
        return 1
    print(f"✓ config loaded from {cfg.config_path}")

    import os
    import shutil
    import subprocess

    from .models import (
        BACKEND_AGENTS_SDK,
        BACKEND_CLAUDE_CLI,
        BACKEND_CODEX_CLI,
        ModelResolutionError,
        is_openai_model,
        parse_model_spec,
        resolve_model,
    )

    specs = {}
    spec_errors = {}
    for role in cfg.model_slots():
        try:
            specs[role] = parse_model_spec(cfg.model_for(role))
        except ModelResolutionError as exc:
            spec_errors[role] = str(exc)
    backends = {spec.backend for spec in specs.values()}

    checks: list[tuple[str, bool, str]] = []
    checks.append(("SLACK_BOT_TOKEN", bool(cfg.slack_bot_token), "required"))
    checks.append(
        ("SLACK_APP_TOKEN", bool(cfg.slack_app_token), "required for Socket Mode (xapp-, connections:write)")
    )
    needs_openai_key = any(
        spec.backend == BACKEND_AGENTS_SDK and is_openai_model(spec.model) for spec in specs.values()
    )
    needs_anthropic_key = any(
        spec.backend == BACKEND_AGENTS_SDK and not is_openai_model(spec.model)
        for spec in specs.values()
    )
    checks.append(
        (
            "OPENAI_API_KEY",
            bool(os.environ.get("OPENAI_API_KEY")) or not needs_openai_key,
            "required for gpt-* API models" if needs_openai_key else "not needed (no OpenAI API models configured)",
        )
    )
    checks.append(
        (
            "ANTHROPIC_API_KEY",
            bool(os.environ.get("ANTHROPIC_API_KEY")) or not needs_anthropic_key,
            "required for claude API models" if needs_anthropic_key else "not needed (no Anthropic API models configured)",
        )
    )

    def _cli_login(binary: str, args: list[str], probe: str | None = None) -> tuple[bool, str]:
        path = shutil.which(binary)
        if not path:
            return False, f"{binary} CLI not found on PATH"
        try:
            result = subprocess.run([binary, *args], capture_output=True, text=True, timeout=15)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return False, f"{binary} status check failed: {exc}"
        output = (result.stdout or "") + (result.stderr or "")
        if probe is not None:
            ok = probe in output
        else:
            ok = result.returncode == 0
        return ok, "logged in" if ok else f"not logged in (run `{binary} login`)"

    if BACKEND_CODEX_CLI in backends:
        ok, note = _cli_login("codex", ["login", "status"])
        checks.append(("codex CLI", ok, note))
    if BACKEND_CLAUDE_CLI in backends:
        ok, note = _cli_login("claude", ["auth", "status"], probe='"loggedIn": true')
        if ok:
            note = "logged in"
        checks.append(("claude CLI", ok, note))
    jira_configured = bool(cfg.jira_email and cfg.jira_api_token)
    jira_partially_configured = bool(cfg.jira_email or cfg.jira_api_token) and not jira_configured
    checks.append(
        (
            "Jira credentials",
            not jira_partially_configured,
            (
                "configured"
                if jira_configured
                else "set both JIRA_EMAIL and JIRA_API_TOKEN"
                if jira_partially_configured
                else "not configured (optional adapter)"
            ),
        )
    )
    checks.append(
        (
            "GITLAB_PUSH_TOKEN",
            True,
            "configured" if cfg.gitlab_token else "not configured (optional adapter)",
        )
    )
    checks.append(("product repo", cfg.product_repo.is_dir(), str(cfg.product_repo)))
    checks.append(("support repo", cfg.support_repo.is_dir(), str(cfg.support_repo)))

    from . import db
    from .migrate import MIGRATION_MARKER, legacy_db_path

    cfg.ensure_local_dirs()
    conn = db.connect(cfg.state_db)
    db.init_schema(conn)
    marker = db.get_state(conn, MIGRATION_MARKER)
    legacy_exists = legacy_db_path(cfg).is_file()
    if marker:
        checks.append(("legacy state", True, f"migrated ({marker})"))
    elif legacy_exists:
        checks.append(("legacy state", True, "found; will migrate automatically on first boot"))
    else:
        checks.append(("legacy state", True, "none found (fresh install)"))
    conn.close()

    for role in cfg.model_slots():
        role_model = cfg.model_for(role)
        if role in spec_errors:
            checks.append((f"model[{role}]", False, spec_errors[role]))
            continue
        spec = specs[role]
        try:
            if spec.backend == BACKEND_AGENTS_SDK:
                resolve_model(spec.model)
            checks.append((f"model[{role}]", True, f"{role_model.model} [{spec.backend}]"))
        except ModelResolutionError as exc:
            checks.append((f"model[{role}]", False, str(exc)))

    ok = True
    for name, passed, note in checks:
        mark = "✓" if passed else "✗"
        if not passed:
            ok = False
        print(f"{mark} {name}: {note}")

    if cfg.slack_bot_token and cfg.slack_app_token:
        async def _auth() -> None:
            from .runtime import build_runtime

            rt = build_runtime(cfg)
            try:
                info = await rt.slack.auth_test()
                print(f"✓ Slack auth: bot user {info.get('user_id')} in {info.get('team')}")
            finally:
                await rt.close()

        try:
            asyncio.run(_auth())
        except Exception as exc:  # noqa: BLE001
            print(f"✗ Slack auth failed: {exc}")
            ok = False
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="threadharbor", description="ThreadHarbor integration runtime")
    sub = parser.add_subparsers(dest="command")

    p_tui = sub.add_parser("tui", help="Run the bot with the TUI dashboard (default)")
    p_tui.add_argument("--backfill-hours", type=float, default=None, help="Catch up N hours of history at startup")
    p_tui.set_defaults(func=cmd_tui)

    p_run = sub.add_parser("run", help="Run the bot headless")
    p_run.add_argument("--backfill-hours", type=float, default=None)
    p_run.set_defaults(func=cmd_run)

    p_check = sub.add_parser("check", help="Validate config, tokens, models, and Slack auth")
    p_check.set_defaults(func=cmd_check)

    p_init = sub.add_parser("init-db", help="Create the local state database (migrates legacy state)")
    p_init.set_defaults(func=cmd_init_db)

    p_migrate = sub.add_parser("migrate-legacy", help="Import state from the legacy router database")
    p_migrate.add_argument("--legacy-path", default=None, help="Path to the legacy sqlite (default: .local/threadharbor-support-router.sqlite)")
    p_migrate.add_argument("--force", action="store_true", help="Re-run even if already migrated")
    p_migrate.set_defaults(func=cmd_migrate_legacy)

    p_backfill = sub.add_parser("backfill", help="Process the last N hours of channel history, then exit")
    p_backfill.add_argument("--hours", type=float, required=True)
    p_backfill.set_defaults(func=cmd_backfill)

    p_edit = sub.add_parser(
        "edit-message",
        help="Edit one of ThreadHarbor's Slack messages (new text on stdin) through the bot's renderer",
    )
    p_edit.add_argument("--channel", required=True, help="Channel id, e.g. C000HELP")
    p_edit.add_argument("--ts", required=True, help="ts of the ThreadHarbor message to edit")
    p_edit.set_defaults(func=cmd_edit_message)

    p_delete = sub.add_parser(
        "delete-message", help="Delete one of ThreadHarbor's Slack messages (supervisor repair)"
    )
    p_delete.add_argument("--channel", required=True, help="Channel id, e.g. C000HELP")
    p_delete.add_argument("--ts", required=True, help="ts of the ThreadHarbor message to delete")
    p_delete.set_defaults(func=cmd_delete_message)

    p_nudge = sub.add_parser(
        "nudge",
        help="Queue an operator-instructed agent run on a conversation (instruction on stdin)",
    )
    p_nudge.add_argument("--channel", required=True, help="Channel id of the conversation")
    p_nudge.add_argument("--ts", required=True, help="root_ts of the conversation thread")
    p_nudge.add_argument(
        "--role", default="", help="Pin the responding role (e.g. engineering, support)"
    )
    p_nudge.set_defaults(func=cmd_nudge)

    p_replan = sub.add_parser(
        "replan", help="Rebuild an investigation's plan document in the reference format"
    )
    p_replan.add_argument("--jira", required=True, help="Jira issue key, e.g. ISSUE-397")
    p_replan.set_defaults(func=cmd_replan)

    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        args = parser.parse_args(["tui"])
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
