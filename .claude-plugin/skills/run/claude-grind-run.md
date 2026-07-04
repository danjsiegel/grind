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
   If not initialised: run `uv run grind init` and tell the user to edit `.grind/engine.yaml` before continuing.

3. Start the run:
   ```
   uv run grind run "<objective>" --json
   ```
   Parse the JSON output.

4. Present the result:
   - If `hold_type == "plan_review"`: open the `review_paths.plan` file and show the plan inline. Tell the user to review it and use `/grind:approve` or `/grind:reject` when ready.
   - If `state == "failed"`: show the hold_reason and suggest `uv run grind inspect --run-id <id>` to see artifacts.
   - Always show: `run_id`, `state`, and the next command.

## Notes

- Do NOT start the run if the objective contains destructive operations (`rm -rf`, `git push --force`, etc.) without explicit user confirmation.
- If `--json` fails (e.g. old grind version), fall back to `uv run grind run "<objective>"` and parse the plain text output.
