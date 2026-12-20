---
name: status
description: Show where the latest (or a given) grind run stands: state, hold, open findings, cost.
argument-hint: "[run_id]"
---

# /grind:status

Show the current state of the most recent grind run (or a specific run).

## Usage

`/grind:status [run_id]`

## Steps

1. Run:
   ```
   grind status [--run-id <run_id>] --json
   ```

2. Parse and present as a structured summary:

   **Run** `<run_id>`
   **State** `<state>` — translate to plain English:
   - `awaiting_operator` → "Held — waiting for your decision"
   - `completed` → "Done ✓"
   - `failed` → "Failed — needs attention"
   - `doing` → "Implementing..."
   - `validating` → "Running validation commands..."
   - `checking` → "Running checker..."

   If `hold_type` is present: show the hold type label and `hold_reason`.
   If `hold_type == "plan_review"`: say "Use `/grind:approve` to proceed or `/grind:reject` to replan."
   If `open_finding_count > 0`: say "Open findings: <N> — use `/grind:findings` to review."

3. Always show the iteration count, total cost, and `updated_at`.

4. If `state` is terminal (`completed`, `failed`, `aborted`): suggest `/grind:debrief` to write a session summary.
