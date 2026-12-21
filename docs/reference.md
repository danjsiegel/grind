# Grind reference

Configuration, commands and persistence. For what Grind is and why, see the [README](../README.md).

## Configuration

`grind init --cwd /path/to/target-repo` writes `/path/to/target-repo/.grind/engine.yaml`.
That file is also used by `grind verify-backend --cwd /path/to/target-repo --role <role>`
when you omit `--model`.

If the target repo does not have `.grind/engine.yaml`, `grind run` and related commands
fall back to built-in defaults for that target repo. `grind init --cwd ...` is still the
recommended path because it scaffolds an editable engine config and the default policy pack
where the target repo will actually store its run state.

```yaml
# .grind/engine.yaml
state:
  kind: duckdb
  path: .grind/state/grind.duckdb

artifacts:
  root: .grind/artifacts

retention:
  mode: manual
  export_root: .grind/archive
  keep_artifacts_days:

validation:
  commands:
    - uv run pytest tests -q
  stop_on_failure: true

models:
  planner:
    provider: github_cli
    model: claude-sonnet-4.6

  implementer:
    provider: kilo_cli
    model: kilo/anthropic/claude-sonnet-4.6
    agent: code
    variant: thinking

  checker:
    provider: kilo_cli
    model: kilo/anthropic/claude-sonnet-4.6
    agent: ask
    variant: instant

  adjudicator:
    provider: github_cli
    model: claude-sonnet-4.6
```

Fields per role entry:

| Field | Required | Description |
|---|---|---|
| `provider` | yes | `kilo_cli`, `claude_cli` or `github_cli` |
| `model` | yes | provider-native model identifier accepted by that backend CLI |
| `agent` | no | Kilo agent name (verified by `kilo_cli.agent_presence`). For `claude_cli`: `code` may edit files, anything else is read-only (Read, Grep, Glob) |
| `allowed_tools` | no | `claude_cli` only: extra `--allowedTools` rules for writer roles, e.g. `Bash(uv run pytest *)` |
| `max_turns` | no | `claude_cli` only: `--max-turns` cap |
| `variant` | no | Kilo `--variant`; for `claude_cli`, `--effort` (low, medium, high, xhigh, max) |

Storage fields:

| Field | Required | Description |
|---|---|---|
| `state.kind` | yes | currently `duckdb` |
| `state.path` | yes | canonical ledger path; default `.grind/state/grind.duckdb` |
| `artifacts.root` | yes | local artifact root; default `.grind/artifacts` |
| `retention.mode` | yes | currently `manual`; Grind does not auto-prune, but `grind prune` can remove old terminal runs and their artifacts |
| `retention.export_root` | yes | reserved for future archive/export flows |
| `retention.keep_artifacts_days` | no | placeholder for future policy-driven retention |
| `validation.commands` | yes | shell commands run by `grind resume` during the validation slice |
| `validation.stop_on_failure` | yes | stop after the first failing validation command |
| `validation.prove_new_tests` | no | default `false`. When `true`, each test function added or changed in the iteration is run on the pre-change baseline snapshot and on the current tree; see [Test proof](#test-proof) |
| `validation.prove_timeout_seconds` | no | wall-clock budget for both proof runs together (default 120) |
| `validation.prove_max_tests` | no | most changed tests to run; the rest are listed as `not_checked` (default 20) |
| `execution.max_iterations` | no | iteration cap per run (default 3) |
| `execution.max_finding_drift` | no | hold with `finding_drift` after this many consecutive fix cycles that add new findings while root findings stay open (default 2; empty disables) |
| `execution.max_check_act_cycles` | no | cap on check→act cycles per resume |

### Test proof

A green suite does not show that the iteration's tests test the change: a new
test that also passes on the old code proves nothing, and a change that deletes
behaviour with no test looks the same as a proven fix. With
`validation.prove_new_tests: true` the engine computes this itself while it
builds the difference surface:

1. It finds test functions (`test_*` functions and methods of `Test*` classes in
   `test_*.py` / `*_test.py` files) that are new or whose AST changed since the
   baseline snapshot. Comment and whitespace edits do not count.
2. It extracts the baseline into a temporary directory, copies the changed test
   files, `conftest.py` files and other files under `tests/` over it, and runs
   just those tests there with pytest; then runs them again on the current tree.
   The interpreter is the target repo's `.venv` if it has one, and the tree under
   test (and its `src/`) is put first on `PYTHONPATH` so an editable install does
   not shadow the baseline code.
3. It records the result on the surface:

| Field | Meaning |
|---|---|
| `validation_delta.proof.status` | `completed`, `skipped` (with `reason`: no baseline, no changed tests, no pytest validation command) or `error` |
| `validation_delta.proof.tests[]` | per test: `node_id`, `fails_on_baseline` (`true` / `false` / `"error"`), `passes_on_current`, `baseline_outcome`, `current_outcome`, `proven` |
| `validation_delta.proof.not_checked` | changed tests beyond `prove_max_tests` |
| `risk_delta.unproven_tests` | how many checked tests were not proven (passed on baseline, or could not be run) |
| `risk_delta.unproven_change` | non-test files changed and no test was proven |

A test whose module cannot import against the baseline (for example it imports
a function the change adds) but passes on the current tree counts as failing on
the baseline. The proof is bounded by the time limit and test cap, only supports
pytest, and never fails the run: runner problems are recorded as `"error"`. The
checker and adjudicator are told that a test passing on the baseline proves
nothing about the change.

---

## Commands

### `grind init`

Initialize the local engine workspace.

```bash
grind init
grind init --cwd /path/to/target-repo
grind init --force
```

Use `--cwd` when Grind is operating on a repo other than the one you launched the
command from. This creates the config file, storage directories, and applies the
DuckDB schema migrations in the target repo.

### `grind verify-backend`

Checks that backend CLIs are installed, authenticated, and ready for model-bound
execution.

```bash
# verify all configured backends
grind verify-backend

# verify one backend explicitly
grind verify-backend --cwd /path/to/target-repo --backend github_cli
grind verify-backend --cwd /path/to/target-repo --backend kilo_cli

# verify a real GitHub CLI model
grind verify-backend --cwd /path/to/target-repo --backend github_cli --model claude-sonnet-4.6

# verify a Kilo model/agent combination
grind verify-backend --cwd /path/to/target-repo --backend kilo_cli --model kilo/anthropic/claude-sonnet-4.6 --agent code --variant thinking

# resolve model settings from .grind/engine.yaml
grind verify-backend --cwd /path/to/target-repo --backend github_cli --role planner
grind verify-backend --cwd /path/to/target-repo --backend kilo_cli --role checker

# fail if skipped probes would otherwise be treated as not-applicable
grind verify-backend --strict

# machine-readable output
grind verify-backend --json
```

Exit codes: `0` all required probes passed, `1` a required probe failed, `2`
configuration error or inconclusive result.

### `grind run`

Create a real stored run in DuckDB.

```bash
# inline objective
grind run --cwd /path/to/target-repo "Run the Kepler handoff benchmark"

# objective from file
grind run --cwd /path/to/target-repo --objective-file /path/to/V1_1_HANDOFF.md

# machine-readable output
grind run --cwd /path/to/target-repo --objective-file /path/to/V1_1_HANDOFF.md --json
```

Current behavior of `grind run`:

- creates a `runs` row
- creates a single `tasks` row
- captures a baseline `workspace_checkpoints` row and checkpoint artifact
- invokes the configured planner backend and persists planning prompt/response artifacts
- creates a completed planning stage and plan review artifact
- records `created -> planning -> plan_review -> awaiting_operator` transitions
- leaves the run in `awaiting_operator` with `operator_status = hold`

#### Background runs

`grind run ... --background` and `grind resume <run_id> --background` start a detached worker
(`python -m grind`, its own session, stdin closed) and return at once:

```json
{"run_id": "run_...", "background": true, "pid": 12345,
 "log": ".../.grind/state/logs/<run_id>.log", "pid_file": ".../.grind/state/logs/<run_id>.pid"}
```

The worker keeps running if the caller exits. It starts in the caller's working directory, so
relative `--cwd`, `--config` and `--objective-file` paths mean what they meant to the caller.
Poll it with `grind status --run-id <run_id> --json` (below). `resume --background` appends to
the same log.

#### Errors under `--json`

Every command run with `--json` reports errors as JSON on stdout as well as text on stderr,
with exit code 2: `{"error": "...", "command": "status"}`. Unexpected exceptions add
`"unexpected": true` (the traceback stays on stderr).

### `grind resume`

Resume a held run after operator review.

```bash
# continue the latest held run path
grind resume --cwd /path/to/target-repo <run_id>

# restore the selected checkpoint before validation
grind resume --cwd /path/to/target-repo <run_id> --restore-checkpoint

# restore a specific checkpoint before validation
grind resume --cwd /path/to/target-repo <run_id> --restore-checkpoint --checkpoint-id <checkpoint_id>

# machine-readable output
grind resume --cwd /path/to/target-repo <run_id> --json
```

Current behavior of `grind resume`:

- records an operator `resume` action
- optionally restores a stored checkpoint artifact into the workspace
- runs a real implementer-backed `doing` stage and persists prompt/response/output artifacts
- transitions the run through `plan_ready`, `doing`, `awaiting_validation`, and `validating`
- runs the configured `validation.commands`
- persists validation stdout/stderr artifacts and `validations` rows
- builds a `difference_surface` artifact and a `semantic_audit_report` artifact during `semantic_auditing`
- when `validation.prove_new_tests` is on, runs new/changed tests against the baseline snapshot and records `validation_delta.proof`
- invokes real checker and adjudicator stages after validation passes
- captures a `pre_act` checkpoint and runs a real implementer-backed `acting` stage when adjudicated blockers remain
- returns to `awaiting_operator` on validation failure or unresolved post-act blockers
- completes the run when the adjudicated actionable set is empty

### `grind restore-checkpoint`

Restore the latest or specified checkpoint artifact into the workspace.

```bash
grind restore-checkpoint --cwd /path/to/target-repo <run_id>
grind restore-checkpoint --cwd /path/to/target-repo <run_id> --checkpoint-id <checkpoint_id>
grind restore-checkpoint --cwd /path/to/target-repo <run_id> --json
```

### `grind status`

Summarize the latest run or a specific run directly from DuckDB.

```bash
grind status --cwd /path/to/target-repo
grind status --cwd /path/to/target-repo --run-id <run_id>
grind status --cwd /path/to/target-repo --json
```

`status` and `hold-reason` report whether a worker is driving the run:

| Field | Meaning |
|---|---|
| `worker_state` | `running` (a live worker holds the run), `idle` (held or finished: nothing should be running), `stalled` (mid-stage with no live worker: it crashed or was killed) |
| `worker_alive`, `worker_pid`, `last_heartbeat_at` | the lease holder's liveness; a worker is dead after 30 s without a heartbeat, or at once if its process is gone on this machine |

With a plain DuckDB ledger the running worker holds the file lock for the whole stage, and a
just-started run has no ledger row yet. In those cases both commands answer from the worker's
pid file instead (`"source": "pid_file"`, `state: null`): `worker_alive` is still accurate, and a
dead worker comes with `log_tail`. A Quack `state.db_uri` gives full status while a run is live.

A `stalled` run that died in `doing` or `validating` is recovered by `grind resume`; one that
died in a later stage must be aborted and started again.

### `grind findings`

List stored findings for the latest run or a specific run.

```bash
grind findings --cwd /path/to/target-repo
grind findings --cwd /path/to/target-repo --run-id <run_id>
grind findings --cwd /path/to/target-repo --json
```

---

## Token and cost accounting

Grind reads usage from each backend's own output and stores it per model call (`grind report` totals it by role and model).

| Backend | Input tokens | Output tokens | Cost |
|---|---|---|---|
| `claude_cli` | `usage.input_tokens` | `usage.output_tokens` | `total_cost_usd` |
| `github_cli` | prompt size at the final usage checkpoint: for a multi-turn session, the last turn's context, so a lower bound | sum of `outputTokens` over every assistant message | none in dollars; `premium_requests` is stored in the call's metadata |
| `kilo_cli` | sum of `part.tokens.input` over every `step_finish` | sum of `output` + `reasoning` over every `step_finish` (`reasoning_tokens` stored separately) | sum of `part.cost` (0 on free models) |

## Persistence layout

The local canonical ledger is DuckDB.

- DB path: `.grind/state/grind.duckdb`
- Artifacts root: `.grind/artifacts`
- Export root: `.grind/archive`

The ledger currently stores:

- runs
- tasks
- stages
- transitions
- artifacts
- findings
- dispositions
- workspace checkpoints
- validations
- operator actions

Retention posture is currently manual. Grind does not auto-delete ledger rows or
artifact history, but you can explicitly prune old terminal runs with
`grind prune --keep-last N`.

---

## Project layout

```text
src/grind/
  cli.py               # grind init, grind run, grind verify-backend
  config.py            # engine config loading and default config rendering
  artifacts/
    store.py           # local artifact writer
  engine/
    orchestrator.py    # stored-run orchestration with planning/do/validate/audit/check/act slices
    state_machine.py   # RunState transition rules
  models/              # Pydantic domain models and ledger record models
  state/
    migrations/        # DuckDB schema migrations
    repositories.py    # typed DuckDB repositories
    store.py           # bootstrap/open helpers
  verification/        # backend probe infrastructure
tests/
```

## Tests

```bash
uv run pytest
```

