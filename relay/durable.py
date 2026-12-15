"""Run the pipeline on steadfast, for runs that must survive the process.

With the file record, a run continues when someone runs the command again. On steadfast
the run lives in Postgres: any worker can pick it up, a worker that dies is replaced
when its lease runs out, and an approval is a signal that can arrive days later while
no process is held open. The pipeline function is the same one; steadfast's ``Context``
provides the same ``step`` and ``wait_for``.

Needs the ``durable`` extra and a Postgres database (steadfast ships a compose file).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from relay.pipeline import pipeline
from relay.stages import Stages

WORKFLOW = "relay"


def workflow(
    stages: Stages,
    *,
    announce: Callable[[dict[str, Any], dict[str, Any]], Any] | None = None,
    deliver: Callable[[dict[str, Any], dict[str, Any]], Any] | None = None,
) -> Callable[[Any, dict[str, Any]], dict[str, Any]]:
    """The pipeline as a steadfast workflow. The gates travel with the job."""

    def run(ctx: Any, payload: dict[str, Any]) -> dict[str, Any]:
        return pipeline(
            ctx, payload["job"], stages,
            gates=tuple(payload.get("gates", ())), announce=announce, deliver=deliver,
        )  # fmt: skip

    return run


def start(dsn: str, job: dict[str, Any], gates: tuple[str, ...] = (), **runtime: Any) -> str:
    from steadfast import Runtime

    handle = Runtime(dsn, **runtime)
    try:
        return str(handle.start(WORKFLOW, {"job": job, "gates": list(gates)}, run_id=job["id"]))
    finally:
        handle.close()


def approve(
    dsn: str, run_id: str, gate: str, approved: bool, note: str = "", **runtime: Any
) -> None:
    from steadfast import Runtime

    handle = Runtime(dsn, **runtime)
    try:
        handle.signal(run_id, f"approve_{gate}", {"approved": approved, "note": note})
    finally:
        handle.close()


def status(dsn: str, run_id: str, **runtime: Any) -> dict[str, Any]:
    from steadfast import Runtime

    handle = Runtime(dsn, **runtime)
    try:
        return dict(handle.get(run_id))
    finally:
        handle.close()


def work(
    dsn: str,
    stages: Stages,
    *,
    announce: Callable[[dict[str, Any], dict[str, Any]], Any] | None = None,
    deliver: Callable[[dict[str, Any], dict[str, Any]], Any] | None = None,
    **worker_options: Any,
) -> int:
    """Advance every run that can make progress. Returns how many runs were picked up.

    A stage takes minutes, so the worker holds a two-minute lease and renews it while
    the stage runs. If the worker dies, another one takes the run when the lease ends.
    """
    from steadfast import Worker

    options = {"lease_s": 120.0, "heartbeat": True, **worker_options}
    worker = Worker(
        dsn, {WORKFLOW: workflow(stages, announce=announce, deliver=deliver)}, **options
    )
    try:
        return int(worker.run_until_idle())
    finally:
        worker.close()
