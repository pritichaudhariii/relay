"""Command line."""

from __future__ import annotations

import argparse
import gzip
import json
import os
import sys
import uuid
from collections.abc import Sequence
from dataclasses import asdict
from pathlib import Path
from typing import Any

from mender.models import ChatModel, ProviderError, QuotaExhausted, load_env

from relay import __version__
from relay.journal import FileContext, Paused, read, signal
from relay.pipeline import GATES, pipeline
from relay.stages import Settings, StageError, Stages

SUBSET = Path("benchmarks/verified-30.json")


def home() -> Path:
    return Path(os.environ.get("RELAY_HOME", Path.home() / ".relay"))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="relay", description="Takes an issue to a reviewed pull request."
    )
    parser.add_argument("--version", action="version", version=f"relay {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="start a run for a GitHub issue")
    run.add_argument("issue", help="owner/name#number, or the issue's URL")
    run.add_argument("--model", required=True, help="<provider>:<model>")
    run.add_argument("--image", default="python:3.12", help="base container image")
    run.add_argument("--setup", default="", help="shell command that installs the project")
    run.add_argument(
        "--gates", default="plan,deliver",
        help="comma-separated points that wait for approval: plan, deliver, or none",
    )  # fmt: skip
    run.add_argument("--min-interval", type=float, default=0.0)
    run.add_argument("--max-rework", type=int, default=1)
    run.set_defaults(fn=_run)

    for name, approved in (("approve", True), ("reject", False)):
        decide = sub.add_parser(name, help=f"{name} a waiting run at a gate, then continue it")
        decide.add_argument("run")
        decide.add_argument("gate", choices=GATES)
        decide.add_argument("--note", default="", help="guidance or the reason")
        decide.set_defaults(fn=_decide, approved=approved)

    resume = sub.add_parser("resume", help="continue a run from its record")
    resume.add_argument("run")
    resume.set_defaults(fn=_resume)

    show = sub.add_parser("show", help="print what a run has done so far")
    show.add_argument("run")
    show.set_defaults(fn=_show)

    sub.add_parser("list", help="list runs").set_defaults(fn=_list)

    bench = sub.add_parser("bench", help="SWE-bench Verified: run and score the pipeline")
    actions = bench.add_subparsers(dest="action", required=True)
    brun = actions.add_parser("run", help="run the pipeline on the subset (resumable)")
    brun.add_argument("--model", required=True)
    brun.add_argument("--name", default="", help="run name; defaults to <model>__pipeline")
    brun.add_argument("--min-interval", type=float, default=4.2)
    brun.add_argument("--limit", type=int)
    brun.add_argument("--max-rework", type=int, default=1)
    brun.set_defaults(fn=_bench_run)
    bscore = actions.add_parser("score", help="score a run with the official evaluation")
    bscore.add_argument("name")
    bscore.set_defaults(fn=_bench_score)

    report = sub.add_parser("report", help="render results as Markdown and a chart")
    report.add_argument("--out", type=Path, default=Path("docs/RESULTS.md"))
    report.add_argument("--chart", type=Path, default=Path("docs/results.svg"))
    report.set_defaults(fn=_report)

    args = parser.parse_args(argv)
    load_env()
    try:
        return int(args.fn(args))
    except StageError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


# -- runs on GitHub issues ----------------------------------------------------------------


def _paths(run_id: str) -> tuple[Path, Path]:
    folder = home() / run_id
    if not (folder / "job.json").exists():
        raise SystemExit(f"no run named {run_id!r} in {home()}")
    return folder / "job.json", folder / "run.json"


def _run(args: argparse.Namespace) -> int:
    from relay import github
    from relay.stages import prepare_image

    repo, number = github.parse_reference(args.issue)
    gates = tuple(g for g in args.gates.split(",") if g and g != "none")
    unknown = [g for g in gates if g not in GATES]
    if unknown:
        raise SystemExit(f"unknown gate {unknown[0]!r}; choose from {', '.join(GATES)}")
    ChatModel(args.model)  # fail on a bad model or a missing key before doing any work
    run_id = f"{repo.split('/')[1]}-{number}-{uuid.uuid4().hex[:6]}"
    folder = home() / run_id
    issue = github.fetch_issue(repo, number)
    commit = github.clone(repo, folder / "repo")
    print(f"{run_id}: preparing the workspace", file=sys.stderr)
    image = prepare_image(folder / "repo", args.image, args.setup)
    job = {
        "id": run_id,
        "issue": f"{issue['title']}\n\n{issue.get('body') or ''}",
        "image": image,
        "workdir": "/workspace",
        "github": {
            "repo": repo, "issue": number, "title": issue["title"], "url": issue["url"],
            "checkout": str(folder / "repo"), "commit": commit,
        },
        "model": args.model,
        "min_interval": args.min_interval,
        "gates": list(gates),
        "settings": asdict(Settings(max_rework=args.max_rework)),
    }  # fmt: skip
    (folder / "job.json").write_text(json.dumps(job, indent=1) + "\n", encoding="utf-8")
    return _advance(run_id)


def _advance(run_id: str) -> int:
    from relay import github

    job_path, record = _paths(run_id)
    job = json.loads(job_path.read_text(encoding="utf-8"))
    stages = Stages(ChatModel(job["model"], job["min_interval"]), Settings(**job["settings"]))
    ctx = FileContext(record)
    try:
        result = pipeline(
            ctx, job, stages, gates=tuple(job["gates"]),
            announce=github.post_plan, deliver=github.open_pull_request,
        )  # fmt: skip
    except Paused as pause:
        gate = pause.waiting_for.removeprefix("approve_")
        print(f"{run_id}: waiting for approval at {gate!r}")
        print(f"  relay show {run_id}\n  relay approve {run_id} {gate}")
        return 0
    except (QuotaExhausted, ProviderError) as exc:
        print(f"{run_id}: stopped ({exc}). Continue with: relay resume {run_id}", file=sys.stderr)
        return 3
    ctx.finish(result)
    print(f"{run_id}: {result['status']}")
    if result.get("delivered"):
        print(f"  {result['delivered']['url']}")
    return 0 if result["status"] in ("delivered", "ready") else 1


def _decide(args: argparse.Namespace) -> int:
    _, record = _paths(args.run)
    waiting = read(record).get("waiting_for")
    if waiting != f"approve_{args.gate}":
        raise SystemExit(f"{args.run} is not waiting at {args.gate!r} (waiting for: {waiting})")
    signal(record, waiting, {"approved": args.approved, "note": args.note})
    return _advance(args.run)


def _resume(args: argparse.Namespace) -> int:
    return _advance(args.run)


def describe(record: dict[str, Any]) -> list[str]:
    """One line per finished step of a run."""
    lines = []
    for step in record["steps"]:
        name, result = step["name"], step["result"]
        stage = name.split("_")[0]
        calls = result.get("usage", {}).get("calls") if isinstance(result, dict) else None
        if stage == "plan":
            detail = ", ".join(result["files"]) if result.get("ok") else "no plan"
        elif stage == "reproduce":
            detail = result["command"] if result.get("ok") else "no failing test written"
        elif stage == "code":
            changed = result["patch"].count("\ndiff --git") + result["patch"].startswith("diff")
            detail = f"{result['exit']}, {changed} file(s) changed"
        elif stage == "check":
            detail = (
                ("test passes" if result["passes"] else "test FAILS")
                if result["ran"]
                else "no test"
            )
        elif stage == "review":
            detail = result["verdict"] + (
                f": {result['comments'][:140]}" if result["comments"] else ""
            )
        else:
            detail = json.dumps(result)[:140]
        cost = f"{calls:>3} calls" if calls is not None else " " * 9
        lines.append(f"  {name:<14} {cost}  {detail}")
    return lines


def _show(args: argparse.Namespace) -> int:
    job_path, record_path = _paths(args.run)
    job = json.loads(job_path.read_text(encoding="utf-8"))
    record = read(record_path)
    print(f"{args.run}  {job['github']['url']}")
    print("\n".join(describe(record)))
    plan = next((s["result"] for s in record["steps"] if s["name"] == "plan"), None)
    if record.get("waiting_for") == "approve_plan" and plan:
        from relay.stages import format_plan

        print("\nPlan awaiting approval:\n" + format_plan(plan))
    if record.get("waiting_for") == "approve_deliver":
        code = [s["result"] for s in record["steps"] if s["name"].startswith("code_")]
        print("\nChange awaiting approval:\n" + code[-1]["patch"])
    if record.get("waiting_for"):
        print(f"\nwaiting for: {record['waiting_for']}")
    elif "result" in record:
        print(f"\nresult: {record['result']['status']}")
    return 0


def _list(args: argparse.Namespace) -> int:
    for job_path in sorted(home().glob("*/job.json")):
        record = read(job_path.with_name("run.json"))
        state = (
            record["result"]["status"]
            if "result" in record
            else (record.get("waiting_for") or "stopped")
        )
        print(f"{job_path.parent.name:<40} {state}")
    return 0


# -- benchmark ----------------------------------------------------------------------------


def _task_ids() -> list[str]:
    subset = json.loads(SUBSET.read_text(encoding="utf-8"))
    return [task for task in subset["tasks"] if task not in subset.get("excluded", {})]


def _bench_run(args: argparse.Namespace) -> int:
    from mender.bench import load_tasks

    from relay import bench

    name = args.name or f"{args.model.split(':', 1)[-1]}__pipeline"
    stages = Stages(ChatModel(args.model, args.min_interval), Settings(max_rework=args.max_rework))
    tasks = load_tasks(_task_ids())[: args.limit]
    completed, stopped = bench.run(tasks, stages, Path("runs") / name)
    print(f"{completed} of {len(tasks)} tasks done in runs/{name}")
    if stopped:
        print(f"stopped: {stopped[:300]}\nrun the same command to resume", file=sys.stderr)
        return 3
    return 0


def _bench_score(args: argparse.Namespace) -> int:
    from mender.bench import load_tasks

    from relay import bench

    records = bench.load(Path("runs") / args.name)
    if not records:
        raise SystemExit(f"no finished tasks in runs/{args.name}")
    rows = bench.score(args.name, load_tasks(list(records)), records, Path("runs/_eval"))
    model, _, config = args.name.partition("__")
    Path("results").mkdir(exist_ok=True)
    Path(f"results/{args.name}.json").write_text(
        json.dumps({"name": args.name, "model": model, "config": config, "rows": rows}, indent=1)
        + "\n",
        encoding="utf-8",
    )
    with gzip.open(f"results/{args.name}.records.json.gz", "wt", encoding="utf-8") as archive:
        json.dump(records, archive)
    done = sum(r["resolved"] for r in rows)
    first = sum(r["first_resolved"] for r in rows)
    print(f"{args.name}: {done} of {len(rows)} resolved ({first} after the first round)")
    return 0


def _report(args: argparse.Namespace) -> int:
    from relay import report

    results = [
        json.loads(p.read_text(encoding="utf-8")) for p in sorted(Path("results").glob("*.json"))
    ]
    pipelines = [r for r in results if "first_resolved" in (r["rows"] or [{}])[0]]
    baselines = [r for r in results if r not in pipelines]
    if not pipelines:
        raise SystemExit("no scored pipeline runs in results/")
    args.chart.write_text(report.render_chart(pipelines, baselines) + "\n", encoding="utf-8")
    args.out.write_text(
        report.render_markdown(pipelines, baselines, args.chart.name) + "\n", encoding="utf-8"
    )
    print(f"{len(pipelines)} pipeline run(s) in {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
