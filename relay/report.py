"""Turn scored runs into the tables and chart in docs/.

Nothing here is typed by hand: CI regenerates both files from results/ and fails if
they differ from what is committed.
"""

from __future__ import annotations

from typing import Any


def _pct(part: int, whole: int) -> str:
    return f"{100 * part / whole:.0f}%" if whole else "n/a"


def _count(rows: list[dict[str, Any]], **where: Any) -> int:
    return sum(1 for r in rows if all(r[k] == v for k, v in where.items()))


def summarise(result: dict[str, Any]) -> dict[str, Any]:
    rows = result["rows"]
    n = len(rows)
    reviewed = [r for r in rows if r["first_verdict"] in ("approve", "request_changes")]
    reworked = [r for r in rows if r["rounds"] > 1]
    tested = [r for r in rows if r["test_written"] and r["first_patched"]]
    stage_calls: dict[str, int] = {}
    for r in rows:
        for stage, calls in r["stage_calls"].items():
            stage_calls[stage] = stage_calls.get(stage, 0) + calls
    return {
        "name": result["name"],
        "model": result["model"],
        "tasks": n,
        "first_resolved": _count(rows, first_resolved=True),
        "resolved": _count(rows, resolved=True),
        "calls": round(sum(r["calls"] for r in rows) / n, 1) if n else 0,
        "tokens": round(sum(r["tokens"] for r in rows) / n) if n else 0,
        "stage_calls": {k: round(v / n, 1) for k, v in stage_calls.items()} if n else {},
        "plan_ok": _count(rows, plan_ok=True),
        "plan_right_file": _count(rows, plan_right_file=True),
        "test_written": _count(rows, test_written=True),
        "first_patched": _count(rows, first_patched=True),
        # the reproduction test as a signal, on tasks that have a test and a first patch
        "tested": len(tested),
        "pass_resolved": _count(tested, first_test_passes=True, first_resolved=True),
        "pass_unresolved": _count(tested, first_test_passes=True, first_resolved=False),
        "fail_resolved": _count(tested, first_test_passes=False, first_resolved=True),
        "fail_unresolved": _count(tested, first_test_passes=False, first_resolved=False),
        # the reviewer as a judge of the first patch
        "reviewed": len(reviewed),
        "approve_resolved": _count(reviewed, first_verdict="approve", first_resolved=True),
        "approve_unresolved": _count(reviewed, first_verdict="approve", first_resolved=False),
        "reject_resolved": _count(reviewed, first_verdict="request_changes", first_resolved=True),
        "reject_unresolved": _count(
            reviewed, first_verdict="request_changes", first_resolved=False
        ),
        # what a second round did
        "reworked": len(reworked),
        "rework_fixed": _count(reworked, first_resolved=False, resolved=True),
        "rework_broke": _count(reworked, first_resolved=True, resolved=False),
        "rework_still_right": _count(reworked, first_resolved=True, resolved=True),
        "rework_still_wrong": _count(reworked, first_resolved=False, resolved=False),
    }


def _baseline_for(summary: dict[str, Any], baselines: list[dict[str, Any]]) -> dict[str, Any]:
    """The single-agent run on the same model, cut down to the tasks the pipeline ran."""
    for baseline in baselines:
        if baseline["model"] == summary["model"]:
            return baseline
    return {}


