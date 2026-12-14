"""Every number in README.md, CITATION.cff and the measured sections of docs/results.md comes
from the measurements or the price table.

`scripts/measure/analyse.py` rebuilds `measurements/<date>/summary.json` from the committed raw
files, offline; CI runs it and fails on any diff. Bounds that follow from configuration (the
default output reservation times a list price) are computed here from `prices.toml`. A claim
is a fragment of a document with `{key}` placeholders; anything else with a digit is listed as
fixed. Sections 1-5 of docs/results.md (and their Setup table) have no committed raw data, say
so, and are left out by section.
"""

import json
import re
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest
from docnumbers import check

from skinflint.budget import DEFAULT_MAX_OUTPUT

ROOT = Path(__file__).resolve().parents[1]
MEASURED = ROOT / "measurements" / "2026-10-10" / "summary.json"
PRICES = ROOT / "src" / "skinflint" / "data" / "prices.toml"


def values() -> dict[str, str]:
    out = json.loads(MEASURED.read_text(encoding="utf-8"))
    models = tomllib.loads(PRICES.read_text(encoding="utf-8"))["anthropic"]["models"]
    opus, sonnet = models["claude-opus-5-5"], models["claude-sonnet-5-5"]
    out["bound.output_tokens"] = f"{DEFAULT_MAX_OUTPUT:,}"
    out["bound.opus"] = f"{DEFAULT_MAX_OUTPUT * opus['output'] / 1e6:.2f}"
    out["bound.opus_fast"] = f"{DEFAULT_MAX_OUTPUT * opus['fast']['output'] / 1e6:.2f}"
    out["bound.sonnet"] = f"{DEFAULT_MAX_OUTPUT * sonnet['output'] / 1e6:.2f}"
    return out


README = [
    "by up to {caps.estimate.max_over_0} in",
    "sends {overhead.on.prompt} prompt tokens with tool search on, {overhead.on.builtin} of them "
    "built-in tool definitions",
    "sends {overhead.off.prompt} tokens instead of {overhead.direct.prompt} "
    "(+{overhead.proxy_vs_direct})",
    "spend ended between ${caps.estimate.min} and ${caps.estimate.max} on a "
    "${caps.estimate.cap} cap (up to {caps.estimate.max_over} over)",
    "reserved ${caps.worst_case.claude-sonnet-5-5.min} for a first Sonnet 5.5 request "
    "(${caps.worst_case.claude-sonnet-5-5.max} later in a session) and "
    "${caps.worst_case.claude-opus-5-5.min} for a first Opus 5.5 request",
    "re-wrote {cache.mcp.rewritten} tokens and made turn 2 cost {cache.mcp.times_control} times "
    "the control",
    "Across {ledger.runs_compared} runs the totals were identical, {ledger.ledger_total} each",
    "Four servers cost {overhead.mcp.on} tokens with tool search on and {overhead.mcp.off} with "
    "it off",
    "It reserves {bound.output_tokens} output tokens when a request sets no `max_tokens`",
    "{caps.estimate.agents_min}-{caps.estimate.agents_max} agents, one task",
    "By {overhead.direct_gap.min}-{overhead.direct_gap.max} tokens",
    "up to ${bound.opus} per in-flight Claude Code request on Claude Opus 5.5 with "
    "{bound.output_tokens} output tokens (${bound.opus_fast} in fast mode, ${bound.sonnet} on "
    "Sonnet 5.5)",
    "Measured with {caps.estimate.agents_min}-{caps.estimate.agents_max} parallel Claude Code "
    "agents on a ${caps.estimate.cap} cap, spend ended between ${caps.estimate.min_2} and "
    "${caps.estimate.max_2}",
    "${caps.worst_case.claude-sonnet-5-5.min} for a first Claude Code request on Sonnet 5.5 (up "
    "to ${caps.worst_case.claude-sonnet-5-5.max} later in a session), "
    "${caps.worst_case.claude-opus-5-5.min} on Opus 5.5",
]

HEADING = re.compile(r"^## (.+)$", re.MULTILINE)
NO_RAW_DATA = re.compile(r"Setup$|[1-5]\. ")


def with_raw_data(text: str) -> str:
    """docs/results.md without the sections whose raw data is not committed."""
    intro, *sections = HEADING.split(text)
    kept = [intro]
    for title, body in zip(sections[::2], sections[1::2], strict=True):
        if not NO_RAW_DATA.match(title):
            kept.append(f"## {title}{body}")
    return "".join(kept)


