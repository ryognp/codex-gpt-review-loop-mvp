# Review Loop CLI

Review Loop CLI helps maintainers hand off a small code change for implementation
and review. It runs required local checks between the two handoffs, limits the
number of iterations, and records the outcome of each run. It uses the Python
standard library. This is an independently developed project.

[日本語スタートガイド](START_HERE_JA.md)

## Try the offline demo

Run this command from the repository root.

```sh
python3 -B examples/manual_demo.py
```

```text
WAITING_FOR_HUMAN (implementer)
WAITING_FOR_HUMAN (reviewer)
APPROVED (1 iteration)
```

The [demo](examples/manual_demo.py) uses a fictional project in a temporary
directory. It supplies sample responses for both manual handoffs and runs a
required check on the changed file before entering review. It needs no account,
API key, or external model. To try the same workflow with your own actors, see
[Manual handoff](#manual-handoff).

## Operator reference

The CLI supports deterministic mock runs, local command adapters, and manual
handoffs. A separate synthetic smoke test can invoke one external reviewer
after explicit, single-use approval. The [reset plan](docs/MVP_RESET_PLAN.md)
records the scope and development milestones.

The accepted input milestone is `MVP_M2_REAL_LOCAL_ADAPTERS_COMPLETE`. M3 Phase
A stops as `MVP_M3_READY_FOR_APPROVED_EXTERNAL_SMOKE` with zero external child
executions. Only an operator's exact, unexpired approval can enable the single
synthetic reviewer smoke. No flow asks for or stores an API key, token,
password, or other credential, and no flow runs login, package installation,
Docker, production, or Git-write commands.

日本語の操作手順は[オペレータークイックスタート](docs/OPERATOR_QUICKSTART_JA.md)を参照してください。

## Requirements and tests

The source supports Python 3.9 or later. Use a supported Python release for new
setups. No package installation is needed. The [CI workflow](.github/workflows/ci.yml)
runs the test suite and offline demo on Python 3.11 and 3.14.

```sh
PYTHONPATH=src python3 -B -m unittest discover -s tests -v
```

Tests use temporary directories and do not create a project-local `runs/`
directory.

## M2 local project flow

Start one configured local project with the existing `start` command:

```sh
PYTHONPATH=src python3 -B -m review_loop.cli start \
  --project-config /absolute/path/to/project-config.json \
  --run-id local-demo \
  --task "Implement and review one bounded local change"
```

The config's absolute `runs_dir` is authoritative. If `--runs-dir` is also
provided to `start`, it must resolve to the same directory. A complete command
adapter/check/change-capture example is in
[`config/projects.example.json`](config/projects.example.json). Replace its
illustrative local script paths with adapters whose JSON contracts you control;
the example intentionally does not guess flags for any model CLI.

The strict config requires `schema_version`, `project_id`, absolute
`project_root`, disjoint `runs_dir`, both role adapters, `checks`,
`change_capture` (an object or `null`), explicit `max_iterations` of 1 or 2,
and `policy`. Unknown fields, duplicate check IDs, command strings, empty argv,
`shell=true`, non-positive timeouts, traversal, symlink project roots, unknown
capabilities, and secret-bearing values are rejected before a run starts.

Command adapter argv may use only `{request_path}`, `{response_path}`,
`{project_root}`, `{run_dir}`, and `{iteration}`. Requests are atomically written
under the run directory. Children execute with `shell=False`, exact project-root
cwd, a clean allowlisted environment, a mandatory timeout, and captured/redacted
stdout and stderr. Implementer responses have exactly `summary` and
`changed_files`; reviewer responses follow `schemas/review.schema.json` exactly.
Nonzero exit, timeout, missing/malformed response, schema mismatch, or escaped
response/change paths fails closed.

Configured checks run in order. A required failure stops before review; an
optional failure follows `policy.optional_check_failure` (`continue` or `fail`).
The optional change-capture command runs after passing checks, always at exact
project-root cwd, and saves bounded output as `iteration-NNN/diff.patch` with
exit/timeout/duration/hash/size metadata. Reviewer context contains only bounded
diff/check summaries and tails—not complete process logs.

## Manual handoff

Use `"adapter": "manual"` for either role, or declare a capability that M2 may
not execute (`external_model`, `network`, or `credential_access`). At that step
the run exports `handoffs/<gate_id>/request.json` and `request.md`, transitions
to `WAITING_FOR_HUMAN`, and performs zero child executions. Inspect it with:

```json
{
  "adapter": "manual",
  "adapter_id": "operator-implementer",
  "role": "implementer",
  "capabilities": [],
  "requires_human_approval": true,
  "timeout_seconds": 300
}
```

```sh
PYTHONPATH=src python3 -B -m review_loop.cli handoff-export \
  --runs-dir /absolute/path/to/review-loop-runs \
  --run-id local-demo
```

Create a UTF-8 response file using the exact envelope shown in `request.md`,
then import it:

```sh
PYTHONPATH=src python3 -B -m review_loop.cli handoff-import \
  --runs-dir /absolute/path/to/review-loop-runs \
  --run-id local-demo \
  --response /absolute/path/to/response.json
```

Import verifies `run_id`, `gate_id`, role, and iteration; rejects secret-like
human input; consumes a response exactly once; and resumes the same run without
replaying completed implementation, check, capture, or review steps. `status`
shows `pending_handoff`, and `summary` names the required operator action.

`resume --approve` never authorizes a manual/capability handoff and cannot cause
an external-model, network, or credential-capable adapter to execute in M2.

## Deterministic mock CLI

Start a run. `--run-id` is optional; omitting it creates a safe ID.

```sh
PYTHONPATH=src python3 -B -m review_loop.cli start \
  --runs-dir ./runs \
  --run-id demo \
  --task "Make a bounded example change" \
  --scenario changes_then_approve
```

The M0 command name `mock-run` remains an alias for `start`. Inspect stored
runs with these commands:

```sh
PYTHONPATH=src python3 -B -m review_loop.cli status \
  --runs-dir ./runs --run-id demo

PYTHONPATH=src python3 -B -m review_loop.cli list --runs-dir ./runs

PYTHONPATH=src python3 -B -m review_loop.cli summary \
  --runs-dir ./runs --run-id demo
```

A human-approval scenario stops before approval and returns exit code 3:

```sh
PYTHONPATH=src python3 -B -m review_loop.cli start \
  --runs-dir ./runs \
  --run-id human-demo \
  --task "Exercise the human gate" \
  --scenario human_approval_required

PYTHONPATH=src python3 -B -m review_loop.cli resume \
  --runs-dir ./runs \
  --run-id human-demo \
  --approve \
  --approved-by operator
```

Without `--approve`, `resume` leaves a human-waiting run unchanged. For an
active run interrupted between durable checkpoints, `resume` continues from
the stored step. It keeps the same run ID and iteration budget and does not
repeat a completed implementer, check, or reviewer call.

## Mock scenarios

| Scenario | Deterministic result |
| --- | --- |
| `immediate_approve` | Approves at iteration 1 |
| `changes_then_approve` | Requests one fix, then approves at iteration 2 |
| `check_failure` | Fails closed before reviewer invocation |
| `implementer_failure` | Records the adapter error and ends `FAILED` |
| `reviewer_failure` | Records the adapter error and ends `FAILED` |
| `human_approval_required` | Stops `WAITING_FOR_HUMAN`; explicit resume approves |

No scenario can advance beyond iteration 2.

## State and exit contract

| Persisted state | Exit code |
| --- | ---: |
| `APPROVED` | 0 |
| `FAILED` | 1 |
| active/interrupted | 2 |
| `WAITING_FOR_HUMAN` | 3 |
| `BLOCKED` | 4 |

`start`, `resume`, `status`, and `summary` use this mapping. A successful
`list` returns 0. Missing or unreadable runs return 1.

## Persistence and resume contract

Each run retains only bounded operational evidence:

```text
runs/<run_id>/
├── state.json
├── events.jsonl
├── task.md
├── policy-snapshot.json
├── iteration-001/
│   ├── change-summary.json
│   ├── checks.json
│   └── review.json
├── iteration-002/              # only when consumed
│   ├── change-summary.json
│   ├── checks.json
│   └── review.json
├── approvals/                  # only when a human gate is requested
└── final-summary.md
```

If a component fails before producing its normal result, the corresponding
iteration JSON contains a small failure record. A process that produces
stdout/stderr must place those logs in the same iteration directory; the mock
scenarios do not launch such a process and therefore create no empty log files.

`state.json` uses same-directory atomic replacement. `events.jsonl` uses
append-only writes. Before resume, the run ID, state-transition chain,
iteration values, and completed-step sequence are checked against the event
history. Any contradiction stops as `FAILED` before adapters are invoked.
Secret-like keys, bearer values, and recognizable secret assignments are
redacted before persistence.

`final-summary.md` contains the run ID, original task, final state, iterations
consumed, checks summary, unresolved blocking findings, required human action,
stop reason, and absolute evidence directory.

## Bounded reviewer context

`review_loop.context_bundle.build_context_bundle` remains a pure interface.
Mock review iterations retain the M1 fields; configured local reviews also add
a non-secret role/capability summary. Each review receives:

- the original task;
- the policy snapshot;
- the current change summary;
- the current checks summary;
- unresolved `BLOCKER`/`HIGH` findings from only the immediately prior review;
- a short run-state summary;
- for M2 local runs, non-secret adapter roles/capabilities and a bounded current
  diff/check summary.

It excludes complete conversations, all-iteration bodies, resolved findings,
non-blocking prior findings, and persisted step-result history. M1 constructs
the bundle but sends it only to the in-process deterministic mock reviewer.

## Exact approval and synthetic smoke

Phase A discovers only `claude` and `codex` executable paths and invokes only
`--version`, `--help`, and (when documented) `exec --help`. It stores a bounded
redacted summary and help digest—not full help text. A profile is supported only
when the observed help documents every selected non-interactive/input/output/
read-only flag. Claude is preferred; Codex is the fallback and is identified as
a nested Codex child. If neither contract is clear, the result is manual
handoff/`MVP_M3_CLI_DISCOVERY_UNSUPPORTED`; flags are never guessed.

Prepare a run outside the protected project tree. This performs discovery and
creates the pending gate, but cannot start an external model:

```sh
PYTHONPATH=src python3 -B -m review_loop.cli smoke-prepare \
  --runs-dir /absolute/path/to/review-loop-smoke-runs \
  --run-id m3-smoke \
  --project-root /absolute/path/to/this-project
```

Inspect the gate at any time:

```sh
PYTHONPATH=src python3 -B -m review_loop.cli approvals \
  --runs-dir /absolute/path/to/review-loop-smoke-runs \
  --run-id m3-smoke
```

The preparation output prints the exact `gate_id`, role, iteration, action and
request digests, capability set, redacted command, expiry, and an operator
command. Approval requires all displayed values plus a simple acknowledgement;
for example (use the actual digest printed for the run):

```sh
PYTHONPATH=src python3 -B -m review_loop.cli approve \
  --runs-dir /absolute/path/to/review-loop-smoke-runs \
  --run-id m3-smoke \
  --gate-id external-smoke-reviewer-001 \
  --digest DISPLAYED_ACTION_DIGEST \
  --role reviewer \
  --iteration 1 \
  --capability local_process \
  --capability external_model \
  --capability network \
  --acknowledge

PYTHONPATH=src python3 -B -m review_loop.cli resume \
  --runs-dir /absolute/path/to/review-loop-smoke-runs \
  --run-id m3-smoke
```

Use `deny` instead of `approve` to record one fail-closed denial. A request is
immutable and starts `PENDING`; resolution and consumption are separate atomic
JSON records. Resolution is allowed once. Immediately before the one child
start, resume revalidates run, gate, role, iteration, executable, exact argv
digest, cwd, synthetic request digest, expiry, and exact capability set, then
consumes the approval once. A prechild failure does not consume it. A consumed,
denied, expired, mismatched, or replayed approval cannot run a child.

The smoke sends only a fixed fictional task, a 10–30 line fictional diff, a
fixture check summary, and the strict reviewer schema. Its cwd is the run-owned
synthetic directory; no real project source is placed in the request. The child
receives a clean allowlisted environment and closed stdin, runs with
`shell=False`, has one timeout, zero retries, and is limited to capabilities
`local_process`, `external_model`, and `network`. Output is bounded, redacted,
strictly validated, and checked alongside protected-project mutation detection.
The run uses at most 15 persistent evidence files.

`status` and `summary` show gate status, capabilities, redacted command, expiry,
resolution/consumption counts, next action, and external child count. Successful
authorized validation ends as
`MVP_M3_HUMAN_GATES_AND_EXTERNAL_SMOKE_COMPLETE`; without approval it remains
`MVP_M3_READY_FOR_APPROVED_EXTERNAL_SMOKE` with child count zero.

## Maintainer pilot

The project's M4 pilot recorded an `APPROVED` run after manual implementation,
required checks, and manual review in one iteration. The
[reset plan](docs/MVP_RESET_PLAN.md) describes the follow-on milestones.
