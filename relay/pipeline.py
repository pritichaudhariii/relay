"""The pipeline: an issue in, a reviewed change out.

    plan ─▶ [approval] ─▶ reproduce ─▶ code ─▶ check ─▶ review ─┬▶ [approval] ─▶ deliver
                                        ▲                       │
                                        └── changes requested ──┘

The function below is the whole control flow. Each stage goes through ``ctx.step`` and
each approval through ``ctx.wait_for``, so the same function runs to completion in one
go, stops for a person, or continues after a crash, depending only on the context.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from relay.journal import Context
from relay.stages import Stages

GATES = ("plan", "deliver")


def _usage(*records: dict[str, Any]) -> dict[str, Any]:
    total = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "seconds": 0.0}
    for record in records:
        for key in total:
            total[key] += record.get("usage", {}).get(key, 0)
    total["seconds"] = round(total["seconds"], 1)
    return total


def pipeline(
    ctx: Context,
    job: dict[str, Any],
    stages: Stages,
    *,
    gates: tuple[str, ...] = (),
    announce: Callable[[dict[str, Any], dict[str, Any]], Any] | None = None,
    deliver: Callable[[dict[str, Any], dict[str, Any]], Any] | None = None,
) -> dict[str, Any]:
    """Run one issue through the stages.

    ``gates`` names the points where a person must approve before the run continues.
    ``announce`` is called with the plan before the plan gate (to post it where the
    person will see it); ``deliver`` is called with the result at the end (to open a
    pull request). Both are steps, so neither happens twice.
    """
    settings = stages.settings
    plan = ctx.step("plan", stages.plan, job)

    if "plan" in gates:
        if announce is not None:
            ctx.step("announce_plan", announce, job, plan)
        decision = ctx.wait_for("approve_plan") or {}
        if not decision.get("approved"):
            return {
                "status": "rejected",
                "at": "plan",
                "note": decision.get("note", ""),
                "usage": _usage(plan),
            }
        if decision.get("note"):
            plan = {**plan, "note": decision["note"]}

    repro: dict[str, Any] = {"ok": False}
    if settings.reproduce:
        repro = ctx.step("reproduce", stages.reproduce, job, plan)

    rounds: list[dict[str, Any]] = []
    spent = [plan, repro]
    patch, feedback = "", ""
    for number in range(1, settings.max_rework + 2):
        coded = ctx.step(f"code_{number}", stages.code, job, plan, repro, patch, feedback)
        spent.append(coded)
        patch = coded["patch"]
        checked = ctx.step(f"check_{number}", stages.check, job, repro, patch)
        review: dict[str, Any] = {"verdict": "skipped", "comments": ""}
        if settings.review and patch.strip():
            review = ctx.step(f"review_{number}", stages.review, job, plan, repro, patch, checked)
            spent.append(review)
        rounds.append(
            {
                "round": number,
                "patch": patch,
                "exit": coded["exit"],
                "test_ran": checked["ran"],
                "test_passes": checked["passes"],
                "verdict": review["verdict"],
                "comments": review["comments"],
            }
        )
        if review["verdict"] != "request_changes":
            break
        feedback = review["comments"]

    result: dict[str, Any] = {
        "status": "ready" if patch.strip() else "no_patch",
        "job": job["id"],
        "plan": {k: plan.get(k) for k in ("ok", "summary", "files", "steps", "expected", "note")},
        "reproduction": {
            "ok": bool(repro.get("ok")),
            "command": repro.get("command", ""),
            "files": repro.get("files", []),
            "test_patch": repro.get("test_patch", ""),
        },
        "rounds": rounds,
        "patch": patch,
        "usage": _usage(*spent),
    }

    if result["status"] == "ready" and "deliver" in gates:
        decision = ctx.wait_for("approve_deliver") or {}
        if not decision.get("approved"):
            return {**result, "status": "rejected", "at": "deliver"}
    if result["status"] == "ready" and deliver is not None:
        result["delivered"] = ctx.step("deliver", deliver, job, result)
        result["status"] = "delivered"
    return result