def results_claims() -> list[str]:
    opus, sonnet = "caps.worst_case.claude-opus-5-5", "caps.worst_case.claude-sonnet-5-5"
    claims = [
        # Correction at the top, and section 6.
        "about {overhead.2.1.287.none.direct_smaller} smaller: {overhead.2.1.287.none.direct} "
        "prompt tokens on Claude Code 2.1.287, against {overhead.2.1.287.none.off_low} and "
        "{overhead.2.1.287.none.off_high} (two runs)",
        "except 2.1.287 without MCP ({overhead.2.1.287.none.off}; the cold cost is for the "
        "{overhead.2.1.287.none.off_low} run)",
        "the 1-hour cache at Haiku 4.5's ${price.haiku-4-5.cache_write_1h}/MTok",
        "sent {overhead.direct_off.min} to {overhead.direct_off.max} tokens",
        "but {overhead.direct_gap.min}-{overhead.direct_gap.max} tokens higher: "
        "{overhead.2.1.250.none.gap} on 2.1.250, {overhead.2.1.296.none.gap} on 2.1.296 and on "
        "2.1.287 with MCP, and {overhead.2.1.287.none.gap} on 2.1.287 without MCP (against the "
        "{overhead.2.1.287.none.off_low} run)",
        "Haiku 5.5 {overhead.haiku-5-5.none.off} / {overhead.haiku-5-5.none.on} tokens, Sonnet "
        "5.5 {overhead.sonnet-5-5.none.off} / {overhead.sonnet-5-5.none.on}. With four MCP "
        "servers: Haiku 5.5 {overhead.haiku-5-5.mcp.off} / {overhead.haiku-5-5.mcp.on}, Sonnet "
        "5.5 {overhead.sonnet-5-5.mcp.off} / {overhead.sonnet-5-5.mcp.on}",
        "is {overhead.proxy_vs_direct} larger than direct ({overhead.off.prompt} against "
        "{overhead.direct.prompt} tokens on 2.1.296)",
        "four MCP servers cost {overhead.mcp.on} tokens per request: their tools are deferred "
        "and only their names (the list of deferred tools grows from "
        "{overhead.split.on.none.deferred} to {overhead.split.on.mcp.deferred} tokens) and the "
        "servers' instructions ({overhead.split.on.mcp.mcp_instructions}) are sent. With it off "
        "they cost {overhead.mcp.off}, of which {overhead.split.off.mcp.mcp_tools} are tool "
        "definitions",
        "the default prompt grew by {overhead.growth.off} tokens ({overhead.growth.off_pct}) "
        "with tool search off and by {overhead.growth.on} ({overhead.growth.on_pct}) with it on",
        "{overhead.off.prompt} tokens on Haiku 4.5, {overhead.haiku-5-5.none.off} on Haiku 5.5, "
        "{overhead.sonnet-5-5.none.off} on Sonnet 5.5",
        # Section 7.
        "spend ended between ${caps.estimate.min} and ${caps.estimate.max} against the "
        "${caps.estimate.cap} cap; three rounds went over, by at most "
        "${caps.estimate.max_over_usd} ({caps.estimate.max_over})",
        "the uncached input rate (${price.opus-5-5.input}/MTok on Opus 5.5), but each wrote "
        "{caps.r1.first.cache_write} tokens to the 1-hour cache at "
        "${price.opus-5-5.cache_write_1h}/MTok and cost ${caps.r1.first.cost}",
        "the documented bound (${bound.opus} per in-flight Opus 5.5 request: "
        "{bound.output_tokens} output tokens at ${price.opus-5-5.output}/MTok",
        "a few hundred output tokens, not {bound.output_tokens}",
        "four rounds ended {caps.estimate.under_min}-{caps.estimate.under_max}% under the cap",
        "It reserved ${" + sonnet + ".min} for a first Claude Code request on Sonnet 5.5 (up to "
        "${" + sonnet + ".max} for a later one in r10, as the prompt grew) and ${" + opus + ".min} "
        "on Opus 5.5, against an actual ${caps.request_cost.min}-{caps.request_cost.max} per "
        "request. A ${caps.r7.cap} cap therefore refused every first request",
        "With a ${caps.r10.cap} cap, three requests filled the cap",
        "the round spent ${caps.r10.spend_2}",
        "The reservations only fit {caps.worst_case.output_tokens} output tokens",
        "An unset `inference_geo` is priced at {caps.worst_case.geo_unset}x. On Opus 5.5, "
        "{caps.worst_case.output_tokens} tokens at ${" + opus + ".output_rate}/MTok is "
        "${" + opus + ".output_cost}, which leaves ${" + opus + ".prompt_left} for a prompt of "
        "about {" + opus + ".prompt_k} tokens at the 1-hour cache-write rate "
        "(${price.opus-5-5.cache_write_1h}/MTok x {caps.worst_case.geo_unset}). On Sonnet 5.5, "
        "{caps.worst_case.output_tokens} at ${" + sonnet + ".output_rate}/MTok is "
        "${" + sonnet + ".output_cost}, which leaves ${" + sonnet + ".prompt_left} for about "
        "{" + sonnet + ".prompt_k} tokens. With {caps.worst_case.alternative_output_tokens} "
        "output tokens the prompt bound would have to be about {" + opus + ".alternative_prompt_k} "
        "tokens on Opus 5.5 ({" + sonnet + ".alternative_prompt_k} on Sonnet 5.5)",
        '"${caps.r10.refusal.used} of ${caps.r10.refusal.cap} used this session" was '
        "${caps.r10.refusal.spent} spent plus ${caps.r10.refusal.used} reserved",
        "{caps.killed.total} agents were killed mid-stream",
        "missed {caps.killed.missed_min}-{caps.killed.missed_max}% of the round's spend; the "
        "ledger kept it (for example r5: ${caps.r5.reported} reported, ${caps.r5.spend} in the "
        "ledger)",
        "in r5 (the same cached prefix) had {caps.r5.same_step.output} output tokens; the two "
        "cut-off ones were estimated at {caps.aborted.r5.tokens_min} and "
        "{caps.aborted.r5.tokens_max}",
        # Section 8.
        "the tool-definition prefix ({cache.shared_prefix} tokens)",
        "| none (control) | ${cache.control.cost} | {cache.control.read} / "
        "{cache.control.written} |",
        "| one tool removed (`--disallowedTools NotebookEdit`) | ${cache.tools.cost} | "
        "{cache.tools.read} / {cache.tools.written} |",
        "| one MCP server added (`--mcp-config`, memory) | ${cache.mcp.first.cost} first, "
        "${cache.mcp.after.cost} after | {cache.mcp.first.read} / {cache.mcp.first.written}, "
        "then {cache.mcp.after.read} / {cache.mcp.after.written} |",
        "+{cache.mcp.more} more added",
        "| model switched to Haiku 5.5 | ${cache.model.first.cost} first, "
        "${cache.model.after.cost} after | {cache.model.first.read} / "
        "{cache.model.first.written}, then {cache.model.after.read} / "
        "{cache.model.after.written} |",
        "(Sonnet 4.6) | ${cache.ttl.full.cost} | {cache.ttl.full.read} / "
        "{cache.ttl.full.written} |",
        "| `CLAUDE.md` edited | ${cache.claude_md.cost} | {cache.claude_md.read} / "
        "{cache.claude_md.written} |",
        "| `--append-system-prompt` changed | ${cache.system.cost} | {cache.system.read} / "
        "{cache.system.written} |",
        "| `--system-prompt` replaced | ${cache.system_full.cost} | {cache.system_full.read} / "
        "{cache.system_full.written} |",
        "| new git commit in the working directory | ${cache.git.cost} | {cache.git.read} / "
        "{cache.git.written} |",
        "re-wrote {cache.mcp.rewritten} tokens and made turn 2 cost {cache.mcp.times_control} "
        "times the control",
        "re-wrote the whole prefix ({cache.ttl.full.written} tokens). Turn 2 cost "
        "${cache.ttl.full.cost}, about {cache.ttl.full.times_hit} times a full hit at Sonnet 4.6 "
        "prices (computed, ${cache.ttl.full.hit_cost})",
        "so {cache.ttl.partial.read} tokens were read after all",
        "(about {cache.claude_md.extra_low}-{cache.claude_md.extra_high} tokens: turn 2 wrote "
        "{cache.claude_md.written} tokens against the control's {cache.control.written})",
        "The API gave a reason in {cache.api_reason.trials} trials, all `tools_changed`. "
        "skinflint's local verdict named the same change in {cache.api_reason.named_locally}. In "
        "the other {cache.api_reason.hit_locally} (MCP, second and third trial) it said `hit`, "
        "because {cache.mcp.after.read} tokens were read from the first trial's cache; "
        "{cache.mcp.after.written_k} tokens were still re-written",
        # Section 9.
        "({ledger.runs_compared} runs: {ledger.runs.overhead} overhead, {ledger.runs.agents} "
        "agents, {ledger.runs.cache} cache trials)",
        "The totals were identical: {ledger.ledger_total} each; the largest difference for one "
        "run was {ledger.largest_difference} dollars",
        "about ${spend.net} API-equivalent",
        "`spend.jsonl` records ${spend.recorded}",
        "the turn-1 costs of the {spend.resumed.trials} trials in `cachebreak.json`, "
        "`cachebreak-extra.json` and `cachebreak-smoke.json` (${spend.resumed.turn1})",
    ]
    for version in ("2.1.250", "2.1.287", "2.1.296"):
        for servers, tag in (("none", "none"), ("4 servers", "mcp")):
            k = f"overhead.{version}.{tag}"
            claims.append(
                f"| {version} | {servers} | {{{k}.direct}} | {{{k}.off}} | {{{k}.on}} "
                f"| ${{{k}.off_cold}} / ${{{k}.on_cold}} |"
            )
    for search in ("off", "on"):
        for servers, tag in (("no MCP", "none"), ("4 servers", "mcp")):
            k = f"overhead.split.{search}.{tag}"
            claims.append(
                f"| tool search {search}, {servers} | {{{k}.builtin}} | {{{k}.mcp_tools}} "
                f"| {{{k}.system}} | {{{k}.skills}} | {{{k}.prompt}} |"
            )
    for number in range(1, 11):
        k = f"caps.r{number}"
        claims.append(
            f"| r{number} | {{{k}.model}} | {{{k}.reserve}} | ${{{k}.cap}} | {{{k}.agents}} "
            f"| {{{k}.killed}} | {{{k}.refused}} | ${{{k}.spend}} | {{{k}.against_cap}} |"
        )
    for rounds, model in (("r2-r4", "Opus 5.5"), ("r5", "Opus 5.5"), ("r10", "Sonnet 5.5")):
        k = f"caps.aborted.{rounds}"
        claims.append(
            f"| {rounds} ({model}) | {{{k}.rows}} | {{{k}.chars}} | {{{k}.tokens}} "
            f"| ${{{k}.cost}} |"
        )
    return claims


