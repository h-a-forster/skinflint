"""Summarise the raw measurements in measurements/<date>/ as markdown tables (summary.md) and
the figures README.md and docs/results.md quote (summary.json, checked by tests/test_docs.py).

For the cache breakers it also replays skinflint's cache doctor on a copy of each trial's
ledger with the API diagnostics removed, so the local verdict can be compared with the API's.
That step needs the trial ledgers under $MEASURE_SCRATCH/cachebreak/.

    MEASURE_SCRATCH=... SKINFLINT_BIN=... python scripts/measure/analyse.py
"""

from __future__ import annotations

import json
import re
import shutil
import sqlite3
import statistics

from common import OUT, SCRATCH, cli_json, spent, write_json

# List prices on the measurement date, $/MTok: input, output, cache read, 5-minute cache write,
# 1-hour cache write. `list_prices` checks them against every ledger row before they are quoted.
LIST_PRICES = {
    "claude-haiku-4-5": (1.0, 5.0, 0.10, 1.25, 2.0),
    "claude-sonnet-4-6": (3.0, 15.0, 0.30, 3.75, 6.0),
    "claude-sonnet-5-5": (2.0, 10.0, 0.10, 2.5, 4.0),
    "claude-opus-5-5": (4.0, 20.0, 0.20, 5.0, 8.0),
}
HAIKU45_1H_WRITE = LIST_PRICES["claude-haiku-4-5"][4]  # cold cost of the overhead runs
# What skinflint's worst-case reservation assumed at the measured commit: the output tokens
# reserved when a request sets no `max_tokens` (or Claude Code's 128000), and the multiplier for
# an `inference_geo` the request leaves unset. OUTPUT_ALTERNATIVE is the per-model output limit
# Claude Code reports (`modelUsage.maxOutputTokens`), which the reservations rule out.
OUTPUT_RESERVED = 128_000
OUTPUT_ALTERNATIVE = 32_000
GEO_UNSET = 1.1
MODEL_NAMES = {"claude-opus-5-5": "Opus 5.5", "claude-sonnet-5-5": "Sonnet 5.5"}
ABORTED_GROUPS = {"r2-r4": ("r2", "r3", "r4"), "r5": ("r5",), "r10": ("r10",)}


def overhead() -> list[str]:
    lines = [
        "| Version | Model | MCP servers | Tool search | Prompt tokens | Built-in tools "
        "| MCP tools | System prompt | Cold cost |",
        "|---|---|---|---|---:|---:|---:|---:|---:|",
    ]
    cells = json.loads((OUT / "overhead.json").read_text())
    models = OUT / "overhead-models.json"
    if models.exists():
        cells += json.loads(models.read_text())
    seen = set()
    for c in cells:
        key = (c["version"], c["model"], c["mcp"], c["tool_search"])
        if key in seen:
            continue
        seen.add(key)
        p = (c["main_profile"] or {}).get("profile", {})
        groups = {g["group"]: g["tokens"] for g in p.get("groups", [])}
        mcp = sum(v for k, v in groups.items() if k.startswith("tools: mcp"))
        total = p.get("total_tokens", 0)
        reps = [
            (x["main_profile"] or {}).get("profile", {}).get("total_tokens")
            for x in cells
            if (x["version"], x["model"], x["mcp"], x["tool_search"]) == key
        ]
        spread = "" if len(set(reps)) == 1 else f" ({min(reps):,}-{max(reps):,})"
        cold = f"${total * HAIKU45_1H_WRITE / 1e6:.4f}" if c["model"] == "claude-haiku-4-5" else "-"
        ts = "on (`ENABLE_TOOL_SEARCH=true`)" if c["tool_search"] == "true" else "off (default)"
        lines.append(
            f"| {c['version']} | {c['model']} | {c['mcp']} | {ts} | {total:,}{spread} "
            f"| {groups.get('tools: built-in', 0):,} | {mcp:,} | "
            f"{groups.get('system prompt', 0):,} | {cold} |"
        )
    return lines


