from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from mender.models import QuotaExhausted
from mender.sandbox import Sandbox

from relay.journal import FileContext, Paused, signal
from relay.pipeline import pipeline
from relay.stages import Settings, StageError, Stages, is_test_path, workspace
from tests.conftest import (
    APPROVE,
    FIX,
    PLAN,
    PY,
    REPRO_COMMAND,
    REPRODUCE,
    REWORK,
    SEND_BACK,
    WRONG_FIX,
    Script,
    tool,
)

Opener = Callable[[dict[str, Any]], Sandbox]


def test_test_paths() -> None:
    for path in ("tests/test_a.py", "pkg/tests/models.py", "test_a.py", "a_test.py", "conftest.py"):
        assert is_test_path(path), path
    for path in ("pkg/core.py", "pkg/testing.py", "contest.py"):
        assert not is_test_path(path), path


def test_plan_must_name_files_that_exist(job: dict[str, Any], opener: Opener) -> None:
    model = Script(
        tool("submit_plan", summary="s", files=["stats/missing.py"], steps=["fix"]),
        tool("submit_plan", summary="s", files="stats/core.py", steps="1. fix the divisor"),
    )
    plan = Stages(model, opener=opener).plan(job)
    assert plan["ok"] and plan["files"] == ["stats/core.py"]
    assert plan["steps"] == ["1. fix the divisor"]
    assert "do not exist: stats/missing.py" in plan["rejections"][0]
    assert model.offered[0] == ["search", "view", "submit_plan"]  # the planner cannot edit
    assert plan["usage"]["calls"] == 2


def test_a_plan_that_never_arrives_is_reported_not_invented(
    job: dict[str, Any], opener: Opener
) -> None:
    look = tool("search", pattern="mean")
    plan = Stages(Script(look, look), Settings(plan_steps=2), opener).plan(job)
    assert plan["ok"] is False and "files" not in plan


def test_reproduction_must_fail_before_the_fix_and_touch_only_tests(
    job: dict[str, Any], opener: Opener
) -> None:
    passing = "def test_ok():\n    assert True\n"
    model = Script(
        tool("submit_test", command=REPRO_COMMAND),  # nothing written yet
        tool("create", path="tests/test_repro.py", content=passing),
        tool("submit_test", command=REPRO_COMMAND),  # passes: reproduces nothing
        *REPRODUCE[:1],
        tool("create", path="scratch.py", content="print(1)\n"),
        tool("submit_test", command=REPRO_COMMAND),  # a file outside the tests changed
    )
    stages = Stages(model, Settings(reproduce_steps=8), opener)
    repro = stages.reproduce(job, {"ok": False})
    assert repro["ok"] is False
    assert "not added or changed any test file" in repro["rejections"][0]
    assert "The test passes, so it does not reproduce the bug" in repro["rejections"][1]
    assert "Only test files may change, but these did: scratch.py" in repro["rejections"][2]


def test_reproduction_rejects_a_command_that_ran_no_test(
    job: dict[str, Any], opener: Opener
) -> None:
    model = Script(
        *REPRODUCE[:1],
        tool("submit_test", command=f"{PY} -m pytest -q tests/test_absent.py"),
        *REPRODUCE[1:],
    )
    repro = Stages(model, opener=opener).reproduce(job, {"ok": False})
    assert "failed without running the test" in repro["rejections"][0]
    assert repro["ok"] and repro["files"] == ["tests/test_repro.py"]
    assert "+def test_three():" in repro["test_patch"] and "__pycache__" not in repro["test_patch"]
    assert "assert mean([1, 2, 3]) == 2" in repro["failing_output"]


def test_the_fix_is_separate_from_the_test_and_checked_against_it(
    job: dict[str, Any], opener: Opener
) -> None:
    stages = Stages(Script(*REPRODUCE, *FIX), opener=opener)
    repro = stages.reproduce(job, {"ok": False})
    coded = stages.code(job, {"ok": False}, repro)
    assert coded["exit"] == "submitted" and coded["usage"]["calls"] == 2
    assert "+    return sum(values) / len(values)" in coded["patch"]
    assert "test_repro" not in coded["patch"]  # the patch is the fix and nothing else
    assert stages.check(job, repro, coded["patch"]) == {
        "ran": True, "passes": True, "output": stages.check(job, repro, coded["patch"])["output"],
    }  # fmt: skip
    assert stages.check(job, repro, "")["ran"] is False
    assert stages.check(job, {"ok": False}, coded["patch"])["ran"] is False


