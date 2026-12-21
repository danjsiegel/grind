---
name: resume
description: Resume a held grind run, routing by hold type (validation_blocked, diminishing_returns, scope_expansion, ...).
argument-hint: "[run_id]"
---

# /grind:resume

Resume a held run after an operator hold.

## Usage

`/grind:resume [run_id]`

## Steps

1. If no `run_id` provided, get current run from `grind status --json`.

2. Check the current hold type:
   ```
   grind hold-reason <run_id> --json
   ```

   Handle by hold type:
   - `plan_review` → use `/grind:approve` instead (redirect the user)
   - `validation_blocked` → show the failed commands; ask if the user wants to fix them or update the policy with `grind patch-policy`
   - `diminishing_returns` or `max_iterations` → show findings with `/grind:findings`; ask whether to extend iterations or abort
   - `scope_expansion` → show violated files; ask the user to update `safe_paths` in policy pack first
   - `merge_conflict` → instruct user to resolve the git conflict manually, then resume
   - terminal state (`completed`, `failed`, `aborted`) → say "Run is already <STATE>. Use `/grind:status` for next steps."

3. For holds that are safe to resume directly:
   ```
   grind resume <run_id> --background --json
   ```
   If `hold-reason` shows `worker_state == "stalled"` and `state` is `doing` or `validating`,
   this same command recovers it. A worker that died in a later stage cannot be resumed:
   `grind abort <run_id>` and start the run again.

4. Wait for the worker (see `/grind:run`, "Waiting for the worker"), then call
   `/grind:status` and show the outcome.