RESULTS_FIXED = [
    "sections 1-5",
    "Sections 1-5",
    "sections 1-3",
    "sections 6-8",
    "sections 6-9",
    "Sections 6-9",
    "section 6",
    "## 6.",
    "## 7.",
    "## 8.",
    "## 9.",
    "Python 3.13",
    "Haiku 4.5",
    "Haiku 5.5",
    "Sonnet 4.6",
    "Sonnet 5.5",
    "Opus 5.5",
    "4 servers",
    "turn 1",
    "turn 2",
    "Turn 2",
    # Parameters of scripts/measure/capstress.py and common.py, and an HTTP status.
    "21 Python files",
    "about 40 turns",
    "10-40 content deltas",
    "`max_tokens = 128000`",
    "the 402",
    "default $28",
]


FIXED = {
    "README.md": [
        "Python 3.11+",
        "127.0.0.1:4100",
        "Claude Code 2.1.296 and earlier",
        "Sonnet 5.5",
        "Opus 5.5",
        "Python 3.14",
        "HTTP 402 / 429",
        "(5m and 1h)",
        "section 6",
        "section 7",
        "section 8",
        "section 9",
        "Section 8",
        "Seven rounds",
        "turn 2 cost",
    ],
    "CITATION.cff": ["cff-version: 1.2.0", "version: 0.1.1"],
    "docs/results.md": RESULTS_FIXED,
}

