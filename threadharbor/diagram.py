"""Methodology diagram: deterministic SVG recap of a fix run.

Built from agent_runs/agent_events rows — never from model-recalled numbers —
so phases, agents, models, and loop counts are exact. Rendered to PNG via
cairosvg when installed, else macOS qlmanage (+ sips crop).
"""

from __future__ import annotations

import math
import subprocess
import xml.sax.saxutils as sax
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

_MODEL_NAMES = {
    "claude-fable-5": "Claude Fable 5",
    "claude-opus-4-8": "Claude Opus 4.8",
    "claude-opus-4-7": "Claude Opus 4.7",
    "claude-opus-4-6": "Claude Opus 4.6",
    "claude-haiku-4-5": "Claude Haiku 4.5",
    "claude-sonnet-5": "Claude Sonnet 5",
    "claude-sonnet-4-6": "Claude Sonnet 4.6",
    "claude-sonnet-4-5": "Claude Sonnet 4.5",
    "gpt-5.6-sol": "GPT-5.6 Sol",
    "gpt-5.6-terra": "GPT-5.6 Terra",
    "gpt-5.6-luna": "GPT-5.6 Luna",
    "gpt-5.5": "GPT-5.5",
    "gpt-5.2": "GPT-5.2",
}

# USD per million tokens (input, output) — Anthropic list prices. CLI
# subscription usage isn't billed per token, so costs are estimates at list
# rates. Unknown models show "n/a" unless priced via [model_pricing] in
# threadharbor.toml, which overrides/extends this table.
_LIST_PRICES: dict[str, tuple[float, float]] = {
    "claude-fable-5": (10.00, 50.00),
    "claude-opus-4-8": (5.00, 25.00),
    "claude-opus-4-7": (5.00, 25.00),
    "claude-opus-4-6": (5.00, 25.00),
    "claude-sonnet-5": (3.00, 15.00),
    "claude-sonnet-4-6": (3.00, 15.00),
    "claude-sonnet-4-5": (3.00, 15.00),
    "claude-haiku-4-5": (1.00, 5.00),
    # OpenAI list prices (standard tier, checked 2026-07)
    "gpt-5.5": (5.00, 30.00),
    # GPT-5.6 tiers (list prices, checked 2026-07-10). ultra mode's higher
    # cost shows through token counts, not per-token price.
    "gpt-5.6-sol": (5.00, 30.00),
    "gpt-5.6-terra": (2.50, 20.00),
    "gpt-5.6-luna": (1.00, 8.00),
}

# Activity-style labels, Title Case. The debugging role IS the engineering
# agent doing fix work — one "Engineering" bucket, not two names.
_ROLE_DISPLAY = {
    "receptionist": "Receptionist",
    "classifier": "Classification",
    "triage": "Triage",
    "support": "Support",
    "engineering": "Engineering",
    "debugging": "Engineering",
    "feature_request": "Feature Request",
    "incident": "Incident Bug",
    "self_improvement": "Self-Improvement",
    "planner": "Planning",
}


def display_role(role: str) -> str:
    if role.startswith("plan_review"):
        return "Plan Review"
    if role.startswith("code_review"):
        return "Code Review"
    return _ROLE_DISPLAY.get(role, role.replace("_", " ").title())


# Historical/backends aliases (e.g. the retired Amp CLI's fable@max).
_MODEL_ALIASES = {"fable@max": "claude-fable-5", "fable": "claude-fable-5"}


def _normalize_model(model: str) -> str:
    name = (model or "").split("/", 1)[-1].strip()
    return _MODEL_ALIASES.get(name, name)


def pretty_model(model: str) -> str:
    name = _normalize_model(model)
    if name in _MODEL_NAMES:
        return _MODEL_NAMES[name]
    if not name:
        return "unknown model"
    if name.startswith("claude-"):
        # New Claude ids must never render as raw slugs in user-visible
        # recaps ("claude-sonnet-5" once sat beside "Claude Fable 5").
        parts = name.split("-")
        words = [part.capitalize() for part in parts if not part.replace(".", "").isdigit()]
        version = ".".join(part for part in parts if part.replace(".", "").isdigit())
        return (" ".join(words) + (f" {version}" if version else "")).strip()
    return name


