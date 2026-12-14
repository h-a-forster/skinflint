"""Generate README figures from measurements/2026-10-10/summary.json.

Every value plotted here is read from summary.json (rebuilt offline by analyse.py), so the
figures stay aligned with README.md and docs/results.md. Run with matplotlib installed, e.g.:

    uv run --no-project --no-build --python 3.12 --with matplotlib python scripts/measure/figures.py
"""

from __future__ import annotations

import json
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.lines import Line2D
from matplotlib.patches import Patch

ROOT = Path(__file__).resolve().parents[2]
SUMMARY = ROOT / "measurements" / "2026-10-10" / "summary.json"
OUT_DIR = ROOT / "docs" / "figures"

BG = "#ffffff"
TEXT = "#1a202c"
MUTED = "#4a5568"
GRID = "#e2e8f0"
SPINE = "#cbd5e0"

# Cohesive colorblind-friendly palette
C_DIRECT = "#718096"
C_BUILTIN = "#2b6cb0"
C_MCP = "#dd6b20"
C_SYSTEM = "#319795"
C_SKILLS = "#805ad5"
C_OTHER = "#a0aec0"

C_UNDER = "#2b6cb0"
C_OVER = "#c53030"
C_HIT = "#2f855a"
C_BREAK = "#dd6b20"
C_BIGBREAK = "#c53030"


def _int(data: dict[str, str], key: str) -> int:
    return int(data[key].replace(",", ""))


def _float(data: dict[str, str], key: str) -> float:
    return float(data[key].replace(",", "").lstrip("$"))


def _style_axes(ax: plt.Axes) -> None:
    ax.set_facecolor(BG)
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    ax.spines["left"].set_color(SPINE)
    ax.spines["bottom"].set_color(SPINE)
    ax.tick_params(colors=TEXT, labelsize=9.5)
    ax.set_axisbelow(True)


def make_prompt_overhead(data: dict[str, str]) -> Path:
    """Stacked horizontal bar chart of fixed prompt overhead on a one-word request."""
    direct = _int(data, "overhead.direct.prompt")
    rows = [
        ("Direct to Anthropic API\n(default)", None, direct, None),
        (
            "Proxy + ENABLE_TOOL_SEARCH=true\n(no MCP)",
            "on.none",
            _int(data, "overhead.split.on.none.prompt"),
            data["overhead.2.1.296.none.on_cold"],
        ),
        (
            "Proxy + ENABLE_TOOL_SEARCH=true\n(4 MCP servers)",
            "on.mcp",
            _int(data, "overhead.split.on.mcp.prompt"),
            data["overhead.2.1.296.mcp.on_cold"],
        ),
        (
            "Proxy default, tool search off\n(no MCP)",
            "off.none",
            _int(data, "overhead.split.off.none.prompt"),
            data["overhead.2.1.296.none.off_cold"],
        ),
        (
            "Proxy default, tool search off\n(4 MCP servers)",
            "off.mcp",
            _int(data, "overhead.split.off.mcp.prompt"),
            data["overhead.2.1.296.mcp.off_cold"],
        ),
    ]

    fig, ax = plt.subplots(figsize=(11.0, 5.0), dpi=200, facecolor=BG)
    _style_axes(ax)

    ys = list(range(len(rows)))
    bar_h = 0.58

    for y, (_label, tag, total, cold) in enumerate(rows):
        if tag is None:
            ax.barh(y, total, height=bar_h, color=C_DIRECT, alpha=0.82, edgecolor=BG, linewidth=0.8)
            ax.text(
                total + 800,
                y,
                f"{total:,} tok  (direct baseline)",
                va="center",
                ha="left",
                fontsize=9.3,
                fontweight="bold",
                color=TEXT,
                parse_math=False,
            )
            continue

        builtin = _int(data, f"overhead.split.{tag}.builtin")
        mcp = _int(data, f"overhead.split.{tag}.mcp_tools")
        system = _int(data, f"overhead.split.{tag}.system")
        skills = _int(data, f"overhead.split.{tag}.skills")
        other = max(0, total - (builtin + mcp + system + skills))

        parts = [
            (builtin, C_BUILTIN),
            (mcp, C_MCP),
            (system, C_SYSTEM),
            (skills, C_SKILLS),
            (other, C_OTHER),
        ]
        left = 0
        for val, color in parts:
            if val > 0:
                ax.barh(
                    y,
                    val,
                    left=left,
                    height=bar_h,
                    color=color,
                    edgecolor=BG,
                    linewidth=0.6,
                )
                if val >= 5500:
                    ax.text(
                        left + val / 2,
                        y,
                        f"{val / 1000:.1f}k",
                        va="center",
                        ha="center",
                        fontsize=8.5,
                        color="#ffffff",
                        fontweight="bold",
                        parse_math=False,
                    )
                left += val

        extra = ""
        if tag == "off.none":
            extra = f"  (+{data['overhead.proxy_vs_direct']} vs direct)"
        elif tag == "on.mcp":
            extra = f"  (+{data['overhead.mcp.on']} MCP)"
        elif tag == "off.mcp":
            extra = f"  (+{data['overhead.mcp.off']} MCP)"
        ax.text(
            total + 800,
            y,
            f"{total:,} tok  (${cold} cold){extra}",
            va="center",
            ha="left",
            fontsize=9.1,
            fontweight="bold" if tag in ("on.none", "off.none") else "normal",
            color=C_BIGBREAK if tag in ("off.none", "off.mcp") else TEXT,
            parse_math=False,
        )

    ax.axvline(direct, color=C_DIRECT, linestyle="--", linewidth=1.1, alpha=0.7)
    ax.set_yticks(ys)
    ax.set_yticklabels([r[0] for r in rows], fontsize=9.4, color=TEXT)
    ax.invert_yaxis()
    ax.set_xlim(0, 74_000)
    ax.set_xticks(range(0, 65_000, 10_000))
    ax.xaxis.set_major_formatter(plt.FuncFormatter(lambda x, _: f"{int(x / 1000)}k" if x else "0"))
    ax.grid(axis="x", color=GRID, linewidth=0.8)
    ax.set_xlabel("Prompt tokens sent for a one-word request (cold cache)", fontsize=10, color=TEXT)

    handles = [
        Patch(facecolor=C_BUILTIN, label="Built-in tools"),
        Patch(facecolor=C_MCP, label="MCP tool definitions"),
        Patch(facecolor=C_SYSTEM, label="System prompt"),
        Patch(facecolor=C_SKILLS, label="Skills list"),
        Patch(facecolor=C_OTHER, label="Other context & prompt"),
    ]
    ax.legend(
        handles=handles,
        loc="upper left",
        bbox_to_anchor=(0.0, 1.15),
        ncol=5,
        frameon=False,
        fontsize=8.8,
        handlelength=1.2,
        columnspacing=1.2,
    )

    fig.suptitle(
        'Fixed prompt overhead on "Reply with exactly: hi" (Claude Code 2.1.296, Haiku 4.5)',
        fontsize=12,
        fontweight="bold",
        color=TEXT,
        x=0.04,
        ha="left",
        y=0.97,
    )
    fig.text(
        0.04,
        0.02,
        "Source: measurements/2026-10-10/summary.json (no CLAUDE.md, --strict-mcp-config, "
        "Haiku 4.5 1h cache-write rate $2/MTok).",
        fontsize=8.3,
        color=MUTED,
        parse_math=False,
    )
    fig.subplots_adjust(left=0.26, right=0.98, top=0.80, bottom=0.17)

    out = OUT_DIR / "prompt-overhead.png"
    fig.savefig(out, dpi=200, facecolor=BG)
    plt.close(fig)
    return out


