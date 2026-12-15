"""Measure the pipeline on SWE-bench Verified, on the tasks mender was measured on.

Each task is run once through the whole pipeline with no approval gates. Two patches
are scored by the official evaluation: the one from the first coding round, and the
final one. Where they differ, the difference is what the review loop did.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from mender.bench import ACTIVATE, Task, evaluate, files_in_patch, read_reports
from mender.models import ProviderError, QuotaExhausted

from relay.journal import FileContext, read
from relay.pipeline import pipeline
from relay.stages import StageError, Stages


def job_for(task: Task) -> dict[str, Any]:
    return {
        "id": task.id,
        "issue": task.issue,
        "image": task.image,
        "activate": ACTIVATE,
        "workdir": "/testbed",
    }


def run(tasks: list[Task], stages: Stages, out: Path) -> tuple[int, str]:
    """Run every task that has no result yet. Returns (completed, why it stopped).

    A task interrupted by a spent quota keeps the stages it finished, so the same
    command continues inside that task and not from its start.
    """
    completed = 0
    for task in tasks:
        path = out / f"{task.id}.json"
        if "result" in read(path):
            completed += 1
            continue
        ctx = FileContext(path)
        try:
            result = pipeline(ctx, job_for(task), stages)
        except (QuotaExhausted, ProviderError) as exc:
            return completed, f"{type(exc).__name__}: {exc}"
        except StageError as exc:
            result = {"status": "error", "error": str(exc), "rounds": [], "patch": ""}
        ctx.finish(result)
        completed += 1
        rounds = result["rounds"]
        print(
            f"{task.id:<34} {result['status']:<9} rounds {len(rounds)}  "
            f"test {'pass' if rounds and rounds[-1]['test_passes'] else '-':<4}  "
            f"review {rounds[-1]['verdict'] if rounds else '-':<15}  "
            f"{result.get('usage', {}).get('calls', 0):>3} calls",
            flush=True,
        )
    return completed, ""


def load(directory: Path) -> dict[str, dict[str, Any]]:
    records = {p.stem: read(p) for p in sorted(directory.glob("*.json"))}
    return {task: record for task, record in records.items() if "result" in record}


def _predictions(path: Path, name: str, patches: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [
        {"instance_id": task, "model_name_or_path": name, "model_patch": patch}
        for task, patch in patches.items()
    ]
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


def score_patches(name: str, patches: dict[str, str], workdir: Path) -> dict[str, bool]:
    """Resolved or not, per task, from the official evaluation."""
    patched = {task: patch for task, patch in patches.items() if patch.strip()}
    if not patched:
        return {}
    predictions = workdir / f"{name}.jsonl"
    _predictions(predictions, name, patched)
    reports = read_reports(evaluate(predictions.resolve(), name, workdir, list(patched)))
    return {task: bool(reports.get(task, {}).get("resolved")) for task in patched}


def score(
    name: str, tasks: list[Task], records: dict[str, dict[str, Any]], workdir: Path
) -> list[dict[str, Any]]:
    final = {task: record["result"]["patch"] for task, record in records.items()}
    first = {
        task: (record["result"]["rounds"][0]["patch"] if record["result"]["rounds"] else "")
        for task, record in records.items()
    }
    final_resolved = score_patches(f"{name}-final", final, workdir)
    # Only patches the review loop changed need a second evaluation.
    changed = {task: patch for task, patch in first.items() if patch != final[task]}
    first_resolved = {**final_resolved, **{task: False for task in changed}}
    first_resolved.update(score_patches(f"{name}-first", changed, workdir))
    return [
        row(task, records[task.id], first_resolved, final_resolved)
        for task in tasks
        if task.id in records
    ]


def _stage_calls(record: dict[str, Any]) -> dict[str, int]:
    calls: dict[str, int] = {}
    for step in record["steps"]:
        stage = step["name"].split("_")[0]
        usage = step["result"].get("usage") if isinstance(step["result"], dict) else None
        if usage:
            calls[stage] = calls.get(stage, 0) + usage["calls"]
    return calls


def row(
    task: Task, record: dict[str, Any], first: dict[str, bool], final: dict[str, bool]
) -> dict[str, Any]:
    result = record["result"]
    rounds = result["rounds"]
    plan = result.get("plan", {})
    one = rounds[0] if rounds else {}
    last = rounds[-1] if rounds else {}
    usage = result.get("usage", {})
    return {
        "task": task.id,
        "repo": task.repo.split("/")[1],
        "status": result["status"],
        "plan_ok": bool(plan.get("ok")),
        "plan_right_file": bool(set(plan.get("files") or []) & set(task.gold_files)),
        "test_written": bool(result.get("reproduction", {}).get("ok")),
        "rounds": len(rounds),
        "first_patched": bool(one.get("patch", "").strip()),
        "first_right_file": bool(set(files_in_patch(one.get("patch", ""))) & set(task.gold_files)),
        "first_test_passes": bool(one.get("test_passes")),
        "first_verdict": one.get("verdict", "none"),
        "first_resolved": bool(first.get(task.id)),
        "final_test_passes": bool(last.get("test_passes")),
        "final_verdict": last.get("verdict", "none"),
        "resolved": bool(final.get(task.id)),
        "calls": usage.get("calls", 0),
        "tokens": usage.get("prompt_tokens", 0) + usage.get("completion_tokens", 0),
        "seconds": usage.get("seconds", 0.0),
        "stage_calls": _stage_calls(record),
    }
