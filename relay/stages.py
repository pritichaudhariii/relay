"""The stages of the pipeline.

    plan → reproduce → code → check → review

Every stage is a function from JSON to JSON. A stage never relies on a container left
behind by the one before it: it starts a clean sandbox and applies the patches it was
handed. That is what lets a run stop after any stage (for a person's approval, a spent
quota, or a crash) and continue later from its record alone.
"""

from __future__ import annotations

import shlex
import subprocess
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from mender.agent import Config, solve
from mender.models import ProviderError, QuotaExhausted
from mender.sandbox import DockerSandbox, Sandbox, SandboxError
from mender.tools import clip

from relay.roles import Model, Role, as_list, run_role

STRING = {"type": "string"}
LIST = {"type": "array", "items": {"type": "string"}}


class StageError(RuntimeError):
    """A stage could not do its work for a reason that is not the model's answer."""


@dataclass(frozen=True)
class Settings:
    plan_steps: int = 10
    reproduce_steps: int = 12
    code_steps: int = 25
    rework_steps: int = 15
    review_steps: int = 6
    max_rework: int = 1
    reproduce: bool = True
    review: bool = True
    command_timeout_s: float = 90.0


def is_test_path(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return (
        "/tests/" in f"/{path}"
        or "/test/" in f"/{path}"
        or name.startswith("test_")
        or name.endswith("_test.py")
        or name == "conftest.py"
    )


# -- sandboxes ------------------------------------------------------------------------


def prepare_image(repo: Path, base_image: str, setup: str) -> str:
    """Build an image holding the repository with its dependencies installed.

    Setup needs the network (it downloads packages); the stages must not have it. So
    setup runs once, in a container with network access, and the result is saved as an
    image that every stage then starts from with the network off.
    """
    tag = f"relay-workspace:{uuid.uuid4().hex[:12]}"
    with DockerSandbox(base_image, workdir="/workspace", network=True) as sandbox:
        sandbox.copy_in(repo)
        sandbox.run("git config --global --add safe.directory /workspace", 30)
        if setup:
            done = sandbox.run(setup, 900)
            if not done.ok:
                raise StageError(f"setup failed:\n{done.output[-2000:]}")
        saved = subprocess.run(["docker", "commit", sandbox.name, tag], capture_output=True)
        if saved.returncode != 0:
            raise StageError(saved.stderr.decode(errors="replace").strip())
    return tag


def _apply(sandbox: Sandbox, patch: str, what: str) -> None:
    if not patch.strip():
        return
    sandbox.write(".relay.patch", patch if patch.endswith("\n") else patch + "\n")
    done = sandbox.run(
        "git apply --whitespace=nowarn .relay.patch; s=$?; rm -f .relay.patch; exit $s"
    )
    if not done.ok:
        raise StageError(f"the {what} does not apply:\n{done.output[-1500:]}")


def docker_sandbox(job: dict[str, Any]) -> Sandbox:
    try:
        return DockerSandbox(
            job["image"], workdir=job.get("workdir", "/testbed"), activate=job.get("activate", "")
        )
    except SandboxError as exc:
        raise StageError(str(exc)) from exc


@contextmanager
def workspace(
    job: dict[str, Any],
    opener: Callable[[dict[str, Any]], Sandbox] = docker_sandbox,
    *,
    test_patch: str = "",
    patch: str = "",
) -> Iterator[Sandbox]:
    """A clean checkout with the reproduction test committed and ``patch`` applied on top.

    Committing the test means ``git diff HEAD`` afterwards is the fix and nothing else.
    """
    sandbox = opener(job)
    try:
        if test_patch.strip():
            _apply(sandbox, test_patch, "reproduction test")
            done = sandbox.run(
                "git add -A . && git -c user.name=relay -c user.email=relay@localhost "
                "commit -q -m 'reproduction test'"
            )
            if not done.ok:
                raise StageError(f"could not commit the reproduction test:\n{done.output[-800:]}")
        _apply(sandbox, patch, "patch")
        yield sandbox
    finally:
        sandbox.close()


NOISE = ("__pycache__/", ".pytest_cache/", ".mypy_cache/", ".ruff_cache/", ".relay.patch")


def _changed(sandbox: Sandbox) -> list[str]:
    """Paths that differ from the last commit, including new files, without caches."""
    lines = sandbox.run("git status --porcelain --untracked-files=all").output.splitlines()
    paths = [line[3:].split(" -> ")[-1].strip('"') for line in lines if len(line) > 3]
    return [p for p in paths if not p.endswith(".pyc") and not any(n in p for n in NOISE)]


def _source_diff(sandbox: Sandbox, exclude: list[str]) -> str:
    skip = " ".join(shlex.quote(f":(exclude){path}") for path in exclude)
    return str(sandbox.run(f"git diff HEAD --no-color -- . {skip}").output)


# -- roles ----------------------------------------------------------------------------

PLANNER = Role(
    name="planner",
    system="""You are a senior engineer reading a bug report for a repository you have not seen.
Your job is to work out where the problem is and how to fix it. You do not change anything.

Find the code the issue is about: search first, then read. Decide which file or files
need to change and what the change is. Then call submit_plan.

Keep the plan short and specific. Name real files and real functions. If the issue
states the expected behaviour, repeat it exactly; the fix will be judged against it.
Always respond with a tool call. You have a limited number of steps.""",
    tools=("search", "view"),
    finish="submit_plan",
    finish_description="Hand the plan to the engineers who will write the test and the fix.",
    finish_schema={
        "type": "object",
        "properties": {
            "summary": {**STRING, "description": "The cause of the bug, in one or two sentences"},
            "files": {**LIST, "description": "Source files that need to change"},
            "steps": {**LIST, "description": "The change to make, as short steps"},
            "expected": {**STRING, "description": "The behaviour the fix must produce"},
        },
        "required": ["summary", "files", "steps"],
    },
    max_steps=10,
)

TESTER = Role(
    name="tester",
    system="""You are a test engineer. A bug has been reported and analysed; it is not fixed yet.
Write one test that reproduces it: a test that FAILS now because of the bug and will PASS
once the bug is fixed as the issue asks.

How to work:
1. Find where the project's existing tests for this code live and how they are run.
2. Add your test there, in the existing style. Add to an existing test file when one fits.
3. Run it and confirm it fails for the reason in the issue, not because of a typo or a
   missing import.
4. Call submit_test with the exact shell command that runs only your test.

Change test files only, inside the project's test directory. Do not fix the bug.
Delete any scratch files you created before you finish.
Always respond with a tool call. You have a limited number of steps.""",
    tools=("bash", "search", "view", "edit", "create"),
    finish="submit_test",
    finish_description="Hand over the failing test and the command that runs it.",
    finish_schema={
        "type": "object",
        "properties": {
            "command": {**STRING, "description": "Shell command that runs only the new test"},
            "explanation": {**STRING, "description": "What the test checks, in one sentence"},
        },
        "required": ["command"],
    },
    max_steps=12,
)

REVIEWER = Role(
    name="reviewer",
    system="""You are reviewing a colleague's fix for a reported bug before it is merged.
You are given the issue, the plan, the diff, and the result of the reproduction test.
The diff is already applied in the repository in front of you.

Check, in this order:
1. Does the change produce the behaviour the issue asks for, in every case it mentions?
2. Could it break existing behaviour that callers rely on?
3. Is it the smallest change that fixes the cause, in the right place?

Read the code around the change before you decide; run something if that settles a doubt.
Approve a fix that is correct even if you would have written it differently. Request
changes only for a concrete defect, and say exactly what is wrong and what to do instead.
Always respond with a tool call. You have a limited number of steps.""",
    tools=("bash", "search", "view"),
    finish="submit_review",
    finish_description="Give the verdict.",
    finish_schema={
        "type": "object",
        "properties": {
            "verdict": {**STRING, "enum": ["approve", "request_changes"]},
            "comments": {**STRING, "description": "What is wrong and what to do instead"},
        },
        "required": ["verdict"],
    },
    max_steps=6,
)

# Output that means the command did not run the test at all.
NOT_A_TEST_FAILURE = (
    "no tests ran",
    "Ran 0 tests",
    "SyntaxError",
    "IndentationError",
    "file or directory not found",
    "ImportError while loading",
    "command not found",
    "No such file or directory",
)


def _stage_record(outcome: Any) -> dict[str, Any]:
    return {
        "usage": outcome.usage.to_dict(),
        "trace": outcome.trace,
        "rejections": outcome.rejections,
    }


def format_plan(plan: dict[str, Any]) -> str:
    if not plan.get("ok"):
        return ""
    lines = [plan["summary"], "", "Files: " + ", ".join(plan["files"]), "", "Steps:"]
    lines += [f"{n}. {step}" for n, step in enumerate(plan["steps"], 1)]
    if plan.get("expected"):
        lines += ["", f"Expected behaviour: {plan['expected']}"]
    if plan.get("note"):
        lines += ["", f"Note from the person who approved this plan: {plan['note']}"]
    return "\n".join(lines)


class Stages:
    """The stage functions, bound to a model and settings."""

    def __init__(
        self,
        model: Model,
        settings: Settings | None = None,
        opener: Callable[[dict[str, Any]], Sandbox] = docker_sandbox,
    ) -> None:
        self.model = model
        self.settings = settings or Settings()
        self.opener = opener

    # -- plan -------------------------------------------------------------------------

    def plan(self, job: dict[str, Any]) -> dict[str, Any]:
        role = replace(PLANNER, max_steps=self.settings.plan_steps)
        with workspace(job, self.opener) as sandbox:

            def validate(arguments: dict[str, Any]) -> str:
                files = as_list(arguments.get("files"))
                if not files:
                    return "Name at least one file that needs to change."
                missing = [f for f in files if not sandbox.run(f"test -f {shlex.quote(f)}", 20).ok]
                if missing:
                    return (
                        f"These files do not exist: {', '.join(missing)}. Use paths relative "
                        "to the repository root, as search prints them."
                    )
                if not as_list(arguments.get("steps")):
                    return "Give the change to make as at least one step."
                return ""

            task = (
                f"Analyse this issue and plan the fix.\n\n<issue>\n{job['issue'].strip()}\n</issue>"
            )
            outcome = run_role(
                role, task, sandbox, self.model,
                validate=validate, command_timeout_s=self.settings.command_timeout_s,
            )  # fmt: skip
        record = _stage_record(outcome)
        if outcome.result is None:
            return {"ok": False, **record}
        return {
            "ok": True,
            "summary": str(outcome.result.get("summary", "")).strip(),
            "files": as_list(outcome.result.get("files")),
            "steps": as_list(outcome.result.get("steps")),
            "expected": str(outcome.result.get("expected", "")).strip(),
            **record,
        }

    # -- reproduce --------------------------------------------------------------------

    def reproduce(self, job: dict[str, Any], plan: dict[str, Any]) -> dict[str, Any]:
        role = replace(TESTER, max_steps=self.settings.reproduce_steps)
        accepted: dict[str, Any] = {}
        with workspace(job, self.opener) as sandbox:

            def validate(arguments: dict[str, Any]) -> str:
                command = str(arguments.get("command", "")).strip()
                if not command:
                    return "Give the shell command that runs your test."
                changed = _changed(sandbox)
                if not changed:
                    return "You have not added or changed any test file."
                outside = [path for path in changed if not is_test_path(path)]
                if outside:
                    return (
                        f"Only test files may change, but these did: {', '.join(outside)}. "
                        "Undo those changes (git checkout, or delete new files)."
                    )
                done = sandbox.run(command, self.settings.command_timeout_s)
                tail = clip(done.output.strip(), 1500)
                if done.timed_out:
                    return f"The command timed out. Run only your test.\n{tail}"
                if done.exit_code == 0:
                    return (
                        "The test passes, so it does not reproduce the bug. It has to fail "
                        f"before the fix.\n{tail}"
                    )
                broken = next((m for m in NOT_A_TEST_FAILURE if m in done.output), "")
                if broken:
                    return (
                        f"The command failed without running the test ({broken!r}). Fix the "
                        f"test or the command.\n{tail}"
                    )
                accepted.update(command=command, output=tail, files=changed)
                return ""

            task = (
                "Write a test that reproduces this issue.\n\n"
                f"<issue>\n{job['issue'].strip()}\n</issue>"
            )
            if plan.get("ok"):
                task += f"\n\n<analysis>\n{format_plan(plan)}\n</analysis>"
            outcome = run_role(
                role, task, sandbox, self.model,
                validate=validate, command_timeout_s=self.settings.command_timeout_s,
            )  # fmt: skip
            test_patch = ""
            if outcome.result is not None:
                files = " ".join(shlex.quote(path) for path in accepted["files"])
                test_patch = sandbox.run(
                    f"git add -- {files} && git diff --cached HEAD --no-color"
                ).output
        record = _stage_record(outcome)
        if outcome.result is None or not test_patch.strip():
            return {"ok": False, **record}
        return {
            "ok": True,
            "command": accepted["command"],
            "files": accepted["files"],
            "failing_output": accepted["output"],
            "explanation": str(outcome.result.get("explanation", "")).strip(),
            "test_patch": test_patch,
            **record,
        }

    # -- code -------------------------------------------------------------------------

    def code(
        self,
        job: dict[str, Any],
        plan: dict[str, Any],
        repro: dict[str, Any],
        previous_patch: str = "",
        feedback: str = "",
    ) -> dict[str, Any]:
        rework = bool(previous_patch.strip())
        issue = job["issue"].strip()
        if plan.get("ok"):
            issue += (
                "\n\nA colleague has analysed this issue. Their analysis may be wrong; the "
                f"issue text above is the authority.\n<analysis>\n{format_plan(plan)}\n</analysis>"
            )
        if repro.get("ok"):
            issue += (
                "\n\nA test that reproduces the issue has been added in "
                f"{', '.join(repro['files'])}. It fails now and should pass after your fix. "
                f"Run it with:\n{repro['command']}\nDo not edit or delete those files."
            )
        if rework:
            issue += (
                "\n\nA first version of the fix is already applied in the repository "
                "(see `git diff`). A reviewer asked for changes:\n"
                f"<review>\n{feedback.strip()}\n</review>\n"
                "Address the review. Keep what is right in the current change."
            )
        steps = self.settings.rework_steps if rework else self.settings.code_steps
        config = Config(
            name="relay", max_steps=steps, command_timeout_s=self.settings.command_timeout_s
        )
        test_files = list(repro.get("files", [])) if repro.get("ok") else []
        with workspace(
            job, self.opener, test_patch=repro.get("test_patch", ""), patch=previous_patch
        ) as sandbox:
            run = solve(issue, sandbox, self.model, config, task=job["id"])
            if run.exit == "quota":
                raise QuotaExhausted(run.error)
            if run.exit == "model_error":
                raise ProviderError(run.error)
            patch = _source_diff(sandbox, test_files)
        return {
            "patch": patch,
            "exit": run.exit,
            "summary": run.summary,
            "steps": len(run.steps),
            "rejections": run.rejections,
            "usage": {
                "calls": len(run.steps),
                "prompt_tokens": run.prompt_tokens,
                "completion_tokens": run.completion_tokens,
                "seconds": run.seconds,
            },
            "trace": [
                {
                    "index": step.index,
                    "content": step.content,
                    "calls": [
                        {
                            "name": c.name,
                            "arguments": c.arguments,
                            "output": clip(c.output, 1500),
                        }
                        for c in step.calls
                    ],
                }
                for step in run.steps
            ],
        }

    # -- check ------------------------------------------------------------------------

    def check(self, job: dict[str, Any], repro: dict[str, Any], patch: str) -> dict[str, Any]:
        """Run the reproduction test against the fix. No model is involved."""
        if not repro.get("ok") or not patch.strip():
            return {"ran": False, "passes": False, "output": ""}
        with workspace(job, self.opener, test_patch=repro["test_patch"], patch=patch) as sandbox:
            done = sandbox.run(repro["command"], self.settings.command_timeout_s)
        return {
            "ran": True,
            "passes": done.exit_code == 0,
            "output": clip(done.output.strip(), 1500),
        }

    # -- review -----------------------------------------------------------------------

    def review(
        self,
        job: dict[str, Any],
        plan: dict[str, Any],
        repro: dict[str, Any],
        patch: str,
        checked: dict[str, Any],
    ) -> dict[str, Any]:
        role = replace(REVIEWER, max_steps=self.settings.review_steps)
        if not checked.get("ran"):
            test_line = "No reproduction test is available."
        elif checked["passes"]:
            test_line = "The reproduction test passes with this change."
        else:
            test_line = (
                "The reproduction test still FAILS with this change:\n" + checked["output"][-800:]
            )
        task = f"Review this fix.\n\n<issue>\n{job['issue'].strip()}\n</issue>"
        if plan.get("ok"):
            task += f"\n\n<plan>\n{format_plan(plan)}\n</plan>"
        task += f"\n\n<diff>\n{clip(patch, 8000)}\n</diff>\n\n{test_line}"

        def validate(arguments: dict[str, Any]) -> str:
            verdict = str(arguments.get("verdict", "")).strip().lower()
            if verdict not in ("approve", "request_changes"):
                return "verdict must be approve or request_changes."
            if verdict == "request_changes" and len(str(arguments.get("comments", ""))) < 20:
                return "Say what is wrong and what to do instead."
            return ""

        with workspace(
            job, self.opener, test_patch=repro.get("test_patch", ""), patch=patch
        ) as sandbox:
            outcome = run_role(
                role, task, sandbox, self.model,
                validate=validate, command_timeout_s=self.settings.command_timeout_s,
            )  # fmt: skip
        record = _stage_record(outcome)
        if outcome.result is None:
            # A reviewer that reaches no verdict does not block the change.
            return {"verdict": "none", "comments": "", **record}
        return {
            "verdict": str(outcome.result["verdict"]).strip().lower(),
            "comments": str(outcome.result.get("comments", "")).strip(),
            **record,
        }