def make_caps_and_cache(data: dict[str, str]) -> Path:
    """Two-panel chart: (A) parallel-agent spend vs $1 cap, (B) turn-2 cache-breaker cost."""
    fig, (ax1, ax2) = plt.subplots(
        1, 2, figsize=(12.6, 5.2), dpi=200, facecolor=BG, gridspec_kw={"width_ratios": [1.05, 1.0]}
    )
    _style_axes(ax1)
    _style_axes(ax2)

    # Panel A: parallel-agent spend against $1 cap (estimate mode)
    rounds = ["r1", "r2", "r3", "r4", "r5", "r6", "r9"]
    cap = _float(data, "caps.estimate.cap")
    spends = [_float(data, f"caps.{r}.spend") for r in rounds]
    deltas = [data[f"caps.{r}.against_cap"] for r in rounds]
    xlabels = [
        f"{r}\n{data[f'caps.{r}.agents']}a "
        f"{'Opus' if 'Opus' in data[f'caps.{r}.model'] else 'Sonnet'}"
        for r in rounds
    ]
    colors = [C_OVER if s > cap else C_UNDER for s in spends]

    xs = list(range(len(rounds)))
    ax1.bar(xs, spends, width=0.66, color=colors, edgecolor=BG, linewidth=0.8)
    ax1.axhline(cap, color=TEXT, linestyle="--", linewidth=1.2)

    for x, s, d in zip(xs, spends, deltas, strict=True):
        if s > cap:
            ax1.text(
                x,
                s + 0.025,
                f"${s:.2f}\n{d}",
                ha="center",
                va="bottom",
                fontsize=8.2,
                color=C_OVER,
                fontweight="bold",
                parse_math=False,
            )
        else:
            ax1.text(
                x,
                s - 0.04,
                f"${s:.2f}\n{d}",
                ha="center",
                va="top",
                fontsize=8.0,
                color="#ffffff",
                fontweight="bold",
                parse_math=False,
            )

    ax1.set_xticks(xs)
    ax1.set_xticklabels(xlabels, fontsize=8.5)
    ax1.set_ylim(0, 1.36)
    ax1.yaxis.set_major_formatter(plt.FuncFormatter(lambda v, _: f"${v:.2f}"))
    ax1.grid(axis="y", color=GRID, linewidth=0.8)
    ax1.set_ylabel("Ledger spend (USD)", fontsize=9.8, color=TEXT)
    ax1.set_title(
        "A. Parallel agents on a $1 cap (reserve = estimate)",
        fontsize=10.5,
        fontweight="bold",
        color=TEXT,
        loc="left",
        pad=22,
    )
    ax1.legend(
        handles=[
            Patch(facecolor=C_UNDER, label="Under cap"),
            Patch(facecolor=C_OVER, label="Overshoot (in-flight)"),
            Line2D([0], [0], color=TEXT, linestyle="--", linewidth=1.2, label=f"${cap:g} cap"),
        ],
        loc="upper left",
        bbox_to_anchor=(0.0, 1.09),
        ncol=3,
        frameon=False,
        fontsize=8.3,
        handlelength=1.4,
        columnspacing=1.0,
    )
    ax1.text(
        0.0,
        -0.25,
        f"Range: ${data['caps.estimate.min']}–${data['caps.estimate.max']} "
        f"(max +{data['caps.estimate.max_over']}).  "
        f"worst_case: 0% over ($0 on $1 cap; ${data['caps.r10.spend_2']} on $5 cap).",
        transform=ax1.transAxes,
        fontsize=8.2,
        color=MUTED,
        parse_math=False,
    )

    # Panel B: turn-2 cost on --resume by change (Haiku 4.5, tool search off)
    breakers = [
        ("No change (control)", _float(data, "cache.control.cost"), C_HIT, "hit"),
        ("System prompt / git commit", _float(data, "cache.system.cost"), C_HIT, "hit"),
        ("CLAUDE.md edited", _float(data, "cache.claude_md.cost"), C_HIT, "hit"),
        (
            "1 tool removed\n(NotebookEdit)",
            _float(data, "cache.tools.cost"),
            C_BREAK,
            "tools_changed",
        ),
        (
            "1 MCP server added\n(first trial, 37,880 tok)",
            _float(data, "cache.mcp.first.cost"),
            C_BIGBREAK,
            f"{data['cache.mcp.times_control']}x control",
        ),
    ]
    yb = list(range(len(breakers)))
    vals = [b[1] for b in breakers]
    bcolors = [b[2] for b in breakers]
    ax2.barh(yb, vals, height=0.56, color=bcolors, edgecolor=BG, linewidth=0.8)
    for y, (_name, val, col, note) in enumerate(breakers):
        ax2.text(
            val + 0.0022,
            y,
            f"${val:.4f}  ({note})",
            va="center",
            ha="left",
            fontsize=8.8,
            color=col if col != C_HIT else TEXT,
            fontweight="bold" if col == C_BIGBREAK else "normal",
            parse_math=False,
        )
    ax2.set_yticks(yb)
    ax2.set_yticklabels([b[0] for b in breakers], fontsize=9.0, color=TEXT)
    ax2.invert_yaxis()
    ax2.set_xlim(0, 0.132)
    ax2.set_xticks([0.0, 0.02, 0.04, 0.06, 0.08, 0.10, 0.12])
    ax2.xaxis.set_major_formatter(plt.FuncFormatter(lambda v, _: f"${v:.2f}"))
    ax2.grid(axis="x", color=GRID, linewidth=0.8)
    ax2.set_xlabel("Turn-2 cost on --resume (USD, Haiku 4.5)", fontsize=9.8, color=TEXT)
    ax2.set_title(
        "B. What breaks the prompt cache on turn 2",
        fontsize=10.5,
        fontweight="bold",
        color=TEXT,
        loc="left",
        pad=22,
    )
    ax2.text(
        0.0,
        -0.25,
        f"5m TTL expiry (Sonnet 4.6, 5m32s idle): ${data['cache.ttl.full.cost']} "
        f"({data['cache.ttl.full.times_hit']}x a full hit, {data['cache.ttl.full.written']} tok).",
        transform=ax2.transAxes,
        fontsize=8.2,
        color=MUTED,
        parse_math=False,
    )

    fig.suptitle(
        "Measured cap behavior under parallel load and prompt-cache break cost "
        "(Claude Code 2.1.296)",
        fontsize=11.8,
        fontweight="bold",
        color=TEXT,
        x=0.03,
        ha="left",
        y=0.97,
    )
    fig.text(
        0.03,
        0.018,
        "Source: measurements/2026-10-10/summary.json.  "
        "Panel A: 4–8 parallel claude -p agents sharing one session cap.  "
        "Panel B: 3 trials per change, Haiku 4.5.",
        fontsize=8.2,
        color=MUTED,
        parse_math=False,
    )
    fig.subplots_adjust(left=0.07, right=0.98, top=0.79, bottom=0.24, wspace=0.44)

    out = OUT_DIR / "caps-and-cache.png"
    fig.savefig(out, dpi=200, facecolor=BG)
    plt.close(fig)
    return out


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    data = json.loads(SUMMARY.read_text(encoding="utf-8"))
    for path in (make_prompt_overhead(data), make_caps_and_cache(data)):
        print(path.relative_to(ROOT))


if __name__ == "__main__":
    main()
