"""The pipeline on steadfast: a worker dies mid-run and another one finishes the job.

Needs Postgres (``docker compose up -d`` in the steadfast repository, or the service
in CI). Skipped when no database answers.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from typing import Any

import pytest

from relay import durable
from relay.stages import Stages
from tests.conftest import APPROVE, FIX, PLAN, REPRODUCE, Script

psycopg = pytest.importorskip("psycopg")
steadfast = pytest.importorskip("steadfast")

DSN = os.environ.get("STEADFAST_DSN", "postgresql://steadfast:steadfast@localhost:54329/steadfast")
LEASE = 30.0


def database_answers() -> bool:
    try:
        psycopg.connect(DSN, connect_timeout=2).close()
    except psycopg.Error:
        return False
    return True


pytestmark = pytest.mark.skipif(not database_answers(), reason="Postgres is not running")


@pytest.fixture
def schema() -> Iterator[str]:
    name = f"t_{uuid.uuid4().hex[:12]}"
    yield name
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute(f'DROP SCHEMA IF EXISTS "{name}" CASCADE')


class WorkerDied(BaseException):
    """Not an Exception: nothing in the worker catches it, as nothing catches SIGKILL."""


def test_a_run_outlives_the_worker_that_started_it(
    job: dict[str, Any], opener: Any, schema: str
) -> None:
    clock = steadfast.VirtualClock()
    options = {"schema": schema, "clock": clock, "lease_s": LEASE, "heartbeat": False}
    posted: list[str] = []
    delivered: list[str] = []

    def announce(job: dict[str, Any], plan: dict[str, Any]) -> dict[str, Any]:
        posted.append(plan["summary"])
        return {"comment": "url"}

    def deliver(job: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
        delivered.append(result["patch"])
        return {"url": "https://example.test/pull/1"}

    def work(model: Script) -> int:
        return durable.work(
            DSN, Stages(model, opener=opener), announce=announce, deliver=deliver, **options
        )

    at = {"schema": schema, "clock": clock}
    run_id = durable.start(DSN, job, gates=("plan",), **at)

    # Worker one writes the plan, posts it, and lets go of the run: nothing is held
    # open while a person decides.
    first = Script(*PLAN)
    work(first)
    assert durable.status(DSN, run_id, **at)["status"] == "waiting"
    assert first.calls == 2 and posted == ["mean divides by n - 1"]

    durable.approve(DSN, run_id, "plan", True, "keep the docstring", **at)

    # Worker two writes the failing test, then dies in the middle of the coding stage.
    second = Script(*REPRODUCE, FIX[0], WorkerDied())
    with pytest.raises(WorkerDied):
        work(second)
    assert durable.status(DSN, run_id, **at)["status"] == "running"

    # Nobody else can take the run until the dead worker's lease runs out.
    assert work(Script()) == 0
    clock.advance(LEASE + 1)

    # Worker three replays the plan, the approval and the test from the journal, and
    # runs only what was never recorded: the coding stage, from its start, and the review.
    third = Script(*FIX, *APPROVE)
    work(third)
    run = durable.status(DSN, run_id, **at)
    assert run["status"] == "completed" and run["result"]["status"] == "delivered"
    assert third.calls == 3 and "keep the docstring" in third.seen[0][1]["content"]
    assert len(posted) == 1 and len(delivered) == 1  # posted once, delivered once
    assert run["result"]["rounds"][0]["test_passes"] is True
    assert "len(values)" in delivered[0]
