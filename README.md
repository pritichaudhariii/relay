# relay

[![CI](https://github.com/pritichaudhariii/relay/actions/workflows/ci.yml/badge.svg)](https://github.com/pritichaudhariii/relay/actions/workflows/ci.yml)

Takes a GitHub issue to a reviewed pull request. A planner works out the cause, a
tester writes a test that fails because of the bug, a coder fixes it, the test is run
against the fix, and a reviewer approves the change or sends it back. A person approves
the plan before any code is written and approves the change before the pull request is
opened.

It is also an experiment. Splitting an agent into roles costs model calls, and it is
usually shipped without checking that the extra roles earn them. Every stage here
leaves a result that is compared with the truth afterwards, so the question "does the
reviewer help?" has a number for an answer.

![Architecture](docs/architecture.svg)

## One issue, start to finish

[Issue #1](https://github.com/pritichaudhariii/relay-playground/issues/1) in the
sandbox repository: `parse_duration("1.5h")` returns 300, not 90.

```console
$ relay run pritichaudhariii/relay-playground#1 --model gemini:gemini-3.1-flash-lite --setup "pip install -e . pytest"
relay-playground-1-65d9b2: waiting for approval at 'plan'
```

The plan is posted on the issue as a comment. It names the regex that only captures
integers and proposes rounding the result. The issue asks for `1.5m` to become 2, and
Python's `round()` would turn `2.5m` into 2, so the plan is approved with a note:

```console
$ relay approve relay-playground-1-65d9b2 plan --note "Round half up (1.5m is 2 and 2.5m is 3). Python's round() rounds half to even, so do not use it on its own."
relay-playground-1-65d9b2: waiting for approval at 'deliver'

$ relay show relay-playground-1-65d9b2
  plan             3 calls  shiftplan/durations.py
  announce_plan             {"comment": "https://github.com/pritichaudhariii/relay-playground/issues/1#issuecomment-..."}
  reproduce        5 calls  pytest tests/test_decimal_durations.py
  code_1          24 calls  submitted, 1 file(s) changed
  check_1                   test passes
  review_1         5 calls  approve: The fix correctly addresses the issue by updating the regex to support decimal numbers and using `int(total + 0.5)` ...
```

```diff
-_PART = re.compile(r"(\d+)\s*([mhdw])")
+_PART = re.compile(r"(\d+(?:\.\d+)?)\s*([mhdw])")
...
-        total += int(amount) * MINUTES[unit]
-    return total
+        total += float(amount) * MINUTES[unit]
+    return int(total + 0.5)
```

The note reached the coder: the fix rounds half up. After the second approval:

```console
$ relay approve relay-playground-1-65d9b2 deliver
relay-playground-1-65d9b2: delivered
  https://github.com/pritichaudhariii/relay-playground/pull/5
```

The pull request's description is assembled from the run's record, not written by a
model: the cause, the reproduction command, whether that test passes with the fix,
each review verdict, and what the run cost.

All three issues in the sandbox were taken to a pull request this way:

| Issue | Pull request | Model calls | Reproduction test | Review |
|---|---|---|---|---|
| [#1 decimal durations](https://github.com/pritichaudhariii/relay-playground/issues/1) | [#5](https://github.com/pritichaudhariii/relay-playground/pull/5) | 37 | fails before, passes after | approved |
| [#2 back-to-back intervals](https://github.com/pritichaudhariii/relay-playground/issues/2) | [#4](https://github.com/pritichaudhariii/relay-playground/pull/4) | 24 | fails before, passes after | approved |
| [#3 repeated occurrences](https://github.com/pritichaudhariii/relay-playground/issues/3) | [#6](https://github.com/pritichaudhariii/relay-playground/pull/6) | 29 | fails before, passes after | no verdict within its step budget |

The third row is shown as it happened. The reviewer ran out of steps, the change went
forward marked as unreviewed, and the pull request says so.

## Does splitting the work help?

Three small bugs in a small library prove that the plumbing works. They do not show
that four roles beat one agent. For that, relay runs on the SWE-bench Verified tasks
that [mender](https://github.com/pritichaudhariii/mender) (the single agent used here
as the coder) was measured on, and the official evaluation scores two patches per
task: the one from the first coding round, and the final one after review.

| Comparison | What it isolates |
|---|---|
| single agent → pipeline, first round | what a plan and a reproduction test add |
| pipeline, first round → final | what the review loop adds, or removes |
| the agent's own test against the hidden tests | whether "our test passes" can be trusted |
| the reviewer's verdict against the hidden tests | whether the reviewer can tell a right fix from a wrong one |

**Status: the benchmark is running.** It uses a free-tier model with a daily request
limit, and the 29 tasks take about three days. Tables are generated into
[docs/RESULTS.md](docs/RESULTS.md) when the run is scored, and this section will carry
the findings, including if the answer is that the extra stages cost more than they
return. The single-agent baseline on the same model and tasks is 16 of 29.

## How it is built

**Stages are functions from JSON to JSON.** No stage relies on a container left behind
by the one before it. Each starts a clean, network-less container, applies the patches
it was handed, does its work and returns its result as data. The state of a run is its
record and nothing else, so stopping for an approval, running out of quota and crashing
are all handled the same way: read the record, skip what is finished.

**Finishing calls are validated.** A plan naming a file that does not exist is sent
back to the planner. A "reproduction" that passes, or that fails only because of a
syntax error, is sent back to the tester with its own output. After two refusals a
stage ends with no result and the run continues without it; a missing test is recorded
as missing, never faked.

**Roles are limited by their tools.** The planner and the reviewer cannot edit files
because the editing tools are not in their list.

**The same pipeline runs on two kinds of record.** By default it is one JSON file per
run. For several workers and crash recovery it runs unchanged on
[steadfast](https://github.com/pritichaudhariii/steadfast) (durable execution on
Postgres). A test runs one issue across three workers: one writes the plan and lets go
while a person decides, one is killed in the middle of the coding stage, and the third
finishes without repeating a model call for the plan or the test, posts nothing twice
and delivers once.

| Part | File | What it does |
|---|---|---|
| Roles | [relay/roles.py](relay/roles.py) | One model, a restricted tool list, a validated finishing call |
| Stages | [relay/stages.py](relay/stages.py) | Plan, reproduce, code, check, review; clean workspaces; prompts |
| Pipeline | [relay/pipeline.py](relay/pipeline.py) | The control flow: gates, the review loop, what is kept from each round |
| Record | [relay/journal.py](relay/journal.py) | Run-once steps and signals in a JSON file |
| Durable runs | [relay/durable.py](relay/durable.py) | The same pipeline as a steadfast workflow |
| GitHub | [relay/github.py](relay/github.py) | Issue in, plan comment, branch, pull request |
| Benchmark | [relay/bench.py](relay/bench.py), [relay/report.py](relay/report.py) | SWE-bench runs, official scoring of both rounds, generated tables |

The reasoning behind each choice, and what was left out: [docs/DESIGN.md](docs/DESIGN.md).

## Use it

Requires Python 3.11+, Docker, the [GitHub CLI](https://cli.github.com/) logged in, and
an API key for a provider with an OpenAI-compatible endpoint (Gemini, Groq, OpenRouter,
OpenAI) or a local Ollama.

```bash
pip install git+https://github.com/pritichaudhariii/relay
```

```bash
export GEMINI_API_KEY=...
```

```bash
relay run owner/repo#12 --model gemini:gemini-3.1-flash-lite --setup "pip install -e . pytest"
```

| Command | What it does |
|---|---|
| `relay run <issue>` | Start a run. `--gates none` runs straight through; the default waits at `plan` and `deliver` |
| `relay show <run>` | What each stage did, and the plan or the diff that is waiting for approval |
| `relay approve <run> <gate> [--note ...]` | Approve and continue. A note on the plan is shown to every later stage |
| `relay reject <run> <gate> --note ...` | End the run with the reason recorded |
| `relay resume <run>` | Continue a run that stopped (a spent quota, a closed laptop) |
| `relay list` | Every run and where it stands |

Comments and pull requests are made through `gh` as you. relay opens a pull request
and never merges one.

## Limits

- **It covers issue to pull request.** Deployment, monitoring and the rest of the
  lifecycle are out of scope. So is deciding what to build.
- **Small models, small bugs.** Everything here was run on a free-tier model. It fixes
  contained bugs with a clear report; it should not be expected to make design changes.
- **The reviewer is a model.** Its approval is evidence, not a guarantee, which is why
  the last gate is a person. How much its verdict is worth is one of the things the
  benchmark measures.
- **A crash costs the stage that was running.** Recovery is per stage, not per tool
  call.
- **Python projects.** The pre-submit compile check and the test-file rules assume
  Python. The pipeline itself does not.

## Development

```bash
pip install -e ".[dev,durable]"
```

```bash
make check test
```

33 tests. One starts real containers; one runs the pipeline on Postgres across three
workers (start a database with `docker compose up -d` in the steadfast repository, or
it is skipped).

## License

MIT