def test_the_coder_is_told_about_the_plan_the_test_and_the_review(
    job: dict[str, Any], opener: Opener
) -> None:
    model = Script(*PLAN, *REPRODUCE, *WRONG_FIX, *REWORK)
    stages = Stages(model, opener=opener)
    plan = stages.plan(job)
    repro = stages.reproduce(job, plan)
    first = stages.code(job, plan, repro)
    brief = model.seen[4][1]["content"]
    assert "mean divides by n - 1" in brief and REPRO_COMMAND in brief
    assert "tests/test_repro.py" in brief and "<review>" not in brief
    assert stages.check(job, repro, first["patch"])["passes"] is False
    second = stages.code(job, plan, repro, first["patch"], "divide by len(values)")
    assert "<review>\ndivide by len(values)\n</review>" in model.seen[6][1]["content"]
    assert "len(values) + 1" not in second["patch"]  # the rework starts from the first patch
    assert stages.check(job, repro, second["patch"])["passes"] is True


def test_review_sees_the_diff_and_the_test_result(job: dict[str, Any], opener: Opener) -> None:
    model = Script(tool("submit_review", verdict="maybe"), *SEND_BACK)
    stages = Stages(model, opener=opener)
    patch = "--- a/stats/core.py\n+++ b/stats/core.py\n@@ -1 +1 @@\n-x\n+y\n"
    with pytest.raises(StageError):  # a patch that does not apply is an error, not a verdict
        stages.review(job, {"ok": False}, {"ok": False}, patch, {"ran": False})
    good = Stages(Script(*REPRODUCE, *FIX), opener=opener)
    repro = good.reproduce(job, {"ok": False})
    fix = good.code(job, {"ok": False}, repro)["patch"]
    review = stages.review(job, {"ok": False}, repro, fix, {"ran": True, "passes": True})
    assert review["verdict"] == "request_changes" and "divisor" in review["comments"]
    assert "verdict must be approve or request_changes" in review["rejections"][0]
    shown = model.seen[0][1]["content"]
    assert "+    return sum(values) / len(values)" in shown
    assert "The reproduction test passes with this change." in shown
    silent = Stages(Script(tool("view", path="stats/core.py")), Settings(review_steps=1), opener)
    assert silent.review(job, {"ok": False}, repro, fix, {"ran": False})["verdict"] == "none"


def test_workspace_refuses_a_patch_that_does_not_apply(job: dict[str, Any], opener: Opener) -> None:
    with pytest.raises(StageError, match="does not apply"):
        with workspace(job, opener, patch="not a patch\n"):
            pass


# -- the pipeline -----------------------------------------------------------------------------


def test_the_pipeline_end_to_end(job: dict[str, Any], opener: Opener, tmp_path: Path) -> None:
    model = Script(*PLAN, *REPRODUCE, *FIX, *APPROVE)
    result = pipeline(FileContext(tmp_path / "run.json"), job, Stages(model, opener=opener))
    assert result["status"] == "ready" and len(result["rounds"]) == 1
    assert result["rounds"][0]["test_passes"] and result["rounds"][0]["verdict"] == "approve"
    assert result["reproduction"]["ok"] and result["plan"]["files"] == ["stats/core.py"]
    assert result["usage"]["calls"] == 7 == model.calls
    assert "len(values)" in result["patch"]


def test_a_rejected_fix_goes_back_once_and_both_patches_are_kept(
    job: dict[str, Any], opener: Opener, tmp_path: Path
) -> None:
    model = Script(*PLAN, *REPRODUCE, *WRONG_FIX, *SEND_BACK, *REWORK, *SEND_BACK)
    result = pipeline(FileContext(tmp_path / "run.json"), job, Stages(model, opener=opener))
    first, second = result["rounds"]
    assert (first["test_passes"], first["verdict"]) == (False, "request_changes")
    assert "len(values) + 1" in first["patch"] and "len(values) + 1" not in second["patch"]
    assert second["test_passes"] and result["patch"] == second["patch"]
    # a second request for changes does not start a third round
    assert second["verdict"] == "request_changes" and model.calls == 10