def render_markdown(
    pipelines: list[dict[str, Any]], baselines: list[dict[str, Any]], chart: str | None = None
) -> str:
    out = [
        "# Results",
        "",
        "Produced by `relay bench run`, `relay bench score` and `relay report`. Patches are "
        "scored by the official SWE-bench evaluation against tests no stage ever sees. One "
        "attempt per task at temperature 0, with no approval gates.",
        "",
    ]
    if chart:
        out += [f"![Single agent against the pipeline]({chart})", ""]
    out += [
        "## Does the pipeline beat one agent?",
        "",
        "The single agent is [mender](https://github.com/pritichaudhariii/mender) with 25 "
        "steps, on the same model and the same tasks. The first-round column is the "
        "pipeline's patch before any review; the final column is after the review loop.",
        "",
        "| Model | Tasks | Single agent | Pipeline, first round | Pipeline, final | "
        "Model calls per task: single / pipeline |",
        "|---|---|---|---|---|---|",
    ]
    summaries = [summarise(r) for r in pipelines]
    for result, s in zip(pipelines, summaries, strict=True):
        tasks = {r["task"] for r in result["rows"]}
        base = [r for r in _baseline_for(s, baselines).get("rows", []) if r["task"] in tasks]
        solo = sum(1 for r in base if r["resolved"])
        solo_cell = f"{solo}/{len(base)} ({_pct(solo, len(base))})" if base else "not run"
        solo_calls = f"{sum(r['steps'] for r in base) / len(base):.1f}" if base else "n/a"
        out.append(
            f"| {s['model']} | {s['tasks']} | {solo_cell} | "
            f"{s['first_resolved']}/{s['tasks']} ({_pct(s['first_resolved'], s['tasks'])}) | "
            f"**{s['resolved']}/{s['tasks']} ({_pct(s['resolved'], s['tasks'])})** | "
            f"{solo_calls} / {s['calls']} |"
        )
    out += [
        "",
        "## What each stage produced",
        "",
        "| Model | Plan written | Plan names a file the real fix changes | Failing test written | "
        "First round produced a patch |",
        "|---|---|---|---|---|",
    ]
    for s in summaries:
        n = s["tasks"]
        out.append(
            f"| {s['model']} | {s['plan_ok']}/{n} | {s['plan_right_file']}/{n} | "
            f"{s['test_written']}/{n} | {s['first_patched']}/{n} |"
        )
    out += [
        "",
        "Model calls per task, by stage:",
        "",
        "| Model | Plan | Reproduce | Code | Review |",
        "|---|---|---|---|---|",
    ]
    for s in summaries:
        c = s["stage_calls"]
        out.append(
            f"| {s['model']} | {c.get('plan', 0)} | {c.get('reproduce', 0)} | "
            f"{c.get('code', 0)} | {c.get('review', 0)} |"
        )
    out += [
        "",
        "## Is the agent's own test a signal worth trusting?",
        "",
        "For tasks where a failing test was written and the first round produced a patch: "
        "did the agent's test passing agree with the hidden tests?",
        "",
        "| Model | Tasks | Test passes, fix correct | Test passes, fix wrong | "
        "Test fails, fix correct | Test fails, fix wrong |",
        "|---|---|---|---|---|---|",
    ]
    for s in summaries:
        out.append(
            f"| {s['model']} | {s['tested']} | {s['pass_resolved']} | {s['pass_unresolved']} | "
            f"{s['fail_resolved']} | {s['fail_unresolved']} |"
        )
    out += [
        "",
        "## Is the reviewer a good judge?",
        "",
        "The reviewer's verdict on the first patch, against whether that patch was correct.",
        "",
        "| Model | Reviewed | Approved, correct | Approved, wrong (missed) | "
        "Changes requested, wrong (caught) | Changes requested, correct (false alarm) |",
        "|---|---|---|---|---|---|",
    ]
    for s in summaries:
        out.append(
            f"| {s['model']} | {s['reviewed']} | {s['approve_resolved']} | "
            f"{s['approve_unresolved']} | {s['reject_unresolved']} | {s['reject_resolved']} |"
        )
    out += [
        "",
        "## What did a second round do?",
        "",
        "| Model | Sent back | Wrong → correct | Correct → wrong | Stayed correct | Stayed wrong |",
        "|---|---|---|---|---|---|",
    ]
    for s in summaries:
        out.append(
            f"| {s['model']} | {s['reworked']} | {s['rework_fixed']} | {s['rework_broke']} | "
            f"{s['rework_still_right']} | {s['rework_still_wrong']} |"
        )
    out += [
        "",
        "## Every task",
        "",
        "`R` resolved · `x` patch, not resolved · `-` no patch. Test: `P` the agent's test "
        "passes, `F` it fails, blank: no test. Review: `ok` approved, `chg` changes requested.",
        "",
    ]
    for result, s in zip(pipelines, summaries, strict=True):
        solo_rows = {r["task"]: r for r in _baseline_for(s, baselines).get("rows", [])}
        out += [
            f"### {s['name']}",
            "",
            "| Task | Single agent | First round | Test | Review | Final | Calls |",
            "|---|---|---|---|---|---|---|",
        ]
        for r in result["rows"]:
            single = solo_rows.get(r["task"])
            out.append(
                f"| {r['task']} | {_mark(single['resolved'], single['patched']) if single else ''} | "
                f"{_mark(r['first_resolved'], r['first_patched'])} | "
                f"{('P' if r['first_test_passes'] else 'F') if r['test_written'] else ''} | "
                f"{ {'approve': 'ok', 'request_changes': 'chg'}.get(r['first_verdict'], '') } | "
                f"{_mark(r['resolved'], r['status'] != 'no_patch' and r['rounds'] > 0)} | "
                f"{r['calls']} |"
            )
        out.append("")
    return "\n".join(out).rstrip()


