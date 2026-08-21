"""ThreadHarbor TUI: the bot's front panel.

Runs the whole bot (Socket Mode + agents) inside the Textual app and renders a
live dashboard of agent runs. Drill into a run for its streaming transcript,
cancel/retry runs, pause intake, trigger catch-up, and edit per-role models.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen, Screen
from textual.widgets import DataTable, Footer, Header, Input, Label, RichLog, Static

from ..config import ALL_ROLES, Config
from ..runtime import Runtime, build_runtime

STATUS_STYLES = {
    "queued": "yellow",
    "running": "bold cyan",
    "succeeded": "green",
    "failed": "bold red",
    "cancelled": "dim",
}

EVENT_STYLES = {
    "user_input": ("▶ input", "cyan"),
    "message": ("✎ message", "green"),
    "tool_call": ("⚙ tool", "yellow"),
    "tool_output": ("↳ output", "bright_black"),
    "reasoning": ("… reasoning", "bright_black"),
    "agent": ("agent", "blue"),
    "status": ("status", "blue"),
    "triage": ("triage", "magenta"),
    "error": ("error", "red"),
}


def _age(iso: str | None) -> str:
    if not iso:
        return "-"
    try:
        then = datetime.fromisoformat(iso)
    except ValueError:
        return "-"
    delta = datetime.now(timezone.utc) - then
    seconds = int(delta.total_seconds())
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m{seconds % 60:02d}s"
    return f"{seconds // 3600}h{(seconds % 3600) // 60:02d}m"


class StatusBar(Static):
    def update_status(self, *, slack: str, paused: bool, running: int, queued: int, note: str = "") -> None:
        text = Text()
        text.append(" Slack: ")
        text.append(slack, "green" if slack == "connected" else "yellow")
        text.append("  Intake: ")
        text.append("PAUSED", "bold red") if paused else text.append("live", "green")
        text.append(f"  Running: {running}  Queued: {queued}  ")
        if note:
            text.append(note, "bright_black")
        self.update(text)


class RunDetailScreen(Screen):
    BINDINGS = [
        Binding("escape", "app.pop_screen", "Back"),
        Binding("c", "cancel_run", "Cancel run"),
    ]

    def __init__(self, run_id: int) -> None:
        super().__init__()
        self.run_id = run_id

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        self.info = Static(id="run-info")
        yield self.info
        self.log_view = RichLog(highlight=False, markup=False, wrap=True, id="run-log")
        yield self.log_view
        yield Footer()

    def on_mount(self) -> None:
        app: ThreadHarborTUI = self.app  # type: ignore[assignment]
        row = app.rt.conn.execute("SELECT * FROM agent_runs WHERE id = ?", (self.run_id,)).fetchone()
        if row is not None:
            conv = app.rt.conn.execute(
                "SELECT title FROM conversations WHERE channel_id = ? AND root_ts = ?",
                (row["channel_id"], row["root_ts"]),
            ).fetchone()
            title = conv["title"] if conv and conv["title"] else f"{row['channel_id']}:{row['root_ts']}"
            info = Text()
            info.append(f" Run #{self.run_id}  ", "bold")
            info.append(f"{row['role']}  ", "magenta")
            info.append(f"{row['model']}  ", "blue")
            info.append(row["status"], STATUS_STYLES.get(row["status"], ""))
            info.append(f"  {title}")
            if row["error"]:
                info.append(f"\n error: {row['error']}", "red")
            self.info.update(info)
        for event in app.rt.conn.execute(
            "SELECT kind, payload FROM agent_events WHERE run_id = ? ORDER BY seq", (self.run_id,)
        ):
            self._write_event(event["kind"], event["payload"])
        self._pump_task = self.run_worker(self._pump(), exclusive=False)

    async def _pump(self) -> None:
        app: ThreadHarborTUI = self.app  # type: ignore[assignment]
        queue = app.rt.bus.subscribe()
        try:
            while True:
                event = await queue.get()
                if event.get("topic") == "run.event" and event.get("run_id") == self.run_id:
                    self._write_event(str(event.get("kind")), str(event.get("payload")))
                elif event.get("topic") == "run.finished" and event.get("run_id") == self.run_id:
                    status = str(event.get("status"))
                    self.log_view.write(Text(f"── run {status} ──", STATUS_STYLES.get(status, "bold")))
        finally:
            app.rt.bus.unsubscribe(queue)

    def _write_event(self, kind: str, payload: str) -> None:
        label, style = EVENT_STYLES.get(kind, (kind, ""))
        header = Text(f"[{label}] ", style)
        body = Text(payload)
        self.log_view.write(header.append_text(body))

    def action_cancel_run(self) -> None:
        app: ThreadHarborTUI = self.app  # type: ignore[assignment]
        if app.manager and app.manager.cancel_run(self.run_id):
            self.notify(f"Cancelling run {self.run_id}")
        else:
            self.notify("Run is not running", severity="warning")


class ModelsScreen(ModalScreen):
    BINDINGS = [Binding("escape", "app.pop_screen", "Back")]

    def compose(self) -> ComposeResult:
        with Vertical(id="models-dialog"):
            yield Label(
                " Models — select a row, type `<model> [effort]`, press Enter ", id="models-title"
            )
            self.table = DataTable(id="models-table")
            yield self.table
            self.input = Input(
                placeholder="e.g. `codex-cli/gpt-5.5 xhigh` · `claude-cli/claude-opus-4-8 max` · `gpt-5.5` · effort `-` clears"
            )
            yield self.input
            yield Label(
                " codex-cli/* → ChatGPT login · claude-cli/* → claude.ai login · plain names → API keys\n"
                " effort: low|medium|high|xhigh (codex/OpenAI) · low|medium|high|xhigh|max (claude)\n"
                " consult_codex/consult_claude power the consultation tools · saved to config/threadharbor.toml ",
                id="models-help",
            )

    def on_mount(self) -> None:
        app: ThreadHarborTUI = self.app  # type: ignore[assignment]
        self.table.cursor_type = "row"
        self.table.add_columns("role", "model", "reasoning_effort")
        for slot in app.rt.cfg.model_slots():
            role_model = app.rt.cfg.model_for(slot)
            self.table.add_row(slot, role_model.model, role_model.reasoning_effort or "-", key=slot)
        self.table.focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        app: ThreadHarborTUI = self.app  # type: ignore[assignment]
        value = event.value.strip()
        if not value:
            return
        row = self.table.cursor_row
        if row is None or row < 0:
            self.notify("Select a role row first", severity="warning")
            return
        parts = value.split()
        model_name = parts[0]
        effort: str | None = None
        if len(parts) > 1:
            effort = parts[1].strip().lower()
            if effort in {"-", "none", "off"}:
                effort = None
            elif effort not in {"low", "medium", "high", "xhigh", "max"}:
                self.notify(f"Unknown effort {parts[1]!r} (low|medium|high|xhigh|max|-)", severity="error")
                return
        if len(parts) > 2:
            self.notify("Format: <model> [effort]", severity="error")
            return
        role = str(self.table.get_row_at(row)[0])
        try:
            app.set_role_model(role, model_name, effort)
        except Exception as exc:  # noqa: BLE001
            self.notify(f"Could not set model: {exc}", severity="error")
            return
        self.table.update_cell(role, self.table.ordered_columns[1].key, model_name)
        self.table.update_cell(role, self.table.ordered_columns[2].key, effort or "-")
        self.input.value = ""
        self.notify(f"{role} → {model_name}{f' @ {effort}' if effort else ''} (next run uses it)")


class Dashboard(Screen):
    BINDINGS = [
        Binding("enter", "open_run", "Transcript", priority=True),
        Binding("c", "cancel_run", "Cancel"),
        Binding("r", "retry_run", "Retry"),
        Binding("p", "toggle_pause", "Pause/resume intake"),
        Binding("g", "catch_up", "Catch-up scan"),
        Binding("m", "models", "Models"),
        Binding("q", "app.quit", "Quit"),
    ]

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        self.status_bar = StatusBar(id="status-bar")
        yield self.status_bar
        self.table = DataTable(id="runs-table")
        yield self.table
        yield Footer()

    def on_mount(self) -> None:
        self.table.cursor_type = "row"
        self.table.add_columns("run", "role", "model", "conversation", "status", "turns", "tokens", "age")
        self._columns = list(self.table.ordered_columns)
        app: ThreadHarborTUI = self.app  # type: ignore[assignment]
        for row in app.rt.conn.execute(
            "SELECT id FROM agent_runs ORDER BY id DESC LIMIT 200"
        ).fetchall():
            self._upsert_run(int(row["id"]), scroll=False)
        self.set_interval(5, self._refresh_ages)
        self._refresh_status()
        self.table.focus()

    # -- rendering ----------------------------------------------------------

    def _run_cells(self, run) -> list:  # noqa: ANN001
        app: ThreadHarborTUI = self.app  # type: ignore[assignment]
        conv = app.rt.conn.execute(
            "SELECT title FROM conversations WHERE channel_id = ? AND root_ts = ?",
            (run["channel_id"], run["root_ts"]),
        ).fetchone()
        title = (conv["title"] if conv and conv["title"] else f"{run['channel_id']}:{run['root_ts']}")[:48]
        status_text = Text(run["status"], STATUS_STYLES.get(run["status"], ""))
        tokens = f"{run['input_tokens']}/{run['output_tokens']}" if run["input_tokens"] else "-"
        age_source = run["ended_at"] or run["started_at"] or run["created_at"]
        age = _age(age_source)
        if run["status"] == "running":
            age = _age(run["started_at"]) + " ⏱"
        return [str(run["id"]), run["role"], run["model"], title, status_text, str(run["turns"] or "-"), tokens, age]

    def _upsert_run(self, run_id: int, *, scroll: bool = True) -> None:
        app: ThreadHarborTUI = self.app  # type: ignore[assignment]
        run = app.rt.conn.execute("SELECT * FROM agent_runs WHERE id = ?", (run_id,)).fetchone()
        if run is None:
            return
        key = str(run_id)
        cells = self._run_cells(run)
        if key in self.table.rows:
            for column, value in zip(self._columns, cells):
                self.table.update_cell(key, column.key, value, update_width=True)
        else:
            self.table.add_row(*cells, key=key)
            if scroll:
                self.table.move_cursor(row=self.table.row_count - 1)

    def _refresh_ages(self) -> None:
        app: ThreadHarborTUI = self.app  # type: ignore[assignment]
        for row in app.rt.conn.execute(
            "SELECT id FROM agent_runs WHERE status IN ('queued', 'running')"
        ).fetchall():
            self._upsert_run(int(row["id"]), scroll=False)
        self._refresh_status()

    def _refresh_status(self, note: str = "") -> None:
        app: ThreadHarborTUI = self.app  # type: ignore[assignment]
        counts = {"running": 0, "queued": 0}
        for row in app.rt.conn.execute(
            "SELECT status, COUNT(*) AS n FROM agent_runs WHERE status IN ('queued','running') GROUP BY status"
        ):
            counts[row["status"]] = row["n"]
        paused = bool(app.manager and app.manager.intake_paused)
        self.status_bar.update_status(
            slack=app.slack_status, paused=paused, running=counts["running"], queued=counts["queued"], note=note
        )

    # -- bus events ----------------------------------------------------------

    def handle_bus_event(self, event: dict) -> None:
        topic = str(event.get("topic", ""))
        if topic in {"run.created", "run.started", "run.finished"}:
            self._upsert_run(int(event["run_id"]))
            self._refresh_status()
        elif topic == "run.event":
            self._upsert_run(int(event["run_id"]), scroll=False)
        elif topic in {"manager.paused", "manager.resumed", "slack.connected", "slack.connecting", "bot.ready"}:
            self._refresh_status()
        elif topic == "catchup.done":
            self._refresh_status(note=f"catch-up done: {event.get('counts')}")
        elif topic == "self_improvement.applied":
            self.notify(
                f"Self-improvement pushed ({str(event.get('commit_sha'))[:12]}). Restart to load it.",
                timeout=20,
            )
        elif topic == "intake.error":
            self.notify("Intake error — see .local/threadharbor.log", severity="error")

    # -- actions ----------------------------------------------------------

    def _selected_run_id(self) -> int | None:
        if self.table.cursor_row is None or self.table.row_count == 0:
            return None
        try:
            return int(str(self.table.get_row_at(self.table.cursor_row)[0]))
        except (ValueError, IndexError):
            return None

    def action_open_run(self) -> None:
        run_id = self._selected_run_id()
        if run_id is not None:
            self.app.push_screen(RunDetailScreen(run_id))

    def action_cancel_run(self) -> None:
        app: ThreadHarborTUI = self.app  # type: ignore[assignment]
        run_id = self._selected_run_id()
        if run_id is None or app.manager is None:
            return
        if app.manager.cancel_run(run_id):
            self.notify(f"Cancelling run {run_id}")
        else:
            self.notify(f"Run {run_id} is not running", severity="warning")

    def action_retry_run(self) -> None:
        app: ThreadHarborTUI = self.app  # type: ignore[assignment]
        run_id = self._selected_run_id()
        if run_id is None or app.manager is None:
            return

        async def _retry() -> None:
            message = await app.manager.retry_run(run_id)
            self.notify(message)

        self.run_worker(_retry(), exclusive=False)

    def action_toggle_pause(self) -> None:
        app: ThreadHarborTUI = self.app  # type: ignore[assignment]
        if app.manager is None:
            return
        if app.manager.intake_paused:
            app.manager.resume()
            self.notify("Intake resumed")
        else:
            app.manager.pause()
            self.notify("Intake paused (running jobs continue)")
        self._refresh_status()

    def action_catch_up(self) -> None:
        app: ThreadHarborTUI = self.app  # type: ignore[assignment]
        if app.intake is None:
            return

        async def _go() -> None:
            counts = await app.intake.catch_up()
            self.notify(f"Catch-up: {counts}")

        self.run_worker(_go(), exclusive=False)

    def action_models(self) -> None:
        self.app.push_screen(ModelsScreen())


class ThreadHarborTUI(App):
    TITLE = "ThreadHarbor — integration runtime"
    CSS = """
    #status-bar { height: 1; background: $surface; color: $text; }
    #runs-table { height: 1fr; }
    #run-info { height: auto; padding: 0 1; background: $surface; }
    #run-log { height: 1fr; }
    #models-dialog {
        width: 90; height: auto; max-height: 80%;
        background: $panel; border: thick $accent; padding: 1;
    }
    #models-title { text-style: bold; }
    #models-help { color: $text-muted; }
    """

    def __init__(self, cfg: Config, backfill_hours: float | None = None) -> None:
        super().__init__()
        self.cfg = cfg
        self.backfill_hours = backfill_hours
        self.rt: Runtime = build_runtime(cfg)
        self.manager = None
        self.intake = None
        self.slack_status = "starting"
        self.dashboard = Dashboard()

    async def on_mount(self) -> None:
        from agents import set_tracing_disabled

        from ..manager import AgentManager, IntakeService

        set_tracing_disabled(True)
        self.manager = AgentManager(self.rt)
        self.intake = IntakeService(self.rt, self.manager)
        await self.push_screen(self.dashboard)
        self.run_worker(self._pump_bus(), exclusive=False)
        self.run_worker(self._start_bot(), exclusive=False)

    async def _start_bot(self) -> None:
        from ..slack_app import SlackService

        try:
            await self.rt.startup()
        except Exception as exc:  # noqa: BLE001
            self.slack_status = "auth failed"
            self.dashboard.notify(f"Slack auth failed: {exc}", severity="error", timeout=30)
            return
        try:
            slack_service = SlackService(self.rt)
        except RuntimeError as exc:
            self.slack_status = "no app token"
            self.dashboard.notify(str(exc), severity="error", timeout=60)
            return
        window = int(self.backfill_hours * 3600) if self.backfill_hours is not None else None

        async def _catch_up_background() -> None:
            # Same contract as the headless runner: recovery sweeps run
            # BEHIND the live socket, never in front of it (2026-08-05).
            try:
                await self.intake.catch_up(window)
            except Exception as exc:  # noqa: BLE001
                self.dashboard.notify(f"Catch-up failed: {exc}", severity="warning")

        self.run_worker(_catch_up_background(), exclusive=False)
        self.slack_status = "connected"
        self.dashboard.handle_bus_event({"topic": "slack.connected"})
        try:
            await slack_service.start()
        except asyncio.CancelledError:
            await slack_service.close()
            raise
        except Exception as exc:  # noqa: BLE001
            self.slack_status = "disconnected"
            self.dashboard.notify(f"Slack connection error: {exc}", severity="error", timeout=30)

    async def _pump_bus(self) -> None:
        queue = self.rt.bus.subscribe()
        try:
            while True:
                event = await queue.get()
                if event.get("topic") == "slack.connected":
                    self.slack_status = "connected"
                screen = self.screen
                if isinstance(screen, Dashboard):
                    screen.handle_bus_event(event)
                elif isinstance(screen, RunDetailScreen):
                    self.dashboard.handle_bus_event(event)
        finally:
            self.rt.bus.unsubscribe(queue)

    def set_role_model(self, role: str, model_name: str, reasoning_effort: str | None = None) -> None:
        """Validate, hot-apply, and persist a per-role model + effort change."""
        from ..config import RoleModel
        from ..models import BACKEND_AGENTS_SDK, parse_model_spec, resolve_model

        role_model = RoleModel(model=model_name, reasoning_effort=reasoning_effort)
        spec = parse_model_spec(role_model)  # raises on bad backend
        if spec.backend == BACKEND_AGENTS_SDK:
            resolve_model(spec.model)  # raises on unresolvable API model names
        self.cfg.role_models[role] = role_model
        import tomlkit

        doc = tomlkit.parse(self.cfg.config_path.read_text(encoding="utf-8"))
        models = doc.setdefault("models", tomlkit.table())
        entry = models.get(role)
        if entry is None or isinstance(entry, str):
            table = tomlkit.table()
            models[role] = table
            entry = table
        entry["model"] = model_name
        if reasoning_effort:
            entry["reasoning_effort"] = reasoning_effort
        elif "reasoning_effort" in entry:
            del entry["reasoning_effort"]
        self.cfg.config_path.write_text(tomlkit.dumps(doc), encoding="utf-8")

    async def on_unmount(self) -> None:
        if self.manager is not None:
            await self.manager.close()
        await self.rt.close()