def review_stats(roles: list[str]) -> tuple[int, int]:
    """(rounds, reviewers) from consortium sub-run roles like plan_review_2.

    Reviewer index is the trailing number; a round runs every reviewer once,
    so rounds = ceil(total runs / distinct reviewers).
    """
    if not roles:
        return 0, 0
    reviewers = len({role.rsplit("_", 1)[-1] for role in roles})
    return math.ceil(len(roles) / max(reviewers, 1)), reviewers


@dataclass
class Phase:
    name: str
    detail: str
    loops: int = 0  # ×N badge when > 1
    kind: str = "work"  # work | review | publish


@dataclass
class EconRow:
    label: str
    runs: int
    input_tokens: int
    output_tokens: int
    cost: float | None  # None when no price is known for the model(s)


@dataclass
class Economics:
    by_agent: list[EconRow] = field(default_factory=list)
    by_model: list[EconRow] = field(default_factory=list)
    total_input: int = 0
    total_output: int = 0
    total_cost: float | None = None
    cost_complete: bool = True  # False when any run's model lacks a price
    duration_seconds: float | None = None


@dataclass
class Methodology:
    jira_key: str
    # Display title: the Jira key when there is one, else a caller-supplied
    # gist (no-ticket operator builds titled a recap "investigation").
    title: str = ""
    phases: list[Phase] = field(default_factory=list)
    economics: Economics | None = None


def _cost(model: str, input_tokens: int, output_tokens: int,
          prices: dict[str, tuple[float, float]]) -> float | None:
    if input_tokens == 0 and output_tokens == 0:
        return 0.0  # zero tokens cost zero regardless of pricing knowledge
    name = _normalize_model(model)
    rate = prices.get(name)
    if rate is None:
        return None
    return (input_tokens * rate[0] + output_tokens * rate[1]) / 1_000_000


def gather_economics(
    conn: Any, channel_id: str, root_ts: str,
    pricing_overrides: dict[str, tuple[float, float]] | None = None,
) -> Economics:
    """Full-conversation cost/tokens/duration, from run records."""
    prices = dict(_LIST_PRICES)
    if pricing_overrides:
        prices.update(pricing_overrides)
    rows = conn.execute(
        "SELECT role, model, input_tokens, output_tokens, created_at, ended_at "
        "FROM agent_runs WHERE channel_id = ? AND root_ts = ? ORDER BY id",
        (channel_id, root_ts),
    ).fetchall()
    econ = Economics()
    agents: dict[str, EconRow] = {}
    models: dict[str, EconRow] = {}
    first_start: str | None = None
    last_end: str | None = None
    for row in rows:
        in_tok = int(row["input_tokens"] or 0)
        out_tok = int(row["output_tokens"] or 0)
        cost = _cost(row["model"], in_tok, out_tok, prices)
        if cost is None:
            econ.cost_complete = False
        for key, bucket in (
            (display_role(str(row["role"])), agents),
            (pretty_model(str(row["model"])), models),
        ):
            entry = bucket.get(key)
            if entry is None:
                entry = bucket[key] = EconRow(key, 0, 0, 0, 0.0)
            entry.runs += 1
            entry.input_tokens += in_tok
            entry.output_tokens += out_tok
            if entry.cost is not None:
                entry.cost = None if cost is None else entry.cost + cost
        econ.total_input += in_tok
        econ.total_output += out_tok
        if cost is not None:
            econ.total_cost = (econ.total_cost or 0.0) + cost
        created, ended = row["created_at"], row["ended_at"]
        if created and (first_start is None or created < first_start):
            first_start = created
        if ended and (last_end is None or ended > last_end):
            last_end = ended
    # Invocation order: dicts preserve first-seen order of the id-ordered scan.
    econ.by_agent = list(agents.values())
    econ.by_model = list(models.values())
    if first_start and last_end:
        from datetime import datetime

        try:
            delta = datetime.fromisoformat(last_end) - datetime.fromisoformat(first_start)
            econ.duration_seconds = max(delta.total_seconds(), 0.0)
        except ValueError:
            econ.duration_seconds = None
    return econ


def _fmt_tokens(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}k"
    return str(n)


def _fmt_cost(cost: float | None, complete: bool = True) -> str:
    if cost is None:
        return "n/a"
    text = f"${cost:,.2f}"
    return text + ("+" if not complete else "")


def _fmt_duration(seconds: float | None) -> str:
    if seconds is None:
        return "unknown"
    total = int(seconds)
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}h {minutes:02d}m"
    if minutes:
        return f"{minutes}m {secs:02d}s"
    return f"{secs}s"


