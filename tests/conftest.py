from __future__ import annotations

import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from mender.models import Reply, ToolCall
from mender.sandbox import LocalSandbox, Sandbox

PY = sys.executable

BUGGY = '''def mean(values):
    """Return the arithmetic mean of a non-empty list."""
    return sum(values) / (len(values) - 1)
'''

ISSUE = "mean() is wrong\n\nmean([1, 2, 3]) returns 3.0. It should return 2.0."

REPRO_TEST = "from stats.core import mean\n\n\ndef test_three():\n    assert mean([1, 2, 3]) == 2\n"
REPRO_COMMAND = f"{PY} -m pytest -q -p no:cacheprovider tests/test_repro.py"


@pytest.fixture
def template(tmp_path: Path) -> Path:
    """A tiny git repository with one bug in it."""
    sandbox = LocalSandbox(tmp_path / "template")
    sandbox.root.mkdir()
    sandbox.write("stats/__init__.py", "")
    sandbox.write("stats/core.py", BUGGY)
    sandbox.write("tests/test_core.py", "def test_nothing():\n    assert True\n")
    setup = (
        "git init -q && git config user.email t@example.com && git config user.name t "
        "&& git add -A && git commit -q -m start"
    )
    assert sandbox.run(setup).ok
    return Path(sandbox.root)


@pytest.fixture
def opener(template: Path) -> Iterator[Callable[[dict[str, Any]], Sandbox]]:
    """Each call gives a fresh copy of the template, as a container start would."""
    opened: list[LocalSandbox] = []

    def open_one(job: dict[str, Any]) -> Sandbox:
        sandbox = LocalSandbox()
        assert sandbox.run(f"cp -R '{template}/.' .").ok
        opened.append(sandbox)
        return sandbox

    yield open_one
    for sandbox in opened:
        sandbox.close()


@pytest.fixture
def job() -> dict[str, Any]:
    return {"id": "job-1", "issue": ISSUE, "image": "unused"}


def tool(name: str, **arguments: Any) -> Reply:
    call = ToolCall(f"call_{name}", name, arguments)
    message = {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {"id": call.id, "type": "function", "function": {"name": name, "arguments": "{}"}}
        ],
    }
    return Reply(None, [call], message, prompt_tokens=100, completion_tokens=10)


def say(text: str) -> Reply:
    return Reply(
        text, [], {"role": "assistant", "content": text}, prompt_tokens=100, completion_tokens=5
    )


class Script:
    """A model that plays back replies in order and records what it was shown."""

    def __init__(self, *replies: Reply | BaseException) -> None:
        self.replies = list(replies)
        self.seen: list[list[dict[str, Any]]] = []
        self.offered: list[list[str]] = []

    @property
    def calls(self) -> int:
        return len(self.seen)

    def complete(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> Reply:
        self.seen.append([dict(m) for m in messages])
        self.offered.append([t["function"]["name"] for t in tools])
        if len(self.seen) > len(self.replies):
            raise AssertionError(f"the script has no reply number {len(self.seen)}")
        reply = self.replies[len(self.seen) - 1]
        if isinstance(reply, BaseException):
            raise reply
        return reply


# Replies that take the tiny repository through each stage.
PLAN = [
    tool("search", pattern="def mean"),
    tool("submit_plan", summary="mean divides by n - 1", files=["stats/core.py"],
         steps=["divide by len(values)"], expected="mean([1, 2, 3]) == 2.0"),
]  # fmt: skip
REPRODUCE = [
    tool("create", path="tests/test_repro.py", content=REPRO_TEST),
    tool("submit_test", command=REPRO_COMMAND, explanation="mean of three numbers"),
]
FIX = [
    tool("edit", path="stats/core.py", old="(len(values) - 1)", new="len(values)"),
    tool("submit", summary="divide by the count"),
]
WRONG_FIX = [
    tool("edit", path="stats/core.py", old="(len(values) - 1)", new="(len(values) + 1)"),
    tool("submit", summary="changed the divisor"),
]
APPROVE = [tool("submit_review", verdict="approve", comments="")]
SEND_BACK = [
    tool("submit_review", verdict="request_changes",
         comments="The divisor is still wrong: divide by len(values), not len(values) + 1."),
]  # fmt: skip
REWORK = [
    tool("edit", path="stats/core.py", old="(len(values) + 1)", new="len(values)"),
    tool("submit", summary="divide by the count"),
]
