"""GitHub: read the issue, post the plan, open the pull request.

Everything goes through the ``gh`` command line tool with the user's own login, so
relay holds no token and every comment and pull request is made as that user.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any

from relay.stages import StageError, format_plan


def _run(command: list[str], cwd: Path | None = None, stdin: str | None = None) -> str:
    done = subprocess.run(command, cwd=cwd, input=stdin, capture_output=True, text=True)
    if done.returncode != 0:
        raise StageError(f"{' '.join(command[:3])} failed: {done.stderr.strip()[-800:]}")
    return done.stdout


def parse_reference(reference: str) -> tuple[str, int]:
    """``owner/name#12`` or an issue URL → (``owner/name``, 12)."""
    found = re.fullmatch(r"([\w.-]+/[\w.-]+)#(\d+)", reference) or re.search(
        r"github\.com/([\w.-]+/[\w.-]+)/issues/(\d+)", reference
    )
    if not found:
        raise ValueError(f"expected owner/name#number or an issue URL, got {reference!r}")
    return found.group(1), int(found.group(2))


def fetch_issue(repo: str, number: int) -> dict[str, Any]:
    raw = _run(["gh", "issue", "view", str(number), "--repo", repo, "--json", "title,body,url"])
    issue: dict[str, Any] = json.loads(raw)
    return issue


def clone(repo: str, into: Path) -> str:
    """Clone the default branch. Returns the commit it is at."""
    if not (into / ".git").exists():
        into.parent.mkdir(parents=True, exist_ok=True)
        _run(["gh", "repo", "clone", repo, str(into), "--", "--quiet"])
    return _run(["git", "rev-parse", "HEAD"], cwd=into).strip()


def plan_comment(plan: dict[str, Any], run_id: str) -> str:
    if not plan.get("ok"):
        body = "relay could not produce a plan for this issue."
    else:
        body = format_plan(plan)
    return (
        f"**Proposed plan** (relay run `{run_id}`)\n\n{body}\n\n"
        f"Approve with `relay approve {run_id} plan`, or reject with "
        f'`relay reject {run_id} plan --note "..."`.'
    )


def post_plan(job: dict[str, Any], plan: dict[str, Any]) -> dict[str, Any]:
    github = job["github"]
    url = _run(
        ["gh", "issue", "comment", str(github["issue"]), "--repo", github["repo"],
         "--body-file", "-"],
        stdin=plan_comment(plan, job["id"]),
    )  # fmt: skip
    return {"comment": url.strip()}


def pull_request_body(job: dict[str, Any], result: dict[str, Any]) -> str:
    github = job["github"]
    plan, repro, rounds = result["plan"], result["reproduction"], result["rounds"]
    last = rounds[-1]
    lines = [f"Fixes #{github['issue']}.", ""]
    if plan.get("summary"):
        lines += ["## Cause", "", plan["summary"], ""]
    lines += ["## How this change was checked", ""]
    if repro["ok"]:
        state = "passes" if last["test_passes"] else "**still fails**"
        lines.append(
            f"- A reproduction test was written first ({', '.join(repro['files'])}). "
            f"It failed before the change and {state} with it: `{repro['command']}`"
        )
    else:
        lines.append("- No reproduction test could be written; the change is untested.")
    verdicts = {
        "approve": "approved",
        "request_changes": "requested changes",
        "none": "reached no verdict",
    }
    for entry in rounds:
        said = verdicts.get(entry["verdict"], entry["verdict"])
        lines.append(f"- Review round {entry['round']}: the reviewer {said}.")
        if entry["verdict"] == "request_changes" and entry["comments"]:
            lines.append(f"  > {entry['comments'][:600]}")
    usage = result["usage"]
    lines += [
        "",
        "## Run",
        "",
        f"relay run `{job['id']}`: {usage['calls']} model calls, "
        f"{usage['prompt_tokens'] + usage['completion_tokens']:,} tokens. "
        "Written by an automated pipeline and approved for delivery by a person; "
        "review it as you would any other change.",
    ]
    return "\n".join(lines)


def open_pull_request(job: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    """Commit the fix and its test on a branch, push it, and open a pull request.

    Safe to run twice: an existing pull request for the branch is returned as it is.
    """
    github = job["github"]
    checkout = Path(github["checkout"])
    branch = f"relay/issue-{github['issue']}"
    existing = json.loads(
        _run(["gh", "pr", "list", "--repo", github["repo"], "--head", branch,
              "--state", "all", "--json", "url"])
    )  # fmt: skip
    if existing:
        return {"url": existing[0]["url"], "branch": branch}
    _run(["git", "checkout", "-q", "-B", branch, github["commit"]], cwd=checkout)
    for patch in (result["reproduction"]["test_patch"], result["patch"]):
        if patch.strip():
            _run(["git", "apply", "--whitespace=nowarn", "-"], cwd=checkout, stdin=patch)
    _run(["git", "add", "-A"], cwd=checkout)
    title = f"Fix #{github['issue']}: {github['title']}"[:120]
    _run(["git", "commit", "-q", "-m", title], cwd=checkout)
    _run(["git", "push", "-q", "--force", "origin", branch], cwd=checkout)
    url = _run(
        ["gh", "pr", "create", "--repo", github["repo"], "--head", branch,
         "--title", title, "--body-file", "-"],
        stdin=pull_request_body(job, result),
    )  # fmt: skip
    return {"url": url.strip().splitlines()[-1], "branch": branch}