def gather_methodology(
    conn: Any, channel_id: str, root_ts: str, debug_run_id: int, jira_key: str = "",
    fallback_title: str = "",
) -> Methodology:
    debug_row = conn.execute(
        "SELECT model FROM agent_runs WHERE id = ?", (debug_run_id,)
    ).fetchone()
    debug_model = pretty_model(debug_row["model"] if debug_row else "")
    # The WHOLE conversation, not just runs after the final debugging run: a
    # build that dies and resurrects leaves its planner/plan-review runs with
    # LOWER ids than the successor, and an `id > debug_run_id` filter silently
    # dropped Plan and Plan Review (4 rounds) from a posted flow while the
    # economics table below it still counted them.
    subs = conn.execute(
        "SELECT role, model FROM agent_runs WHERE channel_id = ? AND root_ts = ? ORDER BY id",
        (channel_id, root_ts),
    ).fetchall()

    def models_for(rows: list) -> str:
        return " / ".join(dict.fromkeys(pretty_model(r["model"]) for r in rows)) or "n/a"

    planners = [r for r in subs if r["role"] == "planner"]
    plan_reviews = [r for r in subs if str(r["role"]).startswith("plan_review")]
    code_reviews = [r for r in subs if str(r["role"]).startswith("code_review")]

    def tool_calls(name: str) -> int:
        # Events record CLI tool calls as "threadharbor.<name> [status]" — the old
        # "mcp__threadharbor__<name>(" pattern matched nothing, so the MR + CI phase
        # vanished from a posted flow despite a created MR and green pipeline.
        return conn.execute(
            "SELECT COUNT(*) AS n FROM agent_events WHERE run_id = ? AND kind = 'tool_call' "
            "AND (payload LIKE ? OR payload LIKE ?)",
            (debug_run_id, f"threadharbor.{name} %", f"mcp__threadharbor__{name}(%"),
        ).fetchone()["n"]

    m = Methodology(jira_key=jira_key, title=jira_key or fallback_title or "investigation")
    # Conversational runs before the fix run: the intake/triage story. Without
    # this the flow starts at Investigate while economics still shows Triage —
    # the two halves must cover the same lifecycle.
    intake = conn.execute(
        "SELECT role, model FROM agent_runs WHERE channel_id = ? AND root_ts = ? AND id < ? "
        "AND role NOT IN ('planner') AND role NOT LIKE 'plan_review%' "
        "AND role NOT LIKE 'code_review%' AND role != 'debugging' ORDER BY id",
        (channel_id, root_ts, debug_run_id),
    ).fetchall()
    if intake:
        agents = " + ".join(dict.fromkeys(display_role(str(r["role"])) for r in intake))
        m.phases.append(
            Phase(
                "Intake & Triage",
                f"{agents} · {models_for(intake)}",
                loops=len(intake),
                kind="intake",
            )
        )
    m.phases.append(Phase("Investigate", f"engineering agent · {debug_model}"))
    if planners:
        m.phases.append(
            Phase("Plan", f"planning consult · {models_for(planners)}", loops=len(planners))
        )
    if plan_reviews:
        rounds, reviewers = review_stats([r["role"] for r in plan_reviews])
        m.phases.append(
            Phase(
                "Plan Review",
                f"{reviewers} reviewer{'s' if reviewers != 1 else ''} · {models_for(plan_reviews)}",
                loops=rounds,
                kind="review",
            )
        )
    m.phases.append(Phase("Implement", f"engineering agent · {debug_model}"))
    if code_reviews:
        rounds, reviewers = review_stats([r["role"] for r in code_reviews])
        m.phases.append(
            Phase(
                "Code Review",
                f"{reviewers} reviewer{'s' if reviewers != 1 else ''} · {models_for(code_reviews)}",
                loops=rounds,
                kind="review",
            )
        )
    mr_calls = tool_calls("create_merge_request")
    pipeline_waits = tool_calls("wait_for_pipeline") + tool_calls("check_pipeline")
    if mr_calls or pipeline_waits:
        m.phases.append(
            Phase("Merge Request + CI", "GitLab MR · pipeline checks", loops=pipeline_waits)
        )
    m.phases.append(
        Phase("Publish", "Jira comment · engineering recap · reporter reply", kind="publish")
    )
    return m


