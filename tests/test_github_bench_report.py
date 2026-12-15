from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from mender.bench import Task

from relay import bench, cli, github, report
from relay.journal import FileContext
from relay.pipeline import pipeline
from relay.stages import Stages
from tests.conftest import APPROVE, FIX, PLAN, REPRODUCE, REWORK, SEND_BACK, WRONG_FIX, Script


def test_issue_references() -> None:
    assert github.parse_reference("octo/tools#12") == ("octo/tools", 12)
    assert github.parse_reference("https://github.com/octo/my.tools/issues/7") == (
        "octo/my.tools", 7,
    )  # fmt: skip
    with pytest.raises(ValueError):
        github.parse_reference("octo/tools")


RESULT: dict[str, Any] = {
    "plan": {"ok": True, "summary": "mean divides by n - 1"},
    "reproduction": {
        "ok": True, "command": "pytest tests/test_repro.py", "files": ["tests/test_repro.py"],
        "test_patch": "",
    },
    "rounds": [
        {"round": 1, "verdict": "request_changes", "comments": "Wrong divisor.",
         "test_passes": False},
        {"round": 2, "verdict": "approve", "comments": "", "test_passes": True},
    ],
    "patch": "",
    "usage": {"calls": 31, "prompt_tokens": 90_000, "completion_tokens": 2_000},
}  # fmt: skip
JOB = {"id": "tools-12-abc123", "github": {"repo": "octo/tools", "issue": 12, "title": "mean"}}


def test_the_pull_request_says_how_the_change_was_checked() -> None:
    body = github.pull_request_body(JOB, RESULT)
    assert body.startswith("Fixes #12.")
    assert "mean divides by n - 1" in body
    assert "It failed before the change and passes with it: `pytest tests/test_repro.py`" in body
    assert "Review round 1: the reviewer requested changes." in body and "> Wrong divisor." in body
    assert "Review round 2: the reviewer approved." in body
    assert "31 model calls, 92,000 tokens" in body
    untested = {**RESULT, "reproduction": {**RESULT["reproduction"], "ok": False}}
    assert "the change is untested" in github.pull_request_body(JOB, untested)
    failing = {**RESULT, "rounds": RESULT["rounds"][:1]}
    assert "**still fails**" in github.pull_request_body(JOB, failing)


def test_the_plan_comment_says_how_to_approve() -> None:
    plan = {"ok": True, "summary": "s", "files": ["a.py"], "steps": ["fix"], "expected": ""}
    comment = github.plan_comment(plan, "tools-12-abc123")
    assert "Files: a.py" in comment and "relay approve tools-12-abc123 plan" in comment
    assert "could not produce a plan" in github.plan_comment({"ok": False}, "r")


# -- benchmark --------------------------------------------------------------------------------


def task(name: str) -> Task:
    return Task(name, "octo/stats", "1.0", "<15 min fix", "issue", "image", ("stats/core.py",))


@pytest.fixture
def records(job: dict[str, Any], opener: Any, tmp_path: Path) -> dict[str, dict[str, Any]]:
    """Two finished runs: one approved at once, one sent back and reworked."""
    scripts = {
        "t1": Script(*PLAN, *REPRODUCE, *FIX, *APPROVE),
        "t2": Script(*PLAN, *REPRODUCE, *WRONG_FIX, *SEND_BACK, *REWORK, *APPROVE),
    }
    for name, script in scripts.items():
        ctx = FileContext(tmp_path / "runs" / f"{name}.json")
        ctx.finish(pipeline(ctx, {**job, "id": name}, Stages(script, opener=opener)))
    FileContext(tmp_path / "runs" / "t3.json").step("plan", lambda: {"ok": False})  # unfinished
    return bench.load(tmp_path / "runs")