def _mark(resolved: bool, patched: bool) -> str:
    return "**R**" if resolved else ("x" if patched else "-")


def render_chart(pipelines: list[dict[str, Any]], baselines: list[dict[str, Any]]) -> str:
    """Three bars per model: single agent, pipeline first round, pipeline final."""
    summaries = [summarise(r) for r in pipelines]
    width, left, bar_w, row_h = 900, 250, 400, 96
    height = 62 + row_h * len(summaries)
    colours = ("#b6c2cf", "#7fa8d1", "#009E73")
    ink, muted = "#1f2328", "#57606a"
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" width="{width}" '
        f'height="{height}" role="img" aria-label="Tasks resolved by a single agent, by the '
        'pipeline after its first round, and by the pipeline after review">',
        "<style>text{font-family:-apple-system,'Segoe UI',Helvetica,Arial,sans-serif;"
        f"fill:{ink}}}.t{{font-size:15px;font-weight:600}}.h{{font-size:13px;font-weight:600}}"
        f".s{{font-size:12px;fill:{muted}}}.v{{font-size:12px;font-weight:600}}</style>",
        f'<rect width="{width}" height="{height}" rx="10" fill="#ffffff"/>',
        '<text x="24" y="30" class="t">Tasks resolved: one agent against the pipeline</text>',
    ]
    for i, (result, s) in enumerate(zip(pipelines, summaries, strict=True)):
        y = 52 + i * row_h
        tasks = {r["task"] for r in result["rows"]}
        base = [r for r in _baseline_for(s, baselines).get("rows", []) if r["task"] in tasks]
        bars = [
            (sum(1 for r in base if r["resolved"]), "single agent (mender)"),
            (s["first_resolved"], "pipeline, first round"),
            (s["resolved"], "pipeline, after review"),
        ]
        parts.append(f'<text x="24" y="{y + 24}" class="h">{s["model"]}</text>')
        parts.append(f'<text x="24" y="{y + 42}" class="s">{s["tasks"]} tasks</text>')
        for j, (value, label) in enumerate(bars):
            by = y + 6 + j * 24
            w = max(2.0, bar_w * value / max(1, s["tasks"]))
            parts.append(
                f'<rect x="{left}" y="{by}" width="{w:.1f}" height="18" rx="3" fill="{colours[j]}"/>'
            )
            parts.append(f'<text x="{left + w + 8:.1f}" y="{by + 13}" class="v">{value}</text>')
            parts.append(f'<text x="{left + w + 34:.1f}" y="{by + 13}" class="s">{label}</text>')
    parts.append("</svg>")
    return "\n".join(parts)