_PALETTE = {
    "work": ("#eef2ff", "#6366f1"),
    "review": ("#fef3c7", "#d97706"),
    "publish": ("#dcfce7", "#16a34a"),
    "intake": ("#f1f5f9", "#64748b"),
}


def economics_text(m: Methodology) -> str:
    """Slack-mrkdwn recap mirroring the diagram, for searchable history."""
    lines = [f"*Methodology recap — {m.title or m.jira_key or 'investigation'}*"]
    flow = " → ".join(
        phase.name + (f" (×{phase.loops})" if phase.loops > 1 else "")
        for phase in m.phases
    )
    lines.append(f"• Flow: {flow}")
    econ = m.economics
    if econ is not None:
        def row_line(row: EconRow) -> str:
            return (
                f"  ◦ {row.label} — {row.runs} run{'s' if row.runs != 1 else ''} · "
                f"{_fmt_tokens(row.input_tokens)} in / {_fmt_tokens(row.output_tokens)} out · "
                f"{_fmt_cost(row.cost)}"
            )

        lines.append("• By agent (invocation order):")
        lines.extend(row_line(row) for row in econ.by_agent)
        lines.append("• By model:")
        lines.extend(row_line(row) for row in econ.by_model)
        lines.append(
            f"• Total: {_fmt_tokens(econ.total_input)} in / {_fmt_tokens(econ.total_output)} out · "
            f"est. {_fmt_cost(econ.total_cost, econ.cost_complete)}"
        )
        lines.append(f"• End-to-end duration: {_fmt_duration(econ.duration_seconds)}")
        lines.append("_costs estimated at list prices_")
    return "\n".join(lines)


