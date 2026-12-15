# Design

How relay is put together, and why.

![Architecture](architecture.svg)

## The question

A single coding agent already turns an issue into a patch. The common next step is to
split the work across roles (a planner, a tester, a coder, a reviewer) on the theory
that each role does one thing well and a reviewer catches what the coder missed.

That theory costs model calls, and it is usually shipped without checking that it pays.
relay is built to check it. Every stage leaves a result that can be compared with the
truth afterwards: did the plan name the right file, did the agent's own test agree
with the hidden tests, did the reviewer approve the correct patches and stop the wrong
ones, did a second round fix more than it broke.

It is also built to be used the way such a system would have to be used in a team: a
person approves the plan before any code is written and approves the change before a
pull request exists, and a run that is waiting for that person holds nothing open.

## Stages are functions from JSON to JSON

The obvious way to chain agents is to keep one container alive and let each role work
in what the last one left behind. That makes the container the state of the run. If the
process dies, or the run waits two days for an approval, the state is gone or a
container has been idling for two days.

In relay no stage depends on a container from a previous stage. Each one:

1. starts a clean container from the task's image
2. applies the patches it was handed (the reproduction test, the fix so far)
3. does its work
4. returns JSON: its findings, and any new patch as text

The state of a run is therefore its record, a list of stage results, and nothing else.
Stopping after any stage and continuing a week later on another machine are the same
operation: read the record, skip what is finished.

The cost is a container start per stage, well under a second each.

### Keeping the fix and the test apart

When a stage starts with a reproduction test, the test is applied and committed inside
the container before anything else. From then on `git diff HEAD` is the fix and only
the fix. The two patches stay separate in the record, which matters twice: the
benchmark scores the fix alone, and the reviewer is shown the fix without the test
mixed in.

## The stages

| Stage | Tools | Finishes with | Accepted only if |
|---|---|---|---|
| Plan | `search`, `view` | cause, files, steps, expected behaviour | every named file exists |
| Reproduce | all | a test and the command that runs it | only test files changed, and the command fails for a reason that is a test failure |
| Code | all | a patch | mender's pre-submit check: a tracked source file changed, and it compiles |
| Check | none (no model) | did the reproduction test pass | |
| Review | `bash`, `search`, `view` | approve, or request changes with comments | a request for changes says what is wrong |

**A finishing call is validated, and refused with the reason.** A plan naming a file
that does not exist goes back to the planner with the missing path. A "reproduction"
that passes goes back to the tester with its own output. After two refusals the stage
ends with no result, and the pipeline carries on without it: a missing plan or a missing
test is recorded as missing, never replaced by an invalid one.

**The planner cannot edit and the reviewer cannot edit.** They are not asked to
refrain; the tools are not in their list.

**"The test fails" is checked more carefully than by exit code.** A test file with a
syntax error also exits non-zero. Output that shows the test never ran (no tests
collected, an import error while loading, a missing file) is refused.

**The check stage uses no model.** Whether the agent's test passes with the fix applied
is a fact. It is established by running the test in a clean container, and handed to
the reviewer as a fact.

**The coder is told the plan may be wrong.** The issue text is named as the authority.
A plan from a small model is a hint about where to look, and a coder that follows a
wrong plan faithfully does worse than one with no plan.

**One rework round, starting from the first patch.** When the reviewer requests
changes, the coder gets the review, the previous patch already applied, and a smaller
step budget. Both patches are kept so that the effect of the round can be measured.
A second request for changes does not start a third round.

**A reviewer with no verdict does not block.** If the reviewer runs out of steps, the
change goes forward marked as unreviewed. The pull request says so.

## The record, and two places to keep it

The pipeline is one function, written against an interface with two methods:

```python
ctx.step(name, fn, *args)  # run once, remember the result
ctx.wait_for(name)  # wait for a signal from outside
```

`relay.journal.FileContext` implements it with one JSON file per run, written by
rename so a crash cannot leave half a record. `wait_for` raises `Paused` when the
signal has not arrived; `relay approve` writes the signal and runs the pipeline again.
This is the default and needs nothing installed.

[steadfast](https://github.com/pritichaudhariii/steadfast) implements the same two
methods on Postgres with leases and fencing. The same pipeline function runs on it
unchanged (`relay.durable`). The test in `tests/test_durable.py` runs one issue across
three workers: the first writes the plan and releases the run while a person decides;
the second writes the test and is killed in the middle of the coding stage; the third
takes over when the lease expires, replays the plan, the approval and the test from
the journal without calling the model, and finishes. The plan is posted once and the
change is delivered once.

What a crash costs is the stage that was running, not the run. Stages are the unit of
recovery because a stage's internal state (a half-explored container) is not worth
saving: restarting a 25-call stage is cheaper than making every tool call durable.

## Approval gates

A gate is `ctx.wait_for("approve_plan")`. Two properties follow from it being a step in
the record:

- **Announcing is a step.** Posting the plan on the issue goes through `ctx.step`, so
  running the pipeline again while it waits does not post the plan twice.
- **A note travels with the approval.** `relay approve <run> plan --note "..."` adds
  the note to the plan that the tester, coder and reviewer are shown. In the sandbox
  repository, the note "round half up; Python's `round()` rounds half to even" changed
  the fix that was written.

Rejection ends the run with the reason recorded.

## GitHub

Through the `gh` command line tool, as the logged-in user. relay holds no token.

Opening the pull request is the last step and is safe to repeat: it first looks for an
existing pull request from the run's branch and returns it if there is one. The
description is assembled from the record, not written by a model: the cause from the
plan, the reproduction command, whether that test passes, each review verdict, and the
cost of the run. A reader of the pull request can see how much checking the change
actually had, including when the answer is "none".

## Workspaces

Installing a project needs the network; a stage must not have it. `prepare_image`
copies the repository into a container with network access, runs the setup command
once, and saves the result as an image. Every stage starts from that image with the
network off.

## Measuring it

`relay bench` runs the pipeline on the same SWE-bench Verified tasks that
[mender](https://github.com/pritichaudhariii/mender) was measured on, with no gates,
and scores two patches per task with the official evaluation: the first round's and
the final one. With the single-agent result for the same model and tasks, that gives:

| Comparison | What it isolates |
|---|---|
| single agent → pipeline first round | what a plan and a reproduction test add |
| pipeline first round → final | what the review loop adds, or removes |
| the agent's test result against the hidden tests | whether "our test passes" means anything |
| the reviewer's verdict against the hidden tests | whether the reviewer can tell right from wrong |

## Left out

- **Agents talking to each other.** Stages pass structured results in one direction,
  with one loop. A free-form conversation between roles is harder to resume, harder to
  measure, and has no clear point at which a person approves.
- **Parallel candidates.** Several coders with a vote would raise the score and the
  cost together; it is a different experiment.
- **Merging.** relay opens a pull request. Merging it is a person's decision.
- **Deployment, monitoring and the rest of the lifecycle.** relay covers issue to
  reviewed pull request, which is the part that can be checked against hidden tests.