def test_stages_can_be_switched_off(job: dict[str, Any], opener: Opener, tmp_path: Path) -> None:
    settings = Settings(reproduce=False, review=False)
    result = pipeline(
        FileContext(tmp_path / "run.json"), job, Stages(Script(*PLAN, *FIX), settings, opener)
    )
    assert result["status"] == "ready" and result["reproduction"]["ok"] is False
    assert result["rounds"][0]["verdict"] == "skipped" and not result["rounds"][0]["test_ran"]


def test_no_patch_is_reported_and_not_reviewed(
    job: dict[str, Any], opener: Opener, tmp_path: Path
) -> None:
    look = tool("view", path="stats/core.py")
    settings = Settings(code_steps=2, reproduce=False)
    result = pipeline(
        FileContext(tmp_path / "run.json"), job, Stages(Script(*PLAN, look, look), settings, opener)
    )
    assert result["status"] == "no_patch" and result["rounds"][0]["verdict"] == "skipped"


def test_gates_pause_the_run_and_approval_continues_it_without_repeating_work(
    job: dict[str, Any], opener: Opener, tmp_path: Path
) -> None:
    path = tmp_path / "run.json"
    model = Script(*PLAN, *REPRODUCE, *FIX, *APPROVE)
    stages = Stages(model, opener=opener)
    posted: list[str] = []
    delivered: list[str] = []

    def announce(job: dict[str, Any], plan: dict[str, Any]) -> dict[str, Any]:
        posted.append(plan["summary"])
        return {"comment": "url"}

    def deliver(job: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
        delivered.append(result["patch"])
        return {"url": "https://example.test/pull/1"}

    def go() -> dict[str, Any]:
        return pipeline(
            FileContext(path), job, stages,
            gates=("plan", "deliver"), announce=announce, deliver=deliver,
        )  # fmt: skip

    with pytest.raises(Paused, match="approve_plan"):
        go()
    assert model.calls == 2 and posted == ["mean divides by n - 1"]
    with pytest.raises(Paused, match="approve_plan"):
        go()  # running again changes nothing and posts nothing
    assert model.calls == 2 and len(posted) == 1

    signal(path, "approve_plan", {"approved": True, "note": "keep the docstring"})
    with pytest.raises(Paused, match="approve_deliver"):
        go()
    assert model.calls == 7 and delivered == []
    assert "keep the docstring" in model.seen[4][1]["content"]  # the note reached the coder

    signal(path, "approve_deliver", {"approved": True})
    result = go()
    assert result["status"] == "delivered" and len(delivered) == 1
    assert result["delivered"] == {"url": "https://example.test/pull/1"}
    assert go()["status"] == "delivered" and len(delivered) == 1 and model.calls == 7


def test_rejection_at_a_gate_ends_the_run(
    job: dict[str, Any], opener: Opener, tmp_path: Path
) -> None:
    path = tmp_path / "run.json"
    model = Script(*PLAN)
    signal(path, "approve_plan", {"approved": False, "note": "wrong module"})
    result = pipeline(FileContext(path), job, Stages(model, opener=opener), gates=("plan",))
    assert result == {
        "status": "rejected", "at": "plan", "note": "wrong module", "usage": result["usage"],
    }  # fmt: skip
    assert model.calls == 2


def test_a_spent_quota_keeps_the_finished_stages(
    job: dict[str, Any], opener: Opener, tmp_path: Path
) -> None:
    path = tmp_path / "run.json"
    interrupted = Script(*PLAN, *REPRODUCE, QuotaExhausted("daily quota"))
    with pytest.raises(QuotaExhausted):
        pipeline(FileContext(path), job, Stages(interrupted, opener=opener))
    resumed = Script(*FIX, *APPROVE)  # the next day: only the remaining stages run
    result = pipeline(FileContext(path), job, Stages(resumed, opener=opener))
    assert result["status"] == "ready" and resumed.calls == 3
    assert result["usage"]["calls"] == 7  # the record still accounts for the whole run