def build_svg(m: Methodology) -> tuple[str, int, int]:
    width, box_h, gap, header = 760, 64, 26, 92
    row_h, section_head = 24, 46
    econ = m.economics
    econ_height = 0
    if econ is not None:
        # divider + title, two section heads, rows, totals row, footer
        rows = len(econ.by_agent) + len(econ.by_model)
        econ_height = 56 + 2 * section_head + rows * row_h + row_h + 40
    height = header + len(m.phases) * (box_h + gap) - gap + 24 + econ_height
    e = sax.escape
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" font-family="Helvetica, Arial, sans-serif">',
        f'<rect width="{width}" height="{height}" fill="#ffffff"/>',
        f'<text x="32" y="52" font-size="24" font-weight="bold" fill="#111827">'
        f"Fix methodology — {e(m.title or m.jira_key or 'investigation')}</text>",
        f'<text x="32" y="74" font-size="13" fill="#6b7280">phases · agents · models · review-loop rounds</text>',
    ]
    y = header
    for index, phase in enumerate(m.phases):
        fill, stroke = _PALETTE.get(phase.kind, _PALETTE["work"])
        parts.append(
            f'<rect x="32" y="{y}" width="{width - 64}" height="{box_h}" rx="10" '
            f'fill="{fill}" stroke="{stroke}" stroke-width="2"/>'
        )
        parts.append(
            f'<text x="52" y="{y + 27}" font-size="17" font-weight="bold" fill="#111827">'
            f"{index + 1}. {e(phase.name)}</text>"
        )
        parts.append(
            f'<text x="52" y="{y + 49}" font-size="13" fill="#4b5563">{e(phase.detail)}</text>'
        )
        if phase.loops > 1:
            suffix = {"review": " rounds", "intake": " runs"}.get(phase.kind, "")
            parts.append(
                f'<text x="{width - 52}" y="{y + 38}" font-size="15" font-weight="bold" '
                f'fill="{stroke}" text-anchor="end">×{phase.loops}{suffix}</text>'
            )
        if index < len(m.phases) - 1:
            ax, ay = width // 2, y + box_h
            parts.append(
                f'<line x1="{ax}" y1="{ay}" x2="{ax}" y2="{ay + gap - 8}" stroke="#9ca3af" stroke-width="2"/>'
                f'<path d="M {ax - 5} {ay + gap - 9} L {ax + 5} {ay + gap - 9} L {ax} {ay + gap - 1} Z" fill="#9ca3af"/>'
            )
        y += box_h + gap
    if econ is not None:
        y += 6
        parts.append(
            f'<line x1="32" y1="{y}" x2="{width - 32}" y2="{y}" stroke="#e5e7eb" stroke-width="2"/>'
        )
        y += 34
        parts.append(
            f'<text x="32" y="{y}" font-size="18" font-weight="bold" fill="#111827">Economics — full request lifecycle</text>'
        )

        col_runs, col_in, col_out, col_cost = width - 300, width - 220, width - 140, width - 52

        def section(title: str, rows: list[EconRow], y: int) -> int:
            parts.append(
                f'<text x="32" y="{y + 24}" font-size="13" font-weight="bold" fill="#6b7280">{e(title)}</text>'
            )
            parts.append(
                f'<text x="{col_runs}" y="{y + 24}" font-size="11" fill="#9ca3af" text-anchor="end">runs</text>'
                f'<text x="{col_in}" y="{y + 24}" font-size="11" fill="#9ca3af" text-anchor="end">in</text>'
                f'<text x="{col_out}" y="{y + 24}" font-size="11" fill="#9ca3af" text-anchor="end">out</text>'
                f'<text x="{col_cost}" y="{y + 24}" font-size="11" fill="#9ca3af" text-anchor="end">est. cost</text>'
            )
            y += section_head
            for row in rows:
                parts.append(
                    f'<text x="52" y="{y}" font-size="13" fill="#111827">{e(row.label)}</text>'
                    f'<text x="{col_runs}" y="{y}" font-size="13" fill="#4b5563" text-anchor="end">{row.runs}</text>'
                    f'<text x="{col_in}" y="{y}" font-size="13" fill="#4b5563" text-anchor="end">{_fmt_tokens(row.input_tokens)}</text>'
                    f'<text x="{col_out}" y="{y}" font-size="13" fill="#4b5563" text-anchor="end">{_fmt_tokens(row.output_tokens)}</text>'
                    f'<text x="{col_cost}" y="{y}" font-size="13" fill="#4b5563" text-anchor="end">{_fmt_cost(row.cost)}</text>'
                )
                y += row_h
            return y

        y = section("By agent", econ.by_agent, y)
        y = section("By model", econ.by_model, y + 6)
        parts.append(
            f'<text x="52" y="{y + 4}" font-size="14" font-weight="bold" fill="#111827">Total</text>'
            f'<text x="{col_in}" y="{y + 4}" font-size="14" font-weight="bold" fill="#111827" text-anchor="end">{_fmt_tokens(econ.total_input)}</text>'
            f'<text x="{col_out}" y="{y + 4}" font-size="14" font-weight="bold" fill="#111827" text-anchor="end">{_fmt_tokens(econ.total_output)}</text>'
            f'<text x="{col_cost}" y="{y + 4}" font-size="14" font-weight="bold" fill="#111827" text-anchor="end">{_fmt_cost(econ.total_cost, econ.cost_complete)}</text>'
        )
        y += row_h + 8
        parts.append(
            f'<text x="32" y="{y}" font-size="15" font-weight="bold" fill="#111827">'
            f"End-to-end duration: {e(_fmt_duration(econ.duration_seconds))}</text>"
        )
        parts.append(
            f'<text x="{width - 32}" y="{y}" font-size="11" fill="#9ca3af" text-anchor="end">'
            "costs estimated at Anthropic list prices; unpriced models shown as n/a</text>"
        )
    parts.append("</svg>")
    return "".join(parts), width, height


def render_png(svg_text: str, width: int, height: int, workdir: Path, basename: str = "methodology") -> Path:
    workdir.mkdir(parents=True, exist_ok=True)
    svg_path = workdir / f"{basename}.svg"
    png_path = workdir / f"{basename}.png"
    svg_path.write_text(svg_text, encoding="utf-8")
    try:
        import cairosvg  # type: ignore[import-not-found]

        cairosvg.svg2png(url=str(svg_path), write_to=str(png_path), output_width=width * 2)
        return png_path
    except ImportError:
        pass
    box = 1520
    result = subprocess.run(
        ["qlmanage", "-t", "-s", str(box), "-o", str(workdir), str(svg_path)],
        capture_output=True, text=True, timeout=60,
    )
    produced = workdir / f"{basename}.svg.png"
    if result.returncode != 0 or not produced.is_file():
        raise RuntimeError(f"SVG rendering failed (qlmanage rc={result.returncode})")
    scale = box / max(width, height)
    subprocess.run(
        ["sips", "--cropToHeightWidth", str(round(height * scale)), str(round(width * scale)), str(produced)],
        capture_output=True, timeout=60,
    )
    produced.replace(png_path)
    return png_path
