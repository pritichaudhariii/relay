from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from mender.sandbox import LocalSandbox

from relay.journal import FileContext, Paused, read, signal
from relay.roles import Role, as_list, run_role
from tests.conftest import Script, say, tool

ROLE = Role(
    name="finder",
    system="Find the file.",
    tools=("search", "view"),
    finish="answer",
    finish_description="Give the answer.",
    finish_schema={
        "type": "object",
        "properties": {"path": {"type": "string"}},
        "required": ["path"],
    },
    max_steps=4,
)


@pytest.fixture
def sandbox(tmp_path: Path) -> LocalSandbox:
    box = LocalSandbox(tmp_path)
    box.write("a.txt", "needle\n")
    return box


def test_a_role_uses_its_tools_and_finishes(sandbox: LocalSandbox) -> None:
    model = Script(tool("search", pattern="needle"), tool("answer", path="a.txt"))
    outcome = run_role(ROLE, "find it", sandbox, model)
    assert outcome.result == {"path": "a.txt"}
    assert outcome.usage.calls == 2 and outcome.usage.prompt_tokens == 200
    assert model.offered[0] == ["search", "view", "answer"]  # only its own tools
    assert "a.txt:1:needle" in outcome.trace[0]["calls"][0]["output"]
    assert "[step 1 of 4; 3 left]" in model.seen[1][-1]["content"]


def test_a_refused_result_is_sent_back_with_the_reason(sandbox: LocalSandbox) -> None:
    def validate(arguments: dict[str, Any]) -> str:
        return "" if arguments["path"] == "a.txt" else "That file does not exist."

    model = Script(tool("answer", path="b.txt"), tool("answer", path="a.txt"))
    outcome = run_role(ROLE, "find it", sandbox, model, validate=validate)
    assert outcome.result == {"path": "a.txt"}
    assert outcome.rejections == ["That file does not exist."]
    assert "Not accepted. That file does not exist." in model.seen[1][-1]["content"]


def test_a_role_that_never_produces_a_valid_result_ends_without_one(
    sandbox: LocalSandbox,
) -> None:
    wrong = tool("answer", path="b.txt")
    outcome = run_role(ROLE, "x", sandbox, Script(wrong, wrong, wrong), validate=lambda a: "no")
    assert outcome.result is None and len(outcome.rejections) == 3
    # missing arguments, prose, unknown tools and the step budget all end the same way
    model = Script(tool("answer"), say("it is a.txt"), tool("rm", path="a.txt"), say("done"))
    outcome = run_role(ROLE, "x", sandbox, model)
    assert outcome.result is None and outcome.usage.calls == 4
    assert outcome.rejections == ["missing path"]
    assert "Respond with a tool call" in model.seen[2][-1]["content"]
    assert "There is no tool named 'rm'" in model.seen[3][-1]["content"]


def test_lists_are_accepted_in_the_shapes_models_send_them() -> None:
    assert as_list(["a.py", " b.py ", ""]) == ["a.py", "b.py"]
    assert as_list('["a.py", "b.py"]') == ["a.py", "b.py"]
    assert as_list("- a.py\n- b.py") == ["a.py", "b.py"]
    assert as_list("a.py, b.py") == ["a.py", "b.py"]
    assert as_list(None) == [] and as_list(7) == []


def test_a_finished_step_is_not_run_again(tmp_path: Path) -> None:
    path = tmp_path / "run.json"
    ran: list[str] = []

    def work(name: str) -> dict[str, Any]:
        ran.append(name)
        return {"name": name, "pair": (1, 2)}

    first = FileContext(path)
    assert first.step("a", work, "a") == {"name": "a", "pair": [1, 2]}
    second = FileContext(path)  # a new process reading the same record
    assert second.step("a", work, "a") == {"name": "a", "pair": [1, 2]}
    assert second.step("b", work, "b")["name"] == "b"
    assert ran == ["a", "b"] and (second.replayed, second.executed) == (1, 1)
    assert not path.with_suffix(".json.tmp").exists()


def test_a_failed_step_leaves_no_record(tmp_path: Path) -> None:
    ctx = FileContext(tmp_path / "run.json")

    def explode() -> None:
        raise RuntimeError("quota")

    with pytest.raises(RuntimeError):
        ctx.step("a", explode)
    assert read(tmp_path / "run.json")["steps"] == []


def test_waiting_pauses_until_the_signal_arrives(tmp_path: Path) -> None:
    path = tmp_path / "run.json"
    ctx = FileContext(path)
    ctx.step("a", lambda: 1)
    with pytest.raises(Paused) as paused:
        ctx.wait_for("approve_plan")
    assert paused.value.waiting_for == "approve_plan"
    assert read(path)["waiting_for"] == "approve_plan"
    signal(path, "approve_plan", {"approved": True, "note": "go"})
    again = FileContext(path)
    assert again.step("a", lambda: 2) == 1
    assert again.wait_for("approve_plan") == {"approved": True, "note": "go"}
