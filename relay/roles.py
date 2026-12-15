"""A role: one model, a small set of tools, and one way to finish.

Each stage of the pipeline other than coding is a role. A role works in a sandbox
through tools until it calls its finishing tool with a structured result, or runs out
of steps. The finishing call is checked before it is accepted, so a plan naming files
that do not exist or a "failing" test that passes is sent back with the reason.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from typing import Any, Protocol

from mender.context import elide
from mender.models import Reply
from mender.sandbox import Sandbox
from mender.tools import Tool, Toolbox, call, clip

TRACE_CHARS = 1500  # how much of each tool output is kept in the run's record
MAX_REJECTIONS = 2


class Model(Protocol):
    def complete(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> Reply: ...


@dataclass
class Usage:
    calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    seconds: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class Role:
    name: str
    system: str
    tools: tuple[str, ...]  # names from the sandbox tool set
    finish: str  # name of the finishing tool
    finish_description: str
    finish_schema: dict[str, Any]
    max_steps: int


@dataclass
class Outcome:
    result: dict[str, Any] | None  # the accepted finishing call, or None if there was none
    trace: list[dict[str, Any]] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)
    rejections: list[str] = field(default_factory=list)


def _spec(name: str, description: str, parameters: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {"name": name, "description": description, "parameters": parameters},
    }


def run_role(
    role: Role,
    task: str,
    sandbox: Sandbox,
    model: Model,
    *,
    validate: Callable[[dict[str, Any]], str] | None = None,
    keep_recent: int = 6,
    command_timeout_s: float = 90.0,
) -> Outcome:
    """Run one role to its finishing call.

    ``validate`` receives the finishing arguments and returns a problem to send back, or
    an empty string to accept. After ``MAX_REJECTIONS`` refusals the role ends with no
    result: a stage that cannot produce a valid result should fail visibly, not pass an
    invalid one downstream.
    """
    toolbox = Toolbox(sandbox, timeout_s=command_timeout_s)
    available: dict[str, Tool] = {t.name: t for t in toolbox.tools("full")}
    tools = {name: available[name] for name in role.tools}
    specs = [t.spec() for t in tools.values()]
    specs.append(_spec(role.finish, role.finish_description, role.finish_schema))
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": role.system},
        {"role": "user", "content": task},
    ]
    outcome = Outcome(result=None)
    started = time.monotonic()

    for index in range(1, role.max_steps + 1):
        reply = model.complete(elide(messages, keep_recent), specs)
        outcome.usage.calls += 1
        outcome.usage.prompt_tokens += reply.prompt_tokens
        outcome.usage.completion_tokens += reply.completion_tokens
        messages.append(reply.message)
        step: dict[str, Any] = {"index": index, "content": reply.content, "calls": []}
        outcome.trace.append(step)

        if not reply.tool_calls:
            messages.append(
                {
                    "role": "user",
                    "content": f"Respond with a tool call. When you are done, call {role.finish}.",
                }
            )
            continue

        finished = False
        for tool_call in reply.tool_calls:
            if tool_call.error:
                output = f"{tool_call.error}. Send the arguments again as one JSON object."
            elif tool_call.name == role.finish:
                arguments = dict(tool_call.arguments)
                missing = [k for k in role.finish_schema["required"] if k not in arguments]
                problem = (
                    f"missing {', '.join(missing)}"
                    if missing
                    else (validate(arguments) if validate else "")
                )
                if problem and len(outcome.rejections) < MAX_REJECTIONS:
                    outcome.rejections.append(problem)
                    output = f"Not accepted. {problem}"
                elif problem:
                    outcome.rejections.append(problem)
                    output = "Not accepted."
                    finished = True
                else:
                    outcome.result = arguments
                    output = "Accepted."
                    finished = True
            elif tool_call.name not in tools:
                names = ", ".join([*tools, role.finish])
                output = f"There is no tool named {tool_call.name!r}. Tools: {names}."
            else:
                output = call(tools[tool_call.name], dict(tool_call.arguments))
            step["calls"].append(
                {
                    "name": tool_call.name,
                    "arguments": tool_call.arguments,
                    "output": clip(output, TRACE_CHARS),
                }
            )
            messages.append({"role": "tool", "tool_call_id": tool_call.id, "content": output})
        if finished:
            break
        left = role.max_steps - index
        note = f"\n[step {index} of {role.max_steps}; {left} left]"
        if left <= 2:
            note += f" Finish now: call {role.finish}."
        messages[-1] = {**messages[-1], "content": messages[-1]["content"] + note}

    outcome.usage.seconds = round(time.monotonic() - started, 1)
    return outcome


def as_list(value: Any) -> list[str]:
    """Models send lists as lists, as JSON strings, or as lines of text. Accept all three."""
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    if isinstance(value, str):
        text = value.strip()
        if text.startswith("["):
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError:
                parsed = None
            if isinstance(parsed, list):
                return [str(item).strip() for item in parsed if str(item).strip()]
        parts = text.replace(",", "\n").splitlines()
        return [p.strip(" -*\t") for p in parts if p.strip(" -*\t")]
    return []
