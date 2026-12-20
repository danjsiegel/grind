---
name: debrief
description: Write a grind session debrief for a run and link AgentsView sessions to it.
argument-hint: "[run_id]"
---

# /grind:debrief

Write a session debrief for the current or specified run and link AgentsView sessions.

## Usage

`/grind:debrief [run_id]`

## Steps

1. Get run status to confirm it is in a terminal or operator-held state:
   ```
   grind status [--run-id <run_id>] --json
   ```

2. Write the session debrief:
   ```
   grind debrief [--run-id <run_id>] --json
   ```
   Show the path of the written session file.

3. Link AgentsView sessions (if the AgentsView DuckDB mirror exists):
   ```
   grind session-bridge [--run-id <run_id>] --json
   ```
   If it returns sessions: show them in a table (session id | agent | started_at | ended_at | tokens | outcome | health).
   If the mirror is not found: mention `agentsview duckdb push` to populate it.

4. Summary line: "Run <id> debriefed. <N> AgentsView sessions linked."

## Notes

- The debrief is written to `.grind/sessions/YYYY-MM-DD_<run_id>.md` and queued for retrieval indexing.
- AgentsView session data helps trace which agent sessions drove the implementation.