def test_both_rounds_are_scored_and_only_changed_patches_twice(
    records: dict[str, dict[str, Any]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert sorted(records) == ["t1", "t2"]  # the unfinished run is not scored
    evaluated: dict[str, list[str]] = {}

    def fake_scores(name: str, patches: dict[str, str], workdir: Path) -> dict[str, bool]:
        evaluated[name] = sorted(t for t, p in patches.items() if p.strip())
        return {t: "len(values) + 1" not in p for t, p in patches.items() if p.strip()}

    monkeypatch.setattr(bench, "score_patches", fake_scores)
    rows = bench.score("run", [task("t1"), task("t2"), task("t3")], records, tmp_path)
    assert evaluated == {"run-final": ["t1", "t2"], "run-first": ["t2"]}
    one, two = rows
    assert (one["first_resolved"], one["resolved"], one["rounds"]) == (True, True, 1)
    assert (two["first_resolved"], two["resolved"], two["rounds"]) == (False, True, 2)
    assert (two["first_verdict"], two["final_verdict"]) == ("request_changes", "approve")
    assert (two["first_test_passes"], two["final_test_passes"]) == (False, True)
    assert one["plan_right_file"] and one["test_written"] and one["first_right_file"]
    assert one["calls"] == 7 and two["calls"] == 10
    assert one["stage_calls"] == {"plan": 2, "reproduce": 2, "code": 2, "review": 1}
    assert two["stage_calls"] == {"plan": 2, "reproduce": 2, "code": 4, "review": 2}


def _row(task_id: str, **over: Any) -> dict[str, Any]:
    base = {
        "task": task_id, "repo": "stats", "status": "ready", "plan_ok": True,
        "plan_right_file": True, "test_written": True, "rounds": 1, "first_patched": True,
        "first_right_file": True, "first_test_passes": True, "first_verdict": "approve",
        "first_resolved": True, "final_test_passes": True, "final_verdict": "approve",
        "resolved": True, "calls": 40, "tokens": 100_000, "seconds": 90.0,
        "stage_calls": {"plan": 5, "reproduce": 10, "code": 20, "review": 5},
    }  # fmt: skip
    return {**base, **over}


PIPELINE = {
    "name": "m__pipeline", "model": "m", "config": "pipeline",
    "rows": [
        _row("t1"),
        _row("t2", first_resolved=False, first_test_passes=False, rounds=2,
             first_verdict="request_changes"),
        _row("t3", first_verdict="request_changes", rounds=2, resolved=False),
        _row("t4", first_resolved=False, resolved=False, test_written=False,
             first_test_passes=False),
    ],
}  # fmt: skip
BASELINE = {
    "name": "m__full", "model": "m", "config": "full",
    "rows": [
        {"task": t, "resolved": t == "t1", "patched": True, "steps": 20}
        for t in ("t1", "t2", "t3", "t4", "t5")
    ],
}  # fmt: skip


def test_summary_separates_what_each_stage_did() -> None:
    s = report.summarise(PIPELINE)
    assert (s["tasks"], s["first_resolved"], s["resolved"]) == (4, 2, 2)
    assert (s["approve_resolved"], s["approve_unresolved"]) == (1, 1)
    assert (s["reject_unresolved"], s["reject_resolved"]) == (1, 1)
    assert (s["rework_fixed"], s["rework_broke"]) == (1, 1)
    assert (s["tested"], s["pass_resolved"], s["fail_unresolved"]) == (3, 2, 1)
    assert s["stage_calls"]["code"] == 20.0 and s["calls"] == 40.0


def test_report_compares_against_the_single_agent_on_the_same_tasks() -> None:
    text = report.render_markdown([PIPELINE], [BASELINE], "results.svg")
    assert "| m | 4 | 1/4 (25%) | 2/4 (50%) | **2/4 (50%)** | 20.0 / 40.0 |" in text
    assert "| m | 2 | 1 | 1 | 0 | 0 |" in text  # second round: one fixed, one broken
    assert "| t2 | x | x | F | chg | **R** | 40 |" in text
    assert "t5" not in text  # a task the pipeline did not run is not counted for either
    chart = report.render_chart([PIPELINE], [BASELINE])
    assert chart.startswith("<svg") and "pipeline, after review" in chart
    assert "not run" in report.render_markdown([PIPELINE], [])


def test_report_command_and_run_listing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "results").mkdir()
    (tmp_path / "docs").mkdir()
    (tmp_path / "results/m__pipeline.json").write_text(json.dumps(PIPELINE))
    (tmp_path / "results/baseline-m.json").write_text(json.dumps(BASELINE))
    assert cli.main(["report"]) == 0
    assert "1/4 (25%)" in (tmp_path / "docs/RESULTS.md").read_text()
    assert (tmp_path / "docs/results.svg").read_text().startswith("<svg")

    monkeypatch.setenv("RELAY_HOME", str(tmp_path / "home"))
    with pytest.raises(SystemExit, match="no run named"):
        cli.main(["show", "nothing"])
    with pytest.raises(SystemExit):
        cli.main(["run", "octo/tools#1", "--model", "ollama:x", "--gates", "merge"])


def test_show_prints_one_line_per_step(
    job: dict[str, Any], opener: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    monkeypatch.setenv("RELAY_HOME", str(tmp_path))
    folder = tmp_path / "tools-12-abc123"
    folder.mkdir()
    (folder / "job.json").write_text(json.dumps({**job, "github": {"url": "https://x/12"}}))
    ctx = FileContext(folder / "run.json")
    model = Script(*PLAN, *REPRODUCE, *WRONG_FIX, *SEND_BACK, *REWORK, *APPROVE)
    ctx.finish(pipeline(ctx, job, Stages(model, opener=opener)))
    assert cli.main(["show", "tools-12-abc123"]) == 0
    out = capsys.readouterr().out
    assert "plan             2 calls  stats/core.py" in out
    assert "check_1                   test FAILS" in out
    assert "review_1         1 calls  request_changes: The divisor is still wrong" in out
    assert "check_2                   test passes" in out and "result: ready" in out
    assert cli.main(["list"]) == 0 and "tools-12-abc123" in capsys.readouterr().out