CLAIMS = {"README.md": README, "CITATION.cff": [], "docs/results.md": results_claims()}


@pytest.mark.parametrize("name", sorted(CLAIMS))
def test_every_number_is_copied_from_the_measurements(name):
    text = (ROOT / name).read_text(encoding="utf-8")
    if name == "docs/results.md":
        text = with_raw_data(text)
    result = check(text, CLAIMS[name], FIXED[name], values())
    problems = [f"claim not found: {c}" for c in result.missing_claims]
    problems += [f"fixed text not found: {c}" for c in result.missing_fixed]
    problems += [f"number not from the measurements: {c}" for c in result.unchecked]
    assert not problems, "\n".join(problems)


def test_the_check_catches_a_changed_or_unlisted_number():
    text = "Spend ended at $0.8906 (9.0% over). See `gpt-5.6-sol`, 2026-10-10, v0.1.1."
    claims = ["${a} ({b} over)"]
    numbers = {"a": "0.8906", "b": "9.0%"}
    clean = check(text, claims, [], numbers)
    assert not (clean.missing_claims or clean.unchecked)
    assert check(text, claims, [], {**numbers, "a": "0.8907"}).missing_claims
    assert check(text + " Also 12 more.", claims, [], numbers).unchecked


def test_only_the_sections_without_raw_data_are_left_out():
    text = with_raw_data((ROOT / "docs" / "results.md").read_text(encoding="utf-8"))
    kept = [title.split(".")[0] for title in HEADING.findall(text)]
    assert kept == ["6", "7", "8", "9", "Reproduce"]
    assert "raw data is not committed" in text


def test_citation_date_is_the_release_tag_date():
    cff = (ROOT / "CITATION.cff").read_text(encoding="utf-8")
    version = re.search(r"^version: (.+)$", cff, re.MULTILINE).group(1)
    released = re.search(r"^date-released: (.+)$", cff, re.MULTILINE).group(1)
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    tag = subprocess.run(
        ["git", "for-each-ref", f"refs/tags/v{version}", "--format=%(creatordate:short)"],
        cwd=ROOT,
        capture_output=True,
        text=True,
    ).stdout.strip()
    if not tag:
        pytest.skip(f"tag v{version} is not in this clone")
    assert released == tag