def capstress() -> list[str]:
    lines = [
        "| Round | Model | Reserve | Cap | Agents | Killed (aborted rows) | Blocked | Ledger total "
        "| Over cap | Completed agents: reported | ledger | Killed agents: ledger |",
        "|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for path in sorted(OUT.glob("capstress-r*.json"), key=lambda p: int(p.stem[11:])):
        d = json.loads(path.read_text())
        s = d["summary"]
        agents = d["agents"].values()
        done = [a for a in agents if a["result"]]
        killed = [a for a in agents if not a["result"]]
        rep = sum(float(a["result"].get("total_cost_usd") or 0) for a in done)
        led = sum(a["ledger_usd"] for a in done)
        kled = sum(a["ledger_usd"] for a in killed)
        aborted = sum(1 for r in d["ledger"] if r["state"] == "aborted")
        over = s["ledger_total_usd"] - s["cap_usd"]
        lines.append(
            f"| {s['round']} | {s['model'].removeprefix('claude-')} "
            f"| {s.get('reserve', 'estimate')} | ${s['cap_usd']:g} "
            f"| {s['agents']} | {len(killed)} ({aborted}) | {s['blocked_rows']} "
            f"| ${s['ledger_total_usd']:.4f} | {'+' if over > 0 else ''}{over / s['cap_usd']:.1%} "
            f"| ${rep:.4f} | ${led:.4f} | ${kled:.4f} |"
        )
    return lines


def aborted() -> list[str]:
    lines = [
        "| Round | Row | Model | Streamed chars | Output tokens (estimated) | Prompt tokens "
        "| Cost (estimated) |",
        "|---|---:|---|---:|---:|---:|---:|",
    ]
    for path in sorted(OUT.glob("capstress-r*.json"), key=lambda p: int(p.stem[11:])):
        d = json.loads(path.read_text())
        for r in d["ledger"]:
            if r["state"] != "aborted":
                continue
            chars = (r["error"] or "").split("estimated from ")[-1].split(" streamed")[0]
            prompt = r["input_tokens"] + r["cache_write_5m"] + r["cache_write_1h"] + r["cache_read"]
            lines.append(
                f"| {d['summary']['round']} | {r['id']} | {r['model']} | {chars} "
                f"| {r['output_tokens']:,} | {prompt:,} | ${r['cost_usd']:.4f} |"
            )
    return lines


def local_verdicts(cell: str, session: str) -> dict | None:
    """skinflint's own cache verdicts for a trial, with the API's diagnostics stripped."""
    src = SCRATCH / "cachebreak" / cell / "sf"
    if not (src / "skinflint.db").exists():
        return None
    dst = SCRATCH / "cachebreak-local" / cell
    shutil.rmtree(dst, ignore_errors=True)
    shutil.copytree(src, dst, ignore=shutil.ignore_patterns("serve.log", "config.toml"))
    con = sqlite3.connect(dst / "skinflint.db")
    con.execute("UPDATE requests SET cache_miss_reason = NULL, cache_missed_tokens = NULL")
    con.commit()
    con.close()
    out = cli_json(dst, "cache", "--session", session)
    return out if isinstance(out, dict) else None


def cachebreak() -> list[str]:
    trials = json.loads((OUT / "cachebreak.json").read_text())
    extra = OUT / "cachebreak-extra.json"
    if extra.exists():
        trials += json.loads(extra.read_text())
    local = {}
    for t in trials:
        sid = t["turn2"].get("session_id") or t["turn1"].get("session_id")
        local[t["cell"]] = local_verdicts(t["cell"], sid) if sid else None
    if any(local.values()):  # without the trial ledgers, keep the committed replay
        write_json("cachebreak-local.json", local)
    else:
        local = json.loads((OUT / "cachebreak-local.json").read_text())
    by: dict[str, list[dict]] = {}
    for t in trials:
        by.setdefault(t["breaker"], []).append(t)
    lines = [
        "| Breaker | Turn-2 cost (median) | Cache read on turn 2 | Tokens re-written | "
        "API reason | skinflint verdict (with API) | skinflint verdict (local only) |",
        "|---|---:|---:|---:|---|---|---|",
    ]
    for breaker, ts in by.items():
        costs, reads, writes, api, joint, alone = [], [], [], [], [], []
        for t in ts:
            # On --resume Claude Code reports the session's cumulative cost.
            costs.append(
                float(t["turn2"].get("total_cost_usd") or 0)
                - float(t["turn1"].get("total_cost_usd") or 0)
            )
            ev = (t["cache"] or {}).get("events", [])
            main = [e for e in ev if e["predecessor_id"] is not None] or ev[-1:]
            e = max(main, key=lambda e: e["prompt_tokens"]) if main else None
            if e:
                reads.append(e["cache_read"])
                writes.append(e["cache_write"])
                api.append(e["api_reason"] or "none")
                joint.append(f"{e['verdict']}: {e['cause']}" if e["cause"] else e["verdict"])
            lev = (local[t["cell"]] or {}).get("events", [])
            le = next((x for x in lev if e and x["record_id"] == e["record_id"]), None)
            if le:
                alone.append(f"{le['verdict']}: {le['cause']}" if le["cause"] else le["verdict"])

        def uniq(xs: list[str]) -> str:
            return "; ".join(
                f"{x} (x{xs.count(x)})" if xs.count(x) > 1 else x for x in dict.fromkeys(xs)
            )

        lines.append(
            f"| {breaker} | ${statistics.median(costs):.4f} "
            f"| {', '.join(f'{x:,}' for x in reads)} | {', '.join(f'{x:,}' for x in writes)} "
            f"| {uniq(api)} | {uniq(joint)} | {uniq(alone)} |"
        )
    return lines


def reconcile_pairs() -> dict[str, list[tuple[float, float]]]:
    """(Claude Code's total_cost_usd, ledger cost) per completed run, by experiment."""
    pairs: dict[str, list[tuple[float, float]]] = {"overhead": [], "agents": [], "cache": []}
    for name in ("overhead.json", "overhead-models.json"):
        for c in json.loads((OUT / name).read_text()):
            rep = c["claude_result"]["total_cost_usd"] or 0
            pairs["overhead"].append((rep, sum(r["cost_usd"] for r in c["ledger"])))
    for d in capstress_rounds():
        for a in d["agents"].values():
            if a["result"]:
                rep = float(a["result"]["total_cost_usd"] or 0)
                pairs["agents"].append((rep, a["ledger_usd"]))
    for name in ("cachebreak.json", "cachebreak-extra.json"):
        for t in json.loads((OUT / name).read_text()):
            # Cumulative on --resume: turn 2's figure covers the whole session.
            rep = t["turn2"]["total_cost_usd"] or 0
            pairs["cache"].append((rep, sum(r["cost_usd"] for r in t["ledger"])))
    return pairs


def reconcile() -> list[str]:
    """Claude Code's total_cost_usd against the ledger, per completed run."""
    pairs = [pair for group in reconcile_pairs().values() for pair in group]
    worst = max(abs(led - rep) for rep, led in pairs)
    return [
        f"- Runs compared: {len(pairs)}",
        f"- Claude Code total: ${sum(p[0] for p in pairs):.6f}",
        f"- Ledger total: ${sum(p[1] for p in pairs):.6f}",
        f"- Largest per-run difference: ${worst:.2e}",
    ]


def capstress_rounds() -> list[dict]:
    paths = sorted(OUT.glob("capstress-r*.json"), key=lambda p: int(p.stem[11:]))
    return [json.loads(p.read_text()) for p in paths]


def _prompt(cell: dict) -> int:
    return (cell["main_profile"] or {}).get("profile", {}).get("total_tokens", 0)


def numbers() -> dict[str, str]:
    """The figures README.md and docs/results.md quote, formatted as they quote them, from the
    committed files."""
    n: dict[str, str] = {}
    first: dict[tuple, dict] = {}
    for c in json.loads((OUT / "overhead.json").read_text()):
        first.setdefault((c["version"], c["mcp"], c["tool_search"]), c)
    direct = {
        (c["version"], c["mcp"], c["tool_search"]): c["prompt_tokens_reported"]
        for c in json.loads((OUT / "direct.json").read_text())
    }
    latest = "2.1.296"
    on, off = first[(latest, "none", "true")], first[(latest, "none", "default")]
    groups = {g["group"]: g["tokens"] for g in on["main_profile"]["profile"]["groups"]}
    n["overhead.on.prompt"] = f"{_prompt(on):,}"
    n["overhead.on.builtin"] = f"{groups['tools: built-in']:,}"
    n["overhead.off.prompt"] = f"{_prompt(off):,}"
    n["overhead.direct.prompt"] = f"{direct[(latest, 'none', 'default')]:,}"
    n["overhead.proxy_vs_direct"] = f"{_prompt(off) / direct[(latest, 'none', 'default')] - 1:.0%}"
    n["overhead.mcp.on"] = f"{_prompt(first[(latest, '4 servers', 'true')]) - _prompt(on):,}"
    n["overhead.mcp.off"] = f"{_prompt(first[(latest, '4 servers', 'default')]) - _prompt(off):,}"
    gaps = [
        direct[(v, m, "false")] - _prompt(first[(v, m, "default")])
        for (v, m, t) in first
        if t == "default"
    ]
    n["overhead.direct_gap.min"], n["overhead.direct_gap.max"] = f"{min(gaps):,}", f"{max(gaps):,}"

    rounds = [json.loads(p.read_text())["summary"] for p in OUT.glob("capstress-r*.json")]
    estimate = [s for s in rounds if s.get("reserve", "estimate") == "estimate"]
    spend = [s["ledger_total_usd"] for s in estimate]
    over = max(s["ledger_total_usd"] / s["cap_usd"] - 1 for s in estimate)
    caps = {s["cap_usd"] for s in estimate}
    if len(caps) != 1:
        raise ValueError(f"estimate rounds use several caps: {caps}")
    n["caps.estimate.rounds"] = str(len(estimate))
    n["caps.estimate.cap"] = f"{caps.pop():g}"
    n["caps.estimate.min"], n["caps.estimate.max"] = f"{min(spend):.4f}", f"{max(spend):.4f}"
    n["caps.estimate.min_2"], n["caps.estimate.max_2"] = f"{min(spend):.2f}", f"{max(spend):.2f}"
    n["caps.estimate.max_over"], n["caps.estimate.max_over_0"] = f"{over:.1%}", f"{over:.0%}"
    agents = [s["agents"] for s in estimate]
    n["caps.estimate.agents_min"], n["caps.estimate.agents_max"] = (
        str(min(agents)),
        str(max(agents)),
    )
    needs: dict[str, set[str]] = {}
    for path in OUT.glob("capstress-r*.json"):
        d = json.loads(path.read_text())
        if d["summary"].get("reserve") != "worst_case":
            continue
        for row in d["ledger"]:
            hit = re.search(r"this request needs up to \$([0-9]+\.[0-9]+)", row["error"] or "")
            if hit:
                needs.setdefault(d["summary"]["model"], set()).add(hit.group(1))
    for model, values in needs.items():
        usd = sorted(float(v) for v in values)
        n[f"caps.worst_case.{model}.min"] = f"{usd[0]:.2f}"
        n[f"caps.worst_case.{model}.max"] = f"{usd[-1]:.2f}"

    trials = json.loads((OUT / "cachebreak.json").read_text())
    extra = OUT / "cachebreak-extra.json"
    if extra.exists():
        trials += json.loads(extra.read_text())

    def turn2(t: dict) -> float:
        return float(t["turn2"].get("total_cost_usd") or 0) - float(
            t["turn1"].get("total_cost_usd") or 0
        )

    control = statistics.median(turn2(t) for t in trials if t["breaker"] == "control")
    mcp = min((t for t in trials if t["breaker"] == "mcp"), key=lambda t: t["repeat"])
    events = (mcp["cache"] or {}).get("events", [])
    n["cache.mcp.rewritten"] = f"{max(e['cache_write'] for e in events):,}"
    n["cache.mcp.times_control"] = f"{turn2(mcp) / control:.0f}"

    for line in reconcile():
        key, _, value = line.removeprefix("- ").partition(": ")
        n[f"ledger.{key.lower().replace(' ', '_')}"] = value
    more = (
        list_prices(),
        overhead_numbers(),
        caps_numbers(needs),
        cache_numbers(trials, turn2),
        ledger_numbers(),
    )
    for figures in more:
        clash = n.keys() & figures.keys()
        if clash:
            raise ValueError(f"figures defined twice: {sorted(clash)}")
        n.update(figures)
    return n


def span(values: list, fmt: str = "{:,}") -> str:
    """One formatted value, or `low-high` when the runs differ."""
    low, high = fmt.format(min(values)), fmt.format(max(values))
    return low if low == high else f"{low}-{high}"


def turn2_event(trial: dict) -> dict:
    """The cache doctor's event for a trial's turn-2 request."""
    ev = trial["cache"]["events"]
    main = [e for e in ev if e["predecessor_id"] is not None] or ev[-1:]
    return max(main, key=lambda e: e["prompt_tokens"])


def list_prices() -> dict[str, str]:
    """The rates in LIST_PRICES that priced tokens in the ledgers, checked against every row."""
    rows: list[dict] = []
    for name in ("overhead", "overhead-models", "cachebreak", "cachebreak-extra"):
        for run in json.loads((OUT / f"{name}.json").read_text()):
            rows += run["ledger"]
    for d in capstress_rounds():
        rows += d["ledger"]
    kinds = ("input", "output", "cache_read", "cache_write_5m", "cache_write_1h")
    n: dict[str, str] = {}
    for r in rows:
        model = re.sub(r"-\d{8}$", "", r["model"])
        if model not in LIST_PRICES:
            continue
        tokens = [r["input_tokens"], r["output_tokens"], r["cache_read"]]
        tokens += [r["cache_write_5m"], r["cache_write_1h"]]
        cost = sum(t * p for t, p in zip(tokens, LIST_PRICES[model], strict=True)) / 1e6
        if abs(cost - r["cost_usd"]) > 5e-10:
            raise ValueError(f"{model}: row costs ${r['cost_usd']}, list prices give ${cost}")
        for kind, count, price in zip(kinds, tokens, LIST_PRICES[model], strict=True):
            if count:
                n[f"price.{model.removeprefix('claude-')}.{kind}"] = f"{price:g}"
    return n


def overhead_numbers() -> dict[str, str]:
    """Section 6 of docs/results.md: prompt sizes by version, MCP servers and tool search."""
    n: dict[str, str] = {}
    cells = json.loads((OUT / "overhead.json").read_text())
    cells += json.loads((OUT / "overhead-models.json").read_text())
    runs: dict[tuple, list[int]] = {}
    groups: dict[tuple, dict[str, int]] = {}
    for c in cells:
        key = (c["version"], c["model"], c["mcp"], c["tool_search"])
        runs.setdefault(key, []).append(_prompt(c))
        profile = c["main_profile"]["profile"]["groups"]
        groups.setdefault(key, {g["group"]: g["tokens"] for g in profile})
    direct = {
        (c["version"], c["mcp"], c["tool_search"]): c["prompt_tokens_reported"]
        for c in json.loads((OUT / "direct.json").read_text())
    }
    haiku = "claude-haiku-4-5"
    versions = sorted({version for version, model, _, _ in runs if model == haiku})
    servers = {"none": "none", "4 servers": "mcp"}
    for version in versions:
        for mcp, tag in servers.items():
            off, on = runs[(version, haiku, mcp, "default")], runs[(version, haiku, mcp, "true")]
            unproxied = direct[(version, mcp, "default")]
            key = f"overhead.{version}.{tag}"
            n[f"{key}.direct"] = f"{unproxied:,}"
            n[f"{key}.direct_smaller"] = f"{1 - unproxied / off[0]:.0%}"
            n[f"{key}.off"], n[f"{key}.on"] = span(off), span(on)
            n[f"{key}.off_low"], n[f"{key}.off_high"] = f"{min(off):,}", f"{max(off):,}"
            # Costs and gaps are for the first run of a cell, as in summary.md.
            n[f"{key}.off_cold"] = f"{off[0] * HAIKU45_1H_WRITE / 1e6:.4f}"
            n[f"{key}.on_cold"] = f"{on[0] * HAIKU45_1H_WRITE / 1e6:.4f}"
            n[f"{key}.gap"] = f"{direct[(version, mcp, 'false')] - off[0]:,}"
    forced_off = [tokens for (_, _, search), tokens in direct.items() if search == "false"]
    n["overhead.direct_off.min"] = f"{min(forced_off):,}"
    n["overhead.direct_off.max"] = f"{max(forced_off):,}"

    latest = versions[-1]
    for search, state in (("default", "off"), ("true", "on")):
        for mcp, tag in servers.items():
            g = groups[(latest, haiku, mcp, search)]
            mcp_tools = sum(v for k, v in g.items() if k.startswith("tools: mcp"))
            key = f"overhead.split.{state}.{tag}"
            n[f"{key}.builtin"] = f"{g['tools: built-in']:,}"
            n[f"{key}.mcp_tools"] = f"{mcp_tools:,}"
            n[f"{key}.system"] = f"{g['system prompt']:,}"
            n[f"{key}.skills"] = f"{g['context: skills']:,}"
            n[f"{key}.deferred"] = f"{g.get('context: deferred tools', 0):,}"
            n[f"{key}.mcp_instructions"] = f"{g.get('context: mcp instructions', 0):,}"
            n[f"{key}.prompt"] = f"{runs[(latest, haiku, mcp, search)][0]:,}"
        old, new = (
            runs[(versions[0], haiku, "none", search)][0],
            runs[(latest, haiku, "none", search)][0],
        )
        n[f"overhead.growth.{state}"] = f"{new - old:,}"
        n[f"overhead.growth.{state}_pct"] = f"{new / old - 1:.1%}"
    for (_, model, mcp, search), tokens in runs.items():
        if model != haiku:
            state = "off" if search == "default" else "on"
            n[f"overhead.{model.removeprefix('claude-')}.{servers[mcp]}.{state}"] = span(tokens)
    return n


def caps_numbers(needs: dict[str, set[str]]) -> dict[str, str]:
    """Section 7 of docs/results.md: each round, the worst-case arithmetic, killed clients."""
    n: dict[str, str] = {}
    rounds = {d["summary"]["round"]: d for d in capstress_rounds()}
    over_usd, under, missed, request_costs = [], [], [], []
    aborted: dict[str, list[dict]] = {}
    killed_total = 0
    for name, d in rounds.items():
        s = d["summary"]
        key = f"caps.{name}"
        agents = list(d["agents"].values())
        killed = sum(1 for a in agents if a["killed"])
        killed_total += killed
        spend, cap = s["ledger_total_usd"], s["cap_usd"]
        reported = sum(float(a["result"].get("total_cost_usd") or 0) for a in agents if a["result"])
        n[f"{key}.model"] = MODEL_NAMES[s["model"]]
        n[f"{key}.reserve"] = s.get("reserve", "estimate")
        n[f"{key}.cap"] = f"{cap:g}"
        n[f"{key}.agents"] = str(s["agents"])
        n[f"{key}.killed"] = str(killed)
        n[f"{key}.refused"] = str(s["blocked_rows"])
        n[f"{key}.spend"] = f"{spend:.4f}" if spend else "0"
        n[f"{key}.spend_2"] = f"{spend:.2f}"
        n[f"{key}.against_cap"] = f"{spend / cap - 1:+.1%}"
        n[f"{key}.reported"] = f"{reported:.4f}"
        if killed:
            missed.append(1 - reported / spend)
        if s.get("reserve", "estimate") == "estimate" and spend > cap:
            over_usd.append(spend - cap)
        elif s.get("reserve", "estimate") == "estimate":
            under.append(1 - spend / cap)
        request_costs += [r["cost_usd"] for r in d["ledger"] if r["state"] == "ok"]
        aborted[name] = [r for r in d["ledger"] if r["state"] == "aborted"]
    n["caps.estimate.max_over_usd"] = f"{max(over_usd):.4f}"
    n["caps.estimate.under_min"] = f"{min(under) * 100:.0f}"
    n["caps.estimate.under_max"] = f"{max(under) * 100:.0f}"
    n["caps.request_cost.min"] = f"{min(request_costs):.2f}"
    n["caps.request_cost.max"] = f"{max(request_costs):.2f}"
    n["caps.killed.total"] = str(killed_total)
    n["caps.killed.missed_min"] = f"{min(missed) * 100:.0f}"
    n["caps.killed.missed_max"] = f"{max(missed) * 100:.0f}"

    # r1: every agent's first request was admitted before any had been billed.
    rows = {r["id"]: r for r in rounds["r1"]["ledger"]}
    firsts = [rows[a["ledger_rows"][0]] for a in rounds["r1"]["agents"].values()]
    first = {(r["cache_write_1h"], r["cost_usd"]) for r in firsts}
    if len(first) != 1:
        raise ValueError(f"r1's first requests differ: {first}")
    written, cost = first.pop()
    n["caps.r1.first.cache_write"], n["caps.r1.first.cost"] = f"{written:,}", f"{cost:.4f}"

    # What a reservation leaves for the prompt once OUTPUT_RESERVED output tokens are held.
    n["caps.worst_case.output_tokens"] = f"{OUTPUT_RESERVED:,}"
    n["caps.worst_case.alternative_output_tokens"] = f"{OUTPUT_ALTERNATIVE:,}"
    n["caps.worst_case.geo_unset"] = f"{GEO_UNSET:g}"
    for model, values in needs.items():
        _, output, _, _, write_1h = LIST_PRICES[model]
        key = f"caps.worst_case.{model}"
        need = min(float(v) for v in values)
        held = OUTPUT_RESERVED * output * GEO_UNSET / 1e6
        alternative = OUTPUT_ALTERNATIVE * output * GEO_UNSET / 1e6
        prompt_rate = write_1h * GEO_UNSET / 1e3  # $ per 1,000 tokens
        n[f"{key}.output_rate"] = f"{output * GEO_UNSET:g}"
        n[f"{key}.output_cost"] = f"{held:g}"
        n[f"{key}.prompt_left"] = f"{need - held:.2f}"
        n[f"{key}.prompt_k"] = f"{(need - held) / prompt_rate:.0f}k"
        n[f"{key}.alternative_prompt_k"] = f"{(need - alternative) / prompt_rate:.0f}k"

    # r10: the first refusal counted the reservations of requests still in flight.
    ledger = rounds["r10"]["ledger"]
    refusal = next(r for r in ledger if r["state"] == "blocked")
    used = re.search(r"\$([0-9.]+) of \$([0-9.]+) used", refusal["error"])
    billed = [
        r for r in ledger if r["duration_ms"] and r["ts"] + r["duration_ms"] / 1e3 < refusal["ts"]
    ]
    n["caps.r10.refusal.used"], n["caps.r10.refusal.cap"] = used.group(1), used.group(2)
    n["caps.r10.refusal.spent"] = f"{sum(r['cost_usd'] for r in billed):g}"

    grouped = {name for names in ABORTED_GROUPS.values() for name in names}
    if any(cut and name not in grouped for name, cut in aborted.items()):
        raise ValueError("an aborted row is in no group of ABORTED_GROUPS")
    for label, names in ABORTED_GROUPS.items():
        cut = [r for name in names for r in aborted[name]]
        streamed = [re.search(r"from ([0-9,]+) streamed", r["error"]).group(1) for r in cut]
        tokens = [r["output_tokens"] for r in cut]
        key = f"caps.aborted.{label}"
        n[f"{key}.rows"] = str(len(cut))
        n[f"{key}.chars"] = span([int(chars.replace(",", "")) for chars in streamed])
        n[f"{key}.tokens"] = span(tokens)
        n[f"{key}.tokens_min"], n[f"{key}.tokens_max"] = f"{min(tokens):,}", f"{max(tokens):,}"
        n[f"{key}.cost"] = span([r["cost_usd"] for r in cut], "{:.4f}")
    # r5: completed requests at the step where two streams were cut off (same cached prefix).
    step = {r["cache_read"] for r in aborted["r5"]}
    if len(step) != 1:
        raise ValueError(f"r5's cut-off streams are at different steps: {step}")
    same = [
        r["output_tokens"]
        for r in rounds["r5"]["ledger"]
        if r["state"] == "ok" and r["cache_read"] in step
    ]
    *most, last = (f"{tokens:,}" for tokens in sorted(same))
    n["caps.r5.same_step.output"] = f"{', '.join(most)} and {last}"
    return n


def cache_numbers(trials: list[dict], turn2) -> dict[str, str]:
    """Section 8 of docs/results.md: what each change before turn 2 cost, read and wrote."""
    n: dict[str, str] = {}
    by: dict[str, list[dict]] = {}
    for t in sorted(trials, key=lambda t: t["repeat"]):
        by.setdefault(t["breaker"], []).append(t)
    shared = {t["cache"]["events"][0]["cache_read"] for t in trials} - {0}
    if len(shared) != 1:
        raise ValueError(f"turn 1 read several prefixes from cache: {shared}")
    n["cache.shared_prefix"] = f"{shared.pop():,}"

    def figures(key: str, ts: list[dict]) -> None:
        events = [turn2_event(t) for t in ts]
        n[f"{key}.cost"] = f"{statistics.median(turn2(t) for t in ts):.4f}"
        n[f"{key}.read"] = span([e["cache_read"] for e in events])
        n[f"{key}.written"] = span([e["cache_write"] for e in events])

    for breaker, ts in by.items():
        figures(f"cache.{breaker}", ts)
    # A second session with the same change reads what the first one wrote.
    for breaker in ("mcp", "model"):
        figures(f"cache.{breaker}.first", by[breaker][:1])
        figures(f"cache.{breaker}.after", by[breaker][1:])
    after = [turn2_event(t)["cache_write"] / 1e3 for t in by["mcp"][1:]]
    n["cache.mcp.after.written_k"] = span(after, "{:.1f}k")
    n["cache.mcp.more"] = re.search(r"\+(\d+) more", turn2_event(by["mcp"][0])["cause"]).group(1)

    # The TTL trial that read nothing, and what the same request costs when it reads it all.
    full = [t for t in by["ttl"] if turn2_event(t)["cache_read"] == 0]
    if len(full) != 1:
        raise ValueError(f"{len(full)} TTL trials read nothing from cache")
    figures("cache.ttl.full", full)
    figures("cache.ttl.partial", [t for t in by["ttl"] if t is not full[0]])
    event = turn2_event(full[0])
    row = next(r for r in full[0]["ledger"] if r["id"] == event["record_id"])
    _, _, read, write_5m, write_1h = LIST_PRICES[re.sub(r"-\d{8}$", "", row["model"])]
    saved = row["cache_write_5m"] * (write_5m - read) + row["cache_write_1h"] * (write_1h - read)
    hit = row["cost_usd"] - saved / 1e6
    n["cache.ttl.full.hit_cost"] = f"{hit:.3f}"
    n["cache.ttl.full.times_hit"] = f"{row['cost_usd'] / hit:.0f}"

    # CLAUDE.md content appended after the cached prefix, to the nearest 5 tokens.
    control = [turn2_event(t)["cache_write"] for t in by["control"]]
    edited = [turn2_event(t)["cache_write"] for t in by["claude_md"]]
    n["cache.claude_md.extra_low"] = str(5 * round((min(edited) - max(control)) / 5))
    n["cache.claude_md.extra_high"] = str(5 * round((max(edited) - min(control)) / 5))

    # Trials where the API named a reason, and skinflint's verdict without the API's diagnostics.
    local = json.loads((OUT / "cachebreak-local.json").read_text())
    alone = []
    for t in trials:
        event = turn2_event(t)
        if event["api_reason"]:
            replay = (local[t["cell"]] or {}).get("events", [])
            alone += [e["verdict"] for e in replay if e["record_id"] == event["record_id"]]
    n["cache.api_reason.trials"] = str(len(alone))
    n["cache.api_reason.named_locally"] = str(alone.count("prefix_changed"))
    n["cache.api_reason.hit_locally"] = str(alone.count("hit"))
    return n


def ledger_numbers() -> dict[str, str]:
    """Section 9 of docs/results.md: runs compared, and what the measurements cost."""
    n: dict[str, str] = {}
    pairs = reconcile_pairs()
    for experiment, runs in pairs.items():
        n[f"ledger.runs.{experiment}"] = str(len(runs))
    worst = max(abs(led - rep) for runs in pairs.values() for rep, led in runs)
    n["ledger.largest_difference"] = f"{worst:.0e}"
    # spend.jsonl charges Claude Code's cumulative total_cost_usd for turn 2 of a resumed
    # session, on top of turn 1's own charge.
    resumed = []
    for name in ("cachebreak.json", "cachebreak-extra.json", "cachebreak-smoke.json"):
        resumed += json.loads((OUT / name).read_text())
    twice = sum(float(t["turn1"].get("total_cost_usd") or 0) for t in resumed)
    n["spend.recorded"] = f"{spent():.2f}"
    n["spend.resumed.trials"] = str(len(resumed))
    n["spend.resumed.turn1"] = f"{twice:.2f}"
    n["spend.net"] = f"{spent() - twice:.2f}"
    return n


def main() -> None:
    parts = [
        f"# Measurements {OUT.name}",
        "",
        f"Nested spend recorded: ${spent():.4f} (counts turn 1 of resumed sessions twice)",
        "",
    ]
    parts += ["## Ledger against Claude Code's total_cost_usd", "", *reconcile(), ""]
    parts += ["## Fixed context overhead", "", *overhead(), ""]
    parts += ["## Cap stress (shared session cap)", "", *capstress(), ""]
    parts += ["## Streams cut off by a killed client", "", *aborted(), ""]
    if (OUT / "cachebreak.json").exists():
        parts += ["## Cache breakers", "", *cachebreak(), ""]
    (OUT / "summary.md").write_text("\n".join(parts), newline="\n")
    text = json.dumps(numbers(), indent=1, sort_keys=True) + "\n"
    (OUT / "summary.json").write_text(text, newline="\n")
    print("\n".join(parts))


if __name__ == "__main__":
    main()
