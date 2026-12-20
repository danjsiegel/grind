---
name: approve
description: Approve a grind plan-review hold and resume the run into implementation.
argument-hint: "[run_id]"
---

# /grind:approve

Approve the current plan review hold so implementation can proceed.

## Usage

`/grind:approve [run_id]`

If no `run_id` is given, use the most recent run.

## Steps

1. If no `run_id` was provided, get the current run:
   ```
   grind status --json
   ```
   Extract `run_id`. If `hold_type != "plan_review"` or `state != "awaiting_operator"`:
   say "No plan review hold is active." and stop.

2. Show the plan brief if not already shown:
   ```
   grind inspect <run_id> --json
   ```
   Find the artifact with `artifact_type == "plan_review"` and display its content.
   Ask the user to confirm they have reviewed the plan.

3. Approve:
   ```
   grind approve <run_id> --json
   ```

4. Immediately resume:
   ```
   grind resume <run_id> --json
   ```
   This kicks off the do stage. Stream progress to the user.
   When it returns, call `/grind:status` to show where the run landed.

## Notes

- Never approve without the user reviewing the plan first. Always show the plan before step 3.
- If the user wants to add a budget limit: `grind approve <run_id> --budget-limit-usd <N> --json` before resuming.
