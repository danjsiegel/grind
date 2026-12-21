---
name: run
description: Start a grind run: plan, make the change, then prove it against an engine-built difference surface. Use when the user wants a change made and independently verified, not just generated.
argument-hint: "[objective]"
---

# /grind:run

Start a new grind run against the current repository.

## Usage

`/grind:run [objective]`

If no objective is provided, ask the user for one before proceeding.

## Steps

1. Confirm the user's objective is specific, scoped, and includes a validation command (e.g. `uv run pytest tests -q`). If vague, ask one clarifying question.

2. Check if grind is initialised in the current directory:
   ```
   ls .grind/engine.yaml 2>/dev/null || echo "NOT_INITIALISED"
   ```
   If not initialised: run `grind init` (defaults to the zero-cost Kilo preset; `--preset relay` plans and adjudicates with Claude Code and executes on a free model) and then `grind verify-backend`. Report any failed probe before continuing.

3. Start the run in the background:
   ```
   grind run "<objective>" --background --json
   ```
   It returns at once with `run_id`, `pid` and `log`. Tell the user the run started.

4. Wait for the worker (see below), then present the result:
   - If `hold_type == "plan_review"`: show the plan with `grind hold-reason <run_id> --json`
     (its `review_paths.plan` file). Tell the user to review it and use `/grind:approve` or
     `/grind:reject` when ready.
   - If `state == "failed"` or `worker_state == "stalled"`: show `hold_reason` or `log_tail` and
     suggest `grind inspect <run_id>` to see artifacts.
   - Always show: `run_id`, `state`, and the next command.

## Waiting for the worker

The run executes in a detached background worker, so it keeps going even if this
session's command times out. Poll until the worker stops running:

```
while :; do
  s=$(grind status --run-id <run_id> --json)
  echo "$s" | grep -q '"worker_state": "running"' || break
  sleep 20
done
echo "$s"
```

Run that loop as a background command (stages can take many minutes; a foreground
command may hit its timeout). If it is cut off anyway, just run it again: nothing is lost.

Then read the final `grind status --run-id <run_id> --json`:
- `worker_state == "idle"` and `state == "awaiting_operator"`: the run is held; act on `hold_type`.
- `worker_state == "idle"` and `state` is `completed`, `failed` or `aborted`: the run is done.
- `worker_state == "stalled"`: the worker died mid-stage. Show `log_tail` (or the end of
  `.grind/state/logs/<run_id>.log`), then offer `grind resume <run_id> --background --json` (recovers a worker that died in `doing` or `validating`; one that died later must be aborted with `grind abort <run_id>` and the run started again).
- `source == "pid_file"` means the ledger was busy (a plain DuckDB file is locked while the
  worker writes); `worker_alive` is still accurate.

## Notes

- Do NOT start the run if the objective contains destructive operations (`rm -rf`, `git push --force`, etc.) without explicit user confirmation.
- Under `--json`, errors are also JSON on stdout: `{"error": ..., "command": ...}`.
- If `grind` is not on PATH: `uv tool install git+https://github.com/danjsiegel/grind`.
- Grind's verdict comes from the difference surface (what the engine observed changed, which claims are anchored to evidence, what validation proved). When summarising a run, lead with that, not with the model's own description of its work.
