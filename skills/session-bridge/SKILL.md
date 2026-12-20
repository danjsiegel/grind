---
name: session-bridge
description: Link AgentsView agent sessions to a grind run's time window.
argument-hint: "[run_id]"
---

# /grind:session-bridge

Link AgentsView agent sessions to a grind run to show which sessions drove the work.

## Usage

`/grind:session-bridge [run_id]`

## Steps

1. Check AgentsView mirror is available:
   ```
   ls ~/.agentsview/sessions.duckdb 2>/dev/null || echo "NOT_FOUND"
   ```
   If not found: tell the user to run `agentsview duckdb push` first and stop.

2. Run the bridge:
   ```
   grind session-bridge [--run-id <run_id>] --json
   ```

3. If sessions found: present as a table:
   | Session ID | Agent | Started | Ended | Tokens | Outcome | Health |
   List the grind run's time window alongside for comparison.

4. If no sessions found: say "No AgentsView sessions overlap with this run's time window (<created_at> to <updated_at>)."

## Context

AgentsView tracks all AI coding sessions (Claude Code, Kilo, Codex, etc.) on your machine. Grind cross-references its run timestamps against those sessions to surface which agent sessions actually drove the implementation — connecting the grind audit ledger to the agent activity log.
